"""What the pedal holds, back into files the Studio (and other programs) can open: the Clone slots' captures, the user
IRs and the effect modules (docs/export_media.md). Nothing here writes to the pedal.

    ext, body = takeout.clone_file(slot_bytes, 'Plexi')      # '.nam' or '.tone'
    ext, body = takeout.ir_file(slot_bytes)                  # '.wav'
    names = takeout.save_all(folder, [('Plexi', ext, body), ...])

- a NAM capture: a .nam with its A2-Lite network, the weights bit for bit (nam.document). The .nam it came from may
  have held more (the full A2 network, who made it, the gear): the slot never had that;
- a Clone capture: a .tone, the slot's 0x2000 bytes made a whole capture file again (clonecap.file_data);
- a user IR: a 24-bit mono WAV of its 1024 samples at 44.1 kHz, sample for sample (irs.wav);
- a module: the .elf that was installed, byte for byte.
"""
import json
import os
import re

from waveod_studio import clonecap, irs, nam
from waveod_studio.i18n import tr

RESERVED = re.compile(r'(con|prn|aux|nul|com\d|lpt\d)(\..*)?$', re.I)       # names Windows keeps for devices


def file_name(text, fallback):
    """a slot's or an effect's name as a file name every system takes"""
    s = re.sub(r'[\\/:*?"<>|\x00-\x1f\x7f-\x9f]+', ' ', text).strip().rstrip('. ')
    return '_' + s if RESERVED.match(s) else s or fallback


def clone_file(data, name):
    """(extension, bytes) of the file for a Clone slot's bytes; ValueError when they are not a capture that plays"""
    if nam.is_capture(data):
        return '.nam', json.dumps(nam.document(data, name), ensure_ascii=False).encode('utf-8')
    if clonecap.is_capture(data):
        return '.tone', clonecap.file_data(data)
    raise ValueError(tr('py.takeout_bad_clone', name=name))


def ir_file(data):
    return '.wav', irs.wav(data)


def save_all(folder, files):
    """files [(name, extension, bytes)] into `folder`, none of them over a file already there (a number goes after
    the name); the names written"""
    out = []
    for name, ext, body in files:
        base, n = file_name(name, 'waveod'), 1
        while True:
            fn = '%s%s%s' % (base, ' (%d)' % n if n > 1 else '', ext)
            try:
                with open(os.path.join(folder, fn), 'xb') as f:
                    f.write(body)
                break
            except FileExistsError:
                n += 1
        out.append(fn)
    return out
