"""Captures, IRs and modules from the pedal into files (waveod_studio/takeout.py, docs/export_media.md), and those files
taken back by the Studio: the same bytes for a slot.

    python tests/test_takeout.py [MODEL.nam ...]                 against a pedal made of Python (fast)
    python tests/test_takeout.py --emu WAVEOD.bin [--module M.elf] [MODEL.nam ...]     and the firmware in the emulator
"""
import argparse
import json
import math
import os
import struct
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, '..'))
sys.path.insert(0, HERE)

import test_clonecap as TC                                         # noqa: E402  (its capture files)
import test_pack as TP                                             # noqa: E402  (its pedal and NAM captures)
from waveod_studio import clonecap as CC                           # noqa: E402
from waveod_studio import irs, nam, takeout, webapp, wvlib         # noqa: E402

failed = 0


def check(cond, what):
    global failed
    print('%s  %s' % ('ok  ' if cond else 'FAIL', what))
    failed += not cond


def read(path):
    with open(path, 'rb') as f:
        return f.read()


def files():
    """the bytes of each kind, out to a file and back"""
    tmp = tempfile.mkdtemp(prefix='wvout_')

    def back(data, name):
        ext, body = takeout.clone_file(data, name)
        p = os.path.join(tmp, 'x' + ext)
        with open(p, 'wb') as f:
            f.write(body)
        return ext, p

    for native in (0, 1):
        d = TP.nam_capture(3, flags=native, loud=-21.5)
        ext, p = back(d.ljust(irs.CLONE_DATA, b'\xff'), 'Ção 1')
        got, info = nam.capture(p, native_rate=bool(native))
        check(ext == '.nam' and got == d, 'a NAM capture: .nam, packed again to the same bytes (flags %d)' % native)
    doc = nam.load(p)
    check(nam.is_a2_lite(doc['config']) and doc['metadata']['name'] == 'Ção 1' and doc['sample_rate'] == 48000 and
          doc['config']['head_scale'] == doc['weights'][-1], 'the .nam names itself and passes the A2-Lite check')

    d = CC.slot_data(TC.capture(b'VTSI', 128, 2048))
    ext, p = back(d, 'cab')
    check(ext == '.tone' and len(read(p)) == CC.SIZE and CC.slot_data(CC.load(p)) == d,
          'a long Clone capture: .tone, stored again as the same bytes')
    src = TC.capture(b'HTSI', 128, 512)
    ext, p = back(src[:CC.STORED], 'as it came')
    body = read(p)
    c = CC.crc16(body[0x0c:])
    check(body[:4] == b'VTSI' and not CC.info(body)['levels'] and body[8:10] == bytes((c >> 8, c & 0xff)) and
          body[0x0c:] == src[0x0c:], 'a Clone capture stored as it came: its levels are the pedal\'s now, CRC right')
    cut = CC.file_data(TC.capture(b'VTSI', 128, 2048)[:CC.STORED])
    check(CC.info(cut)['ir2'] == 1886, 'an IR 2 the slot cut: only the taps the slot has')

    bad = bytearray(TP.nam_capture(4))
    bad[nam.HEADER + 5] ^= 1
    for what, d in (('a NAM capture with a bad CRC', bytes(bad)), ('bytes that are no capture', b'\xff' * 0x2000)):
        try:
            takeout.clone_file(d, 'x')
            check(False, what + ': refused')
        except ValueError:
            check(True, what + ': refused')

    x = [int(irs.FULL * 0.999 * math.exp(-k / 90) * math.cos(k * 0.7)) for k in range(irs.SAMPLES)]
    x[5:7] = [-irs.FULL, irs.FULL - 1]
    d = struct.pack('<%di' % irs.SAMPLES, *x)
    p = os.path.join(tmp, 'ir.wav')
    with open(p, 'wb') as f:
        f.write(takeout.ir_file(d)[1])
    y, info = irs.convert(p)
    check(irs.pack(y) == d and not info['resampled'] and not info['cut'], 'an IR: .wav, the same samples back')

    names = [takeout.file_name(n, 'z') for n in ('a/b:c', 'CON', 'com1.x', ' dots.. ', '???', 'Amp 1.5')]
    check(names == ['a b c', '_CON', '_com1.x', 'dots', 'z', 'Amp 1.5'], 'file names: %s' % names)
    d1 = tempfile.mkdtemp(prefix='wvout_')
    got = takeout.save_all(d1, [('A', '.wav', b'1'), ('a', '.wav', b'2')]) + takeout.save_all(d1, [('A', '.wav', b'3')])
    check(len({g.lower() for g in got}) == 3 and read(os.path.join(d1, 'A.wav')) == b'1', 'nothing overwritten: %s' % got)


def through_api(pedal, want_nam, want_ir, elf, tag, broken=()):
    """the calls the page makes, on a pedal holding want_nam {slot: (name, bytes)}, want_ir and module elf"""
    api = webapp.Api.__new__(webapp.Api)
    api._emu, api._progress, api._lib_cache, api._dirs, api._window = False, None, None, {}, None
    api._call = lambda fn: fn(pedal)
    folder = tempfile.mkdtemp(prefix='wvout_')
    asked = []

    def ask(save, types, kind, name='', many=False):
        asked.append(name)
        return os.path.join(folder, 'one ' + name)
    api._ask_path, api._ask_folder = ask, lambda kind: folder

    for n, (name, data) in want_nam.items():
        r = api.export_clone(n)
        check(asked[-1].startswith(name) and os.path.exists(os.path.join(folder, r['file'])),
              '%s: Clone %d into %s' % (tag, n + 1, r['file']))
    r = api.export_clones()
    check(r['count'] == len(want_nam) and r['skipped'] == list(broken), '%s: all captures: %s' % (tag, r))
    for n, (name, data) in want_nam.items():
        p = next(os.path.join(folder, name + e) for e in ('.nam', '.tone') if os.path.exists(os.path.join(folder, name + e)))
        got = nam.capture(p)[0] if p.endswith('.nam') else CC.slot_data(CC.load(p))
        check(got == data, '%s: %s is what Clone %d held' % (tag, os.path.basename(p), n + 1))

    for n, (name, data) in want_ir.items():
        r = api.export_ir(n)
        check(irs.pack(irs.convert(os.path.join(folder, r['file']))[0]) == data, '%s: IR %d into %s' % (tag, n + 1, r['file']))
    r = api.export_irs()
    check(r['count'] == len(want_ir), '%s: all IRs: %s' % (tag, r))

    if elf:
        m = wvlib.describe(elf)
        r = api.export_module(m.id)
        check(read(os.path.join(folder, r['file'])) == elf, '%s: %s is the module installed' % (tag, r['file']))
        r = api.export_modules()
        check(r['count'] == 1 and read(os.path.join(folder, takeout.file_name(m.name, '') + '.elf')) == elf,
              '%s: all modules: %s' % (tag, r))
    for what, fn in (('an empty Clone slot', lambda: api.export_clone(20)), ('an empty IR slot', lambda: api.export_ir(19)),
                     ('a module that is not there', lambda: api.export_module(1))):
        try:
            fn()
            check(False, '%s: %s refused' % (tag, what))
        except RuntimeError as e:
            check(True, '%s: %s refused (%s)' % (tag, what, e))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('nams', nargs='*')
    ap.add_argument('--emu')
    ap.add_argument('--module')
    a = ap.parse_args()
    files()
    for p in a.nams:
        src = nam.find_lite(nam.load(p))
        d, _ = nam.capture(p)
        doc = json.loads(takeout.clone_file(d, 'x')[1])
        same = struct.pack('<1871f', *doc['weights']) == struct.pack('<1871f', *src['weights'])
        diff = [k for k in src['config'] if k != 'head_scale' and doc['config'].get(k) != src['config'][k]]
        check(same and not diff, '%s: its A2-Lite network, weights and config%s' % (os.path.basename(p), diff or ''))

    elf = read(a.module) if a.module else TP.module_elf(tempfile.mkdtemp(prefix='wvout_'))
    caps = {0: ('First', TP.nam_capture(1)), 11: ('Twelve', TP.nam_capture(2, rate=44100.0)),
            23: ('Cab Clone', CC.slot_data(TC.capture(b'VTSI', 128, 2048))), 30: ('Past IRs', TP.nam_capture(5))}
    if a.nams:
        caps[12] = (nam.default_name(a.nams[0]), nam.capture(a.nams[0])[0])
    ir = {2: ('IR three', TP.ir_bytes(1)), 9: ('IR ten', TP.ir_bytes(2))}

    p = TP.FakePedal()
    p.factory.add(2)
    p.clone.update(caps)
    bad = bytearray(TP.nam_capture(6))
    bad[nam.HEADER] ^= 1
    p.clone[7] = ('Broken', bytes(bad))
    p.ir.update(ir)
    if elf:
        p.lib.add(elf)
    through_api(p, caps, ir, elf, 'fake', ['Broken'])
    check(p.writes == [], 'nothing written to the pedal')

    if a.emu:
        from waveod_studio.emulated import EmuTransport
        from waveod_studio.protocol import Pedal as Real
        q = Real(transport=EmuTransport(a.emu), timeout=60)
        for n, (name, data) in caps.items():
            q.write_clone(n, name, data)
        for n, (name, data) in ir.items():
            q.write_ir(n, name, data)
        if elf:
            lib = wvlib.Library()
            lib.add(elf)
            q.write_library(lib.pack())
        through_api(q, caps, ir, elf, 'emulator')
    print('%d failed' % failed)
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(main())
