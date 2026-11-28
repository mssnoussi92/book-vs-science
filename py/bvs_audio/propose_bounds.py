#!/usr/bin/env python3
"""Propose the hand bounds of a take whose silences could not be trusted (split.py refused it): Whisper hears the whole
take with word times, its words are aligned with the turns' words, and each cut is put in the longest silence between
the last word of a turn and the first word of the next. Prints the « --bounds » argument of split.py; nothing is ok
until check_split.py has heard every piece as its own line (a proposal, never a verdict).

  uv run --with faster-whisper==1.1.1 --with numpy python3 py/bvs_audio/propose_bounds.py build/takes/<ep>/<lang>/<req>.wav \
      --texts content/episodes/<ep>/lang/<lang>.json [--model small]

Gemini leaves up to 1.7 s of silence inside a line (« والعلم؟ … مش بالظبط »): four takes out of six were refused on the
shorts 2 and 3, and their bounds were placed by hand from the same two things this tool reads (LIMITES.md).
"""
from __future__ import annotations

import argparse
import difflib
import json
import sys
import wave
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).parent))
from check_split import fold  # noqa: E402

HOP = 0.01
PAD_IN, PAD_OUT = 0.05, 0.08


def silences(x: np.ndarray, rate: int) -> list[tuple[float, float]]:
    """Stretches of at least 0.2 s far under the take's loud parts (35 dB under its 95th percentile)."""
    hop = int(rate * HOP)
    n = len(x) // hop
    db = 20 * np.log10(np.sqrt((x[: n * hop].reshape(n, hop) ** 2).mean(1)) + 1e-9)
    quiet = db < np.percentile(db, 95) - 35
    out, i = [], 0
    while i < n:
        if quiet[i]:
            j = i
            while j < n and quiet[j]:
                j += 1
            if (j - i) * HOP >= 0.2:
                out.append((i * HOP, j * HOP))
            i = j
        else:
            i += 1
    return out


def align(expected: list[str], heard: list[str]) -> list[int | None]:
    """For each expected word, the index of the heard word it matches (Needleman-Wunsch on folded spellings), or None."""
    n, m = len(expected), len(heard)
    sim = [[difflib.SequenceMatcher(None, e, h).ratio() for h in heard] for e in expected]
    gap = -0.4
    score = np.zeros((n + 1, m + 1))
    score[:, 0] = np.arange(n + 1) * gap
    score[0, :] = np.arange(m + 1) * gap
    for i in range(1, n + 1):
        for j in range(1, m + 1):
            score[i, j] = max(score[i - 1, j - 1] + (sim[i - 1][j - 1] * 2 - 1), score[i - 1, j] + gap, score[i, j - 1] + gap)
    match: list[int | None] = [None] * n
    i, j = n, m
    while i > 0 and j > 0:
        if score[i, j] == score[i - 1, j - 1] + (sim[i - 1][j - 1] * 2 - 1):
            if sim[i - 1][j - 1] >= 0.5:
                match[i - 1] = j - 1
            i, j = i - 1, j - 1
        elif score[i, j] == score[i - 1, j] + gap:
            i -= 1
        else:
            j -= 1
    return match


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("wav", type=Path)
    p.add_argument("--texts", type=Path, required=True)
    p.add_argument("--json", type=Path, help="the take's description (default: next to the wav)")
    p.add_argument("--model", default="small")
    p.add_argument("--lang", default="ar")
    a = p.parse_args()
    from faster_whisper import WhisperModel

    take = json.loads((a.json or a.wav.with_suffix(".json")).read_text(encoding="utf-8"))
    texts = json.loads(a.texts.read_text(encoding="utf-8"))["texts"]
    turns = [texts[t["keys"][0]] for t in take["turns"]]
    with wave.open(str(a.wav), "rb") as w:
        rate = w.getframerate()
        x = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32) / 32768
    length = len(x) / rate
    x16 = np.interp(np.arange(0, len(x) * 16000 / rate) * rate / 16000, np.arange(len(x)), x).astype(np.float32)
    model = WhisperModel(a.model, device="cpu", compute_type="int8")
    segs, _ = model.transcribe(x16, language=a.lang, word_timestamps=True, beam_size=5, vad_filter=False, condition_on_previous_text=False)
    heard = [(fold(wd.word), wd.start, wd.end) for s in segs for wd in (s.words or []) if fold(wd.word)]

    expected, owner = [], []
    for t, text in enumerate(turns):
        for word in fold(text).split():
            expected.append(word)
            owner.append(t)
    match = align(expected, [h[0] for h in heard])

    # each turn's first and last heard word
    first: list[float | None] = [None] * len(turns)
    last: list[float | None] = [None] * len(turns)
    for e, j in enumerate(match):
        if j is None:
            continue
        t = owner[e]
        first[t] = heard[j][1] if first[t] is None else min(first[t], heard[j][1])
        last[t] = heard[j][2] if last[t] is None else max(last[t], heard[j][2])
    missing = [i for i, (f0, f1) in enumerate(zip(first, last)) if f0 is None or f1 is None]
    if missing:
        sys.exit(f"no word heard for turn(s) {missing}: place them by hand")

    quiet = silences(x, rate)
    # the cut between two turns: the longest silence between the end of one and the start of the next (Whisper's times
    # are loose by a few tenths: the window is widened by 0.6 s on each side)
    cuts = []
    for t in range(len(turns) - 1):
        lo, hi = last[t] - 0.6, first[t + 1] + 0.6
        inside = [(s, e) for s, e in quiet if e > lo and s < hi]
        if not inside:
            sys.exit(f"no silence between turn {t} and {t + 1} ({last[t]:.2f} → {first[t + 1]:.2f}): place it by hand")
        cuts.append(max(inside, key=lambda q: q[1] - q[0]))
    bounds = []
    for t in range(len(turns)):
        start = 0.0 if t == 0 else cuts[t - 1][1] - PAD_IN
        end = length if t == len(turns) - 1 else cuts[t][0] + PAD_OUT
        if t == 0:   # the leading silence of the take
            lead = [q for q in quiet if q[0] <= 0.05]
            start = max(0.0, (lead[0][1] - PAD_IN) if lead else 0.0)
        if t == len(turns) - 1:
            tail = [q for q in quiet if q[1] >= length - 0.05]
            end = min(length, (tail[0][0] + PAD_OUT) if tail else length)
        bounds.append((max(0.0, start), min(length, end)))
    for t, (s, e) in enumerate(bounds):
        print(f"  {','.join(take['turns'][t]['keys']):28} {s:6.2f} → {e:6.2f}", file=sys.stderr)
    print(",".join(f"{s:.2f}-{e:.2f}" for s, e in bounds))


if __name__ == "__main__":
    main()
