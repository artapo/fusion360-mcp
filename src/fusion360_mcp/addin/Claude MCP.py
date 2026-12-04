"""Fusion 360 side of the Claude MCP bridge.

Runs an HTTP server on a background thread. Fusion's API is main-thread-only,
so requests are handed to Fusion via a CustomEvent and the HTTP thread blocks
on an Event until the main thread posts the result back.

Must be an ADD-IN, not a script: a script's run() returns and Fusion tears
down its context, so the custom event stops being serviced and every
request hangs until timeout.

Install: Utilities > ADD-INS > Add-Ins tab, or copy this folder into
%APPDATA%/Autodesk/Autodesk Fusion 360/API/AddIns/.

Auth: requests must carry 'Authorization: Bearer <token>' matching
~/.claude-fusion-secret. Without it any local process could execute
arbitrary Python in this Fusion session.
"""

import base64
import collections
import http.server
import inspect
import json
import os
import queue
import re
import secrets
import tempfile
import threading
import time
import traceback

import adsk.core
import adsk.fusion  # noqa: F401  (available to eval'd code)

PORT = 8766  # ponytail: 8765 is taken by jlceda-bridge
MARGIN = 10  # server.py waits timeout + MARGIN for a reply; keep the two equal
EVENT_ID = 'claude_mcp_exec'

app = adsk.core.Application.get()
ui = app.userInterface

# Module-level so Fusion's GC doesn't eat the handlers/server mid-session.
_handlers = []
_server = None
_thread = None
_custom_event = None
_pending = queue.Queue()
# Guards job['state'] (queued -> running -> done | cancelled), which the HTTP
# thread and the main thread both flip: a timed-out caller cancels a queued
# job only if the main thread has not claimed it yet.
_lock = threading.Lock()
_running = None  # the job on the main thread right now, for the health probe
_draining = False  # notify() is on the stack (adsk.doEvents() can re-enter it)
_late = []  # outcomes of calls that finished after their caller gave up

TRACE = os.path.join(os.path.dirname(__file__), 'bridge_trace.log')
SECRET_FILE = os.path.join(os.path.expanduser('~'), '.claude-fusion-secret')
_secret = ''


def _load_secret():
    """Read the shared token, creating one on first run."""
    try:
        with open(SECRET_FILE, encoding='utf-8') as fh:
            token = fh.read().strip()
        if token:
            return token
    except OSError:
        pass
    token = secrets.token_urlsafe(32)
    with open(SECRET_FILE, 'w', encoding='utf-8') as fh:
        fh.write(token)
    return token


def _trace(msg):
    """Thread-safe trace; app.log() is main-thread-only and silently drops."""
    try:
        with open(TRACE, 'a', encoding='utf-8') as fh:
            fh.write(time.strftime('%H:%M:%S') + ' ' + threading.current_thread().name + ' ' + str(msg) + chr(10))
    except Exception:  # noqa: BLE001
        pass


class _ExecHandler(adsk.core.CustomEventHandler):
    """Runs on Fusion's main thread. Pops one job, executes it, unblocks HTTP."""

    def notify(self, args):
        # Drain instead of popping one per event: if Fusion ever coalesces
        # events while the main thread is busy, a job would otherwise sit
        # until its caller times out.
        global _running, _draining  # noqa: PLW0603
        # adsk.doEvents() inside a call can deliver our own event again. A
        # nested drain would run other jobs mid-call and clear _running while
        # the outer one still runs; the outer loop picks them up afterwards.
        if _draining:
            return
        _draining = True
        try:
            self._drain()
        finally:
            _draining = False

    def _drain(self):
        global _running, _client  # noqa: PLW0603
        while True:
            try:
                job = _pending.get_nowait()
            except queue.Empty:
                return
            with _lock:
                # Caller timed out: never run it. The deadline is checked here
                # too because a long API call on this thread holds the GIL and
                # can starve the HTTP thread, so its own cancel may come late.
                if job['state'] == 'queued' and time.monotonic() > job['deadline']:
                    job['state'] = 'cancelled'
                if job['state'] != 'queued':
                    continue
                job['state'] = 'running'
                job['t0'] = time.monotonic()
                _running = job
                _client = job.get('client', '')
            try:
                # Docs require terminating the active command before an event
                # handler modifies the model, else Fusion can crash.
                if ui.activeCommand != 'SelectCommand':
                    ui.commandDefinitions.itemById('SelectCommand').execute()
                job['result'] = _run_code(job['code'])
            except Exception:  # noqa: BLE001 - report everything back to the client
                job['result'] = {'ok': False, 'error': traceback.format_exc()}
            finally:
                if job['result'] is None:  # a BaseException escaped the try
                    job['result'] = {'ok': False, 'error': 'call was interrupted'}
                job['result']['ms'] = int((time.monotonic() - job['t0']) * 1000)
                with _lock:
                    job['state'] = 'done'
                    _running = None
                    if job['abandoned']:
                        try:
                            _late.append(_late_note(job))
                        except Exception:  # noqa: BLE001 - never skip done.set()
                            _trace('late note failed: ' + traceback.format_exc())
                job['done'].set()


def _late_note(job) -> str:
    """One line on a call that finished after its caller stopped waiting."""
    res = job['result']
    body = repr(res.get('result')) if res.get('ok') else res.get('error', '')
    code = ' '.join(job['code'].split())[:60]
    return '"%s" %s after %d ms: %s' % (
        code, 'finished' if res.get('ok') else 'failed', res['ms'], body[:300])


def _snapshot() -> str:
    """Compact text state of the design. The cheap alternative to a screenshot.

    ASCII only: mm3 not mm³. Identical bodies collapse into one line, so a
    50-instance pattern costs the same as one body.
    """
    d = adsk.fusion.Design.cast(app.activeProduct)
    if not d:
        return 'no active design (Manufacture workspace?)'
    r = d.rootComponent

    groups = collections.OrderedDict()
    for b in r.bRepBodies:
        bb = b.boundingBox
        key = (
            round(b.physicalProperties.volume * 1000, 3),
            round((bb.maxPoint.x - bb.minPoint.x) * 10, 3),
            round((bb.maxPoint.y - bb.minPoint.y) * 10, 3),
            round((bb.maxPoint.z - bb.minPoint.z) * 10, 3),
            b.faces.count,
            b.isVisible,
        )
        groups.setdefault(key, []).append(b.name)

    parametric = d.designType == adsk.fusion.DesignTypes.ParametricDesignType
    out = ['doc: %s  [%s]  sketches:%d  timeline:%s' % (
        app.activeDocument.name,
        d.unitsManager.defaultLengthUnits,
        r.sketches.count,
        d.timeline.count if parametric else 'direct',
    )]

    params = [p for p in d.userParameters]
    if params:
        out.append('params: ' + ', '.join(
            '%s=%s' % (p.name, p.expression) for p in params[:12]))

    out.append('bodies: %d' % r.bRepBodies.count)
    for (vol, x, y, z, nf, vis), names in groups.items():
        label = names[0] if len(names) == 1 else '%s x%d' % (names[0], len(names))
        out.append('  %-26s %10.3f mm3  %gx%gx%g  faces:%d%s' % (
            label, vol, x, y, z, nf, '' if vis else '  [hidden]'))

    if not groups:
        out.append('  (none)')

    # Mesh bodies are not in bRepBodies; without this an imported STL is
    # invisible here. ponytail: no grouping, add it if patterns of meshes show up.
    if r.meshBodies.count:
        out.append('meshes: %d' % r.meshBodies.count)
        for m in r.meshBodies:
            bb = m.boundingBox
            out.append('  %-26s %gx%gx%g mm  tris:%d%s' % (
                m.name,
                round((bb.maxPoint.x - bb.minPoint.x) * 10, 3),
                round((bb.maxPoint.y - bb.minPoint.y) * 10, 3),
                round((bb.maxPoint.z - bb.minPoint.z) * 10, 3),
                m.mesh.triangleCount, '' if m.isVisible else '  [hidden]'))

    # Assemblies keep their bodies inside components, so the root-only lists
    # above read 0 there. Measured: ~5-15 us per occurrence for these calls and
    # one bounding box per *unique* component, so the walk is left unbounded
    # (allOccurrences itself is O(n)); the line cap keeps the text short.
    occs = r.allOccurrences
    if occs.count:
        comps = collections.OrderedDict()
        grounded = hidden = depth = 0
        for o in occs:
            c = o.component
            comps.setdefault(c.name, [c, 0])[1] += 1
            grounded += o.isGrounded
            hidden += not o.isLightBulbOn
            depth = max(depth, o.fullPathName.count('+') + 1)
        out.append('components: %d occurrences, %d unique, depth:%d%s%s' % (
            occs.count, len(comps), depth,
            ', grounded:%d' % grounded if grounded else '',
            ', hidden:%d' % hidden if hidden else ''))
        # ponytail: 40 component lines, most-instanced first (stable sort keeps
        # first-seen order on ties); the rest is only counted.
        ranked = sorted(comps.values(), key=lambda v: -v[1])
        # boundingBox is loose by ~0.02 mm (preciseBoundingBox: 1-4 ms each and
        # grows with geometry), so round to 0.1 mm; the size is approximate.
        for c, n in ranked[:40]:
            bb = c.boundingBox
            out.append('  %-26s bodies:%d  %gx%gx%g mm' % (
                c.name if n == 1 else '%s x%d' % (c.name, n), c.bRepBodies.count,
                round((bb.maxPoint.x - bb.minPoint.x) * 10, 1),
                round((bb.maxPoint.y - bb.minPoint.y) * 10, 1),
                round((bb.maxPoint.z - bb.minPoint.z) * 10, 1)))
        if len(ranked) > 40:
            out.append('  ... %d more components' % (len(ranked) - 40))

    counts = [(len(r.allJoints), 'joints'), (len(r.allAsBuiltJoints), 'as-built joints'),
              (len(r.allRigidGroups), 'rigid groups')]
    if any(n for n, _ in counts):
        out.append(', '.join('%s: %d' % (k, n) for n, k in counts if n))

    # What the timeline holds, by type. These are the entries undo() removes,
    # so seeing them saves a reconnaissance call before rolling anything back.
    if parametric and d.timeline.count:
        kinds = collections.OrderedDict()
        # ponytail: timeline.item(i) is the cost (the .entity read after it is
        # free) and it grows with the model: 0.9 ms/entry at 70 occurrences,
        # 4.6 ms at 640. So type only the newest 200 entries (the ones undo()
        # touches); older ones are only counted. A count cap, not a time
        # budget: the same model must always print the same line, or the
        # before/after-undo comparison flakes.
        total = d.timeline.count
        seen = min(total, 200)
        for i in range(total - seen, total):
            ent = d.timeline.item(i).entity
            name = type(ent).__name__ if ent else 'unknown'
            kinds[name] = kinds.get(name, 0) + 1
        out.append('timeline: %s%s' % (
            'newest %d of %d: ' % (seen, total) if seen < total else '',
            ', '.join('%dx%s' % (n, k) if n > 1 else k for k, n in kinds.items())))
    return chr(10).join(out)


def _screenshot(width=1000, height=750, view=None) -> dict:
    """Viewport as base64 PNG, returned inline. No file left behind.

    view: named ViewOrientations member (e.g. 'IsoTopRight', 'Front'), or
    None to keep the current camera.
    """
    vp = app.activeViewport
    if view:
        orient = getattr(adsk.core.ViewOrientations, view + 'ViewOrientation', None)
        if orient is None:
            return {'ok': False, 'error': 'unknown view %r' % view}
        cam = vp.camera
        cam.viewOrientation = orient
        cam.isFitView = True
        vp.camera = cam
    vp.refresh()

    path = os.path.join(tempfile.gettempdir(), 'claude_fusion_shot.png')
    if not vp.saveAsImageFile(path, width, height):
        return {'ok': False, 'error': 'saveAsImageFile failed'}
    try:
        with open(path, 'rb') as fh:
            data = base64.b64encode(fh.read()).decode('ascii')
    finally:
        try:
            os.remove(path)  # ponytail: temp file is an implementation detail
        except OSError:
            pass
    return {'ok': True, 'image': data, 'mime': 'image/png'}


def _api(obj, grep=None) -> str:
    """List what `obj` actually offers: methods with signatures, properties.

    The cure for guessing method names. The stubs carry full typed
    signatures (createInput(profile, axis, operation) -> RevolveFeatureInput),
    so one cheap call replaces a write-fail-read-traceback round trip.

    obj may be an instance or a class; grep filters by substring.
    """
    cls = obj if inspect.isclass(obj) else type(obj)
    methods, props = [], []
    for name in dir(cls):
        if name.startswith('_'):
            continue
        if grep and grep.lower() not in name.lower():
            continue
        try:
            attr = getattr(cls, name)
        except Exception:  # noqa: BLE001 - some descriptors raise off-instance
            continue
        if isinstance(attr, property):
            props.append(name)
        elif callable(attr):
            try:
                params = list(inspect.signature(attr).parameters.values())
                if params and params[0].name == 'self':  # keep staticmethod args
                    params = params[1:]
                sig = '(%s)' % ', '.join(str(p) for p in params)
            except (TypeError, ValueError, IndexError):
                sig = '(?)'
            methods.append(name + sig)
        else:
            props.append(name)

    out = [cls.__name__ + (' (filter: %s)' % grep if grep else '')]
    if methods:
        out.append('methods:')
        out += ['  ' + m for m in methods]
    if props:
        out.append('props: ' + ', '.join(props))
    if not methods and not props:
        out.append('  (nothing matched)')
    return chr(10).join(out)


# createInput(...) and similar take different args per feature type; the
# traceback alone doesn't say which. Pull the real signature from the stubs.
def _signature_hint(exc: BaseException, scope: dict) -> str:
    """On a TypeError/AttributeError, append the real signature if findable."""
    msg = str(exc)
    m = re.search(r'(\w+)\(\) (?:missing|takes)', msg)
    if not m:
        return ''
    fname = m.group(1)
    # Walk the last frame's locals/globals for an object exposing that method.
    tb = exc.__traceback__
    while tb and tb.tb_next:
        tb = tb.tb_next
    candidates = {}
    if tb:
        candidates.update(tb.tb_frame.f_locals)
    candidates.update(scope)
    for obj in list(candidates.values()):
        fn = getattr(obj, fname, None)
        if fn is None or not callable(fn):
            continue
        try:
            sig = str(inspect.signature(fn))
        except (TypeError, ValueError):
            doc = (inspect.getdoc(fn) or '').strip().splitlines()
            if not doc:
                continue
            sig = doc[0]
        return ('\n\nHint: %s.%s%s'
                % (type(obj).__name__, fname, sig))
    return ''


# What the last state-changing call of each client created, for undo().
# Keyed by the MCP server process (one per Claude Code session), so one
# session's undo() never takes back another's work. No entry: nothing to undo.
_checkpoints = {}
_client = ''  # client of the job running on the main thread right now

# How many of the newest timeline entries a call's checkpoint lists. Reading
# an entry costs 0.4-1.5 ms on a heavy assembly and this runs before every
# call, so the whole history is out of the question.
TAIL = 10  # ~2 ms per entry at 400 occurrences: 24 cost 48 ms per call


def _timeline():
    """The active parametric timeline, or None (direct modelling has none)."""
    d = adsk.fusion.Design.cast(app.activeProduct)
    if not d or d.designType != adsk.fusion.DesignTypes.ParametricDesignType:
        return None
    return d.timeline


def _delete_entry(entry) -> bool:
    """Delete one timeline entry, on old and new Fusion alike.

    TimelineObject.isDeletable/deleteObject only exist from a certain version
    on (absent in 2704.1.36); deleting entry.entity removes the feature and
    its timeline row either way. Without the fallback the whole rollback
    raised AttributeError and was swallowed as best-effort, so a failed call
    silently kept its geometry.
    """
    if getattr(entry, 'isDeletable', False) and hasattr(entry, 'deleteObject'):
        entry.deleteObject()
        return True
    ent = getattr(entry, 'entity', None)
    if ent is not None and hasattr(ent, 'deleteMe'):
        return bool(ent.deleteMe())
    return False


def _rollback_to(mark: int) -> int:
    """Delete every timeline entry after `mark`. Returns how many went.

    Not used by the bridge itself: the skill calls it for a multi-step manual
    rollback. Moving the marker alone only suppresses features -- they stay
    in the timeline and come back if anything rolls forward. Deleting is what
    actually undoes the work.
    """
    tl = _timeline()
    if tl is None:
        return 0
    removed = 0
    for i in range(tl.count - 1, mark - 1, -1):
        if _delete_entry(tl.item(i)):
            removed += 1
    tl.markerPosition = tl.count  # leave the marker at the end, not mid-history
    return removed


def _mark(design) -> dict:
    """What a parametric design's timeline holds before a call: the newest
    entries (from the marker on, and at least the last TAIL), plus the entry
    just before them as an edge.

    A count alone is not enough to undo a call. When the marker sits
    mid-history, Fusion inserts new features at the marker, not at the end,
    so "everything after the old count" would be the tail of the existing
    history -- deleting it removed features the call never touched. Listing
    the entries lets new ones be told apart wherever they landed.

    Only the window is listed: reading every entry cost 1.7 s per call on a
    1128-entry assembly. New entries land at the marker, which is inside the
    window; a call that moves the marker further back changes the edge, and
    the rollback then refuses instead of guessing.

    The design is kept so the rollback works on the document the call
    changed, not on whichever one is active by then.
    """
    tl = design.timeline
    n, marker = tl.count, tl.markerPosition
    # ponytail: with the marker rolled back far, the window is everything
    # after it and each call pays the full per-entry cost again (~1.7 s at
    # 1128 entries); put the marker back at the end for speed.
    start = max(0, min(n - TAIL, marker))
    edge = None
    # A group row, or a feature with no public API, has entity None, and
    # None == None would match any other such row: the edge must be real.
    while start:
        edge = tl.item(start - 1).entity
        if edge is not None:
            break
        start -= 1
    return {'design': design, 'count': n, 'marker': marker, 'start': start,
            'edge': edge, 'window': [tl.item(i).entity for i in range(start, n)]}


def _new_entries(mark):
    """(index, entity) of each entry the call added, newest first, and
    whether that accounts for every entry it added.

    Entities are compared with ==, never by entityToken (not guaranteed
    stable) or by name (the call may have renamed things).
    """
    tl = mark['design'].timeline
    start, window = mark['start'], mark['window']
    if start and not tl.item(start - 1).entity == mark['edge']:
        return [], False  # history before the window changed: can't tell
    new = []
    for i in range(tl.count - 1, start - 1, -1):
        ent = tl.item(i).entity
        # ponytail: entity-less rows the call added (a group) can't be told
        # apart; they make the result incomplete and the caller is warned.
        if ent is not None and not any(ent == w for w in window):
            new.append((i, ent))
    # More "new" entries than the call added means an old one failed to
    # match (or the call deleted old work): deleting them could hit history
    # the call never made, so trust none of them.
    added = tl.count - mark['count']
    if len(new) > added:
        return [], False
    return new, len(new) == added


def _restore_marker(tl, mark) -> None:
    """Put the marker back: at the end if it was there (wherever the end is
    now), else where it was."""
    at_end = mark['marker'] == mark['count']
    tl.markerPosition = tl.count if at_end else min(mark['marker'], tl.count)


def _rollback_new(mark: dict) -> int:
    """Delete the timeline entries that were not there at `mark`, wherever
    they were inserted, and put the marker back. Returns how many went.

    Works on the marked design's timeline even when another document is
    active (Fusion allows deleting there).
    """
    if not _alive(mark['design']):
        return 0
    tl = mark['design'].timeline
    new, complete = _new_entries(mark)
    # Newest first: deleting index i never shifts a lower one still to go.
    removed = sum(1 for i, _ in new if _delete_entry(tl.item(i)))
    _restore_marker(tl, mark)
    if not complete:
        raise RuntimeError(
            '%d entr%s removed, but the call also edited history before the '
            'last %d entries (or added an entry with no entity), so the rest '
            'could not be told apart and was left in place'
            % (removed, 'y' if removed == 1 else 'ies', len(mark['window'])))
    return removed


def _added(mark: dict) -> dict:
    """Checkpoint for undo(): the entities this call created, not the state
    before it. Deleting exactly those leaves alone whatever another client,
    or the user in the UI, did after the call."""
    new, complete = _new_entries(mark)
    tl = mark['design'].timeline
    return {'design': mark['design'], 'entities': [e for _, e in new],
            'complete': complete, 'marker': mark['marker'], 'count': mark['count'],
            'after': (tl.markerPosition, tl.count)}


def _undo() -> str:
    """Undo this client's last state-changing fusion_eval call."""
    cp = _checkpoints.pop(_client, None)  # ponytail: one level per client
    if cp is None:
        return 'nothing to undo (last call changed nothing, or already undone)'
    if not _alive(cp['design']):
        return 'nothing to undo: the document that call changed was closed'
    tl = cp['design'].timeline
    untouched = (tl.markerPosition, tl.count) == cp['after']
    removed, failed = 0, 0
    for ent in cp['entities']:  # newest first
        if not _alive(ent):
            continue  # already deleted, by the user or a later call
        try:
            to = getattr(ent, 'timelineObject', None)
            if _delete_entry(to) if to is not None else bool(ent.deleteMe()):
                removed += 1
            else:
                failed += 1
        except Exception:  # noqa: BLE001 - keep going, report the count
            _trace('undo delete failed: ' + traceback.format_exc())
            failed += 1
    # Nothing happened since that call: put the marker back where it was
    # before it. Otherwise leave it: Fusion already shifts it down when an
    # entry before it goes, and resetting it would roll back (suppress) work
    # done after the call, or undo the user's own marker move.
    if untouched:
        _restore_marker(tl, cp)
    note = '' if cp['complete'] else (
        ' (that call also added entries that could not be identified; '
        'they are still in the timeline)')
    if failed:
        note += ' (%d could not be deleted)' % failed
    return 'undone in %s: %d timeline entr%s removed, marker at %d of %d%s' % (
        cp['design'].parentDocument.name, removed,
        'y' if removed == 1 else 'ies', tl.markerPosition, tl.count, note)


def _alive(obj) -> bool:
    """False once the object's document is gone (the call closed it).

    Ask the Design, not the Timeline: on a closed document Design.isValid and
    rootComponent.isValid turn False, but Timeline.isValid stays True while
    timeline.count raises "4 : An API Object refers to a deleted Object".
    """
    try:
        return obj is not None and obj.isValid
    except Exception:  # noqa: BLE001 - a dead wrapper can raise on any access
        return False


def _delta(mark, tl, bodies_before, root) -> str:
    """One line on what the call changed in the model, or '' if nothing did."""
    bits = []
    if mark is not None and tl.count != mark:
        bits.append('timeline %d->%d' % (mark, tl.count))
    if root:
        now = root.bRepBodies.count
        if now != bodies_before:
            diff = now - bodies_before
            bits.append('%+d %s' % (diff, 'body' if abs(diff) == 1 else 'bodies'))
    return ', '.join(bits)


def _run_code(code: str) -> dict:
    """Exec user code with Fusion globals; return whatever it puts in `result`."""
    scope = {
        'adsk': adsk,
        'app': app,
        'ui': ui,
        'design': adsk.fusion.Design.cast(app.activeProduct),
        'root': None,
        'result': None,
        'snapshot': _snapshot,
        'screenshot': _screenshot,
        'undo': _undo,
        'api': _api,
    }
    if scope['design']:
        scope['root'] = scope['design'].rootComponent
    design0 = scope['design']  # the user code may rebind `design`

    # Checkpoint on the entries themselves, not on a position: the marker can
    # sit behind the end (user rolled back in the UI, or the call moved it),
    # and new features then land mid-history, not after the old count.
    tl = _timeline()
    # `if tl is None`, never `if tl`: Timeline implements __len__, so an empty
    # one is falsy and `tl.count if tl else None` silently disabled rollback
    # and undo() in every fresh document -- the exact case a first model hits.
    mark = _mark(design0) if tl is not None else None
    bodies_before = scope['root'].bRepBodies.count if scope['root'] else 0

    try:
        exec(code, scope)  # noqa: S102 - arbitrary execution is the whole point
    except BaseException as exc:  # noqa: BLE001 - report everything back
        # Roll back whatever the failed call managed to create, so a crash
        # halfway through never leaves half-built geometry behind.
        undone = 0
        rollback_err = ''
        if mark is not None and _alive(design0) and tl.count > mark['count']:
            try:
                undone = _rollback_new(mark)
            except Exception:  # noqa: BLE001 - rollback is best-effort
                _trace('rollback failed: ' + traceback.format_exc())
                rollback_err = traceback.format_exc().strip().splitlines()[-1]
            # Report a silent no-op too: geometry surviving the error is
            # something the caller must know before trying again.
            if _alive(design0) and tl.count > mark['count'] and not rollback_err:
                rollback_err = 'no entry could be deleted'
        # The previous call's checkpoint stays: this one was rolled back, so
        # that call is still the last change and still exactly undoable.
        err = traceback.format_exc()
        if isinstance(exc, (TypeError, AttributeError)):
            err += _signature_hint(exc, scope)
        if undone:
            err += ('\n\nRolled back %d timeline entr%s created before the error.'
                    % (undone, 'y' if undone == 1 else 'ies'))
        if rollback_err:
            err += ('\n\nWARNING: rollback failed (%s) -- geometry from this '
                    'call is still in the model. Clean it up before retrying.'
                    % rollback_err)
        return {'ok': False, 'error': err}

    # The call may have closed the document it started in: its timeline and
    # root are dead wrappers now, and reading them raised after the code had
    # already succeeded. Nothing to checkpoint or report then. An older
    # checkpoint is kept: it carries its own design, and undo() checks it.
    if not _alive(design0):
        tl, mark = None, None
        scope['root'] = None

    # Only remember a checkpoint when the call actually built something;
    # undo() after a read-only call would otherwise clobber earlier work.
    if mark is not None and tl.count > mark['count']:
        # The call already succeeded: a failure here must not report it as
        # failed (the caller would retry and build it twice).
        try:
            _checkpoints[_client] = _added(mark)
        except Exception:  # noqa: BLE001
            _trace('checkpoint failed: ' + traceback.format_exc())
            _checkpoints.pop(_client, None)  # never undo an older call instead
        for k in [k for k, v in _checkpoints.items() if not _alive(v['design'])]:
            del _checkpoints[k]  # closed documents: nothing left to undo there

    value = scope.get('result')
    try:
        json.dumps(value)
    except (TypeError, ValueError):
        value = repr(value)

    # Report what the call did to the model. A build that returns nothing
    # otherwise comes back as null, and the caller spends a snapshot() just
    # to find out whether it worked.
    changed = _delta(mark['count'] if mark is not None else None, tl,
                     bodies_before, scope['root'])
    if changed:
        return {'ok': True, 'result': value, 'changed': changed}
    return {'ok': True, 'result': value}


class _Handler(http.server.BaseHTTPRequestHandler):
    def do_POST(self):  # noqa: N802 - stdlib naming
        try:
            self._post()
        except Exception:  # noqa: BLE001
            _trace('do_POST crashed: ' + traceback.format_exc())
            raise

    def _authed(self):
        # compare_digest: constant-time, so a wrong token leaks no timing info.
        got = self.headers.get('Authorization', '')
        if secrets.compare_digest(got, 'Bearer ' + _secret):
            return True
        self._reply(401, {'ok': False, 'error': 'Unauthorized'})
        return False

    def do_GET(self):  # noqa: N802 - stdlib naming
        """Health probe, answered here on the HTTP thread: it must work while
        the main thread is stuck, which is exactly when the caller asks."""
        if not self._authed():
            return
        job = _running
        self._reply(200, {
            'ok': True, 'busy': job is not None,
            'running_s': round(time.monotonic() - job['t0'], 1) if job else None,
            'queued': _pending.qsize(), 'late': len(_late)})

    def _post(self):
        if not self._authed():
            return
        try:
            length = int(self.headers.get('Content-Length', 0))
            body = json.loads(self.rfile.read(length) or b'{}')
            code = body.get('code', '')
            timeout = float(body.get('timeout', 60))
            if not isinstance(code, str):
                raise TypeError('code must be a string')
            client = str(body.get('client', ''))  # older servers send none
        except (ValueError, TypeError, AttributeError):
            self._reply(400, {'ok': False, 'error': 'Bad request body'})
            return
        timeout = max(1.0, min(600.0, timeout))  # same clamp as the server

        job = {'code': code, 'client': client, 'result': None, 'done': threading.Event(),
               'state': 'queued', 'abandoned': False,
               'deadline': time.monotonic() + timeout}
        _pending.put(job)
        # fireCustomEvent requires the additionalInfo payload; the 1-arg
        # form raises and kills the handler thread.
        app.fireCustomEvent(EVENT_ID, '{}')  # wake the main thread

        job['done'].wait(timeout=timeout)
        # A long Fusion API call holds the GIL, so this thread can wake far
        # past its deadline, usually just as that call returns. Give the main
        # thread a moment to finish instead of answering "still running".
        if not job['done'].is_set() and time.monotonic() > job['deadline'] + 0.5:
            job['done'].wait(timeout=1)
        # Decide and build the reply under the lock, and never write
        # job['result'] from this thread: the main thread may finish the job
        # in any gap. Draining _late in the same section also keeps this
        # job's own late note out of the reply that says it is still running.
        with _lock:
            state = job['state']
            # 'cancelled' already: the main thread saw the deadline pass first.
            if state in ('queued', 'cancelled'):
                job['state'] = 'cancelled'  # notify() skips it
                run = _running
                busy = ('busy with another call for %.0fs' % (time.monotonic() - run['t0'])
                        if run else 'busy with something other than a call (a '
                        'long compute or a modal dialog open in Fusion)')
                result = {'ok': False, 'error': (
                    "timed out after %gs: Fusion's main thread is %s. This "
                    'call never started and was cancelled, so retrying is '
                    'safe once Fusion is responsive.' % (timeout, busy))}
            elif state == 'running':
                job['abandoned'] = True  # its outcome goes into _late
                result = {'ok': False, 'error': (
                    "still running after %gs on Fusion's main thread and "
                    'cannot be interrupted. Do NOT retry it: that would run '
                    'it twice. Its outcome comes with the next reply.'
                    % timeout)}
            else:  # done, possibly in the gap after wait() gave up
                result = dict(job['result'])
            # Starved past the server's own wait, the caller has hung up and
            # this reply goes nowhere: keep the outcome for the next one, and
            # leave the queued notes for a reply someone reads.
            if time.monotonic() > job['deadline'] + MARGIN - 1:
                if state == 'done':
                    _late.append(_late_note(job))
            elif _late:
                result['late'] = ' | '.join(_late)
                del _late[:]
        self._reply(200, result)

    def _reply(self, status, payload):
        body = json.dumps(payload).encode()
        self.send_response(status)
        # charset matters: without it accented output comes back as mojibake
        # (mm3 -> mmÂ³) because the client falls back to latin-1.
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        pass  # ponytail: silence stdlib's stderr logging, Fusion has no console


def run(_context):
    global _server, _thread, _custom_event, _secret  # noqa: PLW0603

    try:
        _secret = _load_secret()
        # Re-running the script stops a previous instance. The old server
        # owns the port, so it must be shut down or the bind below fails and
        # the stale (possibly outdated) instance keeps serving.
        if _server:
            _server.shutdown()
            _server.server_close()
            _server = None
        try:
            app.unregisterCustomEvent(EVENT_ID)
        except Exception:  # noqa: BLE001
            pass

        _custom_event = app.registerCustomEvent(EVENT_ID)
        handler = _ExecHandler()
        _custom_event.add(handler)
        _handlers.append(handler)

        _server = http.server.ThreadingHTTPServer(('127.0.0.1', PORT), _Handler)
        _thread = threading.Thread(target=_server.serve_forever, daemon=True)
        _thread.start()

        # Add-in: no autoTerminate needed, Fusion keeps the module alive
        # until stop(). A script's run() returns and tears down the
        # context, which is why the custom event was never serviced.
        # No messageBox on success: it is modal, so with "Run on Startup" it
        # held Fusion's main thread at every launch until someone clicked OK,
        # and no call could run meanwhile. The Text Commands panel gets the
        # line instead; a failure below still pops up, since then nothing works.
        _trace('bridge listening on 127.0.0.1:' + str(PORT))
        app.log('Claude MCP bridge listening on 127.0.0.1:' + str(PORT))
    except Exception:  # noqa: BLE001
        # app.log() is main-thread-only and silently drops; trace to file
        # and surface the failure instead of dying quietly.
        _trace('run() failed: ' + traceback.format_exc())
        ui.messageBox('Claude MCP failed to start: ' + traceback.format_exc())


def stop(_context):
    if _server:
        _server.shutdown()
        _server.server_close()
    try:
        app.unregisterCustomEvent(EVENT_ID)
    except Exception:  # noqa: BLE001
        pass
