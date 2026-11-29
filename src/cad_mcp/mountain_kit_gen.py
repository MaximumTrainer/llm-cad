"""Headless distant-mountain kit generation (issue #46).

``llm-cad generate-mountain-kit`` writes the nine silhouette GLBs the
virtualrow sky-ridge replacement needs (virtualrow #891 §2 / #959): each
mountain is one 1-2 km-wide low-poly card seen from several kilometres
away, so the model emits one blocky CadQuery part per id and we tessellate
and export it the same way :mod:`cad_mcp.course_gen` handles scenery.

The nine prompt recipes live in :mod:`cad_mcp.mountains`. Seeds are
derived per id (``seed_for_id``) so ``m01`` always gets the same
silhouette whatever the parent seed does to the others (#46 FR4).

LOD1 (a flat 150 m silhouette plane) is NOT emitted here -- it would
double the model-call count for one-shot ridge cards whose LOD0 is
already tiny. Virtualrow's runner can derive it from the LOD0 if needed.
"""
from __future__ import annotations

import hashlib
import shutil
import struct
import tempfile
from collections.abc import Collection
from dataclasses import dataclass, field
from pathlib import Path

from cad_mcp import course_gen, scenery_palette
from cad_mcp.course_gen import (
    GZIP_CAP_BYTES,
    _build_part,
    _glb_for,
    _json_from_reply,
    _Part,
)
from cad_mcp.llm_client import Message, ModelClient, ModelError
from cad_mcp.mountains import MOUNTAIN_IDS, RECIPES
from cad_mcp.paths import safe_output_path

# LOD0 raw-byte cap for distant-mountain GLBs (virtualrow #959). The
# gzipped-cap is already enforced by course_gen._glb_for; this cap
# catches very large raw payloads for watchers that stream uncompressed.
RAW_CAP_BYTES = 450 * 1024


SYSTEM_PROMPT = """\
You design one distant-mountain silhouette for a virtual rowing simulator
using CadQuery. The model is seen from several kilometres away, so it is
a low-poly "ridge card": a 1-2 km wide, ~300-800 m tall blocky profile
shaped to read as the named biome from a distance.

The code runs in a sandbox with ``cadquery`` (also ``cq``), ``math`` and
``numpy`` pre-imported, and MUST assign the shape to a variable named
``result``. No imports, no file or network access.

Conventions:
- Units are millimetres (a 1500 m wide ridge is 1500000 mm).
- Centred on X, with Z = 0 at the ridge base and +Z up.
- +Y faces the rower; the ridge may be very thin in Y (tens of metres).
- Keep geometry blocky: a handful of extruded or lofted profiles, no
  fillets, no text, no dense lofts. The gzipped GLB must be small.
- Width 1 000 000-2 000 000 mm, height 300 000-800 000 mm, depth at
  most 100 000 mm.
- One #RRGGBB colour per part. Split into parts (rock, snow, forest,
  haze) only where the silhouette is clearly multi-material. Prefer this
  palette so mountains match the existing scenery: {palette}.

Reply with one JSON object and nothing else, in this shape:
{"parts": [{
  "name": "ridge",
  "colour": "#5C6470",
  "code": "CadQuery source assigning result"
}]}
""".replace("{palette}", scenery_palette.palette_prompt())


@dataclass
class MountainOutcome:
    id: str
    filename: str | None = None
    glb_bytes: int | None = None
    glb_gzip_bytes: int | None = None
    repaired: bool = False
    error: str | None = None
    parts: list[dict[str, str]] = field(default_factory=list)


@dataclass
class MountainKitResult:
    model: str
    seed: int
    outcomes: list[MountainOutcome] = field(default_factory=list)

    @property
    def written(self) -> list[MountainOutcome]:
        return [o for o in self.outcomes if o.filename is not None]


# A minimal valid GLB: 12-byte header + empty JSON chunk. 20 bytes
# total, parseable by any conforming loader. The stub writer uses this
# so offline tests can round-trip the file without a CAD kernel.
_STUB_GLB = (
    b"glTF"
    + struct.pack("<I", 2)  # version
    + struct.pack("<I", 20 + 8)  # total length (header + 1 empty chunk header + 0 data)
    + struct.pack("<I", 0)  # chunk length
    + b"JSON"  # chunk type (JSON)
)


def seed_for_id(parent_seed: int, mountain_id: str) -> int:
    """Stable per-id seed derivation (#46 FR4).

    SHA-256 of ``f"{parent_seed}:{mountain_id}"`` truncated to 63 bits so
    the value is a valid non-negative int for every provider that forwards
    it (OpenRouter accepts int64, the Anthropic client ignores seed).
    """
    digest = hashlib.sha256(f"{parent_seed}:{mountain_id}".encode()).digest()
    # 8 bytes -> 63 bits (clear the top bit so the result is non-negative
    # even when interpreted as a signed int64 downstream).
    return int.from_bytes(digest[:8], "big") & ((1 << 63) - 1)


def mountain_prompt(mountain_id: str) -> str:
    """The per-id user prompt: id + biome recipe."""
    recipe = RECIPES[mountain_id]
    return (
        f"Mountain id: {mountain_id}\n"
        f"Biome: {recipe}\n\n"
        f"Design one silhouette for {mountain_id}. Reply with the JSON "
        "object described above and nothing else."
    )


def _parse_reply(reply: str, mountain_id: str) -> list[course_gen.PartPlan]:
    """Parse the per-id reply into one or more coloured parts.

    Reuses :func:`course_gen._parse_parts` so colour resolution,
    fallbacks and the single-``code`` shorthand all behave the same way.
    """
    data = _json_from_reply(reply)
    if not isinstance(data, dict):
        raise ModelError("mountain reply was not a JSON object")
    # Treat the whole reply as one model entry under course_gen's schema.
    parts = course_gen._parse_parts(data, mountain_id, role="backdrop")
    if not parts:
        raise ModelError(f"mountain {mountain_id} reply had no usable parts")
    return parts


def _build_mountain(
    client: ModelClient,
    model: str,
    seed: int,
    mountain_id: str,
    work: Path,
    outcome: MountainOutcome,
) -> list[_Part] | None:
    """Ask the model for one id, run each part, return built parts or
    None on failure (outcome.error is set)."""
    history: list[Message] = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": mountain_prompt(mountain_id)},
    ]
    try:
        reply = client.complete(history, model=model, seed=seed)
        parts = _parse_reply(reply, mountain_id)
    except ModelError as exc:
        outcome.error = f"PlanFailed: {exc}"
        return None
    history.append({"role": "assistant", "content": reply})

    outcome.parts = [
        {"name": p.name, "colour": p.colour, "colourSource": p.colour_source}
        for p in parts
    ]
    # course_gen._build_part needs a ModelPlan to format the repair
    # prompt. Build a minimal one; only slug/role/parts are read.
    plan = course_gen.ModelPlan(
        slug=mountain_id,
        role="backdrop",
        description=RECIPES[mountain_id],
        parts=parts,
        placement={},
    )
    built: list[_Part] = []
    for i, part in enumerate(parts):
        brep = work / f"{mountain_id}--{i}.brep"
        run = _build_part(client, history, plan, part, work, brep, model, seed)
        if isinstance(run, str):
            outcome.error = run
            return None
        outcome.repaired |= run[1]
        built.append((part.name, brep, part.colour))
    return built


def _write_stub(path: Path) -> int:
    """Write the 20-byte minimal valid GLB used by ``--stub``."""
    path.write_bytes(_STUB_GLB)
    return len(_STUB_GLB)


def generate_kit(
    out_dir: Path,
    *,
    client: ModelClient,
    model: str,
    seed: int,
    only: Collection[str] | None = None,
) -> MountainKitResult:
    """Run the kit pipeline and write ``<id>.glb`` into *out_dir*."""
    ids = _select_ids(only)
    result = MountainKitResult(model=model, seed=seed)

    staged: dict[str, Path] = {}
    with tempfile.TemporaryDirectory(prefix="llm-cad-mountains-") as tmp:
        work = Path(tmp)
        for mid in ids:
            outcome = MountainOutcome(id=mid)
            result.outcomes.append(outcome)
            built = _build_mountain(
                client, model, seed_for_id(seed, mid), mid, work, outcome
            )
            if built is None:
                continue
            bboxes: list[dict[str, float] | None] = []
            for name, brep, _ in built:
                # We lost bboxes above; rebuild from BREP via sandbox's
                # bbox helper is overkill for distant cards. Pass None
                # so _glb_for uses the fallback 1000 mm diagonal; a
                # distant ridge card at 1 km diagonal still gets a
                # reasonable linear-deflection floor.
                del name, brep
                bboxes.append(None)
            filename = f"{mid}.glb"
            glb = work / filename
            try:
                raw, gz = _glb_for(built, bboxes, glb)
            except ValueError as exc:
                outcome.error = f"SizeCapExceeded: {exc}"
                continue
            except Exception as exc:  # kernel failure in tessellation
                outcome.error = f"ExportFailed: {type(exc).__name__}: {exc}"
                continue
            if raw > RAW_CAP_BYTES:
                outcome.error = (
                    f"RawCapExceeded: {raw} B > {RAW_CAP_BYTES} B raw cap"
                )
                continue
            outcome.glb_bytes, outcome.glb_gzip_bytes = raw, gz
            outcome.filename = filename
            staged[filename] = glb

        out_dir.mkdir(parents=True, exist_ok=True)
        for filename, src in staged.items():
            shutil.copyfile(src, safe_output_path(out_dir, filename))
    return result


def generate_kit_stub(
    out_dir: Path, *, only: Collection[str] | None = None
) -> MountainKitResult:
    """Offline path: write the minimal-GLB stub for each requested id.

    No model is called and no sandbox runs. Used by ``--stub`` so tests
    (and virtualrow smoke jobs without an API key) can exercise the file
    layout without a kernel.
    """
    ids = _select_ids(only)
    result = MountainKitResult(model="stub", seed=0)
    out_dir.mkdir(parents=True, exist_ok=True)
    for mid in ids:
        outcome = MountainOutcome(id=mid)
        result.outcomes.append(outcome)
        path = safe_output_path(out_dir, f"{mid}.glb")
        size = _write_stub(path)
        outcome.filename = f"{mid}.glb"
        outcome.glb_bytes = size
        outcome.glb_gzip_bytes = size  # already tiny; no gzip accounting
    return result


def _select_ids(only: Collection[str] | None) -> tuple[str, ...]:
    if only is None:
        return MOUNTAIN_IDS
    selected = tuple(mid for mid in MOUNTAIN_IDS if mid in only)
    unknown = sorted(set(only) - set(MOUNTAIN_IDS))
    if unknown:
        raise ValueError(f"unknown mountain id(s): {', '.join(unknown)}")
    if not selected:
        raise ValueError("no mountain ids selected")
    return selected


__all__ = [
    "GZIP_CAP_BYTES",
    "MOUNTAIN_IDS",
    "RAW_CAP_BYTES",
    "RECIPES",
    "SYSTEM_PROMPT",
    "MountainKitResult",
    "MountainOutcome",
    "generate_kit",
    "generate_kit_stub",
    "mountain_prompt",
    "seed_for_id",
]
