#!/usr/bin/env python3
"""MCP server exposing Fusion 360 to Claude Code.

Speaks JSON-RPC over stdio, forwards code to the bridge running inside Fusion.
ponytail: no mcp SDK, the protocol is ~60 lines of stdlib json.
"""

import http.client
import json
import os
import socket
import sys
import traceback
import urllib.error
import urllib.request

# ponytail: env override exists so tests can aim at a second bridge
FUSION_URL = 'http://127.0.0.1:' + os.environ.get('FUSION_MCP_PORT', '8766')
# Which session a call comes from, so undo() takes back this session's last
# call and never another's. The parent is the Claude Code session (or the
# uvx that launched us for it), stable for the life of the session.
CLIENT = str(os.getppid())
SECRET_FILE = os.path.join(os.path.expanduser('~'), '.claude-fusion-secret')
MARGIN = 10  # seconds the add-in gets to answer past its own timeout


def _secret():
    """Token shared with the add-in, which creates it on first run."""
    try:
        with open(SECRET_FILE, encoding='utf-8') as fh:
            return fh.read().strip()
    except OSError:
        return ''

TOOL = {
    'name': 'fusion_eval',
    'description': (
        "Execute Python inside the running Fusion 360 session. "
        "Pre-bound globals: adsk, app, ui, design (active Design), root "
        "(rootComponent). Assign to `result` to return a value; it must be "
        "JSON-serializable or it comes back as repr(). Runs on Fusion's main "
        "thread, so the API is fully usable. Default 60s timeout; pass `timeout` "
        "(seconds, max 600) for slow work like a recompute or an export. A call "
        "that times out while running cannot be stopped: do not retry it, its "
        "outcome arrives with the next reply.\n\n"
        "Example: result = [b.name for b in root.bRepBodies]\n\n"
        "Also pre-bound:\n"
        "- snapshot() -> compact text state of the design (bodies, volumes, "
        "bounding boxes, params). Cheap; prefer it over a screenshot to check "
        "your work.\n"
        "- screenshot(width, height, view) -> renders the viewport and returns "
        "the image inline. view is a ViewOrientations name like 'IsoTopRight' "
        "or 'Front', or omit to keep the current camera. Costs ~10k tokens, "
        "so use it when shape matters and snapshot() when numbers do.\n"
        "- api(obj, filter=None) -> lists the object's real methods with "
        "signatures and its properties, read from the installed API. Use it "
        "instead of guessing a method name, and after any AttributeError; it "
        "is far cheaper than a failed call. Example: result = api(root.features"
        ".revolveFeatures) -> createInput(profile, axis, operation)\n"
        "- undo() -> reverts this session's last call that added timeline "
        "entries, deleting exactly those. One level deep. Edits that add no "
        "entry (a parameter value, a rename) are not covered, and later work "
        "built on the deleted entries can break. A call that raises is rolled "
        "back automatically, so undo() is for taking back work that succeeded.\n"
        "  Assign any of them to `result`: result = snapshot()"
    ),
    'inputSchema': {
        'type': 'object',
        'properties': {
            'code': {'type': 'string', 'description': 'Python source to execute.'},
            'timeout': {'type': 'number', 'description': 'Seconds to wait (default 60, max 600).'},
        },
        'required': ['code'],
    },
}


def _text(msg: str) -> list:
    return [{'type': 'text', 'text': msg}]


def _clamp(value) -> float:
    try:
        return max(1.0, min(600.0, float(value)))
    except (TypeError, ValueError):
        return 60.0


def _health_note(exc) -> str:
    """Tell 'add-in down' from 'main thread busy'. The add-in answers GET on
    its HTTP thread, so a reply means it is up and Fusion is just occupied."""
    req = urllib.request.Request(
        FUSION_URL, headers={'Authorization': 'Bearer ' + _secret()})
    try:
        with urllib.request.urlopen(req, timeout=3) as resp:
            h = json.load(resp)
    except (OSError, ValueError, http.client.HTTPException) as probe:
        # A listener that accepts but never answers is a live process whose
        # threads are starved: a single long API call holds the GIL, so even
        # the add-in's HTTP thread waits for it. Refused means really down.
        if isinstance(getattr(probe, 'reason', probe), (socket.timeout, TimeoutError)):
            return (
                'Fusion 360 is not answering: its main thread is inside one '
                'long API call (a compute or export) that also blocks the '
                "add-in. Don't retry. If this call started, its outcome comes "
                'with the next reply once Fusion is free; no such note means '
                'it never ran.')
        return (
            f'Cannot reach Fusion 360 ({exc}). Is Fusion open with the '
            '"Claude MCP" add-in running? (Utilities > ADD-INS > Add-Ins)')
    what = (f"running one of our calls for {h.get('running_s')}s" if h.get('busy')
            else 'not running any call of ours')
    return (
        f"Fusion's main thread is busy ({what}, {h.get('queued')} queued): a "
        'long compute or a modal dialog open in Fusion. The add-in is up. '
        "Don't retry; wait, then check again.")


def call_fusion(code: str, timeout=60) -> list:
    """Run code in Fusion; return MCP content blocks (text, or an image)."""
    timeout = _clamp(timeout)
    req = urllib.request.Request(
        FUSION_URL,
        data=json.dumps({'code': code, 'timeout': timeout, 'client': CLIENT}).encode(),
        headers={
            'Content-Type': 'application/json',
            'Authorization': 'Bearer ' + _secret(),
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout + MARGIN) as resp:
            payload = json.load(resp)
    except urllib.error.HTTPError as exc:
        if exc.code == 401:
            return _text(
                'Unauthorized: token mismatch. The add-in creates '
                f'{SECRET_FILE} on start; restart the Fusion add-in if the '
                'file was deleted or changed.'
            )
        return _text(f'Fusion returned HTTP {exc.code}: {exc.reason}')
    # IncompleteRead is an HTTPException, but it means the reply arrived cut
    # short, not that Fusion is busy: the call ran, so it must not say "busy".
    except (http.client.IncompleteRead, ValueError) as exc:  # truncated/non-JSON
        return _text(f'Fusion sent a reply this server cannot read ({exc}).')
    except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
        return _text(_health_note(exc))
    blocks = _render(payload)
    # A call that outlived its caller reports here, on the next reply.
    if payload.get('late'):
        blocks += _text('[earlier call finished late] ' + payload['late'])
    return blocks


def _render(payload: dict) -> list:
    if not payload.get('ok'):
        return _text(f"Error in Fusion:\n{payload.get('error')}")

    value = payload.get('result')
    # screenshot() returns its PNG inline rather than as a path on disk.
    if isinstance(value, dict) and value.get('mime') == 'image/png':
        if not value.get('ok'):
            return _text(f"Screenshot failed: {value.get('error')}")
        return [{'type': 'image', 'data': value['image'], 'mimeType': 'image/png'}]
    # snapshot() is already formatted text; don't re-quote it as a JSON string.
    if isinstance(value, str):
        body = value
    else:
        body = json.dumps(value, indent=2, ensure_ascii=False)
    # A build that returns nothing comes back as null; the delta line is what
    # tells the caller it worked, without spending a snapshot() to find out.
    # Time on Fusion's main thread only shows when it is worth a mention.
    tail = payload.get('changed') or ''
    if payload.get('ms', 0) >= 1000:
        tail += (', ' if tail else '') + '%d ms' % payload['ms']
    if tail:
        body = body + '\n[' + tail + ']'
    return _text(body)


def handle(req: dict):
    method = req.get('method')
    if method == 'initialize':
        return {
            'protocolVersion': '2024-11-05',
            'capabilities': {'tools': {}},
            'serverInfo': {'name': 'fusion360', 'version': '1.0.0'},
        }
    if method == 'tools/list':
        return {'tools': [TOOL]}
    if method == 'tools/call':
        params = req.get('params', {})
        if params.get('name') != TOOL['name']:
            return {'content': _text('Unknown tool'), 'isError': True}
        args = params.get('arguments', {})
        return {'content': call_fusion(args.get('code', ''), args.get('timeout', 60))}
    return None  # notifications (e.g. notifications/initialized) get no reply


def _send(resp: dict):
    sys.stdout.write(json.dumps(resp) + '\n')
    sys.stdout.flush()


def main():
    # Windows gives stdio the locale code page (cp1252), which mangles UTF-8
    # code with accented names. Bad bytes become U+FFFD instead of a crash.
    sys.stdin.reconfigure(encoding='utf-8', errors='replace')
    sys.stdout.reconfigure(encoding='utf-8')
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        # Nothing a client sends may kill the process: Claude Code would show
        # the server as disconnected and every later call would fail.
        try:
            req = json.loads(line)
        except ValueError:
            _send({'jsonrpc': '2.0', 'id': None,
                   'error': {'code': -32700, 'message': 'Parse error'}})
            continue
        if not isinstance(req, dict):  # valid JSON, but not a request
            _send({'jsonrpc': '2.0', 'id': None,
                   'error': {'code': -32600, 'message': 'Invalid Request'}})
            continue
        try:
            result = handle(req)
        except Exception:  # noqa: BLE001 - answer, log, keep serving
            traceback.print_exc()
            if 'id' in req:
                _send({'jsonrpc': '2.0', 'id': req['id'],
                       'error': {'code': -32603, 'message': 'Internal error'}})
            continue
        if 'id' not in req:  # notification
            continue
        resp = {'jsonrpc': '2.0', 'id': req['id']}
        if result is None:
            resp['error'] = {'code': -32601, 'message': 'Method not found'}
        else:
            resp['result'] = result
        _send(resp)


if __name__ == '__main__':
    main()
