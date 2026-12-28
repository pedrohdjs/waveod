# Captures, IRs and effects from the pedal into files

waveod Studio's NAM, IRs and Effects screens download what the pedal holds: `Download…` on the slot or the effect
shown, `Download all…` for every one of that screen into a folder (a file already there is never replaced: the new one
gets a number). It only reads the pedal, through the flash reads of protocol 1 (`0x1F000000`), so it needs no firmware
newer than the Studio already does.

| On the pedal | File | Compared with the file that was written to the pedal |
|---|---|---|
| NAM capture | `.nam` | the same A2-Lite network, weights bit for bit; the rest of the file is gone |
| Clone capture | `.tone` | the capture as the slot holds it |
| User IR | `.wav`, 24 bits, mono, 44.1 kHz | the 1024 samples the slot holds |
| Effect module | `.elf` | the same file, byte for byte |

**NAM.** A slot keeps only the A2-Lite network (1871 weights), its sample rate and its loudness (docs/nam.md). The
`.nam` written has the config NAM's trainer gives that network, so NAM players that take A2 models should open it.
What a slot never had cannot come back: the full A2 network of the same file, the author, the gear and the other
metadata. A capture written to run at 44.1 kHz leaves with the rate it was trained at, and the Studio asks about the
rate again when it is written.

**Clone.** A slot keeps 0x2000 of a capture file's 0x2288 bytes. The file gets its full size back, padded with zeros,
IR 2's length cut to the taps the slot has and the CRC made again. A capture with the levels of another unit ("HTSI")
that was stored as it came leaves marked "VTSI", so that writing it again does not change its levels
(docs/clone_import.md). A `.nam` converted for the Clone is a Clone capture from then on: the `.nam` is not in it.

**IR.** The pedal keeps the first 23.2 ms, mono, at 44.1 kHz. A longer, stereo or 48 kHz file does not come back as it
was.

**Left out.** Empty slots, the factory captures the first ten Clone slots play while nothing is stored there, captures
whose bytes are damaged (`Download all…` names them), and the effects that are part of the firmware.

## Code

`studio/waveod_studio/takeout.py` makes the files, with `nam.document` (the inverse of `nam.pack`),
`clonecap.file_data` and `irs.wav`; `webapp.py` has the page's calls (`export_clone`, `export_clones`, ...).

## Checked

`studio/tests/test_takeout.py [--emu FW.bin] [--module M.elf] [MODEL.nam ...]`: every kind goes out to a file, and that
file prepared for a slot again gives the same bytes, against a pretend pedal and against the firmware in the emulator.
