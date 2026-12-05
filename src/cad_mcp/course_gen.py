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
   coarsening ladder while the gzipped size is over the cap -- 1 200 KB
   for a hero landmark, 500 KB for anything else (issue #57 FR6);
5. on the way, the visual-quality pass of issue #57: round the edges of
   hero parts and roofs (FR1), bake jitter and ambient occlusion into
   ``COLOR_0`` (FR2, FR3; :mod:`cad_mcp.scenery_shading`), mark lit
   windows emissive (FR7), and show the model its 4-view render for one
   graded revise round (FR4; :mod:`cad_mcp.scenery_rubric`);
6. write ``<slug>.glb``, ``placements.json`` (with a per-instance seed,
   FR5), ``report.json`` and ``critique/<slug>/`` (FR8).

Determinism: given the same model replies, every output byte is a
function of the inputs. Nothing records a time, a temp path or a random
id; floats are rounded; JSON is written with sorted, fixed formatting;
tessellation and GLB export are already byte-stable (SPEC N4).
"""

from __future__ import annotations

import base64
import gzip
import hashlib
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

from cad_mcp import (
    detail,
    geometry,
    sandbox,
    scenery_palette,
    scenery_rubric,
    scenery_shading,
    scenery_textures,
    scenery_uv,
)
from cad_mcp.llm_client import (
    Message,
    ModelClient,
    ModelError,
    image_block,
    text_block,
)
from cad_mcp.paths import safe_output_path

#: virtualrow NFR2: each GLB must be at most this many bytes gzipped.
GZIP_CAP_BYTES = 500 * 1024
#: Issue #57 FR6: a hero landmark gets virtualrow's high-quality rung
#: budget instead, because that is where the eye lands.
HERO_GZIP_CAP_BYTES = 1200 * 1024
HERO_ROLE = "hero-landmark"

#: FR1: one edge-rounding pass, radius at most this fraction of the
#: part's bounding-box diagonal (halved, then quartered, when OCCT cannot
#: fit it), on every hero-landmark part and on these parts of any model.
FILLET_FRACTION = 0.01
_FILLET_PART_RE = re.compile(r"roof|eave|parapet|coping")

#: FR8: the rubric and the renders it graded, per model, beside the GLBs.
CRITIQUE_DIR = "critique"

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
- Keep geometry simple: a few dozen boxes, cylinders, revolves and
  extrusions. No text, no lofts over many sections, and no fillets or
  chamfers of your own: every hero-landmark part, and every roof, eave,
  parapet and coping, gets one edge-rounding pass automatically after
  your code runs. The exported mesh must stay small.
- Largest dimension at most 60 000 mm.
- One #RRGGBB per part: split a model into parts wherever the real
  thing changes material (walls, roof, windows, doors; deck, railings;
  trunk, foliage). Prefer this palette so models match the existing
  scenery: {palette}.
- Building walls, roofs and tree trunks are textured automatically from
  their part name, so name them plainly ("walls", "roof", "trunk") and
  say the material in the name or description ("brick walls", "slate
  roof", "silver birch"). Write no UVs or textures yourself.

Authoring rules (a measured rubric checks each one after export):
- A hero landmark is split into parts at every material seam: walls,
  roof, windows, doors, trim and foundation are separate parts, never
  one solid.
- Every model has at least one curved primitive (a cylinder, a revolve,
  a sphere cap): a chimney pot, a column, a round window, a canopy.
- A boathouse is never a pure box: give it a pitched or stepped roof,
  bays, a porch or a slipway.
- Every building's roof overhangs its walls on the eaves side (at least
  300 mm).
- Every building taller than 6 m stands on a separate part named
  "foundation" or "plinth".
- A window that should glow at dusk is its own part with "lit": true; it
  is exported emissive, so keep lit windows to the openings a real
  building would light.

Reply with one JSON object and nothing else, in this shape:
{"models": [{
  "slug": "short-kebab-name",
  "role": "hero-landmark" | "bank-material" | "backdrop",
  "description": "one sentence",
  "parts": [{
    "name": "roof",
    "colour": "#4A3F35",
    "code": "CadQuery source assigning result",
    "lit": false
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
    #: A window the model flagged as lit: exported emissive (FR7).
    lit: bool = False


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
    #: FR5: the placement's per-instance seed.
    seed: int = 0
    budget: Budget | None = None
    filleted: bool = False
    #: The measured rubric of the GLB that shipped, and of the first
    #: export when a critique revised it (FR8).
    measured: dict[str, Any] | None = None
    measured_pre: dict[str, Any] | None = None
    critique: dict[str, Any] | None = None
    renders: dict[str, bytes] = field(default_factory=dict)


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
    critique: bool = False
    shading: bool = False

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
                lit=raw.get("lit") is True,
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


class BuiltPart(NamedTuple):
    """One part that ran in the sandbox, ready to export."""

    name: str
    brep: Path
    colour: str  # #RRGGBB
    #: A lit window: exported emissive (FR7).
    lit: bool = False
    #: The same part with its edges rounded (FR1), when a fillet fitted.
    filleted: Path | None = None
    fillet_mm: float = 0.0


_Part = BuiltPart

#: Where the shared texture set goes, relative to the GLBs.
TEXTURE_DIR = "textures"

# glTF sampler: linear, trilinear mips, repeat in both directions.
_SAMPLER = {"magFilter": 9729, "minFilter": 9987, "wrapS": 10497, "wrapT": 10497}
_BASISU = "KHR_texture_basisu"
_EMISSIVE_STRENGTH = "KHR_materials_emissive_strength"

#: Lit windows glow warm tungsten. virtualrow tone-maps with ACES, so a
#: strength above 1 still reads as lamplight at dusk, not as white.
LIT_EMISSIVE = (1.0, 0.78, 0.45)
LIT_EMISSIVE_STRENGTH = 2.0


#: The AO occluder is the model tessellated this many times coarser than
#: the export, at the coarsest angular step.
_AO_COARSEN = 4.0
_AO_ANGULAR = 0.5


class GlbSize(NamedTuple):
    raw: int
    gzip: int
    #: part name -> the texture it was given; a part missing here is flat.
    textured: dict[str, scenery_textures.TextureChoice]


@dataclass(frozen=True)
class Shading:
    """Bake per-vertex colour (FR2 jitter, FR3 AO) into ``COLOR_0``.

    *key* seeds the jitter (the model's slug), so a model keeps its
    shading across runs and two models do not share it.
    """

    key: str
    occlusion: bool = True


def _union_diagonal(bboxes: list[dict[str, float] | None]) -> float:
    boxes = [b for b in bboxes if b]
    if not boxes:
        return 1000.0
    lo = [min(b[f"{a}min"] for b in boxes) for a in "xyz"]
    hi = [max(b[f"{a}max"] for b in boxes) for a in "xyz"]
    return math.dist(lo, hi)


def _rgb(hex_colour: str) -> tuple[float, float, float]:
    r, g, b, _ = scenery_palette.rgba(hex_colour)
    return (r, g, b)


@dataclass
class _Tessellated:
    part: BuiltPart
    verts: np.ndarray[Any, np.dtype[np.float64]]
    faces: np.ndarray[Any, np.dtype[np.int64]]
    normals: np.ndarray[Any, np.dtype[np.float64]]
    uv: np.ndarray[Any, np.dtype[np.float64]] | None
    texture: scenery_textures.TextureChoice | None
    filleted: bool


def _write_coloured_glb(
    parts: list[BuiltPart],
    out: Path,
    linear: float,
    angular: float,
    textures: dict[str, scenery_textures.TextureChoice] | None = None,
    *,
    ktx2: bool = False,
    shading: Shading | None = None,
    use_fillets: bool = False,
) -> tuple[list[int], dict[str, scenery_textures.TextureChoice], list[_Tessellated]]:
    """One mesh per part, each with a PBR material, fully rough and
    non-metallic so the scene's lighting does the shading.

    A part named in *textures* gets ``TEXCOORD_0`` and a material that
    samples the shared texture set by uri (see :func:`_finish_gltf`); any
    part whose UVs cannot be made keeps its flat colour.

    Without *shading* a flat part's colour is its ``baseColorFactor`` --
    the same shape as virtualrow's flat kit GLBs. With it, every part's
    factor is white and the colour moves into ``COLOR_0``, scaled per
    vertex by the seeded jitter and the model's own ambient occlusion
    (:mod:`cad_mcp.scenery_shading`); a textured part's ``COLOR_0`` is the
    jitter and AO alone, modulating its texture.

    *use_fillets* exports each part's rounded B-rep where it has one.
    Returns the triangles per part, the parts that were textured and the
    meshes as exported.
    """
    import trimesh
    from trimesh.visual.material import PBRMaterial
    from trimesh.visual.texture import TextureVisuals

    from cad_mcp.render import load_and_tessellate

    textures = textures or {}
    applied: dict[str, scenery_textures.TextureChoice] = {}
    meshes: list[_Tessellated] = []
    for part in parts:
        filleted = use_fillets and part.filleted is not None
        brep = part.filleted if filleted and part.filleted is not None else part.brep
        verts, faces = load_and_tessellate(brep, linear, angular)
        mesh = trimesh.Trimesh(vertices=verts, faces=faces, process=False)
        mesh.fix_normals()
        choice = textures.get(part.name)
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
                applied[part.name] = choice
        meshes.append(
            _Tessellated(
                part=part,
                verts=np.asarray(mesh.vertices, dtype=np.float64),
                faces=np.asarray(mesh.faces, dtype=np.int64),
                normals=np.asarray(mesh.vertex_normals, dtype=np.float64),
                uv=uv,
                texture=choice if uv is not None else None,
                filleted=filleted,
            )
        )

    # AO for the whole model at once, against a coarse mesh of its
    # unrounded parts: occlusion is about where the masses are, not about
    # a fillet's facets, and ray cost grows with the occluder's triangles.
    occlusion: list[Any] = [None] * len(meshes)
    if shading is not None and shading.occlusion and meshes:
        coarse = [
            load_and_tessellate(m.part.brep, linear * _AO_COARSEN, _AO_ANGULAR)
            for m in meshes
        ]
        offsets = np.cumsum([0] + [len(v) for v, _ in coarse[:-1]])
        occ_v = np.vstack([v for v, _ in coarse])
        occ_f = np.vstack(
            [
                f.astype(np.int64) + off
                for (_, f), off in zip(coarse, offsets, strict=True)
            ]
        )
        light = scenery_shading.clustered_occlusion(
            np.vstack([m.verts for m in meshes]),
            np.vstack([m.normals for m in meshes]),
            occ_v,
            occ_f,
        )
        bounds = np.cumsum([len(m.verts) for m in meshes])[:-1]
        occlusion = list(np.split(light, bounds))

    scene = trimesh.Scene()
    for i, m in enumerate(meshes):
        part = m.part
        flat = m.uv is None
        material: dict[str, Any] = {
            "name": part.name,
            "baseColorFactor": (
                scenery_palette.rgba(part.colour)
                if flat and shading is None
                else [1.0, 1.0, 1.0, 1.0]
            ),
            "metallicFactor": 0.0,
            "roughnessFactor": 1.0,
        }
        if part.lit:
            material["emissiveFactor"] = list(LIT_EMISSIVE)
        mesh = trimesh.Trimesh(vertices=m.verts, faces=m.faces, process=False)
        mesh.visual = TextureVisuals(uv=m.uv, material=PBRMaterial(**material))
        if shading is not None:
            factors = scenery_shading.jitter(m.verts, shading.key, part.name)
            if occlusion[i] is not None:
                factors = factors * occlusion[i]
            base = _rgb(part.colour) if flat else (1.0, 1.0, 1.0)
            mesh.visual.vertex_attributes["color"] = scenery_shading.vertex_colours(
                base, factors
            )
        scene.add_geometry(mesh, geom_name=part.name, node_name=part.name)
    data = scene.export(file_type="glb")
    lit = {p.name for p in parts if p.lit}
    if applied or lit:
        data = _finish_gltf(data, applied, lit, ktx2=ktx2)
    out.write_bytes(data)
    return [len(m.faces) for m in meshes], applied, meshes


def _finish_gltf(
    glb: bytes,
    textured: dict[str, scenery_textures.TextureChoice],
    lit: set[str],
    *,
    ktx2: bool,
) -> bytes:
    """Rewrite the GLB's JSON chunk: link textures and mark lit windows.

    Each textured mesh's material points at the shared texture set by uri
    (``textures/<name>.png``), never embedded, so every model on a course
    shares one GPU texture. With *ktx2* the texture's ``KHR_texture_basisu``
    source is the ``.ktx2`` and the PNG stays as the plain ``source``, the
    extension's own fallback, so the extension is used but not required.

    Each lit mesh's material gets ``KHR_materials_emissive_strength`` on
    top of its emissive factor; a viewer without the extension still shows
    the factor at strength 1. Only the JSON chunk changes; the binary
    chunk is copied as it is.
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

    def used(extension: str) -> None:
        names = gltf.setdefault("extensionsUsed", [])
        if extension not in names:
            names.append(extension)

    materials: list[dict[str, Any]] = gltf.setdefault("materials", [])
    for mesh in gltf.get("meshes", []):
        name = mesh.get("name")
        choice = textured.get(name)
        if choice is None and name not in lit:
            continue
        for prim in mesh["primitives"]:
            # A fresh material per mesh: the exporter may share one
            # between parts whose materials happened to match.
            material = json.loads(json.dumps(materials[prim["material"]]))
            if choice is not None:
                pbr = material.setdefault("pbrMetallicRoughness", {})
                pbr["baseColorFactor"] = [1.0, 1.0, 1.0, 1.0]
                pbr["baseColorTexture"] = {"index": texture(choice.texture)}
                material["normalTexture"] = {
                    "index": texture(f"{choice.texture}_normal")
                }
            if name in lit:
                material["emissiveFactor"] = list(LIT_EMISSIVE)
                material.setdefault("extensions", {})[_EMISSIVE_STRENGTH] = {
                    "emissiveStrength": LIT_EMISSIVE_STRENGTH
                }
                used(_EMISSIVE_STRENGTH)
            materials.append(material)
            prim["material"] = len(materials) - 1

    if textures:
        gltf["samplers"] = [_SAMPLER]
        gltf["images"] = images
        gltf["textures"] = textures
        if ktx2:
            used(_BASISU)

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
    #: Whether the rounded B-reps (FR1) made it under the cap.
    filleted: bool = False
    #: The meshes as exported, for the rubric and the critique render.
    meshes: list[_Tessellated] = field(default_factory=list, repr=False)

    def tessellation(self) -> dict[str, float]:
        """The tolerances actually used, for ``report.json``."""
        return {
            "linearFraction": self.fraction,
            "linearMm": _r(self.linear_mm),
            "angularRad": self.angular_rad,
            "ladderStep": self.step,
        }


def _glb_for(
    parts: list[BuiltPart],
    bboxes: list[dict[str, float] | None],
    out: Path,
    *,
    gzip_cap: int = GZIP_CAP_BYTES,
    raw_cap: int | None = None,
    ladder: tuple[tuple[float, float], ...] | None = None,
    textures: dict[str, scenery_textures.TextureChoice] | None = None,
    ktx2: bool = False,
    shading: Shading | None = None,
) -> GlbWritten:
    """Export *parts* to one GLB at *out* within the size budget.

    Tessellation is relative to the whole model's size. Tries each
    ``(fraction, angular)`` step of *ladder* (default: the default
    preset's) in turn and keeps the first GLB within *gzip_cap* (and
    *raw_cap*, the on-disk size, when given); raises ``ValueError`` when
    even the coarsest is too big. A finer preset therefore never breaks
    a budget: it just falls further down the ladder. The caps measure
    the GLB alone: UVs and vertex colours count, the shared textures it
    references do not.

    When any part has a rounded B-rep (FR1) the whole ladder is tried
    with the fillets first, then again without: a fillet is the first
    thing dropped to meet the cap, before the model is lost.
    """
    if ladder is None:
        ladder = detail.resolve_scenery(tail=TESS_TAIL).ladder
    diagonal = _union_diagonal(bboxes)
    passes = (True, False) if any(p.filleted for p in parts) else (False,)
    raw = gz = 0
    for use_fillets in passes:
        for step, (fraction, angular) in enumerate(ladder):
            linear = max(diagonal * fraction, _TESS_MIN_LINEAR_MM)
            triangles, applied, meshes = _write_coloured_glb(
                parts,
                out,
                linear,
                angular,
                textures,
                ktx2=ktx2,
                shading=shading,
                use_fillets=use_fillets,
            )
            data = out.read_bytes()
            raw = len(data)
            gz = len(gzip.compress(data, compresslevel=9, mtime=0))
            if gz <= gzip_cap and (raw_cap is None or raw <= raw_cap):
                return GlbWritten(
                    raw,
                    gz,
                    linear,
                    fraction,
                    angular,
                    step,
                    triangles,
                    applied,
                    filleted=use_fillets,
                    meshes=meshes,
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


def wants_fillet(role: str, part_name: str) -> bool:
    """FR1: every part of a hero landmark, and roof eaves and parapet
    copings on any model, get one edge-rounding pass."""
    return role.strip().lower() == HERO_ROLE or bool(_FILLET_PART_RE.search(part_name))


def _fillet(brep: Path, role: str, name: str) -> tuple[Path | None, float]:
    if not wants_fillet(role, name):
        return None, 0.0
    out = brep.with_name(f"{brep.stem}--fillet.brep")
    radius = geometry.fillet_edges(brep, out, FILLET_FRACTION)
    if radius <= 0 or not out.is_file():
        return None, 0.0
    return out, radius


@dataclass
class _BuiltModel:
    parts: list[BuiltPart]
    bboxes: list[dict[str, float] | None]
    repaired: bool = False


def _build_model(
    client: ModelClient,
    history: list[Message],
    plan: ModelPlan,
    parts: list[PartPlan],
    work: Path,
    tag: str,
    *,
    model: str,
    seed: int,
    repair: bool,
) -> _BuiltModel | str:
    """Run every part of *parts*, then round the edges that want it.

    Returns the built parts, or the first part's error text. *repair*
    gives each part one repair round (the plan); a revision (FR4) has
    none, because the revision *is* its one extra round.
    """
    built = _BuiltModel(parts=[], bboxes=[])
    for i, part in enumerate(parts):
        brep = work / f"{plan.slug}--{tag}{i}.brep"
        if repair:
            run = _build_part(client, history, plan, part, work, brep, model, seed)
            if isinstance(run, str):
                return run
            result, repaired = run
            built.repaired |= repaired
        else:
            result = _run_code(part.code, work, brep)
            if not result.ok:
                return f"{part.name}: {result.format_for_llm()}"
        filleted, radius = _fillet(brep, plan.role, part.name)
        built.parts.append(
            BuiltPart(part.name, brep, part.colour, part.lit, filleted, radius)
        )
        built.bboxes.append(result.bbox)
    return built


@dataclass(frozen=True)
class Budget:
    """FR6: where a model sits in the two-tier size budget."""

    tier: str
    gzip_cap: int
    tessellation: detail.SceneryTessellation


def budget_for(role: str, tess: detail.SceneryTessellation) -> Budget:
    """Hero landmarks get the run's detail and the 1 200 KB cap; every
    other role at most ``medium`` detail and the 500 KB cap, so triangles
    go where the eye lands. A run already coarser than ``medium`` keeps
    its own ladder for both tiers."""
    if role.strip().lower() == HERO_ROLE:
        return Budget("hero", HERO_GZIP_CAP_BYTES, tess)
    medium = detail.resolve_scenery(detail.LEGACY_PRESET, tail=TESS_TAIL)
    chosen = tess if tess.fraction >= medium.fraction else medium
    return Budget("standard", GZIP_CAP_BYTES, chosen)


def placement_seed(course_id: str, slug: str, seed: int) -> int:
    """FR5: a stable 32-bit seed per placement, for virtualrow to hash
    into per-instance hue, rotation and scale wobble."""
    digest = hashlib.blake2b(
        f"{course_id}\x00{slug}\x00{seed}".encode(), digest_size=4
    ).digest()
    return int.from_bytes(digest, "little")


def _render_png(written: GlbWritten) -> bytes:
    """The 4-view critique render of the meshes as exported."""
    from cad_mcp import render

    meshes = [
        render.PartMesh(
            verts=m.verts,
            faces=m.faces.astype(np.int32),
            color=_rgb(m.part.colour),
        )
        for m in written.meshes
    ]
    return render.render_assembly(meshes, render.DEFAULT_VIEWS, 800, 600)


def _measured(written: GlbWritten, role: str) -> dict[str, Any]:
    """The measured rubric of the model as authored.

    The authoring rules (FR7) are about what the model wrote, so a part
    that shipped rounded is measured from its unrounded B-rep: the fillet
    would otherwise count as a curved primitive and shave the overhang.
    """
    from cad_mcp.render import load_and_tessellate

    geometry_: list[scenery_rubric.PartGeometry] = []
    for m in written.meshes:
        verts: Any = m.verts
        faces: Any = m.faces
        if m.filleted:
            verts, faces = load_and_tessellate(
                m.part.brep, written.linear_mm, written.angular_rad
            )
        geometry_.append(
            scenery_rubric.PartGeometry(
                name=m.part.name,
                verts=np.asarray(verts, dtype=np.float64),
                faces=np.asarray(faces, dtype=np.int64),
                colour=m.part.colour,
                filleted=m.filleted,
                lit=m.part.lit,
            )
        )
    return scenery_rubric.measure(geometry_, role)


def _ask_with_render(
    client: ModelClient,
    history: list[Message],
    png: bytes,
    prompt: str,
    *,
    model: str,
    seed: int,
) -> dict[str, Any]:
    """One critique turn: the render, then the request. Returns the
    reply's JSON object; raises :class:`ModelError` when there is none."""
    message: Message = {
        "role": "user",
        "content": [
            image_block(base64.b64encode(png).decode("ascii")),
            text_block(prompt),
        ],
    }
    reply = _json_from_reply(
        client.complete([*history, message], model=model, seed=seed)
    )
    if not isinstance(reply, dict):
        raise ModelError("critique reply was not a JSON object")
    return reply


@dataclass
class _Export:
    """A model that fitted its budget, staged under the work directory."""

    built: _BuiltModel
    written: GlbWritten
    glb: Path
    parts: list[PartPlan]


def _export(
    plan: ModelPlan,
    parts: list[PartPlan],
    built: _BuiltModel,
    glb: Path,
    budget: Budget,
    *,
    textures: bool,
    result: GenerationResult,
    work: Path,
    encoder: scenery_textures.KtxEncoder | None,
    shading: bool,
) -> _Export | str:
    choices = _texture_choices(plan, parts) if textures else {}
    if choices and result.textures is None:
        result.textures = _texture_set(work / TEXTURE_DIR, encoder)
    try:
        written = _glb_for(
            built.parts,
            built.bboxes,
            glb,
            gzip_cap=budget.gzip_cap,
            ladder=budget.tessellation.ladder,
            textures=choices,
            ktx2=bool(result.textures and result.textures.ktx2),
            shading=Shading(plan.slug) if shading else None,
        )
    except ValueError as exc:
        return f"SizeCapExceeded: {exc}"
    except Exception as exc:  # a kernel failure in tessellation
        return f"ExportFailed: {type(exc).__name__}: {exc}"
    return _Export(built, written, glb, parts)


def _critique(
    client: ModelClient,
    history: list[Message],
    plan: ModelPlan,
    first: _Export,
    *,
    model: str,
    seed: int,
    revise: Any,
) -> tuple[_Export, dict[str, Any], dict[str, bytes]]:
    """FR4: show the model its render, take one revision, keep the better.

    *revise* builds and exports a revised parts list (or returns the
    error text). The revision replaces the original only when it builds
    and fits the same budget; otherwise the original ships and the report
    says why. Returns the export that ships, the critique record and the
    renders to save beside it (FR8).
    """
    pre_png = _render_png(first.written)
    renders = {"pre.png": pre_png}
    record: dict[str, Any] = {
        "status": "kept",
        "preScores": {},
        "postScores": None,
        "notes": None,
        "error": None,
    }
    try:
        reply = _ask_with_render(
            client,
            history,
            pre_png,
            scenery_rubric.critique_prompt(
                plan.slug, _measured(first.written, plan.role)
            ),
            model=model,
            seed=seed,
        )
    except ModelError as exc:
        record["status"] = "failed"
        record["error"] = f"CritiqueFailed: {exc}"
        return first, record, renders
    record["preScores"] = scenery_rubric.parse_scores(reply.get("scores"))
    notes = reply.get("notes")
    record["notes"] = str(notes).strip()[:500] if notes else None

    raw_parts = reply.get("parts")
    if not isinstance(raw_parts, list) or not raw_parts:
        return first, record, renders
    revised_parts = _parse_parts({"parts": raw_parts}, plan.slug, plan.role)
    revised = revise(revised_parts) if revised_parts else "NoParts: empty revision"
    if isinstance(revised, str):
        record["status"] = "revision-rejected"
        record["error"] = revised
        return first, record, renders

    post_png = _render_png(revised.written)
    renders["post.png"] = post_png
    record["status"] = "revised"
    try:
        graded = _ask_with_render(
            client,
            history,
            post_png,
            scenery_rubric.grade_prompt(plan.slug),
            model=model,
            seed=seed,
        )
    except ModelError as exc:
        record["error"] = f"GradeFailed: {exc}"
    else:
        record["postScores"] = scenery_rubric.parse_scores(graded.get("scores"))
    return revised, record, renders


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
    critique: bool = True,
    shading: bool = True,
) -> GenerationResult:
    """Run the whole pipeline and write the outputs into *out_dir*.

    *tessellation* defaults to the server-wide detail preset with this
    command's coarsening tail; it is the hero tier's, and the other roles
    use at most ``medium`` (:func:`budget_for`).

    With *textures*, walls, roofs and trunks are textured from the shared
    set (:mod:`cad_mcp.scenery_textures`), which is written to
    ``<out_dir>/textures/`` when any written model uses it. KTX2 needs
    the ``ktx`` CLI; without it the GLBs reference the PNGs alone.

    With *critique*, each exported model's 4-view render goes back to the
    model for one graded revise round (FR4), and the rubric and renders
    are saved under ``<out_dir>/critique/<slug>/`` (FR8). With *shading*,
    part colours are baked per vertex with jitter and AO (FR2, FR3).
    """
    tess = tessellation or detail.resolve_scenery(tail=TESS_TAIL)
    result = GenerationResult(
        course_id=course.id,
        model=model,
        seed=seed,
        max_models=max_models,
        llm_cad_sha=llm_cad_sha(),
        tessellation=tess.as_report(),
        critique=critique,
        shading=shading,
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
                seed=placement_seed(course.id, plan.slug, seed),
            )
            result.outcomes.append(outcome)
            try:
                outcome.placement = normalise_placement(
                    plan.placement, course.distance_m
                )
            except ValueError as exc:
                outcome.error = f"InvalidPlacement: {exc}"
                continue

            outcome.parts = _part_entries(plan.parts)
            if not plan.parts:
                outcome.error = "NoParts: the model entry had no usable parts"
                continue
            budget = budget_for(plan.role, tess)
            outcome.budget = budget

            def attempt(
                parts: list[PartPlan],
                tag: str,
                *,
                repair: bool,
                plan: ModelPlan = plan,
                budget: Budget = budget,
            ) -> _Export | str:
                built = _build_model(
                    client,
                    history,
                    plan,
                    parts,
                    work,
                    tag,
                    model=model,
                    seed=seed,
                    repair=repair,
                )
                if isinstance(built, str):
                    return built
                return _export(
                    plan,
                    parts,
                    built,
                    work / f"{plan.slug}--{tag}.glb",
                    budget,
                    textures=textures,
                    result=result,
                    work=work,
                    encoder=encoder,
                    shading=shading,
                )

            first = attempt(plan.parts, "", repair=True)
            if isinstance(first, str):
                outcome.error = first
                continue
            outcome.repaired = first.built.repaired
            shipped = first
            if critique:
                shipped, outcome.critique, outcome.renders = _critique(
                    client,
                    history,
                    plan,
                    first,
                    model=model,
                    seed=seed,
                    revise=lambda parts, attempt=attempt: attempt(
                        parts, "rev", repair=False
                    ),
                )
                if shipped is not first:
                    outcome.parts = _part_entries(shipped.parts)
                outcome.measured_pre = _measured(first.written, plan.role)
            _record_export(outcome, shipped, plan.role)
            filename = f"{plan.slug}.glb"
            staged[filename] = shipped.glb

        textures_dir = work / TEXTURE_DIR if result.textures else None
        _write_outputs(out_dir, result, staged, textures_dir=textures_dir)
    return result


def _part_entries(parts: list[PartPlan]) -> list[dict[str, Any]]:
    return [
        {
            "name": p.name,
            "colour": p.colour,
            "colourSource": p.colour_source,
            "texture": None,
            "uv": None,
            "lit": p.lit,
            "filletMm": None,
        }
        for p in parts
    ]


def _record_export(outcome: Outcome, shipped: _Export, role: str) -> None:
    written = shipped.written
    outcome.filename = f"{outcome.slug}.glb"
    outcome.glb_bytes = written.raw_bytes
    outcome.glb_gzip_bytes = written.gzip_bytes
    outcome.tessellation = written.tessellation()
    outcome.filleted = written.filleted
    outcome.measured = _measured(written, role)
    built = {p.name: p for p in shipped.built.parts}
    for entry, count in zip(outcome.parts, written.triangles, strict=True):
        entry["triangles"] = count
        part = built.get(entry["name"])
        if written.filleted and part is not None and part.filleted is not None:
            entry["filletMm"] = _r(part.fillet_mm)
        applied = written.textured.get(entry["name"])
        if applied is not None:
            entry["texture"] = applied.texture
            entry["uv"] = applied.projection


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


def _texture_choices(
    plan: ModelPlan, parts: list[PartPlan] | None = None
) -> dict[str, scenery_textures.TextureChoice]:
    """Part name -> texture for every part of *plan* that has one."""
    parts = plan.parts if parts is None else parts
    text = " ".join([plan.slug, plan.description, *(p.name for p in parts)])
    choices: dict[str, scenery_textures.TextureChoice] = {}
    for part in parts:
        choice = scenery_textures.choose(part.name, part.colour, text)
        if choice is not None:
            choices[part.name] = choice
    return choices


def _rubric_record(o: Outcome) -> dict[str, Any]:
    critique = o.critique or {}
    return {
        "modelId": o.model_id,
        "slug": o.slug,
        "role": o.role,
        "criteria": scenery_rubric.CRITERIA,
        "measured": o.measured,
        "measuredBeforeRevision": o.measured_pre,
        "graded": {
            "pre": critique.get("preScores"),
            "post": critique.get("postScores"),
            "preMean": scenery_rubric.mean_score(critique.get("preScores") or {}),
            "postMean": scenery_rubric.mean_score(critique.get("postScores") or {}),
        },
        "status": critique.get("status"),
        "notes": critique.get("notes"),
        "error": critique.get("error"),
        "renders": sorted(o.renders),
    }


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

    # FR8: the rubric and the renders it graded, beside the GLBs.
    critiqued = [o for o in result.written if o.critique is not None]
    if critiqued:
        root = safe_output_path(out_dir, CRITIQUE_DIR)
        root.mkdir(exist_ok=True)
        for o in critiqued:
            dest = safe_output_path(root, o.slug)
            dest.mkdir(exist_ok=True)
            for name, png in sorted(o.renders.items()):
                safe_output_path(dest, name).write_bytes(png)
            _write_json(safe_output_path(dest, "rubric.json"), _rubric_record(o))

    if result.written:
        placements = [
            {
                "modelId": o.model_id,
                "filename": o.filename,
                **(o.placement or {}),
                "seed": o.seed,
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
        "heroGzipCapBytes": HERO_GZIP_CAP_BYTES,
        "tessellation": result.tessellation,
        "shading": (
            {
                "attribute": "COLOR_0",
                "jitter": [scenery_shading.JITTER_MIN, scenery_shading.JITTER_MAX],
                "aoFloor": scenery_shading.AO_FLOOR,
                "aoReach": scenery_shading.AO_REACH,
            }
            if result.shading
            else None
        ),
        "critique": result.critique,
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
                "seed": o.seed,
                "budgetTier": o.budget.tier if o.budget else None,
                "detail": o.budget.tessellation.preset if o.budget else None,
                "gzipCapBytes": o.budget.gzip_cap if o.budget else None,
                "glbBytes": o.glb_bytes,
                "glbGzipBytes": o.glb_gzip_bytes,
                "repaired": o.repaired,
                "filleted": o.filleted,
                "tessellation": o.tessellation,
                "parts": o.parts,
                "rubric": (
                    {
                        "measured": o.measured,
                        "graded": _rubric_record(o)["graded"]
                        if o.critique is not None
                        else None,
                    }
                    if o.measured is not None
                    else None
                ),
                "critique": (
                    {
                        "status": o.critique.get("status"),
                        "error": o.critique.get("error"),
                        "dir": f"{CRITIQUE_DIR}/{o.slug}",
                    }
                    if o.critique is not None and o.filename
                    else None
                ),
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
