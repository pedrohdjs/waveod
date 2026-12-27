"""What the MCP server (mcp_server.py) wrote to the pedal, and the way back.

Every write goes through History.change(): what it is about to touch is read from the pedal and kept in a file of
its own BEFORE anything is written (when that file cannot be written, neither is the pedal), then the write runs and
what the pedal holds afterwards is read again. Only the things that really changed stay in the entry. rollback()
puts an entry's old contents back, and is a change like any other: it can be rolled back too.

A snapshot is a dict of items, {"kind:key": value}, all of it plain JSON:

    preset:N         the stored preset N, base64 (None: the place is empty)
    setting:NAME     a setting of the GLOBAL screen
    eq:K             parameter K of the global EQ; eq:on its switch (both belong to the profile playing)
    eq_name:N        the name of EQ profile N
    global:table     the global control table, base64
    favorite:K       favorite K's record, base64 (None: there is none)
    drum:N           drum pattern N's record, base64 (None: empty)
"""
import base64
import datetime
import json
import os
import re
import threading

from waveod_studio import protocol as P
from waveod_studio import wvpreset as WP

EMPTY_ORIGIN = 2                                    # protocol.ORIGINS / PLACES: nothing stored there
EPS = 1e-4                                          # two settings closer than this are the same


class HistoryError(RuntimeError):
    pass


class Conflict(HistoryError):
    """the pedal no longer holds what the change left there"""


def _b64(b):
    return base64.b64encode(bytes(b)).decode('ascii') if b else None


def _bytes(s):
    return base64.b64decode(s) if s else b''


def same(a, b):
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return abs(a - b) < EPS
    return a == b


def split(item):
    kind, _, key = item.partition(':')
    return kind, key


def capture(p, scope):
    """what the pedal holds now of `scope`: dict(presets=[N], settings=True, eq_names=True, globals=True,
    favorites=True, drums=[N])"""
    out = {}
    for i in scope.get('presets', ()):
        origin, data = p.get(i)
        out['preset:%d' % i] = None if origin == EMPTY_ORIGIN else _b64(data)
    if scope.get('settings'):
        s = p.settings()
        for name, d in s.items():
            if name == 'eq':
                out.update({'eq:%d' % k: d2['value'] for k, d2 in enumerate(d) if d2})
            elif not d['ro'] and d['value'] is not None:
                out['eq:on' if name == 'eq_on' else 'setting:' + name] = d['value']
    if scope.get('eq_names'):
        for i, e in enumerate(p.eq_profiles()['profiles']):
            out['eq_name:%d' % i] = e['name']
    if scope.get('globals'):
        out['global:table'] = _b64(p.global_controls().chunk())
    if scope.get('favorites'):
        keys = {f['key'] for f in p.favorites()} | set(scope.get('favorite_keys', ()))
        for k in sorted(keys):
            out['favorite:%d' % k] = _b64(p.favorite_get(k))
    for i in scope.get('drums', ()):
        out['drum:%d' % i] = _b64(p.drum_get(i))
    return out


def scope_of(items):
    """the scope capture() needs to read these items again"""
    s = {}
    for it in items:
        kind, key = split(it)
        if kind == 'preset':
            s.setdefault('presets', []).append(int(key))
        elif kind == 'drum':
            s.setdefault('drums', []).append(int(key))
        elif kind in ('setting', 'eq'):
            s['settings'] = True
        elif kind == 'eq_name':
            s['eq_names'] = True
        elif kind == 'global':
            s['globals'] = True
        elif kind == 'favorite':
            s['favorites'] = True
            s.setdefault('favorite_keys', []).append(int(key))
    return s


def changed(before, after):
    """the items that differ; another EQ profile brings its own EQ along, which is not a change of the EQ"""
    keys = [k for k in dict.fromkeys(list(before) + list(after)) if not same(before.get(k), after.get(k))]
    if 'setting:eq_profile' in keys:
        keys = [k for k in keys if split(k)[0] != 'eq']
    return keys


def restore(p, want, eq_profile=None):
    """the items of `want` written back; eq_profile: the profile the EQ's items belong to"""
    for it, v in want.items():
        kind, key = split(it)
        if kind == 'preset':
            if v is None:
                p.erase(int(key))
            else:
                p.put(int(key), _bytes(v))
        elif kind == 'drum':
            p.drum_put(int(key), _bytes(v))
        elif kind == 'eq_name':
            p.eq_profiles(1, int(key), v)
        elif kind == 'global':
            t = P.controls.Table.from_chunk(_bytes(v))
            if t is None:
                raise HistoryError('the kept global control table cannot be read')
            p.set_global_controls(t)
    # the favorites that go first, then the plain ones, then the defaults (one default a model: storing one takes
    # the mark off the others)
    favs = [(int(split(it)[1]), _bytes(v)) for it, v in want.items() if split(it)[0] == 'favorite']
    for k, rec in sorted(favs, key=lambda f: (bool(f[1]), len(f[1]) > 3 and f[1][3] & 1)):
        p.favorite_put(k, rec)
    settings = {split(it)[1]: v for it, v in want.items() if split(it)[0] == 'setting'}
    if 'master_out' in settings:                    # it moves the jacks' volumes along: first
        got = p.set_settings({'master_out': settings.pop('master_out')})
        settings = {k: v for k, v in settings.items() if not same(got.get(k, {}).get('value'), v)}
    if settings:
        p.set_settings(settings)
    eq = {split(it)[1]: v for it, v in want.items() if split(it)[0] == 'eq'}
    if eq:
        ch = {}
        if 'on' in eq:
            ch['eq_on'] = eq.pop('on')
        if eq:
            ch['eq'] = {int(k): v for k, v in eq.items()}
        now = p.settings().get('eq_profile', {}).get('value')
        away = eq_profile is not None and now is not None and now != eq_profile
        if away:
            p.set_settings({'eq_profile': eq_profile})
        try:
            p.set_settings(ch)
        finally:
            if away:
                p.set_settings({'eq_profile': now})


def describe(items, snaps):
    """the items for people: [dict(kind, label)] (label: '01A · NAME', a setting's name, ...); the EQ's once"""
    out = []
    for it in items:
        kind, key = split(it)
        if kind == 'preset':
            name = ''
            for s in snaps:
                if s.get(it):
                    try:
                        name = WP.Preset.decode(_bytes(s[it])).name.strip()
                        break
                    except WP.FormatError:
                        pass
            label = ' · '.join(x for x in (WP.preset_label(int(key)), name) if x)
        elif kind in ('eq', 'global'):
            label = ''
        elif kind in ('eq_name', 'drum'):
            label = str(int(key) + 1)
        elif kind == 'favorite':
            from waveod_studio import favorites as FV
            label = key
            for s in snaps:
                if s.get(it):
                    try:
                        label = FV.decode(_bytes(s[it]))['name']
                        break
                    except FV.FavoriteError:
                        pass
        else:
            label = key
        d = dict(kind=kind, label=label)
        if d not in out:
            out.append(d)
    return out


class History:
    """the changes kept in `folder`, a JSON file each; nothing is ever deleted from it by itself"""

    def __init__(self, folder):
        self.folder = folder
        self._lock = threading.RLock()

    # ------------------------------------------------------------------ the files
    def _path(self, id_):
        if not re.fullmatch(r'\d{8}-\d{6}-\d{3}', str(id_)):
            raise HistoryError('no such change: %s' % id_)
        return os.path.join(self.folder, '%s.json' % id_)

    def _save(self, e):
        """whole or not at all, and on the disk when this returns"""
        os.makedirs(self.folder, exist_ok=True)
        path = self._path(e['id'])
        with open(path + '.tmp', 'w', encoding='utf-8') as f:
            json.dump(e, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(path + '.tmp', path)

    def _new_id(self):
        base = datetime.datetime.now().strftime('%Y%m%d-%H%M%S')
        n = 0
        while os.path.exists(self._path('%s-%03d' % (base, n))):
            n += 1
        return '%s-%03d' % (base, n)

    def get(self, id_):
        try:
            with open(self._path(id_), encoding='utf-8') as f:
                return json.load(f)
        except (OSError, ValueError):
            raise HistoryError('no such change: %s' % id_) from None

    def list(self, limit=50):
        """the newest changes first: [dict(id, time, tool, summary, status, items, rollback_of, rolled_back_by)]"""
        try:
            names = sorted((n for n in os.listdir(self.folder) if n.endswith('.json')), reverse=True)
        except OSError:
            return []
        out = []
        for n in names:
            if len(out) >= limit:
                break
            try:
                e = self.get(n[:-5])
                out.append(dict({k: e.get(k) for k in ('id', 'time', 'tool', 'summary', 'status', 'rollback_of',
                                                       'rolled_back_by')},
                                items=describe(e['before'], (e['before'], e.get('after') or {}))))
            except (HistoryError, KeyError, ValueError):
                continue                            # a file that is not ours, or damaged: the others still count
        return out

    # ------------------------------------------------------------------ writing
    def change(self, p, tool, summary, scope, write, rollback_of=None):
        """run write(p) with everything in `scope` kept first: (what write returned, the entry or None when nothing
        changed). A write that fails half way stays in the history as 'failed' with what it had touched."""
        with self._lock:
            before = capture(p, scope)
            e = dict(id=self._new_id(), time=datetime.datetime.now().isoformat(timespec='seconds'), tool=tool,
                     summary=summary, status='pending', before=before, after=None,
                     eq_profile=before.get('setting:eq_profile'), rollback_of=rollback_of, rolled_back_by=None)
            try:
                self._save(e)
            except OSError as err:
                raise HistoryError('nothing was written to the pedal: the previous state could not be kept on this '
                                   'computer (%s)' % err) from None
            try:
                result = write(p)
            except BaseException as err:
                e['status'] = 'failed'
                left = self._finish(p, e, scope)
                if left:                            # part of it was written: the caller can say how to undo that
                    err.change_id = left['id']
                raise
            e['status'] = 'done'
            return result, self._finish(p, e, scope)

    def _finish(self, p, e, scope):
        """what the pedal holds now into the entry, only what changed left in it; the entry, None when nothing did.
        When the pedal does not answer, or the disk is full, the entry stays as it was kept before the write: whole"""
        try:
            now = scope if 'favorites' not in scope else dict(
                scope, favorite_keys=[int(split(k)[1]) for k in e['before'] if split(k)[0] == 'favorite'])
            after = capture(p, now)
        except Exception:                           # noqa: BLE001 - the pedal went away: the old state is safe
            try:
                self._save(e)
            except OSError:
                pass
            return e
        keys = changed(e['before'], after)
        try:
            if not keys:
                os.remove(self._path(e['id']))
                return None
            small = dict(e, before={k: e['before'].get(k) for k in keys}, after={k: after.get(k) for k in keys})
            self._save(small)
            return small
        except OSError:
            return e

    # ------------------------------------------------------------------ the way back
    def rollback(self, p, id_, force=False, guard=None):
        """what change `id_` replaced back on the pedal; the entry of the rollback itself (None: everything was
        already as before). When something was changed again since, Conflict unless `force`. guard(p, presets) may
        refuse before anything is written."""
        with self._lock:
            e = self.get(id_)
            want, left = e['before'], e.get('after')
            presets = [int(split(k)[1]) for k in want if split(k)[0] == 'preset']
            scope = scope_of(want)
            now = capture(p, scope)
            eq = any(split(k)[0] == 'eq' for k in want)
            if left is None and 'setting:eq_profile' in want and not same(want['setting:eq_profile'],
                                                                          now.get('setting:eq_profile')):
                want = {k: v for k, v in want.items() if split(k)[0] != 'eq'}     # the profile brings its EQ back
                eq = False
            playing = now.get('setting:eq_profile')
            other_eq = eq and e.get('eq_profile') is not None and playing != e['eq_profile']
            if not force:
                bad = [k for k in want if not same(now.get(k), want[k])
                       and (left is None or not same(now.get(k), left.get(k)))]
                if other_eq:
                    bad = [k for k in bad if split(k)[0] != 'eq'] + ['eq:on']
                if bad:
                    what = ', '.join(' '.join(x for x in (d['kind'], d['label']) if x)
                                     for d in describe(bad, (now, want)))
                    raise Conflict('changed again after this change (or its result is not known): %s. Rolling back '
                                   'would discard that newer state.' % what)
            todo = {k: v for k, v in want.items() if (other_eq and split(k)[0] == 'eq') or not same(now.get(k), v)}
            if not todo:
                return None
            if guard:
                guard(p, presets)
            _, entry = self.change(p, 'rollback', 'Rollback of %s: %s' % (id_, e['summary']), scope,
                                   lambda q: restore(q, todo, e.get('eq_profile')), rollback_of=id_)
            e['rolled_back_by'] = entry['id'] if entry else 'done'
            try:
                self._save(e)
            except OSError:
                pass
            got = capture(p, scope)
            wrong = [k for k in todo if not (other_eq and split(k)[0] == 'eq') and not same(got.get(k), todo[k])]
            if wrong:
                raise HistoryError('the pedal did not take everything back: %s'
                                   % ', '.join(' '.join((d['kind'], d['label'])) for d in describe(wrong, (want,))))
            return entry
