"""The MCP server (mcp_server.py), its tools (mcp_tools.py) and the way back from every write (mcp_history.py).

    python tests/test_mcp.py                              against a fake pedal (a second)
    python tests/test_mcp.py WAVEOD.bin [live | save]     and against the firmware in the emulator (minutes; the two
                                                          parts can run side by side)

Nothing here touches a real pedal or the Studio's own folder: the preferences and the history go to a temporary one.
"""
import copy
import http.client
import json
import os
import shutil
import socket
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, '..'))
sys.path.insert(0, HERE)

import test_drums                                         # noqa: E402  (its MIDI file writer)
from waveod_studio import drums as D                      # noqa: E402
from waveod_studio import i18n, mcp_history as MH, mcp_server as MCP, protocol as P, webapp  # noqa: E402
from waveod_studio import wvpreset as WP                  # noqa: E402

i18n.set_language('en')
failed = 0


def check(cond, what):
    global failed
    print('%s  %s' % ('ok  ' if cond else 'FAIL', what), flush=True)
    failed += not cond


def preset(name, volume=50):
    pr = WP.Preset()
    pr.name = name
    pr.set_chunk(WP.MAIN, bytes([volume, 0, 120, 0, 0, 0, 0]) + bytes([255] * WP.SLOTS))
    return pr.encode()


class FakePedal:
    """a pedal's memory: 240 places, some settings, an EQ of three profiles, drums, favorites"""
    name = 'fake'

    def __init__(self):
        self.store = {0: preset('ONE'), 1: preset('TWO', 40), 2: preset('THREE')}
        self.active, self.modified, self.edited = 0, False, self.store[0]
        self.values = dict(brightness=50, eq_profile=0, vol_out_l=80, cpu_clock=0)
        self.eqs = [[True, [0.0] * 31] for _ in range(3)]
        self.drum = {0: b'x'}
        self.broken = None                          # raised in the middle of the next put
        self.puts = 0

    def info(self):
        return dict(protocol=30, version='t', presets=240, active=self.active, modified=self.modified)

    def presets(self):
        return [dict(index=i, origin=0 if i in self.store else 2, place=0 if i in self.store else 2,
                     name=WP.Preset.decode(self.store[i]).name if i in self.store else '', active=i == self.active)
                for i in range(240)]

    def _reload(self, i):
        if i == self.active:
            self.modified, self.edited = False, self.store.get(i, preset(''))

    def get(self, i):
        if i == P.EDITED:
            return 0, self.edited
        return (0, self.store[i]) if i in self.store else (2, preset('EMPTY'))

    def put(self, i, data):
        self.puts += 1
        if self.broken:
            e, self.broken = self.broken, None
            self.store[i] = data[:-1] + b'\0'
            raise e
        self.store[i] = bytes(data)
        self._reload(i)

    def erase(self, i):
        self.store.pop(i, None)
        self._reload(i)

    def load(self, i):
        self.active = i
        self._reload(i)

    def copy(self, a, b):
        self.put(b, self.store[a])

    def move(self, a, b):
        order = list(range(240))
        order.insert(b, order.pop(a))
        self.store = {n: self.store[o] for n, o in enumerate(order) if o in self.store}
        self._reload(self.active)

    def edit(self, op, a=0, b=0, c=0, value=0.0, text=None):
        if op == P.EDIT_SAVE:
            self.store[a], self.active, self.modified = self.edited, a, False
        elif op in (P.EDIT_NAME, P.EDIT_VOLUME):
            pr = WP.Preset.decode(self.edited)
            if op == P.EDIT_NAME:
                pr.name = text
            else:
                pr.volume = a
            self.edited, self.modified = pr.encode(), True
        else:
            return dict(result=-1, gen=1)
        return dict(result=0, gen=1)

    def rig(self):
        pr = WP.Preset.decode(self.edited)
        return dict(gen=1, loads=1, index=self.active, dirty=self.modified, volume=pr.volume, tempo=120, bpm=120,
                    global_tempo=0, name=pr.name, order=[], blocks=[],
                    route=dict(mode=0, split=1, merge=4, joints=[0] * 6), scene=dict(active=0, editing=False, names=[''] * 4))

    def settings(self):
        on, eq = self.eqs[self.values['eq_profile']]
        out = {k: dict(value=v, min=0, max=100, step=1, ro=False) for k, v in self.values.items()}
        out['eq_on'] = dict(value=int(on), min=0, max=1, step=1, ro=False)
        out['cpu_temp'] = dict(value=40 + time.monotonic() % 10, min=0, max=0, step=0, ro=True)
        out['eq'] = [dict(value=v, min=-12, max=100, step=0.1, ro=False) for v in eq]
        return out

    def set_settings(self, ch):
        for k, v in ch.items():
            if k == 'eq':
                for n, x in v.items():
                    self.eqs[self.values['eq_profile']][1][n] = x
            elif k == 'eq_on':
                self.eqs[self.values['eq_profile']][0] = bool(v)
            else:
                self.values[k] = v
        return self.settings()

    def eq_profiles(self, *a):
        return dict(playing=self.values['eq_profile'], profiles=[dict(on=True, name='')] * 3)

    def drum_get(self, i):
        return self.drum.get(i, b'')

    def drum_put(self, i, rec):
        self.drum[i] = rec

    def favorites(self):
        return []

    def close(self):
        pass


class Client:
    """a small MCP client: legacy (after initialize) or modern (2026-07-28)"""

    def __init__(self, port, modern=False):
        self.port, self.modern, self.n = port, modern, 0

    def raw(self, method='POST', path='/mcp', body=b'', headers=None):
        c = http.client.HTTPConnection('127.0.0.1', self.port, timeout=900)
        h = {'Content-Type': 'application/json', 'Accept': 'application/json, text/event-stream'}
        h.update(headers or {})
        c.request(method, path, body, {k: v for k, v in h.items() if v is not None})
        r = c.getresponse()
        data = r.read()
        c.close()
        return r.status, json.loads(data) if data else None

    def rpc(self, method, params=None, headers=None):
        self.n += 1
        params, h = dict(params or {}), {}
        if self.modern:
            params['_meta'] = {MCP.META_VERSION: '2026-07-28'}
            h = {'MCP-Protocol-Version': '2026-07-28', 'Mcp-Method': method}
            if method == 'tools/call':
                h['Mcp-Name'] = params['name']
        h.update(headers or {})
        return self.raw(body=json.dumps(dict(jsonrpc='2.0', id=self.n, method=method, params=params)).encode(), headers=h)

    def tool(self, name_, **args):
        """(ok, the answer: an object, or the refusal's text)"""
        _, m = self.rpc('tools/call', dict(name=name_, arguments=args))
        if 'error' in m:
            return False, m['error']['message']
        t = m['result']['content'][0]['text']
        return (False, t) if m['result']['isError'] else (True, json.loads(t))


def free_port():
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


WATCH = webapp.Api._watch


def new_api(folder, pedal=None, emu=None):
    webapp.LOG_DIR = folder
    webapp.Api._watch = WATCH if emu else lambda self: None     # no emulator: nothing looks for a real pedal
    api = webapp.Api(emu)
    if pedal:
        api._attach(pedal, pedal.info())
    return api


# ---------------------------------------------------------------------- the transport
def transport(api):
    check(not api.mcp_state()['on'] and not api.status()['mcp']['on'], 'off until it is turned on')
    port = free_port()
    s = api.mcp_set(True, port)
    check(s['on'] and s['url'] == 'http://127.0.0.1:%d/mcp' % port and not s['error'], 'on: %s' % s['url'])
    check(api._mcp.http.server_address[0] == '127.0.0.1', 'listens on this computer only')
    c, m = Client(port), Client(port, modern=True)

    st, r = c.rpc('initialize', dict(protocolVersion='2025-06-18', capabilities={}, clientInfo=dict(name='t', version='1')))
    check(st == 200 and r['result']['protocolVersion'] == '2025-06-18' and 'tools' in r['result']['capabilities'], 'initialize')
    st, r = c.rpc('initialize', dict(protocolVersion='1999-01-01'))
    check(r['result']['protocolVersion'] == MCP.LEGACY[0], 'initialize with an unknown version: ours')
    st, r = c.raw(body=b'{"jsonrpc":"2.0","method":"notifications/initialized"}')
    check(st == 202 and r is None, 'a notification: 202, no body')
    names = [t['name'] for t in c.rpc('tools/list')[1]['result']['tools']]
    check('save_preset' in names and 'rollback' in names and len(names) == len(set(names)), '%d tools' % len(names))
    st, r = m.rpc('server/discover')
    check(st == 200 and '2026-07-28' in r['result']['supportedVersions'] and r['result']['resultType'] == 'complete'
          and r['result']['_meta'][MCP.META_SERVER]['name'] == 'waveod-studio', 'server/discover')
    st, r = m.rpc('tools/list')
    check(st == 200 and r['result']['ttlMs'] > 0 and len(r['result']['tools']) == len(names), 'tools/list, stateless')
    check(m.tool('get_status')[1]['preset'] == '01A', 'tools/call, stateless')
    st, r = m.rpc('tools/call', dict(name='get_status', arguments={}), {'Mcp-Name': 'rollback'})
    check(st == 400 and r['error']['code'] == MCP.HEADER_MISMATCH, 'a header that disagrees: refused')
    st, r = m.rpc('nothing/here')
    check(st == 404 and r['error']['code'] == MCP.NO_METHOD, 'an unknown method')
    st, r = c.rpc('tools/list', headers={'MCP-Protocol-Version': '2030-01-01'})
    check(st == 400 and r['error']['code'] == MCP.BAD_VERSION and r['error']['data']['requested'] == '2030-01-01', 'an unknown version')

    ping = json.dumps(dict(jsonrpc='2.0', id=1, method='ping')).encode()
    for headers, status, what in (
            ({'Origin': 'https://evil.example'}, 403, 'a web page\'s Origin'),
            ({'Origin': 'null'}, 403, 'Origin null'),
            ({'Host': 'evil.example:%d' % port}, 403, 'another Host (DNS rebinding)'),
            ({'Host': '127.0.0.1'}, 403, 'a Host without the port'),
            ({'Content-Type': 'text/plain'}, 415, 'text/plain (what a page can send without asking)'),
            ({'Origin': 'http://localhost:%d' % port, 'Host': 'localhost:%d' % port}, 200, 'localhost, its own Origin')):
        st, r = c.raw(body=ping, headers=headers)
        check(st == status, '%s: %d' % (what, st))
    check(c.raw('GET')[0] == 405 and c.raw('OPTIONS')[0] == 405, 'GET and a preflight: 405')
    check(c.raw(path='/other', body=ping)[0] == 404, 'another path: 404')
    check(c.raw(body=b'{oops')[1]['error']['code'] == MCP.PARSE, 'not JSON')
    check(c.raw(body=b'[' + ping + b']')[0] == 400, 'a batch: refused')
    check(c.raw(headers={'Content-Length': str(99 << 20)})[0] == 413, 'a huge body: refused unread')
    check('no tool' in c.tool('nope')[1], 'an unknown tool')
    check('unknown argument' in c.tool('get_status', x=1)[1], 'an unknown argument')

    with socket.socket() as other:
        if hasattr(socket, 'SO_EXCLUSIVEADDRUSE'):
            other.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            other.bind(('127.0.0.1', port))
            check(False, 'another program cannot share the port')
        except OSError:
            check(True, 'another program cannot share the port')
    with socket.socket() as other:
        other.bind(('127.0.0.1', 0))
        other.listen()
        s = api.mcp_set(True, other.getsockname()[1])
        check(not s['on'] and s['error'], 'a port in use: said, not swapped (%s)' % s['error'])
    for bad in (80, 70000, True):
        try:
            api.mcp_set(True, bad)
            check(False, 'port %r refused' % bad)
        except RuntimeError:
            check(True, 'port %r refused' % bad)
    s = api.mcp_set(True, port, 'read')
    check(s['on'] and api.prefs()['mcp'] is True, 'on again on the first port')
    names = [t['name'] for t in c.rpc('tools/list')[1]['result']['tools']]
    check('get_preset' in names and 'set_block' not in names and 'save_preset' not in names, 'read access: %d tools' % len(names))
    ok, r = c.tool('delete_preset', preset='01B')
    check(not ok and 'not allowed' in r, 'read access: a write refused')
    api.mcp_set(True, access='edit')
    names = [t['name'] for t in c.rpc('tools/list')[1]['result']['tools']]
    check('set_block' in names and 'save_preset' not in names, 'edit access')
    api.mcp_set(True, access='save')
    return c


# ---------------------------------------------------------------------- the safeguards, with the fake pedal
def safeguards(api, pedal, c):
    first = copy.deepcopy(pedal.store)
    ok, r = c.tool('set_preset_info', volume=52)
    check(not ok and 'now plays' in r, 'an edit before reading the preset: refused')
    c.tool('get_preset')
    ok, r = c.tool('set_preset_info', volume=90)
    check(not ok and 'confirm_louder' in r and not pedal.modified, 'a jump in volume needs confirm_louder')
    ok, r = c.tool('set_preset_info', name='NEW', volume=55)
    check(ok and r['volume'] == 55 and pedal.modified and pedal.store == first, 'a live edit stores nothing')
    pedal.active = 1
    ok, r = c.tool('set_preset_info', volume=50)
    check(not ok and '01B' in r, 'the pedal moved to another preset: refused')
    ok, r = c.tool('save_preset', to='02A')
    check(not ok and 4 not in pedal.store, 'and so is saving it')
    pedal.active = 0
    c.tool('get_preset')
    for name, args in (('load_preset', dict(preset='01B')), ('rename_preset', dict(preset='01A', name='X')),
                       ('delete_preset', dict(preset='01A')), ('move_preset', {'from': '01C', 'to': '01A'})):
        ok, r = c.tool(name, **args)
        check(not ok and 'unsaved' in r, '%s would lose unsaved edits: refused' % name)
    ok, r = c.tool('save_preset', to='01B')
    check(not ok and 'overwrite' in r, 'saving over another preset needs overwrite')
    check(pedal.store == first, 'nothing was stored so far')

    n = api.status()['mcp']['changes']
    ok, r = c.tool('save_preset', to='02A')
    check(ok and r['change_id'] and WP.Preset.decode(pedal.store[4]).name == 'NEW', 'saved in an empty place')
    m = api.status()['mcp']
    check(m['changes'] > n and [4, m['changes']] in m['touched'], 'the page is told which preset changed')
    ok, back = c.tool('rollback', change_id=r['change_id'])
    check(ok and 4 not in pedal.store and pedal.store == first, 'rolled back: the place is empty again')
    ok, r = c.tool('rollback', change_id=back['change_id'])
    check(ok and WP.Preset.decode(pedal.store[4]).name == 'NEW', 'the rollback rolled back')
    c.tool('delete_preset', preset='02A')
    c.tool('load_preset', preset='01A')

    ids = []
    for name, args in (('rename_preset', dict(preset='01B', name='RENAMED')), ('copy_preset', {'from': '01A', 'to': '01C', 'overwrite': True}),
                       ('move_preset', {'from': '01A', 'to': '01D'}), ('delete_preset', dict(preset='01B')),
                       ('set_preset_volumes', dict(volumes=[dict(preset='01A', volume=45)]))):
        ok, r = c.tool(name, **args)
        check(ok and r['change_id'], '%s written' % name)
        ids.append(r['change_id'])
    for i in reversed(ids):
        ok, r = c.tool('rollback', change_id=i)
        check(ok, 'rollback %s' % ('done' if ok else r))
    check(pedal.store == first, 'all undone, newest first: every preset as at the start')

    a = c.tool('rename_preset', preset='01B', name='A')[1]['change_id']
    c.tool('rename_preset', preset='01B', name='B')
    ok, r = c.tool('rollback', change_id=a)
    check(not ok and 'force' in r and WP.Preset.decode(pedal.store[1]).name == 'B', 'changed again since: refused')
    check(api.mcp_rollback(a) == dict(done=False, ask='conflict'), 'the page is told to ask')
    ok, r = c.tool('rollback', change_id=a, force=True)
    check(ok and pedal.store == first, 'with force: back')

    pedal.broken = P.PedalError('flash')
    ok, r = c.tool('rename_preset', preset='01B', name='HALF')
    h = api.mcp_history(1)[0]
    check(not ok and h['id'] in r and h['status'] == 'failed' and pedal.store != first, 'a write that failed half way is in the history')
    check(api.mcp_rollback(h['id'])['done'] and pedal.store == first, 'and can be undone')

    def no_disk(self, e):
        raise OSError('disk full')
    save, MH.History._save, puts = MH.History._save, no_disk, pedal.puts
    ok, r = c.tool('rename_preset', preset='01B', name='NODISK')
    MH.History._save = save
    check(not ok and pedal.puts == puts and pedal.store == first, 'no room for the old state: nothing written')

    values, eqs = dict(pedal.values), copy.deepcopy(pedal.eqs)
    s = c.tool('set_settings', settings=dict(brightness=20), eq={'3': 4.5})[1]['change_id']
    check(pedal.values['brightness'] == 20 and pedal.eqs[0][1][3] == 4.5, 'settings and EQ written')
    q = c.tool('set_settings', settings=dict(eq_profile=1))[1]['change_id']
    ok, r = c.tool('rollback', change_id=s)
    check(not ok and pedal.eqs[1] == eqs[1], 'another EQ profile plays: refused, that one left alone')
    ok, r = c.tool('rollback', change_id=s, force=True)
    check(ok and pedal.eqs == eqs and pedal.values['eq_profile'] == 1, 'with force the right profile is restored')
    c.tool('rollback', change_id=q)
    check(pedal.values == values and pedal.eqs == eqs, 'settings as at the start')
    check('left to the user' in c.tool('set_settings', settings=dict(cpu_clock=1))[1], 'the overclock is not offered')
    check('confirm_louder' in c.tool('set_settings', settings=dict(vol_out_l=100))[1], 'an output volume jump refused')
    check('goes from' in c.tool('set_settings', settings=dict(brightness=500))[1], 'out of range refused')
    ok, r = c.tool('set_settings', settings=dict(brightness=50))
    check(ok and r['change_id'] is None, 'nothing different: no entry')
    d = c.tool('delete_drum', place=1)[1]['change_id']
    c.tool('rollback', change_id=d)
    check(pedal.drum[0] == b'x', 'a drum pattern back')
    for bad in ('../../prefs', '20260101-000000-000', ''):
        check('no such change' in c.tool('rollback', change_id=bad)[1], 'change id %r refused' % bad)
    check(api.mcp_history(200) and all(h['items'] for h in api.mcp_history(200)), 'the history lists what each one touched')


# ---------------------------------------------------------------------- the firmware in the emulator
def emulator(fw, part):
    folder = tempfile.mkdtemp(prefix='waveod-mcp-')
    api = new_api(folder, emu=fw)
    try:
        api._booted.wait()
        check(api.status()['phase'] == 'connected', 'the emulator: %s' % (api.status()['message'] or 'connected'))
        c = Client(free_port())
        api.mcp_set(True, c.port)
        call = api._call

        def snap(**scope):
            return call(lambda p: MH.capture(p, scope))

        def must(tool_, **a):
            ok, r = c.tool(tool_, **a)
            check(ok, '%s%s' % (tool_, '' if ok else ': ' + str(r)))
            return r if ok else {}
        start = snap(presets=range(0, 12), settings=True, eq_names=True, globals=True, favorites=True, drums=range(20))
        listing = must('list_presets', include_empty=True)['presets']
        empty = [x['preset'] for x in listing if x.get('empty')]
        e = empty[0]
        ei = WP_INDEX[e]
        if part != 'save':
            live(c, must, snap, start, must('get_preset'))
        if part != 'live':
            saves(c, must, snap, call, e, ei)
        end = snap(presets=range(0, 12), settings=True, eq_names=True, globals=True, favorites=True, drums=range(20))
        check(not MH.changed(start, end), 'the pedal ends as it began %s' % MH.changed(start, end))
    finally:
        api._close()
        shutil.rmtree(folder, ignore_errors=True)


def live(c, must, snap, start, now):
    """the preset that plays: everything heard, nothing stored"""
    must('get_preset', preset='01B')
    must('compare_presets', a='playing', b='01B')
    drives = must('list_effects', menu='DRV')['effects']
    used = {b['cell'] for b in now['blocks']}
    free = next(k for k in range(12) if k not in used)
    slot = must('add_block', menu='DRV', effect=drives[0]['id'], cell=free)['slot']
    r = must('get_preset')
    blk = next(b for b in r['blocks'] if b['slot'] == slot)
    q = next(x for x in blk['params'] if not x.get('options'))
    mid = round((q['min'] + q['max']) / 2)
    r = must('set_block', slot=slot, on=False, params={q['name']: mid})
    check(abs(next(x for x in r['params'] if x['name'] == q['name'])['value'] - mid) <= 1, 'the parameter took the value')
    check('goes from' in c.tool('set_block', slot=slot, params={q['name']: q['max'] + 1000})[1], 'out of range refused')
    must('replace_block', slot=slot, menu='DRV', effect=drives[1]['name'])
    must('copy_block', slot=slot)
    must('remove_block', slot=slot)
    slot = must('paste_block', cell=free)['slot']
    must('set_preset_info', name='MCP TEST', volume=min(100, now['volume'] + 3), bpm=101)
    must('set_routing', mode='parallel', split=1, merge=4)
    must('edit_scene', action='select', scene=2)
    must('edit_scene', action='rename', scene=2, name='LEAD')
    must('set_scene_parameter', slot=slot, param='#0', per_scene=True)
    t = must('get_controls')
    must('play_controls', table=t['table'], mods=t['mods'])
    must('get_levels')
    must('list_captures_and_irs')
    must('get_settings')
    same_now = snap(presets=range(0, 12))
    check(all(start[k] == v for k, v in same_now.items()), 'the live edits stored nothing')


def saves(c, must, snap, call, e, ei):
    """every tool that stores something, each one rolled back"""
    must('get_preset')
    def undo(tool_, scope, **a):
        before = snap(**scope)
        r = must(tool_, **a)
        after = snap(**scope)
        check(bool(r.get('change_id')) and MH.changed(before, after), '%s changed the pedal' % tool_)
        ok, x = c.tool('rollback', change_id=r.get('change_id') or '')
        left = MH.changed(before, snap(**scope))
        check(ok and not left, '%s rolled back%s' % (tool_, '' if ok and not left else ': %s %s' % (x, left)))
        return r
    undo('save_preset', dict(presets=[ei]), to=e)
    must('load_preset', preset='01A', discard_unsaved=True)
    must('get_preset')
    span = dict(presets=range(0, 6))
    undo('rename_preset', span, preset='01B', name='OTHER')
    undo('copy_preset', span, **{'from': '01A', 'to': '01C', 'overwrite': True})
    undo('move_preset', span, **{'from': '01A', 'to': '01D'})
    undo('delete_preset', span, preset='01B')
    undo('set_preset_volumes', span, volumes=[dict(preset='01B', volume=11), dict(preset='01C', volume=12)])
    t = must('get_controls', preset='01B')['table']
    t['label'][0] = 'MCP'
    undo('save_controls', span, preset='01B', table=t)
    g = must('get_global_controls')
    g['label'][1] = 'GLB'
    undo('save_global_controls', dict(globals=True), table=g)
    undo('set_settings', dict(settings=True), settings=dict(brightness=30, tuner_mute=0, standby=0), eq={'30': 40})
    before = snap(settings=True)                    # Out L is the MASTER knob's here: refused after brightness went in
    ok, r = c.tool('set_settings', settings=dict(brightness=30, vol_out_l=40))
    check(not ok and 'half way' in r, 'a write refused half way: %s' % r)
    c.tool('rollback', change_id=r.split('change_id ')[-1].split()[0])
    check(not MH.changed(before, snap(settings=True)), 'and its first half rolled back')
    undo('set_settings', dict(settings=True), settings=dict(eq_profile=2))
    undo('set_settings', dict(settings=True), settings=dict(master_out=1))
    undo('rename_eq_profile', dict(eq_names=True), profile=3, name='STAGE')
    slot = must('get_preset')['blocks'][0]['slot']
    favs = dict(favorites=True)
    undo('save_favorite', favs, slot=slot, name='MINE')
    k1 = must('save_favorite', slot=slot, name='ONE')['key']
    k2 = must('save_favorite', slot=slot, name='TWO')['key']
    must('update_favorite', key=k1, default=True)
    undo('update_favorite', favs, key=k2, default=True)     # the mark leaves ONE, and comes back
    undo('delete_favorite', favs, key=k1)
    must('apply_favorite', key=k2, slot=slot)
    must('revert_edits', discard_unsaved=True)
    must('delete_favorite', key=k1)
    must('delete_favorite', key=k2)
    rec = D.record(D.convert(test_drums.midi([test_drums.rock_bar()])), 'BEAT')
    call(lambda p: p.drum_put(0, rec))
    undo('rename_drum', dict(drums=[0]), place=1, name='OTHER')
    undo('delete_drum', dict(drums=[0]), place=1)
    call(lambda p: p.drum_put(0, b''))


WP_INDEX = {WP.preset_label(i): i for i in range(240)}


def main():
    folder = tempfile.mkdtemp(prefix='waveod-mcp-')
    try:
        pedal = FakePedal()
        api = new_api(folder, pedal)
        c = transport(api)
        safeguards(api, pedal, c)
        api._close()
        check(not api.mcp_state()['on'], 'closed with the window')
        again = new_api(folder, FakePedal())
        check(again.mcp_state()['on'], 'left on: on again at the next start')
        again.mcp_set(False)
        again._close()
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    if len(sys.argv) > 1:
        began = time.monotonic()
        emulator(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else '')
        print('      the emulator: %.0f s' % (time.monotonic() - began))
    print('all ok' if not failed else '%d failed' % failed)
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(main())
