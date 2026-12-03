"""A stand-in for KhronosGroup's ``ktx`` CLI, for machines without it.

It answers ``--version`` and, for ``create``, writes the KTX2 identifier
followed by the source file, logging each command line. That is enough
to test the pipeline's wiring; the real encoder is tested where CI
installs it.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

_SCRIPT = """\
import sys
if "--version" in sys.argv:
    print("ktx version: fake-1.0")
    sys.exit(0)
with open({log!r}, "a") as log:
    log.write(" ".join(sys.argv[1:]) + "\\n")
src, dst = sys.argv[-2], sys.argv[-1]
with open(src, "rb") as f, open(dst, "wb") as g:
    g.write(b"\\xabKTX 20\\xbb\\r\\n\\x1a\\n" + f.read())
"""


def make_fake_ktx(directory: Path) -> tuple[Path, Path]:
    """Write the stand-in into *directory*; return (executable, log)."""
    directory.mkdir(parents=True, exist_ok=True)
    log = directory / "ktx.log"
    script = directory / "ktx_fake_impl.py"
    script.write_text(_SCRIPT.format(log=str(log)), encoding="utf-8")
    if os.name == "nt":
        # Windows runs no shebangs: a .cmd wrapper calls this interpreter.
        exe = directory / "ktx.cmd"
        exe.write_text(f'@"{sys.executable}" "{script}" %*\r\n', encoding="utf-8")
    else:
        exe = directory / "ktx"
        exe.write_text(
            f"#!{sys.executable}\n" + script.read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        exe.chmod(0o755)
    return exe, log
