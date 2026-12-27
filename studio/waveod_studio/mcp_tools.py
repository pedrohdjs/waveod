"""The tools the MCP server (mcp_server.py) offers: the Studio's own functions, for an AI model to call.

Each tool is a method of Tools marked with @tool: its description, the JSON schema of its arguments and the access
it needs. The access is the user's choice in the Studio's panel:

    read    looks at the pedal and changes nothing
    edit    + changes the preset that plays, as turning its knobs does: nothing is stored
    save    + stores presets and settings on the pedal, every write kept first (mcp_history.py)

What protects the user, whatever the model does:
  * every write goes through History.change(), so it can be rolled back;
  * unsaved edits are never thrown away without discard_unsaved;
  * a place that holds a preset is never written over without overwrite;
  * a live edit is refused when the pedal has moved to another preset since the model last looked;
  * a jump up in volume needs confirm_louder.
"""
import os
import threading
import time

from waveod_studio import drums as D
from waveod_studio import favorites as FV
from waveod_studio import mcp_history as MH
from waveod_studio import protocol as P
from waveod_studio import wvpreset as WP

ACCESS = ('read', 'edit', 'save')
MENUS = ('DYN', 'FX', 'WAH', 'DRV', 'AMP', 'CAB', 'IR', 'EQ', 'MOD', 'DLY', 'RVB', 'CLN', 'LOOP', 'SND', 'RTN', 'VOL')
LABELS = {WP.preset_label(i): i for i in range(240)}
MODES = ('series', 'parallel', 'dual')
ROW_IN = ('link', 'in', 'return', 'aux', 'split')
ROW_OUT = ('link', 'out', 'send', 'merge')
LOUDER = 10                                         # volume points up in one call that need confirm_louder
EQ_LEVEL = 30                                       # the global EQ's level (globalset.ts)
LOUD_SETTINGS = ('vol_return', 'vol_out_l', 'vol_out_r', 'vol_send', 'aux', 'input_level', 'usb_mon')
NOT_HERE = {'cpu_clock': 'the CPU clock (overclock) is left to the user, on the pedal or in the Studio'}
CATALOG_S = 60.0


class ToolError(RuntimeError):
    """a refusal the model can read and act on"""


TOOLS = {}                                          # name -> dict(name, access, description, schema, annotations, fn)


def tool(name, access, description, props=None, required=(), destructive=False):
    def mark(fn):
        schema = dict(type='object', properties=props or {}, additionalProperties=False)
        if required:
            schema['required'] = list(required)
        ann = dict(readOnlyHint=access == 'read', openWorldHint=False)
        if access != 'read':
            ann['destructiveHint'] = destructive
        TOOLS[name] = dict(name=name, access=access, description=description, schema=schema, annotations=ann, fn=fn)
        return fn
    return mark


def _s(d, **kw):
    return dict(type='string', description=d, **kw)


def _i(d, lo=None, hi=None):
    out = dict(type='integer', description=d)
    if lo is not None:
        out['minimum'] = lo
    if hi is not None:
        out['maximum'] = hi
    return out


def _b(d):
    return dict(type='boolean', description=d)


PRESET = _s('A preset place, "01A" to "60D"')
SLOT = _i('The block\'s slot, as get_preset gives it', 0, 11)
CELL = _i('A cell of the grid: row * 6 + column, 0..11 (0..17 with the third row on)', 0, 17)
DISCARD = _b('True only when the user agreed to lose the unsaved edits of the preset that plays')
LOUD = _b('True only when the user agreed to a jump of more than %d points up in volume' % LOUDER)
SCENE = _i('Scene 1 to 4', 1, 4)
EFFECT = _s('The effect\'s name (or its hexadecimal id) as list_effects gives it')
MENU = _s('The effect menu', enum=list(MENUS))
CONTROLS_HELP = (
    'A link: {key, modes, when, action, slot, arg, curve, flags, off, on}. '
    'key: 0-3 = A-D, 4 BANK-, 5 BANK+, 6 A+B, 7 B+C, 8 C+D, 9 BANK- and BANK+, 10 the active preset\'s key again, '
    '11 EXP 1 toe switch, 12 EXP 1A, 13 EXP 1B, 14 EXP 2, 15-18 modulators 1-4, 19-20 external footswitches, '
    '128 + n = MIDI CC n. modes: bits 1 PRESET, 2 STOMP, 4 SCENE. when: 0 press, 1 hold, 2 while down, 3 (MIDI CC '
    'only) at the one value in curve. action: 1 function arg, 2 block in slot on / off (arg 0 on, 1 reversed, '
    '2 toggle), 3 parameter arg (its knob) of slot from off to on, 4 scene arg (0-3, 254 next, 253 previous), 5 MIDI '
    'out (slot = channel 0-15, arg = CC, off / on = values; flags bit 2 = program change), 6 nothing (blocks the '
    'global link), 7 triggers ADSR modulator arg. curve: 0 linear, 1 slow, 2 fast. '
    'functions: ' + ', '.join('%d %s' % f for f in (
        (8, 'tap tempo'), (7, 'tuner'), (5, 'looper'), (6, 'drums'), (19, 'previous rhythm'), (18, 'next rhythm'),
        (20, 'EXP A/B'), (12, 'preset -'), (11, 'preset +'), (10, 'bank -'), (9, 'bank +'), (17, 'bank menu'),
        (13, 'preset A'), (14, 'preset B'), (15, 'preset C'), (16, 'preset D'), (23, 'footswitch mode'),
        (40, 'EQ profile -'), (41, 'EQ profile +'))) + ', 42-51 EQ profile 1-10.')


def preset_index(label):
    k = str(label).strip().upper()
    if len(k) == 2:
        k = '0' + k
    if k not in LABELS:
        raise ToolError('"%s" is not a preset place: use "01A" to "60D"' % label)
    return LABELS[k]


def vacant(e):
    return e['place'] == 2 or e['origin'] == 2


def _num(v):
    return round(v, 4) if isinstance(v, float) else v


def _param(q):
    d = dict(name=q['name'], value=_num(q['value']), text=q['text'], min=_num(q['min']), max=_num(q['max']))
    if q['options']:
        d['options'] = q['options']
    for flag in ('scene', 'synced'):
        if q[flag]:
            d[flag] = True
    return d


class Tools:
    """the tools over a webapp.Api: its lock, its pedal and its own functions"""

    def __init__(self, api, folder, backups):
        self.api, self.folder, self.backups = api, folder, backups
        self.changes = 0                            # bumped by every write: the page reads what is stored again
        self.touched = {}                           # stored preset -> the `changes` of its last write
        self._clip = None                           # copy_block's record, not the page's clipboard
        self._seen = None                           # (connection, preset) the model last looked at
        self._catalogs = {}
        self._histories = {}
        self._one = threading.Lock()                # tools run one at a time, in the order they came

    # ------------------------------------------------------------------ the server's side
    def history(self):
        """the changes of this kind of pedal: the emulator's never mix with the real one's"""
        kind = 'emulator' if self.api._emu else 'usb'
        if kind not in self._histories:
            self._histories[kind] = MH.History(os.path.join(self.folder, kind))
        return self._histories[kind]

    @staticmethod
    def listing(access):
        level = ACCESS.index(access)
        return [t for t in TOOLS.values() if ACCESS.index(t['access']) <= level]

    def call(self, name, args, access):
        t = TOOLS.get(name)
        if t is None:
            raise KeyError(name)
        if ACCESS.index(t['access']) > ACCESS.index(access):
            raise ToolError('The user has not allowed this: waveod Studio\'s MCP panel gives "%s" access and %s needs '
                            '"%s". Ask them to change it there.' % (access, name, t['access']))
        self._check(t['schema'], args)
        with self._one:
            return t['fn'](self, **args)

    @staticmethod
    def _check(schema, args):
        """the arguments against the tool's schema (types, ranges, choices): the part of JSON Schema used here"""
        kinds = dict(string=str, integer=int, number=(int, float), boolean=bool, object=dict, array=list)

        def one(where, sc, v):
            kind = sc.get('type')
            if kind and (not isinstance(v, kinds[kind]) or (isinstance(v, bool) and kind != 'boolean')):
                raise ToolError('%s must be of type %s' % (where, kind))
            if 'enum' in sc and v not in sc['enum']:
                raise ToolError('%s must be one of: %s' % (where, ', '.join(map(str, sc['enum']))))
            if 'minimum' in sc and v < sc['minimum'] or 'maximum' in sc and v > sc['maximum']:
                raise ToolError('%s must be between %s and %s' % (where, sc.get('minimum'), sc.get('maximum')))
            if kind == 'array' and 'items' in sc:
                for n, x in enumerate(v):
                    one('%s[%d]' % (where, n), sc['items'], x)
            if kind == 'object' and 'properties' in sc:
                for k in sc.get('required', ()):
                    if k not in v:
                        raise ToolError('%s is missing "%s"' % (where, k))
                for k, x in v.items():
                    if k in sc['properties']:
                        one(k, sc['properties'][k], x)
                    elif sc.get('additionalProperties') is False:
                        raise ToolError('unknown argument "%s"' % k)
        one('arguments', schema, args)

    # ------------------------------------------------------------------ helpers
    def _need(self, protocol, what):
        have = (self.api._info or {}).get('protocol', 0)
        if self.api._pedal is not None and have < protocol:
            raise ToolError('%s needs a newer waveod on the pedal (protocol %d, it has %d)' % (what, protocol, have))

    def _look(self, p, index=None):
        self._seen = (self.api._connections, p.info()['active'] if index is None else index)

    def bump(self, presets=()):
        """something stored changed (these presets, among it): the page finds out by status() (webapp.py)"""
        n = self.changes + 1
        for i in presets:
            self.touched[i] = n
        self.changes = n

    def undo(self, p, change_id, force, guard):
        """History.rollback, and the page told; for the tool and for the page's own button"""
        try:
            return self.history().rollback(p, change_id, force, guard)
        finally:
            try:
                items = self.history().get(change_id)['before']
                self.bump([int(MH.split(k)[1]) for k in items if MH.split(k)[0] == 'preset'])
            except MH.HistoryError:
                pass

    def _live(self, fn):
        """a live edit: the preset the model means must still be the one that plays (the page's chain follows it by
        itself, as it does the pedal's knobs)"""
        def go(p):
            active = p.info()['active']
            if self._seen != (self.api._connections, active):
                raise ToolError('The pedal now plays %s, not the preset you last read. Nothing was changed: read it '
                                'with get_preset and check that the user means this one.' % WP.preset_label(active))
            return fn(p)
        return self.api._call(go)

    @staticmethod
    def _edit(p, op, a=0, b=0, c=0, v=0.0, text=None, what='the change'):
        r = p.edit(op, a, b, c, v, text)
        if r['result'] < 0:
            raise ToolError('the pedal refused %s (code %d)' % (what, r['result']))
        return r

    @staticmethod
    def _guard(p, indexes, discard):
        """writing the active preset loads it again: its unsaved edits would be gone"""
        i = p.info()
        if i['modified'] and i['active'] in indexes and not discard:
            raise ToolError('%s plays with unsaved edits, and this would lose them. Save them first (save_preset), or '
                            'ask the user and pass discard_unsaved.' % WP.preset_label(i['active']))

    @staticmethod
    def _louder(old, new, confirm, what):
        if not confirm and old is not None and new - old > LOUDER:
            raise ToolError('%s would go from %g to %g, a sudden jump in volume. Go up in smaller steps, or ask the '
                            'user and pass confirm_louder.' % (what, old, new))

    def _write(self, tool_, summary, scope, write, guard=None):
        """a write to the pedal's memory, the old state kept first"""
        half = []

        def go(p):
            if guard:
                guard(p)
            try:
                result, entry = self.history().change(p, tool_, summary, scope, write)
            except Exception as err:
                half.append(getattr(err, 'change_id', None))
                raise
            return result, entry, p.info()['active']
        try:
            result, entry, active = self.api._call(go)
            if self._seen and self._seen[0] == self.api._connections and tool_ in ('save_preset', 'move_preset'):
                self._seen = (self._seen[0], active)
        except Exception as err:
            if any(half):
                raise ToolError('%s. It stopped half way and part of it may be on the pedal: tell the user; rollback '
                                'with change_id %s undoes that part.' % (str(err).rstrip('.'), half[0])) from None
            raise
        finally:
            self.bump(scope.get('presets', ()))
        out = dict(change_id=entry['id'] if entry else None)
        if not entry:
            out['note'] = 'nothing was different: nothing changed on the pedal'
        if isinstance(result, dict):
            out.update(result)
        return out

    def _can_empty(self, p, indexes):
        """a write into an empty place can only be undone by a pedal that can empty it again"""
        if (self.api._info or {}).get('protocol', 0) < 22 and any(p.get(i)[0] == MH.EMPTY_ORIGIN for i in indexes):
            raise ToolError('This waveod cannot empty a place again (protocol 22 can), so a preset stored in an empty '
                            'one could not be rolled back. Nothing was written.')

    def _catalog(self, p, menu):
        key = (self.api._connections, menu)
        at, items = self._catalogs.get(key, (0, None))
        if items is None or time.monotonic() - at > CATALOG_S:
            items = p.catalog(menu)
            self._catalogs[key] = (time.monotonic(), items)
        return items

    def _effect(self, p, menu, effect):
        """(menu, index) of an effect by name or id"""
        m = MENUS.index(menu)
        items = [x for x in self._catalog(p, m) if x['kind'] != 'missing']
        want = str(effect).strip().lower()
        hits = [x for x in items if x['name'].strip().lower() == want or '%08x' % x['id'] == want.removeprefix('0x')]
        if len(hits) == 1:
            return m, hits[0]['index']
        if hits:
            raise ToolError('"%s" names %d effects: use the id, one of %s'
                            % (effect, len(hits), ', '.join('%08X' % x['id'] for x in hits)))
        near = [x['name'] for x in items if want in x['name'].lower()][:8]
        raise ToolError('no effect "%s" in %s%s' % (effect, menu, '; close: ' + ', '.join(near) if near else
                                                    '; list_effects has them'))

    @staticmethod
    def _find_param(params, name):
        want = str(name).strip().lower()
        hits = [q for q in params if q['name'].strip().lower() == want]
        if want.startswith('#') and want[1:].isdigit():
            hits = [q for q in params if q['k'] == int(want[1:])]
        if len(hits) != 1:
            raise ToolError('%s parameter "%s"; the block has: %s'
                            % ('more than one' if hits else 'no', name,
                               ', '.join('%s (#%d)' % (q['name'], q['k']) for q in params)))
        return hits[0]

    @staticmethod
    def _value(q, v):
        if isinstance(v, bool):
            v = int(v)
        if isinstance(v, str):
            opts = [o.strip().lower() for o in q['options']]
            if v.strip().lower() in opts:
                return q['min'] + opts.index(v.strip().lower()) * (q['step'] or 1)
            try:
                v = float(v)
            except ValueError:
                raise ToolError('%s takes %s, not "%s"' % (q['name'], ', '.join(q['options']) or 'a number', v)) from None
        if not isinstance(v, (int, float)) or v != v or not q['min'] - 1e-6 <= v <= q['max'] + 1e-6:
            raise ToolError('%s goes from %g to %g, not %s' % (q['name'], q['min'], q['max'], v))
        return float(v)

    def _playing(self, p):
        r = p.rig()
        self._look(p, r['index'])
        lanes = r.get('lanes')
        by = {b['slot']: b for b in r['blocks']}
        route = dict(mode=MODES[r['route']['mode']], split=r['route']['split'], merge=r['route']['merge'],
                     joints=r['route']['joints'])
        if lanes:
            route['rows'] = lanes['row'][:lanes['rows']]
            route['joint3'] = lanes['joint3']
        out = dict(preset=WP.preset_label(r['index']), name=r['name'], unsaved_edits=r['dirty'], volume=r['volume'],
                   bpm=r.get('bpm', r['tempo']), global_tempo=r.get('global_tempo') or None, routing=route,
                   scene=dict(active=r['scene']['active'] + 1, in_play=r['scene']['editing'],
                              names=r['scene']['names']), blocks=[])
        for s in r['order']:
            b = by.get(s)
            if b:
                out['blocks'].append(dict(slot=s, cell=b['cell'], on=b['on'], menu=MENUS[b['menu']], effect=b['name'],
                                          kind=b['kind'], params=[_param(q) for q in p.block(s)]))
        if 'scenes' in r:
            out['scene']['blocks_on'] = [[s for s in by if m >> s & 1] for m in r['scenes']['on']]
        return out

    # ------------------------------------------------------------------ looking
    @tool('get_status', 'read', 'Where the pedal stands: connected or not and why, its firmware, the preset that plays '
          'and whether it has unsaved edits, and the access the user gave this server.')
    def get_status(self):
        s = self.api.status()
        out = dict(connected=s['phase'] == 'connected', message=s['message'], transport=s['transport'],
                   firmware=s['version'], protocol=s['protocol'], access=self.api._mcp_access())
        if out['connected']:
            def go(p):
                i = p.info()
                return dict(preset=WP.preset_label(i['active']), unsaved_edits=i['modified'])
            out.update(self.api._call(go))
        return out

    @tool('list_presets', 'read', 'The presets stored on the pedal: place, name and which one plays. 60 banks of 4.',
          dict(query=_s('Only the names with this text'), include_empty=_b('The empty places too')))
    def list_presets(self, query='', include_empty=False):
        q = query.strip().lower()
        out = []
        for e in self.api.presets():
            empty = vacant(e)
            if (empty and not include_empty) or (q and (empty or q not in e['name'].lower())):
                continue
            d = dict(preset=WP.preset_label(e['index']), name='' if empty else e['name'].strip())
            if empty:
                d['empty'] = True
            if e['active']:
                d['playing'] = True
            out.append(d)
        return dict(presets=out)

    @tool('get_preset', 'read', 'A preset in full: its blocks in signal order with every parameter, its volume (50 = '
          'unity), BPM, routing and scenes. Without `preset`: the one that plays, unsaved edits included, with each '
          'parameter\'s range; call this before editing it. The grid has 6 columns per row.', dict(preset=PRESET))
    def get_preset(self, preset=None):
        if preset is None:
            return self.api._call(self._playing)
        i = preset_index(preset)

        def go(p):
            origin, data = p.get(i)
            if origin == MH.EMPTY_ORIGIN:
                return dict(preset=WP.preset_label(i), empty=True)
            _, blocks = p.describe(i)
            from waveod_studio.webapp import preset_view
            v = preset_view(i, origin, data)
            at = {b['slot']: b for b in v['blocks']}
            names = {b.slot: b for b in blocks}
            out = dict(preset=WP.preset_label(i), name=v['name'], volume=v['volume'], bpm=v['bpm'],
                       routing=dict(v['route'], mode=MODES[v['route']['mode']]), scenes=v['scenes'], blocks=[])
            for s in WP.Preset.decode(data).chain():
                d = names.get(s.slot)
                out['blocks'].append(dict(
                    slot=s.slot, cell=at[s.slot]['cell'], on=bool(s.on),
                    menu=MENUS[s.menu] if 0 <= s.menu < len(MENUS) else '?', effect=d.name if d else '%08X' % s.id,
                    params=[dict(name=q.name, value=_num(s.knobs[q.knob]), min=_num(q.min), max=_num(q.max))
                            for q in (d.params if d else []) if q.knob < len(s.knobs)]))
            return out
        return self.api._call(go)

    @tool('compare_presets', 'read', 'The differences between two presets. "playing" stands for the one that plays, '
          'unsaved edits included.', dict(a=_s('"01A" to "60D", or "playing"'), b=_s('"01A" to "60D", or "playing"')),
          ('a', 'b'))
    def compare_presets(self, a, b):
        return self.api.compare(*(-1 if str(x).strip().lower() == 'playing' else preset_index(x) for x in (a, b)))

    @tool('list_effects', 'read', 'The effects a block can hold, by menu: DYN dynamics, FX pitch and filters, WAH, DRV '
          'drives, AMP, CAB, IR user impulse responses, EQ, MOD, DLY delays, RVB reverbs, CLN amp captures (NAM), LOOP / '
          'SND / RTN the effects loop, VOL. Give a menu, a query, or both.', dict(menu=MENU, query=_s('Text in the name or type')))
    def list_effects(self, menu=None, query=''):
        if menu is None and not query.strip():
            raise ToolError('give a menu or a query: the whole catalog is long')
        q = query.strip().lower()

        def go(p):
            out = []
            for m in range(len(MENUS)) if menu is None else [MENUS.index(menu)]:
                for x in self._catalog(p, m):
                    if x['kind'] != 'missing' and (not q or q in x['name'].lower() or q in x['type'].lower()):
                        out.append(dict(menu=MENUS[m], name=x['name'], id='%08X' % x['id'], type=x['type']))
            return dict(effects=out)
        return self.api._call(go)

    @tool('get_controls', 'read', 'What the footswitches, pedals, MIDI and modulators do in a preset. ' + CONTROLS_HELP,
          dict(preset=PRESET))
    def get_controls(self, preset=None):
        i = self.api._call(lambda p: p.info()['active']) if preset is None else preset_index(preset)
        d = self.api.controls(i, edited=preset is None)
        if preset is None:
            self._seen = (self.api._connections, i)
        d['preset'] = WP.preset_label(d.pop('index'))
        return d

    @tool('get_global_controls', 'read', 'The control table every preset falls back to where it has no link of its own. '
          'Same format as get_controls.')
    def get_global_controls(self):
        self._need(3, 'The global control table')
        return self.api.global_controls()

    @tool('get_settings', 'read', 'The pedal\'s global settings with their ranges, the global EQ (31 parameters, by '
          'position) and its profiles.')
    def get_settings(self):
        s = self.api.settings()
        out = {k: {f: v[f] for f in ('value', 'min', 'max') if f in v} | ({'read_only': True} if v['ro'] else {})
               for k, v in s.items() if k != 'eq'}
        return dict(settings=out, eq=[dict(value=e['value'], min=e['min'], max=e['max']) if e else None for e in s['eq']],
                    eq_profiles=self.api.eq_profiles())

    @tool('list_favorites', 'read', 'The blocks saved as favorites: key, name, effect menu, and whether it is its '
          'model\'s default.')
    def list_favorites(self):
        self._need(17, 'Favorites')
        return dict(favorites=[dict(key=f['key'], name=f['name'], default=f['default'], id='%08X' % f['id'],
                                    menu=MENUS[f['menu']] if 0 <= f['menu'] < len(MENUS) else '?', missing=f['missing'])
                               for f in self.api.favorites()])

    @tool('list_drums', 'read', 'The pedal\'s 20 places for its own drum patterns and what plays now.')
    def list_drums(self):
        d = self.api.drums()
        return dict(playing=d['playing'], playing_place=None if d['playing_place'] is None else d['playing_place'] + 1,
                    patterns=[dict(place=s['place'] + 1, name=s['name'], bpm=s['bpm'], once=s['once'])
                              for s in d['slots'] if s])

    @tool('list_captures_and_irs', 'read', 'The amp captures (NAM) in the Clone slots and the names of the user IRs.')
    def list_captures_and_irs(self):
        return dict(captures=[dict(slot=c['slot'] + 1, name=c['name'], kind=c['kind_text'])
                              for c in self.api.clones() if c['kind'] != P.CLONE_EMPTY],
                    irs=[dict(slot=i + 1, name=n) for i, n in enumerate(self.api._call(lambda p: p.ir_names()))])

    @tool('get_levels', 'read', 'What each block does to the level now, in dB, and the input / output meters and DSP '
          'load. Somebody must be playing for it to mean something.')
    def get_levels(self):
        return dict(levels=self.api.levels(), meters=self.api.meters())

    @tool('list_changes', 'read', 'What this server wrote to the pedal, the newest first, with the change_id rollback '
          'takes.', dict(limit=_i('How many', 1, 200)))
    def list_changes(self, limit=20):
        return dict(changes=self.history().list(limit))

    # ------------------------------------------------------------------ the preset that plays (nothing is stored)
    @tool('load_preset', 'edit', 'Play a stored preset. Refused while the one that plays has unsaved edits, unless '
          'discard_unsaved.', dict(preset=PRESET, discard_unsaved=DISCARD), ('preset',))
    def load_preset(self, preset, discard_unsaved=False):
        i = preset_index(preset)

        def go(p):
            now = p.info()
            if now['modified'] and not discard_unsaved:
                self._guard(p, [now['active']], False)
            p.load(i)
            self._look(p, i)
        self.api._call(go)
        return dict(playing=WP.preset_label(i))

    @tool('revert_edits', 'edit', 'The preset that plays back as it is stored: every unsaved edit goes, the user\'s own '
          'too. Ask the user first.', dict(discard_unsaved=DISCARD), ('discard_unsaved',), destructive=True)
    def revert_edits(self, discard_unsaved):
        if not discard_unsaved:
            raise ToolError('ask the user and pass discard_unsaved: true')
        return self._live(lambda p: p.load(p.info()['active'])) or dict(ok=True)

    @tool('add_block', 'edit', 'A new block with this effect in an empty cell of the preset that plays.',
          dict(menu=MENU, effect=EFFECT, cell=CELL), ('menu', 'effect', 'cell'))
    def add_block(self, menu, effect, cell):
        def go(p):
            if any(b['cell'] == cell for b in p.rig()['blocks']):
                raise ToolError('cell %d is taken: use replace_block, or another cell' % cell)
            m, i = self._effect(p, menu, effect)
            s = self._edit(p, P.EDIT_PLACE, cell, m, i, what='the block (no room in the chain or in the DSP?)')['result']
            return dict(slot=s, params=[_param(q) for q in p.block(s)])
        return self._live(go)

    @tool('replace_block', 'edit', 'Another effect in the place of a block. The old block\'s parameters go.',
          dict(slot=SLOT, menu=MENU, effect=EFFECT), ('slot', 'menu', 'effect'))
    def replace_block(self, slot, menu, effect):
        def go(p):
            p.block(slot)
            m, i = self._effect(p, menu, effect)
            self._edit(p, P.EDIT_REPLACE, slot, m, i, what='the effect')
            return dict(slot=slot, params=[_param(q) for q in p.block(slot)])
        return self._live(go)

    @tool('remove_block', 'edit', 'Take a block out of the preset that plays.', dict(slot=SLOT), ('slot',))
    def remove_block(self, slot):
        def go(p):
            p.block(slot)
            self._edit(p, P.EDIT_REMOVE, slot, what='to remove it')
            return dict(removed=slot)
        return self._live(go)

    @tool('move_block', 'edit', 'Move a block to another cell; a block already there swaps with it.',
          dict(slot=SLOT, cell=CELL), ('slot', 'cell'))
    def move_block(self, slot, cell):
        def go(p):
            p.block(slot)
            self._edit(p, P.EDIT_MOVE, slot, cell, what='the move')
            return dict(slot=slot, cell=cell)
        return self._live(go)

    @tool('set_block', 'edit', 'Turn a block on or off and set its parameters by name, as get_preset shows them. A '
          'parameter with options takes the option\'s name. Every value is checked before any is sent.',
          dict(slot=SLOT, on=_b('The block on or off'),
               params=dict(type='object', description='{parameter name: value}')), ('slot',))
    def set_block(self, slot, on=None, params=None):
        def go(p):
            have = p.block(slot)
            todo = [(q, self._value(q, v)) for q, v in ((self._find_param(have, n), v)
                                                        for n, v in (params or {}).items())]
            for q, v in todo:
                self._edit(p, P.EDIT_PARAM, slot, q['k'], 0, v, what=q['name'])
            if on is not None:
                self._edit(p, P.EDIT_ON, slot, int(on), what='on / off')
            return dict(slot=slot, params=[_param(q) for q in p.block(slot)])
        return self._live(go)

    @tool('set_preset_info', 'edit', 'The name (17 characters), volume (0..100, 50 = unity) and BPM of the preset that '
          'plays.', dict(name=_s('The name', maxLength=17), volume=_i('Volume', 0, 100), bpm=_i('BPM', 40, 300),
                         confirm_louder=LOUD))
    def set_preset_info(self, name=None, volume=None, bpm=None, confirm_louder=False):
        def go(p):
            if volume is not None:
                self._louder(p.rig()['volume'], volume, confirm_louder, 'The preset volume')
            if name is not None:
                self._need(12, 'Renaming the preset that plays')
                self._edit(p, P.EDIT_NAME, text=name[:17], what='the name')
            if volume is not None:
                self._edit(p, P.EDIT_VOLUME, volume, what='the volume')
            if bpm is not None:
                self._edit(p, P.EDIT_BPM, bpm, what='the BPM')
            r = p.rig()
            return dict(name=r['name'], volume=r['volume'], bpm=r.get('bpm', r['tempo']))
        return self._live(go)

    @tool('set_routing', 'edit', 'How the rows of the grid are joined. mode: series (row 1 then row 2), parallel (row 2 '
          'leaves at column `split` and comes back at `merge`), dual (two outputs). With the third row: rows sets what a '
          'row starts from and ends in. levels: {routing parameter number: 0..100} (0-5 the split and merge joints, 6-11 '
          'the third row\'s, 12-14 row input, 15-17 row output, 18-20 row pan).',
          dict(mode=_s('The mode', enum=list(MODES)), split=_i('Column 0..5', 0, 5), merge=_i('Column 1..6', 1, 6),
               third_row=_b('The third row on or off'),
               rows=dict(type='array', description='Rows to change', items=dict(
                   type='object', required=['row'], additionalProperties=False, properties=dict(
                       row=_i('1 to 3', 1, 3), source=_s('What it starts from', enum=list(ROW_IN)),
                       source_row=_i('split only: from which row', 1, 3), source_column=_i('split only', 0, 6),
                       dest=_s('Where it ends', enum=list(ROW_OUT)), dest_row=_i('merge only: into which row', 1, 3),
                       dest_column=_i('merge only', 0, 6)))),
               levels=dict(type='object', description='{number: 0..100}')))
    def set_routing(self, mode=None, split=None, merge=None, third_row=None, rows=None, levels=None):
        def go(p):
            r = p.rig()
            lanes = 'lanes' in r
            todo = {}
            for k, v in (levels or {}).items():
                if not str(k).isdigit() or int(k) > 20 or isinstance(v, bool) or not isinstance(v, (int, float)) \
                        or not 0 <= v <= 100:
                    raise ToolError('levels takes numbers 0..20 with values 0..100, not %s: %s' % (k, v))
                todo[int(k)] = int(round(v))
            if (rows or third_row is not None or any(k > 5 for k in todo)) and not lanes:
                raise ToolError('the third row and the rows\' ends need a newer waveod on the pedal (protocol 18)')
            m = r['route']['mode'] if mode is None else MODES.index(mode)
            if mode is not None and lanes:
                self._edit(p, P.EDIT_MODE, m, what='the mode')
            if split is not None or merge is not None or (mode is not None and not lanes):
                now = p.rig()['route']
                a, b = now['split'] if split is None else split, now['merge'] if merge is None else merge
                if a >= b:
                    raise ToolError('split (%d) must come before merge (%d)' % (a, b))
                self._edit(p, P.EDIT_ROUTE, m, a, b, what='the routing')
            if third_row is not None:
                self._edit(p, P.EDIT_ROW3, int(third_row), what='the third row')
            for w in rows or ():
                for end, op, names in (('source', P.EDIT_ROW_IN, ROW_IN), ('dest', P.EDIT_ROW_OUT, ROW_OUT)):
                    if end in w:
                        at = (w.get(end + '_row', 1) - 1) | w.get(end + '_column', 0) << 8
                        self._edit(p, op, w['row'] - 1, names.index(w[end]), at, what='row %d\'s %s' % (w['row'], end))
            for k, v in todo.items():
                self._edit(p, P.EDIT_JOINT, k, v, what='level %d' % k)
            return self._playing(p)['routing']
        return self._live(go)

    @tool('edit_scene', 'edit', 'Scenes of the preset that plays: select one (edits then go to it), copy one over '
          'another, rename one (10 characters) or bring one back as it is stored.',
          dict(action=_s('What to do', enum=['select', 'copy', 'rename', 'revert']), scene=SCENE,
               to=_i('copy: the scene written over', 1, 4), name=_s('rename: the name', maxLength=10)),
          ('action', 'scene'))
    def edit_scene(self, action, scene, to=None, name=None):
        self._need(10, 'Editing scenes')

        def go(p):
            s = scene - 1
            if action == 'select':
                self._edit(p, P.EDIT_SCENE_PICK, s, what='the scene')
            elif action == 'copy':
                if to is None:
                    raise ToolError('copy needs `to`')
                self._edit(p, P.EDIT_SCENE_COPY, s, to - 1, what='the copy')
            elif action == 'rename':
                self._edit(p, P.EDIT_SCENE_NAME, s, text=name or '', what='the name')
            else:
                self._edit(p, P.EDIT_SCENE_REVERT, s, what='it: the preset is not stored')
            return self._playing(p)['scene']
        return self._live(go)

    @tool('set_scene_parameter', 'edit', 'Make a parameter keep a value of its own in each scene, or the same in all '
          'of them again.', dict(slot=SLOT, param=_s('The parameter\'s name'), per_scene=_b('A value per scene')),
          ('slot', 'param', 'per_scene'))
    def set_scene_parameter(self, slot, param, per_scene):
        self._need(10, 'Editing scenes')

        def go(p):
            q = self._find_param(p.block(slot), param)
            if q['scene'] != per_scene:
                self._edit(p, P.EDIT_SCENE_PARAM, slot, q['k'], what='it: no room for more scene parameters?')
            return _param(self._find_param(p.block(slot), '#%d' % q['k']))
        return self._live(go)

    @tool('copy_block', 'edit', 'Keep a copy of a block (its effect and every parameter) for paste_block, in this preset '
          'or another.', dict(slot=SLOT), ('slot',))
    def copy_block(self, slot):
        self._need(19, 'Copying blocks')

        def go(p):
            self._clip = p.favorite_of(slot, 'CLIPBOARD')
            return dict(copied=slot)
        return self._live(go)

    @tool('paste_block', 'edit', 'The copied block over the one in `slot`, or as a new block in the empty `cell`.',
          dict(slot=SLOT, cell=CELL))
    def paste_block(self, slot=None, cell=None):
        if self._clip is None:
            raise ToolError('nothing was copied: use copy_block first')
        rec = self._clip
        return self._into(slot, cell, lambda p, s, c: p.apply_record(rec, s, c))

    @tool('apply_favorite', 'edit', 'A favorite into the block in `slot`, or as a new block in the empty `cell`.',
          dict(key=_i('The favorite\'s key', 0), slot=SLOT, cell=CELL), ('key',))
    def apply_favorite(self, key, slot=None, cell=None):
        self._need(17, 'Favorites')
        return self._into(slot, cell, lambda p, s, c: p.favorite_apply(key, s, c))

    def _into(self, slot, cell, put):
        if (slot is None) == (cell is None):
            raise ToolError('give either slot or cell')

        def go(p):
            if cell is not None and any(b['cell'] == cell for b in p.rig()['blocks']):
                raise ToolError('cell %d is taken: give its slot to replace it' % cell)
            s = put(p, -1 if slot is None else slot, -1 if cell is None else cell)
            return dict(slot=s, params=[_param(q) for q in p.block(s)])
        return self._live(go)

    @tool('play_drums', 'edit', 'Start or stop the drum machine.', dict(on=_b('Play or stop'),
          place=_i('One of the pedal\'s own patterns (list_drums); without it, the factory bank\'s', 1, 20)), ('on',))
    def play_drums(self, on, place=None):
        d = self.api.drum_play(None if place is None else place - 1, on)
        return dict(playing=d['playing'])

    @tool('measure_loudness', 'edit', 'Play each preset with the sound loaded in the Studio\'s Reamp panel and measure '
          'its loudness (LUFS), to level their volumes. It makes sound and takes some seconds a preset; the preset that '
          'played is loaded again after.', dict(presets=dict(type='array', items=PRESET, description='Up to 20 places'),
                                                discard_unsaved=DISCARD), ('presets',))
    def measure_loudness(self, presets, discard_unsaved=False):
        if not 0 < len(presets) <= 20:
            raise ToolError('1 to 20 presets at a time')
        return self.api.level_measure([preset_index(x) for x in presets], discard_unsaved)

    # ------------------------------------------------------------------ writing: the old state is kept first
    @tool('save_preset', 'save', 'Store the preset that plays, with its edits, in its own place or in another one '
          '(`to`), which then plays. Another place that holds a preset needs overwrite.',
          dict(to=PRESET, overwrite=_b('True only when the user agreed to lose the preset stored there')),
          destructive=True)
    def save_preset(self, to=None, overwrite=False):
        dst = None if to is None else preset_index(to)
        seen = self._seen
        active = self.api._call(lambda p: p.info()['active'])
        i = active if dst is None else dst

        def guard(p):
            if p.info()['active'] != active or seen != (self.api._connections, active):
                self._look(p)
                raise ToolError('The pedal now plays another preset than the one you last read. Nothing was saved: read '
                                'it with get_preset first.')
            if i != active:
                self._taken(p, i, overwrite)
            self._can_empty(p, [i])
        out = self._write('save_preset', 'Save the preset that plays in %s' % WP.preset_label(i), dict(presets=[i]),
                          lambda p: self._edit(p, P.EDIT_SAVE, i, what='to save it') and None, guard)
        return dict(out, saved=WP.preset_label(i))

    @staticmethod
    def _taken(p, i, overwrite):
        e = p.presets()[i]
        if not vacant(e) and not overwrite:
            raise ToolError('%s holds "%s". Choose an empty place, or ask the user and pass overwrite.'
                            % (WP.preset_label(i), e['name'].strip()))

    @tool('rename_preset', 'save', 'A stored preset under a new name (17 characters).',
          dict(preset=PRESET, name=_s('The name', maxLength=17), discard_unsaved=DISCARD), ('preset', 'name'))
    def rename_preset(self, preset, name, discard_unsaved=False):
        i, n = preset_index(preset), name.strip()[:WP.NAME_LEN].rstrip()
        if not n:
            raise ToolError('the name is empty')

        def go(p):
            pr = self._stored(p, i)
            pr.name = n
            p.put(i, pr.encode())
        return self._write('rename_preset', 'Rename %s to %s' % (WP.preset_label(i), n), dict(presets=[i]), go,
                           lambda p: self._guard(p, [i], discard_unsaved))

    @staticmethod
    def _stored(p, i):
        origin, data = p.get(i)
        if origin == MH.EMPTY_ORIGIN:
            raise ToolError('%s is empty' % WP.preset_label(i))
        return WP.Preset.decode(data)

    @tool('copy_preset', 'save', 'A stored preset copied to another place. One that holds a preset needs overwrite.',
          {'from': PRESET, 'to': PRESET, 'overwrite': _b('True only when the user agreed to lose the preset there'),
           'discard_unsaved': DISCARD}, ('from', 'to'), destructive=True)
    def copy_preset(self, to, overwrite=False, discard_unsaved=False, **kw):
        a, b = preset_index(kw['from']), preset_index(to)
        if a == b:
            raise ToolError('both are the same place')

        def guard(p):
            self._stored(p, a)
            self._taken(p, b, overwrite)
            self._can_empty(p, [b])
            self._guard(p, [b], discard_unsaved)
        return self._write('copy_preset', 'Copy %s to %s' % (WP.preset_label(a), WP.preset_label(b)), dict(presets=[b]),
                           lambda p: p.copy(a, b), guard)

    @tool('move_preset', 'save', 'Take a preset out of its place and put it at another; the ones between slide one '
          'place.', {'from': PRESET, 'to': PRESET, 'discard_unsaved': DISCARD}, ('from', 'to'), destructive=True)
    def move_preset(self, to, discard_unsaved=False, **kw):
        a, b = preset_index(kw['from']), preset_index(to)
        if a == b:
            raise ToolError('both are the same place')
        span = list(range(min(a, b), max(a, b) + 1))

        def guard(p):
            self._can_empty(p, span)
            self._guard(p, span, discard_unsaved)
        return self._write('move_preset', 'Move %s to %s' % (WP.preset_label(a), WP.preset_label(b)),
                           dict(presets=span), lambda p: p.move(a, b), guard)

    @tool('delete_preset', 'save', 'Empty a place. Only when the user asked for it.',
          dict(preset=PRESET, discard_unsaved=DISCARD), ('preset',), destructive=True)
    def delete_preset(self, preset, discard_unsaved=False):
        self._need(22, 'Deleting a preset')
        i = preset_index(preset)

        def guard(p):
            self._stored(p, i)
            self._guard(p, [i], discard_unsaved)
        return self._write('delete_preset', 'Delete %s' % WP.preset_label(i), dict(presets=[i]),
                           lambda p: p.erase(i), guard)

    @tool('set_preset_volumes', 'save', 'The volumes (0..100, 50 = unity) of stored presets, to level them.',
          dict(volumes=dict(type='array', description='The presets', items=dict(
              type='object', required=['preset', 'volume'], additionalProperties=False,
              properties=dict(preset=PRESET, volume=_i('Volume', 0, 100)))),
              discard_unsaved=DISCARD, confirm_louder=LOUD), ('volumes',))
    def set_preset_volumes(self, volumes, discard_unsaved=False, confirm_louder=False):
        want = {preset_index(v['preset']): v['volume'] for v in volumes}
        if not want:
            raise ToolError('no preset given')

        def guard(p):
            self._guard(p, want, discard_unsaved)
            for i, v in want.items():
                self._louder(self._stored(p, i).volume, v, confirm_louder, WP.preset_label(i))

        def go(p):
            for i, v in want.items():
                pr = self._stored(p, i)
                if pr.volume != v:
                    pr.volume = v
                    p.put(i, pr.encode())
        return self._write('set_preset_volumes', 'Volumes of %s' % ', '.join(map(WP.preset_label, want)),
                           dict(presets=list(want)), go, guard)

    CONTROL_PROPS = dict(
        table=dict(type='object', description='The whole table as get_controls gives it (`table`), changed: what is left '
                                              'out of it is removed'),
        mods=dict(type='array', description='The 4 modulators as get_controls gives them (`mods`); without it they stay'))

    @tool('play_controls', 'edit', 'The footswitch, pedal, MIDI and modulator table of the preset that plays, tried '
          'without storing it (save_preset stores it). Read get_controls first, change its table and send it whole.',
          CONTROL_PROPS, ('table',))
    def play_controls(self, table, mods=None):
        from waveod_studio.webapp import mods_from, table_from
        self._need(23, 'Trying a control table')
        t, ms = table_from(table), None if mods is None else mods_from(mods)

        def go(p):
            pr = WP.Preset()
            pr.set_controls(t)
            pr.set_mods(WP.Preset.decode(p.get(P.EDITED)[1]).mods() if ms is None else ms)
            p.live(p.info()['active'], pr.encode())
            self.bump()                             # an open controls editor reads it again
            return dict(links=len(t.links))
        return self._live(go)

    @tool('save_controls', 'save', 'The footswitch, pedal, MIDI and modulator table of a stored preset. Read '
          'get_controls first, change its table and send it whole.',
          dict(CONTROL_PROPS, preset=PRESET, discard_unsaved=DISCARD), ('preset', 'table'), destructive=True)
    def save_controls(self, preset, table, mods=None, discard_unsaved=False):
        from waveod_studio.webapp import mods_from, table_from
        i, t, ms = preset_index(preset), table_from(table), None if mods is None else mods_from(mods)

        def go(p):
            pr = self._stored(p, i)
            pr.set_controls(t)
            if ms is not None:
                pr.set_mods(ms)
            p.put(i, pr.encode())
            return dict(links=len(t.links))
        return self._write('save_controls', 'Controls of %s' % WP.preset_label(i), dict(presets=[i]), go,
                           lambda p: self._guard(p, [i], discard_unsaved))

    @tool('save_global_controls', 'save', 'The global control table: functions, scenes and MIDI out only. Read '
          'get_global_controls first and send it whole.', dict(table=CONTROL_PROPS['table']), ('table',),
          destructive=True)
    def save_global_controls(self, table):
        from waveod_studio.webapp import table_from
        self._need(3, 'The global control table')
        t = table_from(table, is_global=True)
        return self._write('save_global_controls', 'Global controls', dict(globals=True),
                           lambda p: p.set_global_controls(t))

    @tool('set_settings', 'save', 'Global settings by name and global EQ parameters by position, as get_settings gives '
          'them. The pedal applies and stores them at once.',
          dict(settings=dict(type='object', description='{name: number}'),
               eq=dict(type='object', description='{position 0..30: number}'), confirm_louder=LOUD), destructive=True)
    def set_settings(self, settings=None, eq=None, confirm_louder=False):
        self._need(9, 'The global settings')
        ch = dict(settings or {})
        for k in ch:
            if k in NOT_HERE:
                raise ToolError('%s cannot be changed from here: %s' % (k, NOT_HERE[k]))
        if 'eq_profile' in ch and (eq or 'eq_on' in ch):
            raise ToolError('change the EQ profile in one call and its EQ in the next')
        if not ch and not eq:
            raise ToolError('nothing to change')

        def guard(p):
            now = p.settings()
            for name, v in list(ch.items()) + [('eq.%s' % k, v) for k, v in (eq or {}).items()]:
                k = name[3:] if name.startswith('eq.') else None
                d = now.get(name) if k is None else now['eq'][int(k)] if k.isdigit() and int(k) < 31 else None
                if d is None:
                    raise ToolError('no setting "%s"' % name)
                if d['ro']:
                    raise ToolError('%s can only be read' % name)
                if isinstance(v, bool) or not isinstance(v, (int, float)) or not d['min'] <= v <= d['max']:
                    raise ToolError('%s goes from %g to %g, not %s' % (name, d['min'], d['max'], v))
                if name in LOUD_SETTINGS or k == str(EQ_LEVEL):
                    self._louder(d['value'], v, confirm_louder, name)

        def go(p):
            c = dict(ch)
            if eq:
                c['eq'] = {int(k): float(v) for k, v in eq.items()}
            p.set_settings(c)
        names = list(ch) + (['EQ'] if eq else [])
        return self._write('set_settings', 'Settings: %s' % ', '.join(names), dict(settings=True), go, guard)

    @tool('rename_eq_profile', 'save', 'The name (12 characters) of a global EQ profile.',
          dict(profile=_i('1 to 10', 1, 10), name=_s('The name', maxLength=12)), ('profile', 'name'))
    def rename_eq_profile(self, profile, name):
        self._need(25, 'EQ profiles')
        return self._write('rename_eq_profile', 'Name of EQ profile %d' % profile, dict(eq_names=True),
                           lambda p: p.eq_profiles(1, profile - 1, name) and None)

    @tool('save_favorite', 'save', 'A block of the preset that plays as a favorite (16 characters).',
          dict(slot=SLOT, name=_s('The name', maxLength=16)), ('slot', 'name'))
    def save_favorite(self, slot, name):
        self._need(17, 'Favorites')
        seen = self._seen

        def guard(p):
            if seen != (self.api._connections, p.info()['active']):
                raise ToolError('The pedal plays another preset than the one you last read: read it with get_preset.')
        return self._write('save_favorite', 'New favorite %s' % name, dict(favorites=True),
                           lambda p: dict(key=p.favorite_put(P.FAV_NEW, p.favorite_of(slot, name))), guard)

    @tool('update_favorite', 'save', 'Rename a favorite, or make it (or not) its model\'s default.',
          dict(key=_i('The favorite\'s key', 0), name=_s('The name', maxLength=16), default=_b('The model\'s default')),
          ('key',))
    def update_favorite(self, key, name=None, default=None):
        self._need(17, 'Favorites')

        def go(p):
            rec = p.favorite_get(key)
            if not rec:
                raise ToolError('no favorite %d' % key)
            f = FV.decode(rec)
            if name is not None:
                f['name'] = name.strip()
            if default is not None:
                f['default'] = default
            p.favorite_put(key, FV.encode(f))
        return self._write('update_favorite', 'Favorite %d' % key, dict(favorites=True), go)

    @tool('delete_favorite', 'save', 'Delete a favorite. Only when the user asked for it.',
          dict(key=_i('The favorite\'s key', 0)), ('key',), destructive=True)
    def delete_favorite(self, key):
        self._need(17, 'Favorites')

        def go(p):
            if not p.favorite_get(key):
                raise ToolError('no favorite %d' % key)
            p.favorite_put(key, b'')
        return self._write('delete_favorite', 'Delete favorite %d' % key, dict(favorites=True), go)

    @tool('rename_drum', 'save', 'The name (16 characters) of a drum pattern.',
          dict(place=_i('1 to 20', 1, 20), name=_s('The name', maxLength=16)), ('place', 'name'))
    def rename_drum(self, place, name):
        return self._write('rename_drum', 'Name of drum pattern %d' % place, dict(drums=[place - 1]),
                           lambda p: p.drum_put(place - 1, D.renamed(self._drum(p, place), name)))

    @tool('delete_drum', 'save', 'Empty a drum pattern\'s place. Only when the user asked for it.',
          dict(place=_i('1 to 20', 1, 20)), ('place',), destructive=True)
    def delete_drum(self, place):
        return self._write('delete_drum', 'Delete drum pattern %d' % place, dict(drums=[place - 1]),
                           lambda p: self._drum(p, place) and p.drum_put(place - 1, b''))

    @staticmethod
    def _drum(p, place):
        rec = p.drum_get(place - 1)
        if not rec:
            raise ToolError('place %d is empty' % place)
        return rec

    @tool('backup_presets', 'read', 'Every preset and the global controls into a backup file on this computer (.wvbak, '
          'which the Studio\'s Presets screen restores). Takes a while. Worth it before a large reorganization.')
    def backup_presets(self):
        os.makedirs(self.backups, exist_ok=True)
        path = os.path.join(self.backups, time.strftime('mcp %Y-%m-%d %H%M%S.wvbak'))
        try:
            return dict(self.api.backup(path), path=path)
        except BaseException:
            try:                                    # half a backup is worse than none
                os.remove(path)
            except OSError:
                pass
            raise

    @tool('rollback', 'save', 'Undo one of this server\'s writes: what it replaced goes back on the pedal. When the same '
          'thing was changed again since, it is refused unless force. The rollback is a change too and can be rolled '
          'back.', dict(change_id=_s('From the write\'s answer or list_changes'),
                        force=_b('True only when the user agreed to lose the newer state'), discard_unsaved=DISCARD),
          ('change_id',), destructive=True)
    def rollback(self, change_id, force=False, discard_unsaved=False):
        def go(p):
            return self.undo(p, change_id, force, lambda q, idx: self._guard(q, idx, discard_unsaved))
        try:
            e = self.api._call(go)
        except MH.Conflict as c:
            raise ToolError('%s Ask the user, then pass force.' % c) from None
        return dict(change_id=e['id'] if e else None,
                    note='rolled back' if e else 'the pedal already was as before that change')
