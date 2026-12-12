# Tuner: the bass mode

Settings › Tuner › Instrument = Bass (`settings.tuner_bass`, editor setting 44) makes the tuner read one note down to
25 Hz. The guitar's tuner stops at 52 Hz, so a bass's low E (41.2 Hz) and a five-string's low B (30.9 Hz) showed
nothing. The bass mode has no six-string view: polytune is neither fed nor read, as with Six-string view = Off.

## Why the guitar's tuner stops at 52 Hz

The tuner runs YIN (`src/dsp/pitch.c`) in the main loop on the guitar input decimated to 22.05 kHz, over the newest
1024 samples (46 ms), every 256 new samples (11.6 ms). The longest period it looks for is 424 samples, which is
52 Hz. A 41.2 Hz note has a period of 535 samples: outside the search, YIN only finds a shallow dip at the second
partial (82 Hz) with a clarity near 0.3, under the 0.8 the tuner asks for, so nothing is shown. The input filter and
the 2:1 decimation pass the low end unchanged; the limit is only the analysis.

YIN needs the window to hold the integration window plus the longest period, and the integration window should be
about one period or more. For 25 Hz (882 samples at 22.05 kHz) that is about 1765 samples, twice the buffer and four
times the work per estimate at the same rate.

## What the bass mode does

- The input is halved again to 11.025 kHz in `model/tuner.c` (the polytune pyramid's half-band, `dsp/halfband.h`)
  into a buffer of 1024 samples (93 ms). The engine and the audio interrupt do not change.
- Every estimate (still every 11.6 ms) runs two analyses on the newest samples (`pitch_detect_cfg`):
  - long: 890 samples (81 ms), integration window 448, periods 14..441 samples, 788 Hz down to 25 Hz;
  - short: 512 samples (46 ms, as the guitar's), integration window 256, periods 14..255, 788 Hz down to 43 Hz.
- The reading is the long analysis when both are clear and agree, or when the short one found the octave above (a
  weak fundamental); the short one when only it is clear (the first 81 ms of a note) or when they disagree otherwise
  (a new note while the long window still holds the old one); else the long one, clear or not.

The guitar's mode is unchanged: `pitch_detect` is the same analysis, its loop bounds still constants (the body is
inlined into both entry points).

## Cost

Per estimate the guitar's analysis is about 425 × 512 = 218k multiply-adds. The bass mode's long analysis is
442 × 448 = 198k and the short one 256 × 256 = 66k: 264k, about 20 % more, in the main loop, not in the audio
interrupt. Memory: 4 KB more of SDRAM for the 11.025 kHz buffer (the guitar's buffer stays).

## Response

The unit test (`tests/test_tuner.c`, test_bass) plays plucked bass strings from A0 (27.5 Hz) to G4 through the tuner
and measures when the note first shows after the onset: notes under 43 Hz about 75 ms, every note above 51 ms, the
same as the guitar's mode on those notes. A note that low needs about two periods of signal to be measured (80 ms at
25 Hz), so the wait below 43 Hz cannot be shorter; the needle still moves every 11.6 ms once the note shows.
Accuracy over the test's notes, detuned ±20 cents and with a fundamental at a quarter of its partials: under 0.5 cent,
always the right octave.
