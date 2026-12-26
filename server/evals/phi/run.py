"""Measure PHI masking on invented notes: ``uv run --extra phi python -m server.evals.phi.run``."""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import statistics
import time
from collections import Counter

from server.evals.phi.notes import Note, build_notes
from server.services.phi import detector
from server.services.phi.masker import Masker
from server.services.phi.text import Span, pattern_spans

_WORD = re.compile(r"[\w'’-]+")


async def _score(notes: list[Note], find) -> dict:
    caught, total, leaks, damage = Counter(), Counter(), [], []
    kept_words = removed_words = clean_notes = untouched = 0
    for note in notes:
        spans: list[Span] = await find(note.text)
        hidden = {i for s in spans for i in range(s.start, s.end)}
        for item in note.identifiers:
            total[item.kind] += 1
            exposed = "".join(note.text[i] for i in range(item.start, item.end) if i not in hidden)
            # Punctuation, titles and a two-letter state are not enough to identify anyone.
            if len(re.sub(r"[\W_]", "", exposed)) <= 2:
                caught[item.kind] += 1
            else:
                leaks.append({"kind": item.kind, "exposed": exposed.strip(), "note": note.text})
        wrong = []
        for word in _WORD.finditer(note.text):
            if any(word.start() < i.end and word.end() > i.start for i in note.identifiers):
                continue
            kept_words += 1
            if any(i in hidden for i in range(word.start(), word.end())):
                removed_words += 1
                wrong.append(word[0])
        if wrong:
            damage.append({"removed": wrong, "note": note.text})
        if not note.identifiers:
            clean_notes += 1
            untouched += not wrong
    return {
        "caught": sum(caught.values()),
        "identifiers": sum(total.values()),
        "by_kind": {kind: f"{caught[kind]}/{count}" for kind, count in sorted(total.items())},
        "words_wrongly_removed": removed_words,
        "other_words": kept_words,
        "clean_notes_untouched": f"{untouched}/{clean_notes}",
        "leaks": leaks,
        "damage": damage,
    }


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed", type=int, default=7)
    parser.add_argument("--tuning", action="store_true", help="use the notes the rules were adjusted on")
    parser.add_argument("--details", action="store_true", help="show every miss and every wrongly removed word")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    notes = build_notes(args.seed, final=not args.tuning)
    masker = Masker(strict=False)
    timings: list[float] = []

    async def patterns(text: str) -> list[Span]:
        return pattern_spans(text)

    async def model(text: str) -> list[Span]:
        return (await detector.detect([text]))[0]

    async def complete(text: str) -> list[Span]:
        started = time.perf_counter()
        spans = await masker._text_spans("note", text)
        timings.append((time.perf_counter() - started) * 1000)
        return spans

    started = time.perf_counter()
    await detector.detect(["warm up"])
    startup = time.perf_counter() - started
    report = {"patterns only": await _score(notes, patterns), "complete": await _score(notes, complete)}
    report["model only"] = await _score(notes, model)
    if args.json:
        print(json.dumps(report, indent=2))
        return
    print(f"{len(notes)} invented notes, {report['complete']['identifiers']} identifiers\n")
    print(f"{'':16}{'caught':>12}{'wrongly removed words':>26}{'clean notes untouched':>26}")
    for name in ("patterns only", "model only", "complete"):
        r = report[name]
        print(
            f"{name:16}{r['caught']:>7}/{r['identifiers']}{r['words_wrongly_removed']:>18}/{r['other_words']}"
            f"{r['clean_notes_untouched']:>24}"
        )
    print("\ncomplete, by kind:", report["complete"]["by_kind"])
    print(f"time per note: median {statistics.median(timings):.0f} ms, slowest {max(timings):.0f} ms")
    print(f"detector start (or connect): {startup:.1f} s")
    if args.details:
        print("\nmissed:", *(f"  {x['exposed']!r} in {x['note']!r}" for x in report["complete"]["leaks"]), sep="\n")
        print(
            "\nwrongly removed:",
            *(f"  {x['removed']} in {x['note']!r}" for x in report["complete"]["damage"]),
            sep="\n",
        )


if __name__ == "__main__":
    asyncio.run(main())
