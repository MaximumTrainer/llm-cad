"""Headless scenery generation for one rownative course (SPEC 10.5, issue #42).

``llm-cad generate-course`` turns a rownative course JSON into a few
scene-ready GLBs plus the placements that put them on the route. It is
what virtualrow's monthly scenery workflow shells out to, so it runs with
no MCP host in the loop:

1. summarise the course for the model (name, place, length, notes,
   polygon names) -- the course file itself is supplied by the caller,
   so nothing here touches the network except the model call;
2. ask the model, once, for a JSON plan: up to ``max_models`` objects,
   each with CadQuery code and a placement;
3. run each model's code through :mod:`cad_mcp.sandbox` -- the same
   sandbox ``execute_cad`` uses, never ``exec()`` -- giving a failed
   model one repair round with the structured error;
4. colour every part (the model's hex, else a palette default from the
   part's name or the model's role -- see :mod:`cad_mcp.scenery_palette`)
   and tessellate to GLB at the requested detail (``--detail``, see
   :mod:`cad_mcp.detail`), with the linear deflection scaled to the
   model's size (scenery is metres across, and the 0.1 mm export
   tolerance would produce millions of triangles), stepping down a
   coarsening ladder while the gzipped size is over the 500 KB cap;
5. write ``<slug>.glb``, ``placements.json`` and ``report.json``.

Determinism: given the same model replies, every output byte is a
function of the inputs. Nothing records a time, a temp path or a random
id; floats are rounded; JSON is written with sorted, fixed formatting;
tessellation and GLB export are already byte-stable (SPEC N4).
"""

from __future__ import annotations

import gzip
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NamedTuple

import numpy as np

from cad_mcp import detail, sandbox, scenery_palette, scenery_textures, scenery_uv
from cad_mcp.llm_client import Message, ModelClient, ModelError
from cad_mcp.paths import safe_output_path

#: virtualrow NFR2: each GLB must be at most this many bytes gzipped.
GZIP_CAP_BYTES = 500 * 1024

BANK_SIDES = ("left", "right", "centre")

# Tessellation for scenery. Linear deflection is a fraction of the
# model's bounding-box diagonal, floored so a tiny model is not
# over-refined. The requested preset (cad_mcp.detail) is the first step
# of the ladder; TESS_TAIL is the coarser retry used when every preset
# step is over the size cap. ``--detail medium`` with this tail is
# exactly the ladder from before presets existed: (0.002, 0.008) at
# 0.5 rad.
TESS_TAIL: tuple[float, ...] = (0.008,)
_TESS_MIN_LINEAR_MM = 1.0

_SLUG_RE = re.compile(r"[^a-z0-9]+")
_ID_RE = re.compile(r"[^A-Za-z0-9_-]+")
_FENCE_RE = re.compile(r"```(?:json|python)?\s*(.*?)```", re.DOTALL)

SYSTEM_PROMPT = """\
You design scenery for a virtual rowing simulator using CadQuery.

Each model is made of one or more coloured parts. Each part's code is
Python that runs in its own sandbox with `cadquery` (also `cq`), `math`
and `numpy` pre-imported, and MUST assign that part's shape to a variable
named `result`. No imports beyond those, no file or network access. All
parts of a model share one coordinate frame, so position each part where
it belongs in the model.

Conventions every model must follow:
- Units are millimetres (a 12 m boathouse is 12000 mm wide).
- Centred on X/Y; Z = 0 is where the model meets the water or bank.
- +Y faces the water.
- Keep geometry simple and blocky: a few dozen boxes, cylinders and
  extrusions. No fillets, no text, no lofts over many sections. The
  exported mesh must stay small.
- Largest dimension at most 60 000 mm.
- One #RRGGBB per part: split a model into parts wherever the real
  thing changes material (walls, roof, windows, doors; deck, railings;
  trunk, foliage). Prefer this palette so models match the existing
  scenery: {palette}.
- Building walls, roofs and tree trunks are textured automatically from
  their part name, so name them plainly ("walls", "roof", "trunk") and
  say the material in the name or description ("brick walls", "slate
  roof", "silver birch"). Write no UVs or textures yourself.

Reply with one JSON object and nothing else, in this shape:
{"models": [{
  "slug": "short-kebab-name",
  "role": "hero-landmark" | "bank-material" | "backdrop",
  "description": "one sentence",
  "parts": [{
    "name": "roof",
    "colour": "#4A3F35",
    "code": "CadQuery source assigning result"
  }],
  "placement": {
    "distanceAlongRouteMeters": number,
    "bankSide": "left" | "right" | "centre",
    "lateralOffsetMeters": number,
    "orientationDegrees": number,
    "scale": number
  }
}]}
""".replace("{palette}", scenery_palette.palette_prompt())


class CourseError(ValueError):
    """The course JSON is unusable; nothing should be generated."""


@dataclass(frozen=True)
class Course:
    id: str
    name: str
    country: str
    distance_m: float | None
    center: tuple[float, float] | None
    notes: str
    polygon_names: tuple[str, ...]


@dataclass
class PartPlan:
    name: str
    colour: str
    colour_source: str
    code: str


@dataclass
class ModelPlan:
    slug: str
    role: str
    description: str
    parts: list[PartPlan]
    placement: dict[str, Any]


@dataclass
class Outcome:
    """What happened to one planned model, for ``report.json``."""

    slug: str
    role: str
    model_id: str
    filename: str | None = None
    glb_bytes: int | None = None
    glb_gzip_bytes: int | None = None
    repaired: bool = False
    error: str | None = None
    placement: dict[str, Any] | None = None
    parts: list[dict[str, Any]] = field(default_factory=list)
    tessellation: dict[str, float] | None = None


@dataclass
class GenerationResult:
    course_id: str
    model: str
    seed: int
    max_models: int
    llm_cad_sha: str
    outcomes: list[Outcome] = field(default_factory=list)
    plan_error: str | None = None
    textures: scenery_textures.TextureSet | None = None
    tessellation: dict[str, float | str] = field(default_factory=dict)

    @property
    def written(self) -> list[Outcome]:
        return [o for o in self.outcomes if o.filename is not None]


# ----------------------------------------------------------------------
# Course input
# ----------------------------------------------------------------------


def load_course(path: Path) -> Course:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise CourseError(f"course file not found: {path}") from None
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CourseError(f"course file is not readable JSON: {exc}") from None
    if not isinstance(raw, dict):
        raise CourseError("course JSON must be an object")

    course_id = _ID_RE.sub("-", str(raw.get("id", "")).strip()).strip("-")
    if not course_id:
        raise CourseError("course JSON has no usable 'id'")

    distance = raw.get("distance_m", raw.get("distanceMeters"))
    distance_m = (
        float(distance) if isinstance(distance, int | float) and distance > 0 else None
    )
    lat = raw.get("center_lat", raw.get("lat"))
    lon = raw.get("center_lon", raw.get("lng"))
    center = (
        (float(lat), float(lon))
        if isinstance(lat, int | float) and isinstance(lon, int | float)
        else None
    )
    polygons = raw.get("polygons") or []
    names = tuple(
        str(p.get("name", "")).strip()
        for p in sorted(
            (p for p in polygons if isinstance(p, dict)),
            key=lambda p: p.get("order", 0) if isinstance(p.get("order"), int) else 0,
        )
        if str(p.get("name", "")).strip()
    )
    return Course(
        id=course_id,
        name=str(raw.get("name") or course_id).strip(),
        country=str(raw.get("country") or "").strip(),
        distance_m=distance_m,
        center=center,
        notes=str(raw.get("notes") or "").strip()[:1500],
        polygon_names=names,
    )


def course_prompt(course: Course, max_models: int) -> str:
    lines = [f"Course: {course.name}"]
    if course.country:
        lines.append(f"Country: {course.country}")
    if course.center:
        lines.append(f"Centre: {course.center[0]:.5f}, {course.center[1]:.5f}")
    if course.distance_m:
        lines.append(f"Route length: {course.distance_m:.0f} m")
    if course.polygon_names:
        lines.append("Course gates in order: " + ", ".join(course.polygon_names))
    if course.notes:
        lines.append(f"Notes: {course.notes}")
    upper = f"0 to {course.distance_m:.0f}" if course.distance_m else "0 or more"
    lines += [
        "",
        f"Design at most {max_models} model(s) that would make a rower "
        "recognise this course. In order of priority: one hero landmark "
        "(a real, distinctive building or bridge on this water if you "
        "know one), one distinctive bank material or edge treatment, and "
        "one backdrop element.",
        f"distanceAlongRouteMeters must be {upper}.",
    ]
    return "\n".join(lines)


# ----------------------------------------------------------------------
# Model replies
# ----------------------------------------------------------------------


def _json_from_reply(reply: str) -> Any:
    text = reply.strip()
    fenced = _FENCE_RE.search(text)
    if fenced:
        text = fenced.group(1).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        start, end = text.find("{"), text.rfind("}")
        if start != -1 and end > start:
            try:
                return json.loads(text[start : end + 1])
            except json.JSONDecodeError:
                pass
    raise ModelError("model reply was not a JSON object")


def slugify(text: str) -> str:
    slug = _SLUG_RE.sub("-", text.lower()).strip("-")[:48].strip("-")
    return slug or "model"


def parse_plan(reply: str, max_models: int) -> list[ModelPlan]:
    data = _json_from_reply(reply)
    models = data.get("models") if isinstance(data, dict) else None
    if not isinstance(models, list) or not models:
        raise ModelError("model reply had no 'models' list")

    plans: list[ModelPlan] = []
    seen: set[str] = set()
    for entry in models[:max_models]:
        if not isinstance(entry, dict):
            continue
        base = slugify(str(entry.get("slug") or entry.get("role") or "model"))
        slug, n = base, 2
        while slug in seen:
            slug = f"{base}-{n}"
            n += 1
        seen.add(slug)
        placement = entry.get("placement")
        role = str(entry.get("role") or "").strip()
        plans.append(
            ModelPlan(
                slug=slug,
                role=role,
                description=str(entry.get("description") or "").strip(),
                parts=_parse_parts(entry, slug, role),
                placement=placement if isinstance(placement, dict) else {},
            )
        )
    if not plans:
        raise ModelError("model reply had no usable model entries")
    return plans


def _parse_parts(entry: dict[str, Any], slug: str, role: str) -> list[PartPlan]:
    """The model's parts, each with a resolved colour.

    A model given as a single ``code`` (no ``parts``) is one part named
    after the model, coloured from a top-level ``colour`` if present.
    """
    raw_parts = entry.get("parts")
    if not isinstance(raw_parts, list) or not raw_parts:
        raw_parts = [
            {
                "name": slug,
                "colour": entry.get("colour", entry.get("color")),
                "code": entry.get("code"),
            }
        ]
    parts: list[PartPlan] = []
    seen: set[str] = set()
    for i, raw in enumerate(raw_parts):
        if not isinstance(raw, dict):
            continue
        base = slugify(str(raw.get("name") or f"part-{i + 1}"))
        name, n = base, 2
        while name in seen:
            name = f"{base}-{n}"
            n += 1
        seen.add(name)
        colour, source = scenery_palette.resolve_colour(
            raw.get("colour", raw.get("color")), name, role
        )
        parts.append(
            PartPlan(
                name=name,
                colour=colour,
                colour_source=source,
                code=str(raw.get("code") or ""),
            )
        )
    return parts


def normalise_placement(
    raw: dict[str, Any], distance_m: float | None
) -> dict[str, Any]:
    """Coerce a model's placement into virtualrow's schema, or raise.

    Distance is clamped onto the route (a landmark 10 m past the finish
    is still useful); anything that cannot be coerced is rejected, so a
    bad placement fails that model loudly instead of shipping garbage.
    """

    def number(key: str, default: float | None = None) -> float:
        value = raw.get(key, default)
        if isinstance(value, bool) or not isinstance(value, int | float):
            raise ValueError(f"placement.{key} must be a number, got {value!r}")
        if not math.isfinite(value):
            raise ValueError(f"placement.{key} must be finite")
        return float(value)

    distance = max(0.0, number("distanceAlongRouteMeters"))
    if distance_m is not None:
        distance = min(distance, distance_m)
    side = raw.get("bankSide")
    if side == "center":
        side = "centre"
    if side not in BANK_SIDES:
        raise ValueError(
            f"placement.bankSide must be one of {BANK_SIDES}, got {side!r}"
        )
    orientation = number("orientationDegrees", 0.0)
    if not -360.0 <= orientation <= 360.0:
        orientation = math.fmod(orientation, 360.0)
    scale = number("scale", 1.0)
    if scale <= 0:
        raise ValueError(f"placement.scale must be > 0, got {scale}")
    return {
        "distanceAlongRouteMeters": _r(distance),
        "bankSide": side,
        "lateralOffsetMeters": _r(number("lateralOffsetMeters", 0.0)),
        "orientationDegrees": _r(orientation),
        "scale": _r(scale),
    }


def _r(value: float) -> float:
    # Round for stable JSON; normalise -0.0 so it prints as 0.0.
    return round(value, 3) + 0.0


# ----------------------------------------------------------------------
# Geometry
# ----------------------------------------------------------------------


_Part = tuple[str, Path, str]  # (name, brep, #RRGGBB)

#: Where the shared texture set goes, relative to the GLBs.
TEXTURE_DIR = "textures"

# glTF sampler: linear, trilinear mips, repeat in both directions.
_SAMPLER = {"magFilter": 9729, "minFilter": 9987, "wrapS": 10497, "wrapT": 10497}
_BASISU = "KHR_texture_basisu"


class GlbSize(NamedTuple):
    raw: int
    gzip: int
    #: part name -> the texture it was given; a part missing here is flat.
    textured: dict[str, scenery_textures.TextureChoice]


def _union_diagonal(bboxes: list[dict[str, float] | None]) -> float:
    boxes = [b for b in bboxes if b]
    if not boxes:
        return 1000.0
    lo = [min(b[f"{a}min"] for b in boxes) for a in "xyz"]
    hi = [max(b[f"{a}max"] for b in boxes) for a in "xyz"]
    return math.dist(lo, hi)


def _write_coloured_glb(
    parts: list[_Part],
    out: Path,
    linear: float,
    angular: float,
    textures: dict[str, scenery_textures.TextureChoice] | None = None,
    *,
    ktx2: bool = False,
) -> tuple[list[int], dict[str, scenery_textures.TextureChoice]]:
    """One mesh per part, each with a PBR material, fully rough and
    non-metallic so the scene's lighting does the shading.

    A part named in *textures* gets ``TEXCOORD_0`` and a material that
    samples the shared texture set by uri (see :func:`_link_textures`);
    every other part, and any part whose UVs cannot be made, keeps a flat
    ``baseColorFactor`` -- the same shape as virtualrow's flat kit GLBs.
    Returns the parts that were textured.
    """
    import trimesh
    from trimesh.visual.material import PBRMaterial
    from trimesh.visual.texture import TextureVisuals

    from cad_mcp.render import load_and_tessellate

    textures = textures or {}
    applied: dict[str, scenery_textures.TextureChoice] = {}
    scene = trimesh.Scene()
    triangles: list[int] = []
    for name, brep, colour in parts:
        verts, faces = load_and_tessellate(brep, linear, angular)
        triangles.append(len(faces))
        mesh = trimesh.Trimesh(vertices=verts, faces=faces, process=False)
        mesh.fix_normals()
        choice = textures.get(name)
        uv = None
        if choice is not None:
            project = (
                scenery_uv.cylindrical
                if choice.projection == "cylindrical"
                else scenery_uv.planar
            )
            try:
                v2, f2, uv = project(np.asarray(mesh.vertices), np.asarray(mesh.faces))
            except (ValueError, IndexError, np.linalg.LinAlgError):
                uv = None  # keep the flat colour rather than lose the part
            else:
                mesh = trimesh.Trimesh(vertices=v2, faces=f2, process=False)
                applied[name] = choice
        mesh.visual = TextureVisuals(
            uv=uv,
            material=PBRMaterial(
                name=name,
                # A texture carries its own colour: the factor is white.
                baseColorFactor=(
                    [1.0, 1.0, 1.0, 1.0]
                    if uv is not None
                    else scenery_palette.rgba(colour)
                ),
                metallicFactor=0.0,
                roughnessFactor=1.0,
            ),
        )
        scene.add_geometry(mesh, geom_name=name, node_name=name)
    data = scene.export(file_type="glb")
    if applied:
        data = _link_textures(data, applied, ktx2=ktx2)
    out.write_bytes(data)
    return triangles, applied


def _link_textures(
    glb: bytes,
    textured: dict[str, scenery_textures.TextureChoice],
    *,
    ktx2: bool,
) -> bytes:
    """Point each textured mesh's material at the shared texture set.

    Images are referenced by uri (``textures/<name>.png``), never embedded,
    so every model on a course shares one GPU texture. With *ktx2* the
    texture's ``KHR_texture_basisu`` source is the ``.ktx2`` and the PNG
    stays as the plain ``source``, which is the extension's own fallback,
    so the extension is used but not required. Only the JSON chunk
    changes; the binary chunk is copied as it is.
    """
    json_len = int.from_bytes(glb[12:16], "little")
    gltf: dict[str, Any] = json.loads(glb[20 : 20 + json_len])
    rest = glb[20 + json_len :]

    images: list[dict[str, Any]] = []
    textures: list[dict[str, Any]] = []
    index: dict[str, int] = {}

    def texture(stem: str) -> int:
        if stem not in index:
            images.append({"uri": f"{TEXTURE_DIR}/{stem}.png", "mimeType": "image/png"})
            entry: dict[str, Any] = {"sampler": 0, "source": len(images) - 1}
            if ktx2:
                images.append(
                    {"uri": f"{TEXTURE_DIR}/{stem}.ktx2", "mimeType": "image/ktx2"}
                )
                entry["extensions"] = {_BASISU: {"source": len(images) - 1}}
            textures.append(entry)
            index[stem] = len(textures) - 1
        return index[stem]

    materials: list[dict[str, Any]] = gltf.setdefault("materials", [])
    for mesh in gltf.get("meshes", []):
        choice = textured.get(mesh.get("name"))
        if choice is None:
            continue
        for prim in mesh["primitives"]:
            # A fresh material per textured mesh: the exporter may share
            # one between parts whose flat materials happened to match.
            material = json.loads(json.dumps(materials[prim["material"]]))
            pbr = material.setdefault("pbrMetallicRoughness", {})
            pbr["baseColorFactor"] = [1.0, 1.0, 1.0, 1.0]
            pbr["baseColorTexture"] = {"index": texture(choice.texture)}
            material["normalTexture"] = {"index": texture(f"{choice.texture}_normal")}
            materials.append(material)
            prim["material"] = len(materials) - 1

    gltf["samplers"] = [_SAMPLER]
    gltf["images"] = images
    gltf["textures"] = textures
    if ktx2:
        used = gltf.setdefault("extensionsUsed", [])
        if _BASISU not in used:
            used.append(_BASISU)

    body = json.dumps(gltf, separators=(",", ":"), ensure_ascii=False).encode()
    body += b" " * (-len(body) % 4)
    chunk = len(body).to_bytes(4, "little") + b"JSON" + body
    total = 12 + len(chunk) + len(rest)
    return glb[:8] + total.to_bytes(4, "little") + chunk + rest


@dataclass(frozen=True)
class GlbWritten:
    """One GLB that fitted its budget, and the step of the ladder it took."""

    raw_bytes: int
    gzip_bytes: int
    linear_mm: float
    fraction: float
    angular_rad: float
    step: int
    triangles: list[int]
    #: part name -> the texture it was given; a part missing here is flat.
    textured: dict[str, scenery_textures.TextureChoice] = field(
        default_factory=dict
    )

    def tessellation(self) -> dict[str, float]:
        """The tolerances actually used, for ``report.json``."""
        return {
            "linearFraction": self.fraction,
            "linearMm": _r(self.linear_mm),
            "angularRad": self.angular_rad,
            "ladderStep": self.step,
        }


def _glb_for(
    parts: list[_Part],
    bboxes: list[dict[str, float] | None],
    out: Path,
    *,
    gzip_cap: int = GZIP_CAP_BYTES,
    raw_cap: int | None = None,
    ladder: tuple[tuple[float, float], ...] | None = None,
    textures: dict[str, scenery_textures.TextureChoice] | None = None,
    ktx2: bool = False,
) -> GlbWritten:
    """Export *parts* to one GLB at *out* within the size budget.

    Tessellation is relative to the whole model's size. Tries each
    ``(fraction, angular)`` step of *ladder* (default: the default
    preset's) in turn and keeps the first GLB within *gzip_cap* (and
    *raw_cap*, the on-disk size, when given); raises ``ValueError`` when
    even the coarsest is too big. A finer preset therefore never breaks
    a budget: it just falls further down the ladder. The caps measure
    the GLB alone: UVs count, the shared textures it references do not.
    """
    if ladder is None:
        ladder = detail.resolve_scenery(tail=TESS_TAIL).ladder
    diagonal = _union_diagonal(bboxes)
    raw = gz = 0
    for step, (fraction, angular) in enumerate(ladder):
        linear = max(diagonal * fraction, _TESS_MIN_LINEAR_MM)
        triangles, applied = _write_coloured_glb(
            parts, out, linear, angular, textures, ktx2=ktx2
        )
        data = out.read_bytes()
        raw = len(data)
        gz = len(gzip.compress(data, compresslevel=9, mtime=0))
        if gz <= gzip_cap and (raw_cap is None or raw <= raw_cap):
            return GlbWritten(
                raw, gz, linear, fraction, angular, step, triangles, applied
            )
    out.unlink(missing_ok=True)
    if raw_cap is not None and raw > raw_cap:
        raise ValueError(
            f"GLB is {raw} bytes on disk even at the coarsest tessellation; "
            f"the cap is {raw_cap}"
        )
    raise ValueError(
        f"GLB is {gz} bytes gzipped even at the coarsest tessellation; "
        f"the cap is {gzip_cap}"
    )


def _run_code(code: str, work: Path, brep: Path) -> sandbox.SandboxResult:
    if not code.strip():
        return sandbox.SandboxResult(
            ok=False, error_type="EmptyCode", message="the model supplied no code"
        )
    return sandbox.run(code, work, brep_out=brep)


def _repair_messages(
    history: list[Message], plan: ModelPlan, part: PartPlan, failure: str
) -> list[Message]:
    return [
        *history,
        {
            "role": "user",
            "content": (
                f"The code for part '{part.name}' of '{plan.slug}' failed in "
                f"the sandbox:\n{failure}\n\n"
                'Reply with one JSON object {"code": "..."} holding the '
                "corrected CadQuery source, and nothing else."
            ),
        },
    ]


# ----------------------------------------------------------------------
# Orchestration
# ----------------------------------------------------------------------


def _build_part(
    client: ModelClient,
    history: list[Message],
    plan: ModelPlan,
    part: PartPlan,
    work: Path,
    brep: Path,
    model: str,
    seed: int,
) -> tuple[sandbox.SandboxResult, bool] | str:
    """Run one part, with one repair round. Returns (result, repaired)
    on success, or the error text for ``report.json``."""
    run = _run_code(part.code, work, brep)
    if run.ok:
        return run, False
    try:
        fix = client.complete(
            _repair_messages(history, plan, part, run.format_for_llm()),
            model=model,
            seed=seed,
        )
        fixed = _json_from_reply(fix)
    except ModelError as exc:
        return f"RepairFailed ({part.name}): {exc}"
    code = fixed.get("code") if isinstance(fixed, dict) else None
    run = _run_code(str(code or ""), work, brep)
    if not run.ok:
        return f"{part.name}: {run.format_for_llm()}"
    return run, True


def llm_cad_sha() -> str:
    """The llm-cad commit this run came from, for ``report.json``."""
    pinned = os.environ.get("LLM_CAD_GIT_SHA", "").strip()
    if pinned:
        return pinned
    try:
        out = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=Path(__file__).resolve().parent,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    sha = out.stdout.strip()
    return sha if out.returncode == 0 and sha else "unknown"


def generate(
    course: Course,
    out_dir: Path,
    *,
    client: ModelClient,
    model: str,
    seed: int,
    max_models: int,
    tessellation: detail.SceneryTessellation | None = None,
    textures: bool = True,
) -> GenerationResult:
    """Run the whole pipeline and write the outputs into *out_dir*.

    *tessellation* defaults to the server-wide detail preset with this
    command's coarsening tail.

    With *textures*, walls, roofs and trunks are textured from the shared
    set (:mod:`cad_mcp.scenery_textures`), which is written to
    ``<out_dir>/textures/`` when any written model uses it. KTX2 needs
    the ``ktx`` CLI; without it the GLBs reference the PNGs alone.
    """
    tess = tessellation or detail.resolve_scenery(tail=TESS_TAIL)
    result = GenerationResult(
        course_id=course.id,
        model=model,
        seed=seed,
        max_models=max_models,
        llm_cad_sha=llm_cad_sha(),
        tessellation=tess.as_report(),
    )
    history: list[Message] = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": course_prompt(course, max_models)},
    ]
    try:
        reply = client.complete(history, model=model, seed=seed)
        plans = parse_plan(reply, max_models)
    except ModelError as exc:
        result.plan_error = str(exc)
        _write_outputs(out_dir, result, staged={})
        return result
    history.append({"role": "assistant", "content": reply})

    encoder = scenery_textures.find_encoder() if textures else None
    staged: dict[str, Path] = {}
    with tempfile.TemporaryDirectory(prefix="llm-cad-course-") as tmp:
        work = Path(tmp)
        for plan in plans:
            outcome = Outcome(
                slug=plan.slug,
                role=plan.role,
                model_id=f"r-{course.id}-{plan.slug}"[:198],
            )
            result.outcomes.append(outcome)
            try:
                outcome.placement = normalise_placement(
                    plan.placement, course.distance_m
                )
            except ValueError as exc:
                outcome.error = f"InvalidPlacement: {exc}"
                continue

            outcome.parts = [
                {
                    "name": p.name,
                    "colour": p.colour,
                    "colourSource": p.colour_source,
                    "texture": None,
                    "uv": None,
                }
                for p in plan.parts
            ]
            if not plan.parts:
                outcome.error = "NoParts: the model entry had no usable parts"
                continue
            built: list[_Part] = []
            bboxes: list[dict[str, float] | None] = []
            for i, part in enumerate(plan.parts):
                brep = work / f"{plan.slug}--{i}.brep"
                run = _build_part(client, history, plan, part, work, brep, model, seed)
                if isinstance(run, str):
                    outcome.error = run
                    break
                outcome.repaired |= run[1]
                built.append((part.name, brep, part.colour))
                bboxes.append(run[0].bbox)
            if outcome.error:
                continue

            filename = f"{plan.slug}.glb"
            glb = work / filename
            choices = _texture_choices(plan) if textures else {}
            if choices and result.textures is None:
                result.textures = _texture_set(work / TEXTURE_DIR, encoder)
            try:
                written = _glb_for(
                    built,
                    bboxes,
                    glb,
                    ladder=tess.ladder,
                    textures=choices,
                    ktx2=bool(result.textures and result.textures.ktx2),
                )
            except ValueError as exc:
                outcome.error = f"SizeCapExceeded: {exc}"
                continue
            except Exception as exc:  # a kernel failure in tessellation
                outcome.error = f"ExportFailed: {type(exc).__name__}: {exc}"
                continue
            outcome.glb_bytes = written.raw_bytes
            outcome.glb_gzip_bytes = written.gzip_bytes
            outcome.tessellation = written.tessellation()
            for entry, count in zip(outcome.parts, written.triangles, strict=True):
                entry["triangles"] = count
                applied = written.textured.get(entry["name"])
                if applied is not None:
                    entry["texture"] = applied.texture
                    entry["uv"] = applied.projection
            outcome.filename = filename
            staged[filename] = glb

        textures_dir = work / TEXTURE_DIR if result.textures else None
        _write_outputs(out_dir, result, staged, textures_dir=textures_dir)
    return result


def _texture_set(
    out: Path, encoder: scenery_textures.KtxEncoder | None
) -> scenery_textures.TextureSet:
    """Write the shared set once per run, before any GLB references it.

    A KTX2 encoder that fails leaves the run on PNG: the GLBs are written
    after this, so they never point at a ``.ktx2`` that does not exist.
    """
    try:
        return scenery_textures.write_set(out, encoder)
    except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
        if encoder is None:
            raise
        shutil.rmtree(out, ignore_errors=True)
        written = scenery_textures.write_set(out, None)
        written.warning = f"KTX2 encoding failed, PNG only: {exc}"
        return written


def _texture_choices(plan: ModelPlan) -> dict[str, scenery_textures.TextureChoice]:
    """Part name -> texture for every part of *plan* that has one."""
    text = " ".join([plan.slug, plan.description, *(p.name for p in plan.parts)])
    choices: dict[str, scenery_textures.TextureChoice] = {}
    for part in plan.parts:
        choice = scenery_textures.choose(part.name, part.colour, text)
        if choice is not None:
            choices[part.name] = choice
    return choices


def _write_outputs(
    out_dir: Path,
    result: GenerationResult,
    staged: dict[str, Path],
    *,
    textures_dir: Path | None = None,
) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    for filename, src in staged.items():
        shutil.copyfile(src, safe_output_path(out_dir, filename))

    # The shared set ships only when a written GLB references it.
    if not any(p.get("texture") for o in result.written for p in o.parts):
        result.textures = None
    if result.textures is not None and textures_dir is not None:
        dest = safe_output_path(out_dir, TEXTURE_DIR)
        dest.mkdir(exist_ok=True)
        for name in result.textures.files:
            shutil.copyfile(textures_dir / name, safe_output_path(dest, name))

    if result.written:
        placements = [
            {
                "modelId": o.model_id,
                "filename": o.filename,
                **(o.placement or {}),
            }
            for o in result.written
        ]
        _write_json(safe_output_path(out_dir, "placements.json"), placements)

    report = {
        "courseId": result.course_id,
        "model": result.model,
        "seed": result.seed,
        "maxModels": result.max_models,
        "llmCadSha": result.llm_cad_sha,
        "gzipCapBytes": GZIP_CAP_BYTES,
        "tessellation": result.tessellation,
        "planError": result.plan_error,
        "textures": (
            {
                "dir": TEXTURE_DIR,
                "ktx2": result.textures.ktx2,
                "encoder": result.textures.encoder,
                "warning": result.textures.warning,
                "files": result.textures.files,
            }
            if result.textures
            else None
        ),
        "models": [
            {
                "modelId": o.model_id,
                "slug": o.slug,
                "role": o.role,
                "filename": o.filename,
                "glbBytes": o.glb_bytes,
                "glbGzipBytes": o.glb_gzip_bytes,
                "repaired": o.repaired,
                "tessellation": o.tessellation,
                "parts": o.parts,
                "error": o.error,
            }
            for o in result.outcomes
        ],
        "failures": [
            {"modelId": o.model_id, "error": o.error}
            for o in result.outcomes
            if o.error is not None
        ],
    }
    _write_json(safe_output_path(out_dir, "report.json"), report)


def _write_json(path: Path, data: Any) -> None:
    path.write_text(
        json.dumps(data, indent=2, sort_keys=False, ensure_ascii=False) + "\n",
        encoding="utf-8",
        newline="\n",
    )
