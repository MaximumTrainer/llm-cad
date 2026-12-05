"""Headless distant-mountain kit (SPEC 10.6, issue #46).

``llm-cad generate-mountain-kit`` builds the nine distant-mountain
silhouettes (``m01``..``m09``) that replace virtualrow's procedural
horizon ridge (virtualrow #957 / #959). Unlike ``generate-course`` it is
course-agnostic and one-shot: the prompts live in the ``mountains/``
prompt bundle (``prompt_bundles/mountains``), one recipe per model.

For each requested model:

1. one model call, with the bundle's system prompt and the model's
   recipe, returns a JSON object with ``lod0`` parts (the ridge card) and
   ``lod1`` parts (the silhouette plane);
2. every part's code runs through :mod:`cad_mcp.sandbox`, exactly as in
   ``generate-course``, with one repair round on failure and the model's
   ``math``, ``random``, ``numpy`` (``np``) and the model's ``SEED`` defined in a
   one-line preamble;
3. each LOD is exported to a flat-coloured GLB through the same
   tessellation and export path as ``generate-course``, coarsening until
   it fits the kit budgets (LOD0 <= 450 KB on disk and <= 500 KB gzipped,
   LOD1 <= 150 KB on disk), or rejected;
4. a model is written (``<id>.glb`` + ``<id>.lod1.glb``) only when both
   LODs pass, and ``report.json`` plus a ``LICENSES.md`` fragment record
   the run.

``--stub`` skips the model and the geometry and writes a minimal valid
GLB for every file, so a downstream pipeline can be exercised offline.

Determinism: each model's seed is a hash of the kit seed and its id
(:func:`model_seed`), so ``m01`` gets the same seed in every run and in
every ``--only`` subset. Given the same model replies, every output byte
is a function of the inputs, as in SPEC 10.5 H7.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import shutil
import struct
import tempfile
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from cad_mcp import course_gen, detail, scenery_palette
from cad_mcp.llm_client import Message, ModelClient, ModelError
from cad_mcp.paths import safe_output_path

BUNDLE_DIR = Path(__file__).resolve().parent / "prompt_bundles" / "mountains"

#: Kit budgets (#46 FR5), the same caps virtualrow's kit gate applies.
LOD0_RAW_CAP_BYTES = 450 * 1024
LOD0_GZIP_CAP_BYTES = course_gen.GZIP_CAP_BYTES
LOD1_RAW_CAP_BYTES = 150 * 1024

LODS = ("lod0", "lod1")

# Mountains are kilometres across; after the requested preset (see
# cad_mcp.detail) the ladder falls back through these fractions, and the
# third, coarsest step gives the LOD1 plane room to fit its smaller
# budget. ``--detail medium`` reproduces the old (0.002, 0.008, 0.02).
TESS_TAIL: tuple[float, ...] = (0.008, 0.02)


class BundleError(ValueError):
    """The prompt bundle on disk is malformed."""


@dataclass(frozen=True)
class Recipe:
    id: str
    name: str
    region: str
    biome: str
    width_m: tuple[int, int]
    height_m: tuple[int, int]
    silhouette: str
    palette: tuple[tuple[str, str], ...]  # (keyword, #RRGGBB), first is default


@dataclass(frozen=True)
class Bundle:
    name: str
    licence: str
    author: str
    system_prompt: str
    recipes: tuple[Recipe, ...]

    @property
    def ids(self) -> tuple[str, ...]:
        return tuple(r.id for r in self.recipes)


@dataclass
class ModelOutcome:
    """What happened to one mountain, for ``report.json``."""

    id: str
    name: str
    biome: str
    seed: int
    filenames: dict[str, str] = field(default_factory=dict)  # lod -> filename
    glb_bytes: dict[str, int] = field(default_factory=dict)
    glb_gzip_bytes: dict[str, int] = field(default_factory=dict)
    parts: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    tessellation: dict[str, dict[str, float]] = field(default_factory=dict)
    repaired: bool = False
    error: str | None = None

    @property
    def written(self) -> bool:
        return self.error is None and set(self.filenames) == set(LODS)


@dataclass
class KitResult:
    model: str
    seed: int
    stub: bool
    llm_cad_sha: str
    outcomes: list[ModelOutcome] = field(default_factory=list)
    tessellation: dict[str, float | str] = field(default_factory=dict)

    @property
    def written(self) -> list[ModelOutcome]:
        return [o for o in self.outcomes if o.written]


# ----------------------------------------------------------------------
# Bundle
# ----------------------------------------------------------------------


def _pair(raw: Any, key: str, path: Path) -> tuple[int, int]:
    if (
        not isinstance(raw, list)
        or len(raw) != 2
        or not all(isinstance(v, int) and v > 0 for v in raw)
    ):
        raise BundleError(f"{path.name}: {key} must be two positive integers")
    return raw[0], raw[1]


def _load_recipe(path: Path) -> Recipe:
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    rid = str(data.get("id", ""))
    if rid != path.stem:
        raise BundleError(f"{path.name}: id {rid!r} does not match the file name")
    raw_palette = data.get("palette")
    if not isinstance(raw_palette, dict) or not raw_palette:
        raise BundleError(f"{path.name}: [palette] is missing or empty")
    palette: list[tuple[str, str]] = []
    for keyword, value in raw_palette.items():
        hex_colour = scenery_palette.normalise_hex(value)
        if hex_colour is None:
            raise BundleError(f"{path.name}: palette.{keyword} is not #RRGGBB")
        palette.append((str(keyword), hex_colour))
    for key in ("name", "region", "biome", "silhouette"):
        if not str(data.get(key, "")).strip():
            raise BundleError(f"{path.name}: {key} is missing")
    return Recipe(
        id=rid,
        name=str(data["name"]).strip(),
        region=str(data["region"]).strip(),
        biome=str(data["biome"]).strip(),
        width_m=_pair(data.get("width_m"), "width_m", path),
        height_m=_pair(data.get("height_m"), "height_m", path),
        silhouette=" ".join(str(data["silhouette"]).split()),
        palette=tuple(palette),
    )


def load_bundle(path: Path = BUNDLE_DIR) -> Bundle:
    """Read ``kit.toml``, ``system.md`` and every ``m??.toml`` recipe."""
    kit = tomllib.loads((path / "kit.toml").read_text(encoding="utf-8"))
    system = (path / "system.md").read_text(encoding="utf-8")
    for lod in LODS:
        for key, value in kit.get(lod, {}).items():
            system = system.replace(f"{{{lod}_{key}}}", f"{value:,}".replace(",", " "))
    if "{lod" in system:
        raise BundleError("system.md has a placeholder kit.toml does not fill")
    recipes = tuple(_load_recipe(p) for p in sorted(path.glob("m[0-9][0-9].toml")))
    if not recipes:
        raise BundleError(f"no recipes in {path}")
    return Bundle(
        name=str(kit.get("name", path.name)),
        licence=str(kit["licence"]),
        author=str(kit["author"]),
        system_prompt=system,
        recipes=recipes,
    )


def select(bundle: Bundle, only: list[str] | None) -> list[Recipe]:
    """The recipes to build, in bundle order; ``ValueError`` on an unknown id."""
    if not only:
        return list(bundle.recipes)
    unknown = sorted(set(only) - set(bundle.ids))
    if unknown:
        raise ValueError(
            f"unknown model id(s) {', '.join(unknown)}; "
            f"the kit has {', '.join(bundle.ids)}"
        )
    return [r for r in bundle.recipes if r.id in set(only)]


def model_seed(kit_seed: int, model_id: str) -> int:
    """The seed one model uses: a hash of the kit seed and its id (#46 FR4).

    Stable across runs, platforms and ``--only`` subsets, and kept in
    the 31-bit range every provider accepts.
    """
    digest = hashlib.sha256(f"{kit_seed}:{model_id}".encode()).hexdigest()
    return int(digest[:8], 16) & 0x7FFFFFFF


def recipe_prompt(recipe: Recipe, seed: int) -> str:
    palette = ", ".join(f"{k} {v}" for k, v in recipe.palette)
    return "\n".join(
        [
            f"Mountain {recipe.id}: {recipe.name}",
            f"Region: {recipe.region} (biome: {recipe.biome})",
            f"Width: {recipe.width_m[0]}-{recipe.width_m[1]} m. "
            f"Highest point: {recipe.height_m[0]}-{recipe.height_m[1]} m.",
            f"Silhouette: {recipe.silhouette}",
            f"Palette: {palette}",
            f"SEED = {seed}",
            "",
            "Design lod0 and lod1 for this mountain.",
        ]
    )


# ----------------------------------------------------------------------
# Model replies
# ----------------------------------------------------------------------


def resolve_colour(
    requested: object, part_name: str, recipe: Recipe
) -> tuple[str, str]:
    """``(hex, source)``: the model's hex, else a palette keyword in the
    part's name, else the recipe's first palette colour."""
    hex_colour = scenery_palette.normalise_hex(requested)
    if hex_colour:
        return hex_colour, "model"
    words = part_name.lower()
    for keyword, value in recipe.palette:
        if keyword in words:
            return value, "part-name"
    return recipe.palette[0][1], "recipe"


def parse_reply(reply: str, recipe: Recipe) -> dict[str, list[course_gen.PartPlan]]:
    """``{"lod0": [...], "lod1": [...]}`` from the model's JSON reply."""
    data = course_gen._json_from_reply(reply)
    if not isinstance(data, dict):
        raise ModelError("model reply was not a JSON object")
    lods: dict[str, list[course_gen.PartPlan]] = {}
    for lod in LODS:
        raw_parts = data.get(lod)
        if isinstance(raw_parts, dict):
            raw_parts = [raw_parts]
        if not isinstance(raw_parts, list) or not raw_parts:
            raise ModelError(f"model reply had no '{lod}' parts")
        parts: list[course_gen.PartPlan] = []
        seen: set[str] = set()
        for i, raw in enumerate(raw_parts):
            if not isinstance(raw, dict):
                continue
            base = course_gen.slugify(str(raw.get("name") or f"part-{i + 1}"))
            name, n = base, 2
            while name in seen:
                name = f"{base}-{n}"
                n += 1
            seen.add(name)
            colour, source = resolve_colour(
                raw.get("colour", raw.get("color")), name, recipe
            )
            parts.append(
                course_gen.PartPlan(
                    name=name,
                    colour=colour,
                    colour_source=source,
                    code=str(raw.get("code") or ""),
                )
            )
        if not parts:
            raise ModelError(f"model reply had no usable '{lod}' parts")
        lods[lod] = parts
    return lods


# ----------------------------------------------------------------------
# Geometry
# ----------------------------------------------------------------------


def _with_seed(code: str, seed: int) -> str:
    # One line, so the sandbox's line numbers are off by exactly one.
    preamble = f"import math, random, numpy; import numpy as np; SEED = {seed}\n"
    return preamble + code if code.strip() else code


def _repair(
    client: ModelClient,
    history: list[Message],
    lod: str,
    part: course_gen.PartPlan,
    failure: str,
    *,
    model: str,
    seed: int,
) -> str:
    """Ask once for corrected code; return it, or raise ModelError."""
    reply = client.complete(
        [
            *history,
            {
                "role": "user",
                "content": (
                    f"The code for {lod} part '{part.name}' failed in the "
                    "sandbox (line 1 is a one-line preamble defining SEED):\n"
                    f"{failure}\n\n"
                    'Reply with one JSON object {"code": "..."} holding the '
                    "corrected CadQuery source, and nothing else."
                ),
            },
        ],
        model=model,
        seed=seed,
    )
    fixed = course_gen._json_from_reply(reply)
    code = fixed.get("code") if isinstance(fixed, dict) else None
    return str(code or "")


def _build_lod(
    client: ModelClient,
    history: list[Message],
    lod: str,
    parts: list[course_gen.PartPlan],
    work: Path,
    stem: str,
    *,
    model: str,
    seed: int,
) -> tuple[list[course_gen._Part], list[dict[str, float] | None], bool]:
    """Run every part of one LOD. Raises ``RuntimeError`` with the
    report text when a part fails its repair round too."""
    built: list[course_gen._Part] = []
    bboxes: list[dict[str, float] | None] = []
    repaired = False
    for i, part in enumerate(parts):
        brep = work / f"{stem}--{lod}--{i}.brep"
        run = course_gen._run_code(_with_seed(part.code, seed), work, brep)
        if not run.ok:
            try:
                code = _repair(
                    client,
                    history,
                    lod,
                    part,
                    run.format_for_llm(),
                    model=model,
                    seed=seed,
                )
            except ModelError as exc:
                raise RuntimeError(f"RepairFailed ({lod}/{part.name}): {exc}") from None
            run = course_gen._run_code(_with_seed(code, seed), work, brep)
            if not run.ok:
                raise RuntimeError(f"{lod}/{part.name}: {run.format_for_llm()}")
            repaired = True
        built.append(course_gen.BuiltPart(part.name, brep, part.colour))
        bboxes.append(run.bbox)
    return built, bboxes, repaired


def filename_for(model_id: str, lod: str) -> str:
    return f"{model_id}.glb" if lod == "lod0" else f"{model_id}.{lod}.glb"


def _caps(lod: str) -> dict[str, int]:
    if lod == "lod0":
        return {"gzip_cap": LOD0_GZIP_CAP_BYTES, "raw_cap": LOD0_RAW_CAP_BYTES}
    return {"gzip_cap": LOD1_RAW_CAP_BYTES, "raw_cap": LOD1_RAW_CAP_BYTES}


def _generate_one(
    bundle: Bundle,
    recipe: Recipe,
    outcome: ModelOutcome,
    work: Path,
    staged: dict[str, Path],
    *,
    client: ModelClient,
    model: str,
    ladder: tuple[tuple[float, float], ...],
) -> None:
    seed = outcome.seed
    history: list[Message] = [
        {"role": "system", "content": bundle.system_prompt},
        {"role": "user", "content": recipe_prompt(recipe, seed)},
    ]
    try:
        reply = client.complete(history, model=model, seed=seed)
        lods = parse_reply(reply, recipe)
    except ModelError as exc:
        outcome.error = f"PlanFailed: {exc}"
        return
    history.append({"role": "assistant", "content": reply})
    outcome.parts = {
        lod: [
            {"name": p.name, "colour": p.colour, "colourSource": p.colour_source}
            for p in parts
        ]
        for lod, parts in lods.items()
    }

    mine: dict[str, Path] = {}
    for lod, parts in lods.items():
        try:
            built, bboxes, repaired = _build_lod(
                client, history, lod, parts, work, recipe.id, model=model, seed=seed
            )
        except RuntimeError as exc:
            outcome.error = str(exc)
            return
        outcome.repaired |= repaired
        filename = filename_for(recipe.id, lod)
        glb = work / filename
        try:
            # Mountains have no walls, roofs or trunks: always flat.
            caps = _caps(lod)
            written = course_gen._glb_for(
                built,
                bboxes,
                glb,
                ladder=ladder,
                gzip_cap=caps["gzip_cap"],
                raw_cap=caps["raw_cap"],
            )
        except ValueError as exc:
            outcome.error = f"SizeCapExceeded ({lod}): {exc}"
            return
        except Exception as exc:  # a kernel failure in tessellation
            outcome.error = f"ExportFailed ({lod}): {type(exc).__name__}: {exc}"
            return
        outcome.glb_bytes[lod] = written.raw_bytes
        outcome.glb_gzip_bytes[lod] = written.gzip_bytes
        outcome.tessellation[lod] = written.tessellation()
        for entry, count in zip(outcome.parts[lod], written.triangles, strict=True):
            entry["triangles"] = count
        mine[lod] = glb
    # Both LODs passed: only now is the pair staged.
    for lod, glb in mine.items():
        outcome.filenames[lod] = glb.name
        staged[glb.name] = glb


def generate(
    bundle: Bundle,
    out_dir: Path,
    *,
    client: ModelClient,
    model: str,
    seed: int,
    only: list[str] | None = None,
    tessellation: detail.SceneryTessellation | None = None,
) -> KitResult:
    """Build every selected model and write the outputs into *out_dir*."""
    recipes = select(bundle, only)
    tess = tessellation or detail.resolve_scenery(tail=TESS_TAIL)
    result = KitResult(
        model=model,
        seed=seed,
        stub=False,
        llm_cad_sha=course_gen.llm_cad_sha(),
        tessellation=tess.as_report(),
    )
    staged: dict[str, Path] = {}
    with tempfile.TemporaryDirectory(prefix="llm-cad-mountains-") as tmp:
        work = Path(tmp)
        for recipe in recipes:
            outcome = ModelOutcome(
                id=recipe.id,
                name=recipe.name,
                biome=recipe.biome,
                seed=model_seed(seed, recipe.id),
            )
            result.outcomes.append(outcome)
            _generate_one(
                bundle,
                recipe,
                outcome,
                work,
                staged,
                client=client,
                model=model,
                ladder=tess.ladder,
            )
        _write_outputs(out_dir, bundle, result, staged)
    return result


# ----------------------------------------------------------------------
# Stub
# ----------------------------------------------------------------------


def stub_glb(model_id: str, lod: str) -> bytes:
    """A minimal valid glTF 2.0 binary: a JSON chunk naming the model and
    no geometry. Byte-stable, so the offline pipeline is reproducible."""
    doc = json.dumps(
        {
            "asset": {
                "version": "2.0",
                "generator": "llm-cad generate-mountain-kit --stub",
            },
            "extras": {"modelId": model_id, "lod": lod, "stub": True},
        },
        separators=(",", ":"),
        sort_keys=True,
    ).encode()
    doc += b" " * (-len(doc) % 4)
    total = 12 + 8 + len(doc)
    return (
        struct.pack("<4sII", b"glTF", 2, total)
        + struct.pack("<I4s", len(doc), b"JSON")
        + doc
    )


def generate_stub(
    bundle: Bundle, out_dir: Path, *, seed: int, only: list[str] | None = None
) -> KitResult:
    """``--stub``: every selected model, both LODs, as :func:`stub_glb`."""
    recipes = select(bundle, only)
    result = KitResult(
        model="stub", seed=seed, stub=True, llm_cad_sha=course_gen.llm_cad_sha()
    )
    staged: dict[str, Path] = {}
    with tempfile.TemporaryDirectory(prefix="llm-cad-mountains-") as tmp:
        work = Path(tmp)
        for recipe in recipes:
            outcome = ModelOutcome(
                id=recipe.id,
                name=recipe.name,
                biome=recipe.biome,
                seed=model_seed(seed, recipe.id),
            )
            for lod in LODS:
                filename = filename_for(recipe.id, lod)
                data = stub_glb(recipe.id, lod)
                (work / filename).write_bytes(data)
                staged[filename] = work / filename
                outcome.filenames[lod] = filename
                outcome.glb_bytes[lod] = len(data)
                outcome.glb_gzip_bytes[lod] = len(
                    gzip.compress(data, compresslevel=9, mtime=0)
                )
            result.outcomes.append(outcome)
        _write_outputs(out_dir, bundle, result, staged)
    return result


# ----------------------------------------------------------------------
# Outputs
# ----------------------------------------------------------------------


def licence_fragment(bundle: Bundle, result: KitResult) -> str:
    """The tier-m ``LICENSES.md`` rows for the models this run wrote (#46 FR6)."""
    source = (
        "stub placeholder, not for release"
        if result.stub
        else f"model `{result.model}`, kit seed {result.seed}"
    )
    lines = [
        "<!-- llm-cad generate-mountain-kit: tier-m licence fragment -->",
        "| Files | Model | Licence | Author / source |",
        "|---|---|---|---|",
    ]
    for o in result.written:
        files = ", ".join(f"`{o.filenames[lod]}`" for lod in LODS)
        lines.append(
            f"| {files} | {o.name} ({o.id}, {o.biome}) | {bundle.licence} | "
            f"{bundle.author}; {source} |"
        )
    return "\n".join(lines) + "\n"


def _write_outputs(
    out_dir: Path, bundle: Bundle, result: KitResult, staged: dict[str, Path]
) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    for filename, src in staged.items():
        shutil.copyfile(src, safe_output_path(out_dir, filename))
    safe_output_path(out_dir, "LICENSES.md").write_text(
        licence_fragment(bundle, result), encoding="utf-8", newline="\n"
    )
    report = {
        "kit": bundle.name,
        "model": result.model,
        "seed": result.seed,
        "stub": result.stub,
        "llmCadSha": result.llm_cad_sha,
        "licence": bundle.licence,
        "caps": {
            "lod0RawBytes": LOD0_RAW_CAP_BYTES,
            "lod0GzipBytes": LOD0_GZIP_CAP_BYTES,
            "lod1RawBytes": LOD1_RAW_CAP_BYTES,
        },
        "tessellation": result.tessellation or None,
        "models": [
            {
                "id": o.id,
                "name": o.name,
                "biome": o.biome,
                "seed": o.seed,
                "files": {lod: o.filenames.get(lod) for lod in LODS},
                "glbBytes": {lod: o.glb_bytes.get(lod) for lod in LODS},
                "glbGzipBytes": {lod: o.glb_gzip_bytes.get(lod) for lod in LODS},
                "repaired": o.repaired,
                "tessellation": {lod: o.tessellation.get(lod) for lod in LODS},
                "parts": o.parts,
                "error": o.error,
            }
            for o in result.outcomes
        ],
        "failures": [
            {"id": o.id, "error": o.error}
            for o in result.outcomes
            if o.error is not None
        ],
    }
    course_gen._write_json(safe_output_path(out_dir, "report.json"), report)
