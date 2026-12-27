# waveod Studio as an MCP server

The Studio can offer its functions to Claude and other assistants on the same computer over MCP (Model Context
Protocol), so that you can ask one to look at presets, edit the one that plays, level volumes or change settings.
It is optional and off until you turn it on.

## Turning it on

`MCP`, in the status bar, opens the panel. The switch starts the server and the panel shows its address, by default
`http://127.0.0.1:42110/mcp`. The port can be changed; when another program has it the panel says so and the server
stays off (it never moves to another port by itself, the clients are set up with this one). Left on, it comes back
the next time the Studio opens. It works while the Studio is open.

In Claude Code, once:

    claude mcp add --transport http --scope user waveod http://127.0.0.1:42110/mcp

Any client that speaks MCP over Streamable HTTP can use the same address.

`What it may do` sets the access, at once, also for clients already connected:

| | |
|---|---|
| Read | presets, effects, controls, settings, levels; a backup file on the computer |
| Edit | also the preset that plays, as if turning its knobs: heard at once, not stored |
| Edit and save (default) | also stores presets, controls, settings, favorites and drum patterns |

## Undoing what was saved

Before every write the server reads what it is about to replace and keeps it in a file on the computer. When that
file cannot be written, nothing is written to the pedal. After the write it reads the pedal again and keeps only what
really changed. The panel lists the writes, each with `Undo`; the assistant has the same as `list_changes` and
`rollback`.

- An undo is itself a write with an entry of its own, so it can be undone.
- When the same thing changed again since (on the pedal, in the Studio or by the assistant), the undo asks first: it
  would drop the newer state.
- A write interrupted half way stays in the list as `interrupted`, with everything it could have touched.
- The files are in `mcp-history` in the Studio's folder (`%APPDATA%\waveodStudio` on Windows), the emulator's apart.
  Nothing removes them by itself.

Live edits are not in the list: they are not stored. Loading the preset again drops them, as on the pedal.

## The Studio follows

The assistant talks to the Studio and only the Studio talks to the pedal, so its window follows what the assistant
does: a live edit shows on the chain as a knob turned on the pedal does, and within about two seconds of a write or an
undo the preset list, the presets' details, the favorites, the settings and an open controls editor show the new state.
An editor holding changes of yours that are not saved is left as it is.

## Other safeguards

- Unsaved edits are not lost by surprise: whatever would load the preset that plays again (writing over it, moving,
  deleting, loading another) is refused until the assistant passes `discard_unsaved`, which it is told to do only
  after asking.
- A place that holds a preset is not written over without `overwrite`.
- A live edit, or a save, is refused when the pedal has moved to another preset since the assistant last read it: you
  can change presets with your foot while it works.
- A jump of more than 10 points up in the volume of a preset, of a jack or of the global EQ needs `confirm_louder`.
- Values out of a parameter's range are refused instead of being cut, and all of a call's values are checked before
  the first one is sent.

These flags are the assistant's word that you agreed. For a stricter limit use the access setting, which the
assistant cannot change.

## What it does not do

Firmware updates, writing captures and IRs, installing or removing effect modules, copying the EQ into another
profile and the CPU overclock are left to the Studio's own screens. The first ones cannot be undone in full through
the pedal's protocol (it has no way to empty a Clone or IR slot), the last one is about the hardware.

## Security

There is no password: any program running on the computer can use the server while it is on. What is kept out is
everything else (`studio/waveod_studio/mcp_server.py`):

- it listens on `127.0.0.1` only, so other computers cannot connect;
- a request must carry the server's own address in `Host`, and one with an `Origin` other than its own is refused, so
  web pages open in the browser cannot reach it, DNS rebinding included;
- only `application/json` bodies are read, up to 4 MB, and no CORS header is ever sent.

## How it is made

| File | |
|---|---|
| `mcp_server.py` | the transport and the protocol, on the standard library: 2026-07-28 (stateless) and 2025-03-26 to 2025-11-25 (`initialize`); one JSON answer per request, no sessions, no streams |
| `mcp_tools.py` | the tools: their schemas, the access each needs, the safeguards |
| `mcp_history.py` | the state kept before every write, and the rollback |

A tool runs under the same lock as the page's own calls, one at a time. `webapp.Api.status()` carries a counter of
the server's writes and the presets they touched; when it moves the page reads those again.

`python studio/tests/test_mcp.py` checks the transport, the safeguards and the rollbacks against a fake pedal;
`python studio/tests/test_mcp.py FW.bin` also runs the tools against the firmware in the emulator and rolls each write
back.
