#!/usr/bin/env python3
"""Regenerate the 4-view course goldens in ``tests/goldens/course/``.

Issue #57 asks for a committed golden set of renders for the visual
quality pass, so a change to filleting, tessellation or the critique
render shows up as a picture rather than a byte diff. This runs
``generate-course`` with the stubbed model from
``tests/test_generate_course.py`` and copies each model's critique
render (``critique/<slug>/pre.png``, plus ``post.png`` for a revised
model) next to the goldens.

As with ``refresh_goldens.py`` this is a deliberate step: look at the
new PNGs before committing them, and say in the commit message what
visibly changed and why. Without ``--write`` it only prints the
perceptual-hash distance of each render from its golden.

Usage::

    uv run python scripts/refresh_course_goldens.py            # inspect only
    uv run python scripts/refresh_course_goldens.py --write    # update goldens
"""
from __future__ import annotations

import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

GOLDENS = ROOT / "tests" / "goldens" / "course"


def main() -> int:
    import imagehash
    from PIL import Image
    from tests.test_generate_course import StubClient, _run

    write = "--write" in sys.argv[1:]
    out = Path(tempfile.mkdtemp(prefix="llm-cad-course-goldens-")) / "out"
    if _run(out, StubClient()) != 0:
        print("generate-course failed; see report.json in", out)
        return 1
    GOLDENS.mkdir(parents=True, exist_ok=True)
    for render in sorted((out / "critique").glob("*/*.png")):
        name = f"{render.parent.name}.{render.stem}.png"
        golden = GOLDENS / name
        new = imagehash.phash(Image.open(render), hash_size=16)
        if golden.exists():
            old = imagehash.phash(Image.open(golden), hash_size=16)
            print(f"{name}: distance {new - old}")
        else:
            print(f"{name}: new")
        if write:
            shutil.copyfile(render, golden)
    print("renders in", out / "critique")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
