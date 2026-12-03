"""Prove SPEC N4: the same model exports byte-identically, every time.

Run standalone::

    uv run python scripts/determinism_check.py
    uv run python scripts/determinism_check.py --json hashes-linux.json

Every export happens in a **separate process**, which is the point: the
old test called ``export_model`` twice inside one interpreter and so only
showed that tessellation is stable in-process. It could not have caught
the STEP header timestamp or the random 3MF UUIDs, because both differ
per *write*, not per *process* -- but a test that never crosses a process
boundary is also blind to anything seeded once at import.

``--json`` writes the hash of each format so CI can compare the files
produced on different operating systems, which is the other half of N4
and cannot be checked from a single runner. It records the default
detail preset, so the cross-OS comparison keeps its shape.

N4 holds "at a fixed tessellation tolerance", and every mesh-detail
preset is one (issue #53), so by default every preset is checked in
turn; ``--detail <preset>`` checks just one.

Children exit via ``os._exit`` after writing a sentinel file. OCP/VTK
crash in native static destructors at interpreter shutdown on this
stack (issue #10), so a child's exit code says nothing about whether its
work succeeded; the sentinel does.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

_REPO_SRC = str(Path(__file__).resolve().parent.parent / "src")
if _REPO_SRC not in sys.path:
    sys.path.insert(0, _REPO_SRC)

FORMATS = ("step", "stl", "3mf", "glb")

# A shape with a curved surface and a through hole: a plain box would
# tessellate to twelve triangles and hide any ordering instability.
MODEL_CODE = """\
import cadquery as cq

result = (
    cq.Workplane("XY")
    .box(50, 30, 10)
    .edges("|Z")
    .fillet(4)
    .faces(">Z")
    .workplane()
    .hole(6)
)
"""


def _sentinel(out_dir: Path) -> Path:
    return out_dir / "_done"


def _build_brep(brep: Path) -> None:
    """Child mode: evaluate MODEL_CODE and persist the B-rep."""
    namespace: dict[str, object] = {}
    exec(MODEL_CODE, namespace)
    result = namespace["result"]
    result.val().exportBrep(str(brep))  # type: ignore[attr-defined]
    _sentinel(brep.parent).write_text("ok")
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(0)


def _export_all(brep: Path, out_dir: Path, preset: str | None = None) -> None:
    """Child mode: write every format from *brep* into *out_dir*."""
    # This process *is* the isolation boundary, so exporting through a
    # nested geometry worker would only orphan a second interpreter per
    # run. The `os._exit` below is what covers the OCP teardown crash
    # that isolation would otherwise have absorbed.
    os.environ["CAD_MCP_GEOMETRY_ISOLATION"] = "0"

    from cad_mcp import detail, export

    tess = detail.resolve(preset)
    out_dir.mkdir(parents=True, exist_ok=True)
    for fmt in FORMATS:
        target = out_dir / f"model{export.FORMAT_EXTENSIONS[fmt]}"
        if fmt == "step":
            export.export_step(brep, target)
        else:
            export.EXPORTERS[fmt](brep, target, tess.linear, tess.angular)
    _sentinel(out_dir).write_text("ok")
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(0)


def _run_child(args: list[str], label: str) -> None:
    proc = subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), *args],
        capture_output=True,
        text=True,
    )
    # Exit code is deliberately not checked; see the module docstring.
    if proc.returncode not in (0, None):
        print(f"  note: {label} exited {proc.returncode} (teardown)")


def _hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def check(
    runs: int = 2, workdir: Path | None = None, detail: str | None = None
) -> dict[str, str]:
    """Export *runs* times in separate processes; return the hashes.

    *detail* is the mesh-detail preset to export at (default: the
    server-wide default).

    Raises ``AssertionError`` naming every format that differed.
    """
    root = workdir or Path(tempfile.mkdtemp(prefix="cad-det-"))
    root.mkdir(parents=True, exist_ok=True)

    brep_dir = root / "brep"
    brep_dir.mkdir(parents=True, exist_ok=True)
    brep = brep_dir / "model.brep"
    # Reuse a B-rep a caller already built in this workdir: the shape is
    # fixed, so rebuilding it is a wasted CadQuery start-up.
    if not brep.exists():
        _run_child(["--build-brep", str(brep)], "brep build")
    if not _sentinel(brep_dir).exists() or not brep.exists():
        msg = "the B-rep build child did not complete"
        raise RuntimeError(msg)

    per_run: list[dict[str, str]] = []
    preset_args = ["--detail", detail] if detail else []
    tag = detail or "default"
    for index in range(runs):
        out_dir = root / f"run-{tag}-{index}"
        _run_child(
            ["--export-all", str(brep), str(out_dir), *preset_args],
            f"run {index}",
        )
        if not _sentinel(out_dir).exists():
            msg = f"export child {index} did not complete"
            raise RuntimeError(msg)
        per_run.append(
            {
                fmt: _hash(out_dir / f"model{_ext(fmt)}")
                for fmt in FORMATS
            }
        )

    first = per_run[0]
    unstable = [
        fmt
        for fmt in FORMATS
        if any(run[fmt] != first[fmt] for run in per_run[1:])
    ]
    if unstable:
        diff = "\n".join(
            f"  {fmt}: " + " ".join(run[fmt][:16] for run in per_run)
            for fmt in unstable
        )
        msg = (
            f"SPEC N4 violated at detail={tag} -- these formats are not "
            f"byte-stable across processes:\n{diff}"
        )
        raise AssertionError(msg)
    return first


def _ext(fmt: str) -> str:
    from cad_mcp.export import FORMAT_EXTENSIONS

    return FORMAT_EXTENSIONS[fmt]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=int, default=2)
    parser.add_argument(
        "--detail",
        default="all",
        help="mesh-detail preset to check, or 'all' (default)",
    )
    parser.add_argument(
        "--json",
        type=Path,
        help="write {format: sha256} here, for cross-OS comparison in CI",
    )
    # Internal child modes.
    parser.add_argument("--build-brep", type=Path, help=argparse.SUPPRESS)
    parser.add_argument(
        "--export-all", type=Path, nargs=2, help=argparse.SUPPRESS
    )
    args = parser.parse_args()

    if args.build_brep is not None:
        _build_brep(args.build_brep)
        return 0
    if args.export_all is not None:
        preset = None if args.detail == "all" else args.detail
        _export_all(args.export_all[0], args.export_all[1], preset)
        return 0

    from cad_mcp.detail import PRESETS, default_preset

    presets = list(PRESETS) if args.detail == "all" else [args.detail]
    root = Path(tempfile.mkdtemp(prefix="cad-det-"))
    by_preset: dict[str, dict[str, str]] = {}
    try:
        for preset in presets:
            by_preset[preset] = check(runs=args.runs, workdir=root, detail=preset)
    except AssertionError as exc:
        print(exc)
        return 1

    print(f"SPEC N4: byte-identical across {args.runs} separate processes")
    for preset, preset_hashes in by_preset.items():
        print(f"  detail={preset}")
        for fmt in FORMATS:
            print(f"    {fmt:5} {preset_hashes[fmt]}")
    hashes = by_preset.get(default_preset()) or next(iter(by_preset.values()))
    if args.json:
        args.json.write_text(json.dumps(hashes, indent=2, sort_keys=True))
        print(f"wrote {args.json}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
