"""Minimal protocol check: python test_mcp_server.py"""
import io, json, os, re, subprocess, sys, threading, time, types

SERVER = os.path.join('src', 'fusion360_mcp', 'server.py')

REQS = [
    {'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {}},
    {'jsonrpc': '2.0', 'method': 'notifications/initialized'},
    {'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list'},
    {'jsonrpc': '2.0', 'id': 3, 'method': 'tools/call',
     'params': {'name': 'fusion_eval', 'arguments': {'code': 'result = 1'}}},
]

out = subprocess.run(
    [sys.executable, SERVER],
    input='\n'.join(json.dumps(r) for r in REQS),
    capture_output=True, text=True, timeout=90,
).stdout
lines = [json.loads(l) for l in out.splitlines() if l.strip()]

assert len(lines) == 3, f'expected 3 replies (notification unanswered), got {len(lines)}: {lines}'
assert [l['id'] for l in lines] == [1, 2, 3], lines
assert lines[0]['result']['serverInfo']['name'] == 'fusion360', lines[0]
assert lines[1]['result']['tools'][0]['name'] == 'fusion_eval', lines[1]
block = lines[2]['result']['content'][0]
assert block['type'] == 'text', block
text = block['text']
assert text == '1' or 'Cannot reach Fusion' in text, text
live = text == '1'

# Image blocks must come back as MCP image content, not a JSON blob of base64.
if live:
    out = subprocess.run(
        [sys.executable, SERVER],
        input=json.dumps({'jsonrpc': '2.0', 'id': 4, 'method': 'tools/call',
                          'params': {'name': 'fusion_eval',
                                     'arguments': {'code': 'result = screenshot(200, 150)'}}}),
        capture_output=True, text=True, timeout=90,
    ).stdout
    img = json.loads(out.splitlines()[0])['result']['content'][0]
    assert img['type'] == 'image', img
    assert img['mimeType'] == 'image/png', img
    assert len(img['data']) > 100, 'empty image payload'

def call(code, _id=[10]):
    """Run one code string through the server, return the first content block."""
    _id[0] += 1
    out = subprocess.run(
        [sys.executable, SERVER],
        input=json.dumps({'jsonrpc': '2.0', 'id': _id[0], 'method': 'tools/call',
                          'params': {'name': 'fusion_eval', 'arguments': {'code': code}}}),
        capture_output=True, text=True, timeout=90,
    ).stdout
    block = json.loads(out.splitlines()[0])['result']['content'][0]
    # Slow calls end in an elapsed-time trailer; it varies run to run, so
    # strip it before comparing snapshots.
    block['text'] = re.sub(r'\n\[\d+ ms\]$', '', re.sub(r', \d+ ms\]$', ']', block['text']))
    return block

# undo(): a failed call rolls itself back, and a good call is undoable once.
if live:
    before = call('result = snapshot()')['text']
    # A previous failed run can leave TEST_* geometry behind, and then every
    # assert below compares against a dirty baseline and blames the wrong
    # thing. Say so instead.
    assert 'TEST_' not in before, (
        'leftover test geometry in the open document -- delete the TEST_* '
        'bodies and their timeline entries, then rerun:\n' + before)

    build = ("import adsk.core, adsk.fusion\n"
             "sk = root.sketches.add(root.xYConstructionPlane)\n"
             "sk.sketchCurves.sketchCircles.addByCenterRadius("
             "adsk.core.Point3D.create(0,0,0), 1.0)\n"
             "ext = root.features.extrudeFeatures\n"
             "inp = ext.createInput(sk.profiles.item(0),"
             " adsk.fusion.FeatureOperations.NewBodyFeatureOperation)\n"
             "inp.setDistanceExtent(False, adsk.core.ValueInput.createByReal(0.5))\n"
             "ext.add(inp).bodies.item(0).name = %r\n")

    # A call that raises after building must leave nothing behind.
    crashed = call(build % 'TEST_CRASH' + "raise RuntimeError('boom')")['text']
    assert 'Rolled back' in crashed, crashed
    assert call('result = snapshot()')['text'] == before, 'crash left geometry behind'

    # A call that succeeds is undoable, exactly once.
    built = call(build % 'TEST_UNDO')['text']
    # It reports what it changed, so a build needs no snapshot to confirm.
    assert '[timeline' in built and 'body' in built, built
    state = call('result = snapshot()')['text']
    assert state != before, 'build did nothing'
    # snapshot() names what the timeline holds, not just how much.
    assert 'ExtrudeFeature' in state, state
    # A failed call in between is rolled back and must not cost the undo of
    # the build before it.
    assert 'Rolled back' in call(build % 'TEST_CRASH2' + "raise RuntimeError('boom')")['text']
    assert 'undone' in call('result = undo()')['text']
    assert call('result = snapshot()')['text'] == before, 'undo did not restore state'
    assert 'nothing to undo' in call('result = undo()')['text'], 'undo went too far'


# api(): introspection over the installed stubs. Runs without Fusion open --
# the stubs carry the same signatures the live objects do.
STUBS = os.path.join(os.path.expanduser('~'), 'AppData', 'Roaming', 'Autodesk',
                     'Autodesk Fusion 360', 'API', 'Python', 'defs')
if os.path.isdir(STUBS):
    import inspect, io, types, warnings
    sys.path.insert(0, STUBS)
    with warnings.catch_warnings():
        warnings.simplefilter('ignore')  # stub docstrings have bad escapes
        import adsk.core, adsk.fusion

    addin = io.open(os.path.join('src', 'fusion360_mcp', 'addin', 'Claude MCP.py'),
                    encoding='utf-8').read()
    mod = types.ModuleType('addin_api')
    mod.inspect = inspect
    exec(compile(addin[addin.index('def _api('):addin.index('# createInput(...) and similar')],
                 'addin', 'exec'), mod.__dict__)

    rev = mod._api(adsk.fusion.RevolveFeatures)
    # The signature that costs a round trip to discover: 3 args, axis in the middle.
    assert "createInput(profile: 'core.Base', axis: 'core.Base'" in rev, rev
    assert 'props: count, isValid, objectType' in rev, rev
    # self is dropped, but staticmethod args must survive it.
    pt = mod._api(adsk.core.Point3D)
    assert 'asArray()' in pt and '(self' not in pt, pt
    assert "create(x: 'float' = 0.0" in pt, pt
    assert 'setOneSideExtent' in mod._api(adsk.fusion.ExtrudeFeatureInput, 'extent')
    assert 'nothing matched' in mod._api(adsk.fusion.RevolveFeatures, 'zzz')
    stubs_ok = True
else:
    stubs_ok = False


# ---- Offline checks: no Fusion needed, so they run in CI too. ----
import http.server, importlib.util
from unittest import mock

# A stand-in for the add-in's HTTP side: records what the server sent.
seen = []
class Stub(http.server.BaseHTTPRequestHandler):
    def do_GET(self):  # health probe
        self._send(json.dumps({'ok': True, 'busy': True, 'running_s': 7.5, 'queued': 2}).encode())
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        seen.append(body)
        if body['code'] == 'junk':
            return self._send(b'{"ok": tr')  # truncated reply
        if body['code'] == 'cut':  # promises more bytes than it sends
            self.send_response(200); self.send_header('Content-Length', '100')
            self.end_headers(); return self.wfile.write(b'{"ok": tr')
        if body['code'] == 'slow':
            time.sleep(2)
        self._send(json.dumps({'ok': True, 'result': body['code'], 'ms': 2500,
                               'late': 'earlier thing'}).encode())
    def _send(self, raw):
        self.send_response(200); self.send_header('Content-Length', str(len(raw)))
        self.end_headers(); self.wfile.write(raw)
    def log_message(self, *a): pass
class Quiet(http.server.ThreadingHTTPServer):
    def handle_error(self, *a): pass  # the 'slow' client hangs up on purpose
stub = Quiet(('127.0.0.1', 0), Stub)
threading.Thread(target=stub.serve_forever, daemon=True).start()
port = stub.server_address[1]
env = dict(os.environ, FUSION_MCP_PORT=str(port))

# The server must outlive anything a client sends: bad JSON, a non-object, a
# call whose arguments blow up in handle(). Every one gets an error, then the
# next request is still served. Also: UTF-8 code survives stdio on Windows.
raw = b'\n'.join([
    b'{not json', b'[1]',
    json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                'params': {'name': 'fusion_eval', 'arguments': 'oops'}}).encode(),
    json.dumps({'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call',
                'params': {'name': 'fusion_eval', 'arguments': {'code': 'a\u00e7\u00e3o', 'timeout': 5}}},
               ensure_ascii=False).encode('utf-8'),
    json.dumps({'jsonrpc': '2.0', 'id': 3, 'method': 'tools/list'}).encode()])
proc = subprocess.run([sys.executable, SERVER], input=raw, capture_output=True, timeout=30, env=env)
got = [json.loads(l) for l in proc.stdout.decode('utf-8').splitlines()]
assert proc.returncode == 0, proc.stderr
assert [g.get('error', {}).get('code') for g in got[:3]] == [-32700, -32600, -32603], got
assert got[3]['result']['content'][0]['text'] == 'a\u00e7\u00e3o\n[2500 ms]', got[3]  # code intact, slow call timed
assert got[3]['result']['content'][1]['text'].endswith('earlier thing'), got[3]  # late outcome surfaced
assert 'timeout' in got[4]['result']['tools'][0]['inputSchema']['properties'], got[4]
# timeout reaches the add-in, and so does who is asking (for undo()): the
# server's parent process, which here is this test.
assert seen[-1] == {'code': 'a\u00e7\u00e3o', 'timeout': 5.0,
                    'client': str(os.getpid())}, seen

# A truncated body is an answer, not a crash; a stalled reply is diagnosed
# through the health probe instead of reported as "cannot reach".
sys.path.insert(0, os.path.dirname(SERVER))
import server
server.FUSION_URL = 'http://127.0.0.1:%d' % port
server.MARGIN = 0
assert 'cannot read' in server.call_fusion('junk')[0]['text']
assert 'cannot read' in server.call_fusion('cut')[0]['text']  # IncompleteRead, not 'busy'
assert server._clamp(9999) == 600 and server._clamp(0) == 1 and server._clamp('x') == 60
busy = server.call_fusion('slow', 1)[0]['text']
assert 'main thread is busy' in busy and "Don't retry" in busy and '7.5s' in busy, busy
# A listener that accepts but never answers (add-in starved by one long call)
# is told apart from one that is not there at all.
import socket
mute = socket.socket(); mute.bind(('127.0.0.1', 0)); mute.listen(5)
server.FUSION_URL = 'http://127.0.0.1:%d' % mute.getsockname()[1]
assert 'not answering' in server.call_fusion('x', 1)[0]['text']
mute.close()
assert 'Cannot reach' in server.call_fusion('x', 1)[0]['text']  # port now closed

# The add-in side, with adsk stubbed: a call that has not started when its
# caller times out must never run; one that has started says so, and its
# outcome rides on the next reply.
fake = mock.MagicMock()
fake.core.CustomEventHandler = object
mods = {'adsk': fake, 'adsk.core': fake.core, 'adsk.fusion': fake.fusion}
saved = {k: sys.modules.get(k) for k in mods}
sys.modules.update(mods)
spec = importlib.util.spec_from_file_location(
    'addin_stub', os.path.join('src', 'fusion360_mcp', 'addin', 'Claude MCP.py'))
addin = importlib.util.module_from_spec(spec)
spec.loader.exec_module(addin)
for k, v in saved.items():
    if v is None: sys.modules.pop(k)
    else: sys.modules[k] = v
addin._secret = 'tok'
ran = []
def fake_run(code):
    ran.append(code)
    if code == 'slow': time.sleep(2)
    return {'ok': True, 'result': code}
addin._run_code = fake_run
addin.app.fireCustomEvent = lambda *a: None  # main thread busy: nobody wakes up
srv = http.server.ThreadingHTTPServer(('127.0.0.1', 0), addin._Handler)
threading.Thread(target=srv.serve_forever, daemon=True).start()

import urllib.error, urllib.request
def hit(body=None, method=None):
    if isinstance(body, dict):
        body = json.dumps(body).encode()
    req = urllib.request.Request('http://127.0.0.1:%d' % srv.server_address[1],
        data=body, method=method, headers={'Authorization': 'Bearer tok'})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        return e.code

assert hit(b'garbage') == 400
assert hit(method='GET')['busy'] is False
# Main thread busy: the caller gives up after 1 s, the job is cancelled.
gone = hit({'code': 'never', 'timeout': 1})
assert 'never started' in gone['error'], gone
addin._ExecHandler().notify(None)  # the main thread frees up later...
assert ran == [], 'cancelled job ran after its caller left: %s' % ran
# Same, when the HTTP thread was starved and never got to cancel it.
addin._pending.put({'code': 'stale', 'state': 'queued', 'deadline': time.monotonic() - 1})
addin._ExecHandler().notify(None)
assert ran == [], 'job past its deadline ran: %s' % ran
# Main thread picks the job up, then outlasts the caller.
addin.app.fireCustomEvent = lambda *a: threading.Thread(
    target=addin._ExecHandler().notify, args=(None,)).start()
mid = hit({'code': 'slow', 'timeout': 1})
assert 'Do NOT retry' in mid['error'], mid
health = hit(method='GET')  # answered on the HTTP thread, main thread busy
assert health['busy'] is True and health['running_s'] > 0, health
time.sleep(1.5)
nxt = hit({'code': 'fast'})
assert nxt['result'] == 'fast' and '"slow" finished' in nxt['late'], nxt
assert 'late' not in hit({'code': 'fast'}), 'late outcome reported twice'
assert ran == ['slow', 'fast', 'fast'], ran
# A long Fusion API call holds the GIL, so the HTTP thread is frozen for the
# whole job. Modelled by running the job inside fireCustomEvent, on the HTTP
# thread. Woken past the server's own wait, the caller is gone: the outcome
# must ride on the next reply instead of going to a dead socket.
addin.MARGIN = 1
addin.app.fireCustomEvent = lambda *a: addin._ExecHandler().notify(None)
hit({'code': 'slow', 'timeout': 1})  # 2 s job: woken at 2 s > 1 + MARGIN - 1
nxt = hit({'code': 'fast'})
assert '"slow" finished' in nxt.get('late', ''), nxt
addin.MARGIN = 10

# Rollback and undo() work from a checkpoint of only the newest timeline
# entries (TAIL, or from the marker on). They must delete what a call added,
# wherever it landed in that window, and never an entry that was there before.
class _Ent:
    isValid = True
    def __init__(s, name): s.name = name
    def __repr__(s): return s.name
class _Row:
    isDeletable = True
    def __init__(s, tl, ent):
        s.tl, s.entity = tl, ent
        if ent is not None: ent.timelineObject = s
    def deleteObject(s):  # like Fusion: an entry going before the marker shifts it
        if s.tl.rows.index(s) < s.tl.markerPosition: s.tl.markerPosition -= 1
        s.tl.rows.remove(s)
        if s.entity is not None: s.entity.isValid = False
class _TL:
    def __init__(s, ents): s.rows = [_Row(s, e) for e in ents]; s.markerPosition = len(ents)
    count = property(lambda s: len(s.rows))
    def item(s, i): return s.rows[i]
    def add(s, at=None):  # like Fusion: new entries land at the marker
        e = _Ent('new%d' % len(s.rows)); pos = s.markerPosition if at is None else at
        s.rows.insert(pos, _Row(s, e))
        if pos <= s.markerPosition: s.markerPosition += 1
        return e
    def ents(s): return [r.entity for r in s.rows]
def _design(ents):
    return types.SimpleNamespace(timeline=_TL(ents), isValid=True,
                                 parentDocument=types.SimpleNamespace(name='doc'))
def _fresh(n=40):
    d = _design([_Ent('e%d' % i) for i in range(n)]); return d, d.timeline.ents()
# Appended at the end: both go, and only the window was read.
d, old = _fresh(); m = addin._mark(d)
assert len(m['window']) == addin.TAIL and m['start'] == 40 - addin.TAIL
d.timeline.add(); d.timeline.add()
assert addin._rollback_new(m) == 2 and d.timeline.ents() == old
# The call moved the marker back inside the window and inserted there.
d, old = _fresh(); m = addin._mark(d)
d.timeline.add(at=35); d.timeline.add()  # 35 > 40 - TAIL
assert addin._rollback_new(m) == 2 and d.timeline.ents() == old, d.timeline.ents()
# Inserted deeper than the window: the edge moved, so nothing is deleted.
d, old = _fresh(); m = addin._mark(d)
x = d.timeline.add(at=3)
try:
    addin._rollback_new(m); raise AssertionError('deep insert not reported')
except RuntimeError as e:
    assert 'could not be told apart' in str(e), e
assert d.timeline.ents() == old[:3] + [x] + old[3:]
# Entity-less rows (groups) can't be the edge: None == None proves nothing.
edge = 40 - addin.TAIL - 1
ents = [_Ent('e%d' % i) for i in range(40)]; ents[edge] = None
assert addin._mark(_design(ents))['start'] == edge
# undo() is per client and deletes what that call created, even after
# another client added work on top of it.
d, old = _fresh(); addin._client = 'A'; m = addin._mark(d)
d.timeline.add(); addin._checkpoints['A'] = addin._added(m)
addin._client = 'B'; m = addin._mark(d); b1 = d.timeline.add()
addin._checkpoints['B'] = addin._added(m)
addin._client = 'A'
assert '1 timeline entry removed' in addin._undo()
assert d.timeline.ents() == old + [b1], d.timeline.ents()
assert 'nothing to undo' in addin._undo()
addin._client = 'B'
assert '1 timeline entry removed' in addin._undo() and d.timeline.ents() == old
# An old entry that stops matching (== false negative) makes more "new"
# entries than the call added: trust none, delete nothing.
d, old = _fresh(); m = addin._mark(d)
d.timeline.rows[35].entity = _Ent('alias'); d.timeline.add()
try:
    addin._rollback_new(m); raise AssertionError('mismatch not refused')
except RuntimeError:
    pass
assert d.timeline.count == 41
# The user rolled the marker back; A inserts there, then B inserts after it.
# A's undo must not leave B's work suppressed behind the marker.
d, old = _fresh(); d.timeline.markerPosition = 30
addin._client = 'A'; m = addin._mark(d); d.timeline.add(); addin._checkpoints['A'] = addin._added(m)
addin._client = 'B'; m = addin._mark(d); b1 = d.timeline.add(); addin._checkpoints['B'] = addin._added(m)
addin._client = 'A'; addin._undo()
assert d.timeline.rows.index(d.timeline.rows[30]) < d.timeline.markerPosition
assert d.timeline.rows[30].entity is b1 and d.timeline.markerPosition == 31
# Nothing happened since the call, which moved the marker back to insert:
# undo() puts the marker back at the end, where the call found it.
d, old = _fresh(); addin._client = 'A'; m = addin._mark(d)
d.timeline.markerPosition = 35; d.timeline.add(); addin._checkpoints['A'] = addin._added(m)
assert '1 timeline entry removed' in addin._undo()
assert d.timeline.ents() == old and d.timeline.markerPosition == 40
# The user already deleted what the call made: undo() skips it quietly.
d, old = _fresh(); m = addin._mark(d); d.timeline.add(); addin._checkpoints['A'] = addin._added(m)
d.timeline.rows[-1].deleteObject()
assert '0 timeline entries removed' in addin._undo() and d.timeline.ents() == old

# snapshot(): the assembly section, against fake objects (no Fusion needed).
# Caps the component list at 40 lines however many components there are.
import collections
class _L(list):
    count = property(len)
class _P:
    def __init__(s, *a): s.x, s.y, s.z = a
class _B:
    minPoint, maxPoint = _P(0, 0, 0), _P(1, 2, 3)
class _C:
    def __init__(s, name): s.name, s.bRepBodies, s.boundingBox = name, _L([1]), _B()
class _O:
    isGrounded, isLightBulbOn, fullPathName = False, True, 'a+b'
    def __init__(s, c): s.component = c
_ns = types.SimpleNamespace
_root = _ns(bRepBodies=_L(), meshBodies=_L(), sketches=_L(), allJoints=[1, 2],
            allAsBuiltJoints=[], allRigidGroups=[],
            allOccurrences=_L(_O(_C('c%d' % i)) for i in range(45) for _ in range(2)))
_design = _ns(rootComponent=_root, designType=0, userParameters=[],
              unitsManager=_ns(defaultLengthUnits='mm'))
snapmod = types.ModuleType('addin_snap')
snapmod.collections = collections
snapmod.adsk = _ns(fusion=_ns(Design=_ns(cast=lambda x: x), DesignTypes=_ns(ParametricDesignType=1)))
snapmod.app = _ns(activeProduct=_design, activeDocument=_ns(name='t'))
_src = io.open(os.path.join('src', 'fusion360_mcp', 'addin', 'Claude MCP.py'), encoding='utf-8').read()
exec(compile(_src[_src.index('def _snapshot('):_src.index('def _screenshot(')], 'addin', 'exec'),
     snapmod.__dict__)
_snap = snapmod._snapshot().splitlines()
assert 'components: 90 occurrences, 45 unique, depth:2' in _snap, _snap
assert _snap.count('  ... 5 more components') == 1, _snap
assert len([l for l in _snap if l.startswith('  c')]) == 40, _snap
assert 'joints: 2' in _snap and '  (none)' in _snap, _snap

print('ok — protocol fine, survives bad input, timeout/cancel logic ok.',
      'Fusion connected, image + undo ok.' if live else 'Fusion not running (expected if closed).',
      'api() ok against stubs.' if stubs_ok else 'stubs absent, api() unchecked.')
