#!/usr/bin/env python3
"""Writes done.wav: the two-note "tu-dun" chime played when Claude finishes a turn.

A short high note and a longer, lower one a fifth down, each a soft bell
(fundamental plus a little of the 2nd and 3rd partials) with a quick attack and
an exponential decay. Stdlib only.

    python3 make-sound.py <out.wav>
"""

import math
import struct
import sys
import wave

RATE = 44100


def bell(freq, dur, start, peak):
    """(start_sample, samples) for one struck note."""
    n = int(dur * RATE)
    out = []
    for i in range(n):
        t = i / RATE
        attack = min(1.0, t / 0.006)
        decay = math.exp(-t * 5.5 / dur)
        v = (math.sin(2 * math.pi * freq * t)
             + 0.28 * math.sin(2 * math.pi * freq * 2 * t) * math.exp(-t * 9)
             + 0.10 * math.sin(2 * math.pi * freq * 3 * t) * math.exp(-t * 14))
        out.append(peak * attack * decay * v / 1.38)
    return int(start * RATE), out


def main(path):
    notes = [bell(783.99, 0.34, 0.00, 0.55),    # G5 - "tu"
             bell(523.25, 0.95, 0.16, 0.70)]    # C5 - "dun"
    total = max(s + len(x) for s, x in notes)
    mix = [0.0] * total
    for start, samples in notes:
        for i, v in enumerate(samples):
            mix[start + i] += v
    # fade the last 30 ms so the tail never clicks
    fade = int(0.03 * RATE)
    for i in range(fade):
        mix[total - fade + i] *= 1 - i / fade
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(b"".join(struct.pack("<h", int(max(-1, min(1, v)) * 32000)) for v in mix))


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "done.wav")
