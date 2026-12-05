#!/usr/bin/env python3
"""Fail when a scenery run's measured rubric regresses (issue #57 FR8).

The nightly scenery run keeps the previous run's ``report.json``; this
compares it with the new one and exits 1, listing each regression, when a
measured check that passed now fails or a model is no longer written.
Graded (model-scored) results are printed as a trend, never gated on.

Usage::

    uv run python scripts/compare_rubrics.py OLD/report.json NEW/report.json
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))


def main(argv: list[str]) -> int:
    from cad_mcp import scenery_rubric

    if len(argv) != 2:
        print(__doc__, file=sys.stderr)
        return 2
    old, new = (json.loads(Path(p).read_text(encoding="utf-8")) for p in argv)
    for model in new.get("models", []):
        graded = (model.get("rubric") or {}).get("graded") or {}
        if graded:
            print(
                f"{model['modelId']}: graded {graded.get('preMean')} -> "
                f"{graded.get('postMean')}"
            )
    found = scenery_rubric.regressions(old, new)
    for line in found:
        print(f"REGRESSION {line}", file=sys.stderr)
    return 1 if found else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
