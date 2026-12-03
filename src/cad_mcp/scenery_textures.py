"""The shared scenery texture set (issue #45, virtualrow #846 / #847).

virtualrow's ``sceneryMesh`` pass can draw textured kit models: a
material's ``baseColorTexture`` (and ``normalTexture``) points at a
``.ktx2`` beside the GLB through ``KHR_texture_basisu``, with a sibling
``.png`` as the fallback. This module is the texture side of that:

* :data:`TEXTURES` -- facade (brick, stone, render, clapboard), roof
  (slate, clay tile) and bark (deciduous, coniferous, birch, palm)
  families. Each is an albedo and a tangent-space normal map, tileable,
  authored for a :data:`TILE_METRES` square so it repeats at a real
  scale. Facades and roofs are at most :data:`FACADE_MAX_PX` square
  (virtualrow's building budget); bark is 256 px so the four families'
  KTX2 files stay inside :data:`BARK_BUDGET_BYTES`.
* :func:`choose` -- which texture, and which UV projection, a generated
  part gets from its name, colour and the model's description, or None
  to keep its flat ``baseColorFactor``.
* :func:`write_set` -- writes the set once per output directory, as PNG
  and (when KhronosGroup's ``ktx`` CLI is available) KTX2 UASTC with a
  full mip chain and Zstandard supercompression, plus ``SOURCES.json``
  and a ``LICENSES.md`` fragment for virtualrow to credit.

Every texture is generated here, procedurally, from a fixed seed: no
download, nothing to attribute beyond this repository, and the files
are released CC0-1.0. The PNGs are byte-identical across runs. The KTX2
files are as deterministic as the pinned encoder.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import struct
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from typing import Any

import numpy as np
from numpy.typing import NDArray

from cad_mcp.paths import safe_output_path

#: Every texture covers a square this many metres on a side.
TILE_METRES = 2.5
#: virtualrow's per-texture building budget.
FACADE_MAX_PX = 512
#: virtualrow #847: the whole bark set, KTX2, albedo and normal maps.
BARK_BUDGET_BYTES = 1_000_000

LICENCE = "CC0-1.0"
AUTHOR = "llm-cad (MaximumTrainer/llm-cad)"

Image = NDArray[np.float64]
Recipe = Callable[[np.random.Generator, int], tuple[Image, Image]]


@dataclass(frozen=True)
class TextureSpec:
    name: str
    group: str  # facade | roof | bark
    size: int
    base: str  # #RRGGBB the texture averages to: the flat colour it replaces
    seed: int
    recipe: Recipe = field(repr=False)


@dataclass(frozen=True)
class TextureChoice:
    texture: str
    projection: str  # planar | cylindrical


# ----------------------------------------------------------------------
# Periodic building blocks. Everything is built from FFT-filtered noise
# and integer-period layouts, so every texture wraps without a seam.
# ----------------------------------------------------------------------


def hex_rgb(hex_colour: str) -> tuple[int, int, int]:
    h = hex_colour.lstrip("#")
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)


def _noise(
    rng: np.random.Generator, n: int, feature_px: float, stretch: float = 1.0
) -> Image:
    """Zero-mean, unit-std periodic noise with features about *feature_px*
    across and *feature_px* x *stretch* tall: > 1 for vertical bark
    fissures, < 1 for horizontal wood grain."""
    white = rng.standard_normal((n, n))
    fy = np.fft.fftfreq(n)[:, None] * stretch
    fx = np.fft.fftfreq(n)[None, :]
    gain = np.exp(-((fx**2 + fy**2) * (feature_px**2) * 2.0))
    out = np.real(np.fft.ifft2(np.fft.fft2(white) * gain))
    std = out.std()
    result: Image = (out - out.mean()) / (std if std > 0 else 1.0)
    return result


def _grid(n: int) -> tuple[Image, Image]:
    """Pixel-centre coordinates in [0, 1): (rows, cols)."""
    c = (np.arange(n) + 0.5) / n
    rows, cols = np.meshgrid(c, c, indexing="ij")
    return rows, cols


def _running_bond(
    n: int, courses: int, per_course: int, offset: float, joint_px: float
) -> tuple[NDArray[np.int64], Image, Image, Image]:
    """Unit ids, in-unit fractions (down, across) and a joint mask for a
    bond of *courses* rows of *per_course* units, alternate rows shifted
    by *offset* of a unit. *courses* is even so the bond wraps."""
    y, x = _grid(n)
    row_f = y * courses
    row = np.floor(row_f).astype(np.int64)
    down = row_f - row
    col_f = x * per_course + offset * (row % 2)
    col = np.floor(col_f).astype(np.int64) % per_course
    across = col_f - np.floor(col_f)
    joint_y = joint_px * courses / n
    joint_x = joint_px * per_course / n
    joint = ((down < joint_y) | (across < joint_x)).astype(np.float64)
    return row * per_course + col, down, across, joint


def _tint(
    rng: np.random.Generator, ids: NDArray[np.int64], count: int, spread: float
) -> Image:
    """A per-unit brightness offset, one draw per unit."""
    table = rng.normal(0.0, spread, size=count)
    out: Image = table[ids]
    return out


def _rgb(base: str, shade: Image) -> Image:
    """The base colour with *shade* (0-255 units) added to every channel."""
    return np.asarray(hex_rgb(base), dtype=np.float64)[None, None, :] + shade[..., None]


def _mix(a: Image, b: str, mask: Image) -> Image:
    colour = np.asarray(hex_rgb(b), dtype=np.float64)[None, None, :]
    out: Image = a * (1 - mask[..., None]) + colour * mask[..., None]
    return out


# ----------------------------------------------------------------------
# Recipes: (rng, size) -> (albedo 0-255 float RGB, height 0-1)
# ----------------------------------------------------------------------


def _brick(rng: np.random.Generator, n: int) -> tuple[Image, Image]:
    # UK stretcher bond: 34 courses of ~74 mm and 11 bricks of ~227 mm
    # (brick plus joint) per 2.5 m.
    ids, _, _, joint = _running_bond(
        n, courses=34, per_course=11, offset=0.5, joint_px=2.0
    )
    shade = _tint(rng, ids, 34 * 11, 14.0) + 6.0 * _noise(rng, n, 1.5)
    shade += 8.0 * _noise(rng, n, 60.0)  # weathering, visible from afar
    albedo = _mix(_rgb("#8B4A3A", shade), "#B8B0A0", joint)
    height = (1 - joint) * (0.85 + 0.05 * _noise(rng, n, 2.0))
    return albedo, height


def _stone(rng: np.random.Generator, n: int) -> tuple[Image, Image]:
    # Coursed ashlar: 10 courses of 250 mm, blocks of random length.
    courses = 10
    y, x = _grid(n)
    row = np.floor(y * courses).astype(np.int64)
    down = y * courses - row
    ids = np.zeros((n, n), dtype=np.int64)
    across_joint = np.zeros((n, n), dtype=bool)
    joint_px = 2.5
    next_id = 0
    for r in range(courses):
        cuts = np.cumsum(rng.uniform(0.12, 0.3, size=12))
        cuts = cuts[cuts < 1.0 - 0.08]
        cuts = np.sort((cuts + rng.uniform(0, 1)) % 1.0)
        rows = row == r
        xs = x[rows]
        block = np.searchsorted(cuts, xs) % len(cuts)
        ids[rows] = next_id + block
        dist = np.abs(xs[:, None] - cuts[None, :])
        dist = np.minimum(dist, 1 - dist).min(axis=1)
        across_joint[rows] = dist * n < joint_px / 2
        next_id += len(cuts)
    joint = ((down * n / courses < joint_px) | across_joint).astype(np.float64)
    shade = _tint(rng, ids, next_id, 10.0) + 7.0 * _noise(rng, n, 2.0)
    shade += 8.0 * _noise(rng, n, 50.0)
    albedo = _mix(_rgb("#9A9184", shade), "#7E776C", joint)
    height = (1 - joint) * (0.8 + 0.1 * _noise(rng, n, 4.0))
    return albedo, height


def _render(rng: np.random.Generator, n: int) -> tuple[Image, Image]:
    grain = _noise(rng, n, 1.2)
    stains = _noise(rng, n, 70.0)
    shade = 4.0 * grain + 10.0 * stains
    return _rgb("#E8E0D0", shade), 0.5 + 0.15 * grain


def _clapboard(rng: np.random.Generator, n: int) -> tuple[Image, Image]:
    # 12 boards per 2.5 m (~208 mm exposure); each lap throws a shadow
    # on the top of the board below it.
    boards = 12
    y, _ = _grid(n)
    row = np.floor(y * boards).astype(np.int64)
    down = y * boards - row
    grain = _noise(rng, n, 12.0, stretch=0.08)  # long along the board
    shade = _tint(rng, row, boards, 5.0) + 5.0 * grain + 6.0 * _noise(rng, n, 60.0)
    shade += 10.0 * down - 5.0  # lighter towards the lap edge
    shade -= 45.0 * (down < 0.1)
    return _rgb("#C9BFA8", shade), 0.2 + 0.8 * down


def _slate(rng: np.random.Generator, n: int) -> tuple[Image, Image]:
    ids, down, _, joint = _running_bond(
        n, courses=20, per_course=16, offset=0.5, joint_px=1.0
    )
    shade = _tint(rng, ids, 20 * 16, 9.0) + 5.0 * _noise(rng, n, 1.5)
    shade += 6.0 * _noise(rng, n, 60.0)
    shade += 14.0 * (down - 0.5)  # each slate's exposed tail catches light
    albedo = _mix(_rgb("#4A3F35", shade), "#2A241E", joint)
    return albedo, (1 - joint) * (0.3 + 0.7 * down)


def _clay_tile(rng: np.random.Generator, n: int) -> tuple[Image, Image]:
    ids, down, across, joint = _running_bond(
        n, courses=16, per_course=10, offset=0.0, joint_px=1.0
    )
    profile = np.sin(np.pi * across)  # pantile curve
    shade = _tint(rng, ids, 16 * 10, 10.0) + 4.0 * _noise(rng, n, 1.5)
    shade += 7.0 * _noise(rng, n, 60.0) + 24.0 * (profile - 0.6) + 8.0 * (down - 0.5)
    albedo = _mix(_rgb("#9A4A32", shade), "#4A2418", joint)
    return albedo, (1 - joint) * (0.2 + 0.8 * profile)


def _bark_deciduous(rng: np.random.Generator, n: int) -> tuple[Image, Image]:
    # Oak-like: dark vertical fissures between corky ridges, the ridges
    # broken up by short cross-checks.
    fissures = _noise(rng, n, 5.0, stretch=5.0) + 0.3 * _noise(rng, n, 3.0)
    fissure = np.clip(1.0 - np.abs(fissures) * 3.0, 0.0, 1.0)
    shade = -70.0 * fissure + 6.0 * _noise(rng, n, 1.0) + 12.0 * _noise(rng, n, 24.0)
    return _rgb("#5A4A3A", shade), 1.0 - fissure


def _voronoi_cracks(
    rng: np.random.Generator, n: int, cells: int
) -> tuple[NDArray[np.int64], Image]:
    """Periodic Voronoi: the nearest seed per pixel and the gap between the
    two nearest seeds (small along a crack), in pixels."""
    seeds = rng.uniform(0, 1, size=(cells, 2))
    y, x = _grid(n)
    dy = np.abs(y[..., None] - seeds[None, None, :, 0])
    dx = np.abs(x[..., None] - seeds[None, None, :, 1])
    dy = np.minimum(dy, 1 - dy) * 0.5  # plates are taller than wide
    dx = np.minimum(dx, 1 - dx)
    dist = np.hypot(dy, dx)
    order = np.argsort(dist, axis=-1)
    nearest = order[..., 0]
    d0 = np.take_along_axis(dist, order[..., :1], axis=-1)[..., 0]
    d1 = np.take_along_axis(dist, order[..., 1:2], axis=-1)[..., 0]
    return nearest.astype(np.int64), (d1 - d0) * n


def _bark_coniferous(rng: np.random.Generator, n: int) -> tuple[Image, Image]:
    # Pine-like: flaky plates split by dark cracks.
    plate, gap = _voronoi_cracks(rng, n, cells=70)
    crack = np.clip(1.0 - gap / 3.0, 0.0, 1.0)
    shade = _tint(rng, plate, 70, 14.0) + 5.0 * _noise(rng, n, 1.0)
    shade += 14.0 * _noise(rng, n, 24.0)
    albedo = _mix(_rgb("#6B4A35", shade), "#2E2018", crack)
    return albedo, 1.0 - crack


def _bark_birch(rng: np.random.Generator, n: int) -> tuple[Image, Image]:
    # Silver birch: pale bark, short dark horizontal lenticels and large
    # dark patches -- the patches are what keep contrast from 10 m.
    lenticel = (_noise(rng, n, 4.0, stretch=0.3) > 1.9).astype(np.float64)
    patch = np.clip((_noise(rng, n, 18.0) - 0.9) * 2.0, 0.0, 1.0)
    shade = 6.0 * _noise(rng, n, 1.0) + 6.0 * _noise(rng, n, 30.0)
    albedo = _mix(_rgb("#D8D4C8", shade), "#2A2622", np.maximum(lenticel * 0.85, patch))
    return albedo, 1.0 - 0.6 * np.maximum(lenticel, patch)


def _bark_palm(rng: np.random.Generator, n: int) -> tuple[Image, Image]:
    # Palm: horizontal leaf-scar rings, 20 per 2.5 m.
    y, _ = _grid(n)
    wobble = 0.08 * _noise(rng, n, 20.0)
    ring = np.abs(np.sin(np.pi * (y * 20 + wobble))) ** 6
    shade = (
        -40.0 * ring
        + 6.0 * _noise(rng, n, 1.0, stretch=0.3)
        + 16.0 * _noise(rng, n, 24.0)
    )
    return _rgb("#7A6A55", shade), 1.0 - ring


_SPECS = (
    TextureSpec("wall_brick", "facade", 512, "#8B4A3A", 4501, _brick),
    TextureSpec("wall_stone", "facade", 512, "#9A9184", 4502, _stone),
    TextureSpec("wall_render", "facade", 512, "#E8E0D0", 4503, _render),
    TextureSpec("wall_clapboard", "facade", 512, "#C9BFA8", 4504, _clapboard),
    TextureSpec("roof_slate", "roof", 512, "#4A3F35", 4505, _slate),
    TextureSpec("roof_tile", "roof", 512, "#9A4A32", 4506, _clay_tile),
    TextureSpec("bark_deciduous", "bark", 256, "#5A4A3A", 4507, _bark_deciduous),
    TextureSpec("bark_coniferous", "bark", 256, "#6B4A35", 4508, _bark_coniferous),
    TextureSpec("bark_birch", "bark", 256, "#D8D4C8", 4509, _bark_birch),
    TextureSpec("bark_palm", "bark", 256, "#7A6A55", 4510, _bark_palm),
)
TEXTURES: dict[str, TextureSpec] = {s.name: s for s in _SPECS}
BARK: tuple[str, ...] = tuple(s.name for s in _SPECS if s.group == "bark")


@cache
def _generated(name: str) -> tuple[NDArray[np.uint8], NDArray[np.uint8]]:
    spec = TEXTURES[name]
    albedo, height = spec.recipe(np.random.default_rng(spec.seed), spec.size)
    # Re-centre on the base colour so the texture reads, on average, as
    # the flat colour it replaces (and as the palette the model chose).
    base = np.asarray(hex_rgb(spec.base), dtype=np.float64)
    albedo = albedo + (base - albedo.reshape(-1, 3).mean(axis=0))
    rgb = np.clip(np.rint(albedo), 0, 255).astype(np.uint8)
    return rgb, _normals_from_height(height)


def albedo(name: str) -> NDArray[np.uint8]:
    """The texture's sRGB albedo, (size, size, 3) uint8."""
    return _generated(name)[0].copy()


def normal_map(name: str) -> NDArray[np.uint8]:
    """The texture's tangent-space normal map (OpenGL / glTF: +Y up)."""
    return _generated(name)[1].copy()


def _normals_from_height(height: Image, strength: float = 2.0) -> NDArray[np.uint8]:
    # Central differences with wrap-around, so the normal map tiles too.
    # Image rows run down while glTF's tangent-space +Y runs up the
    # texture, hence the sign on dy.
    dx = (np.roll(height, -1, axis=1) - np.roll(height, 1, axis=1)) / 2
    dy = (np.roll(height, 1, axis=0) - np.roll(height, -1, axis=0)) / 2
    n = np.stack([-strength * dx, -strength * dy, np.ones_like(height)], axis=-1)
    n /= np.linalg.norm(n, axis=-1, keepdims=True)
    out: NDArray[np.uint8] = np.clip(np.rint((n * 0.5 + 0.5) * 255), 0, 255).astype(
        np.uint8
    )
    return out


# ----------------------------------------------------------------------
# Choosing a texture for a part
# ----------------------------------------------------------------------

# Parts that are never wall, roof or bark however they are named.
_NOT_TEXTURED = re.compile(
    r"window|glaz|glass|door|opening|trim|cupola|balcon|balustrad|flag|sign|"
    r"gutter|frame|rail|pipe|vent|clock|leaf|leaves|foliage|canopy|crown"
)
_BARK_PART = re.compile(r"trunk|bark|bole|stem|branch|limb")
_ROOF_PART = re.compile(r"roof|slate|tiles|tiling|eaves")
_WALL_PART = re.compile(
    r"wall|facade|façade|gable|storey|building|house|tower|clapboard|siding|"
    r"weatherboard|brickwork|masonry"
)

_BIRCH = re.compile(r"\bbirch")
_PALM = re.compile(r"\bpalms?\b|coconut|\bdate\b")
_CONIFER = re.compile(
    r"pine|conifer|\bfirs?\b|spruce|cedar|larch|\byews?\b|cypress|redwood|"
    r"sequoia|hemlock|juniper"
)

# (pattern, texture), checked against the part name and then the model.
_WALL_MATERIALS = (
    (re.compile(r"brick"), "wall_brick"),
    (re.compile(r"render|stucco|plaster|whitewash"), "wall_render"),
    (
        re.compile(r"clapboard|siding|weatherboard|timber-clad|shiplap"),
        "wall_clapboard",
    ),
    (
        re.compile(r"stone|masonry|ashlar|quay|embankment|granite|limestone"),
        "wall_stone",
    ),
)
_ROOF_MATERIALS = (
    (re.compile(r"terracotta|clay|pantile|tiled"), "roof_tile"),
    (re.compile(r"slate"), "roof_slate"),
)


def _nearest(colour: str, names: tuple[str, ...]) -> str:
    rgb = np.asarray(hex_rgb(colour), dtype=np.float64)
    return min(
        names,
        key=lambda n: float(
            np.sum((np.asarray(hex_rgb(TEXTURES[n].base), dtype=np.float64) - rgb) ** 2)
        ),
    )


def _material(
    name: str, text: str, table: tuple[tuple[re.Pattern[str], str], ...]
) -> str | None:
    for source in (name, text):
        for pattern, texture in table:
            if pattern.search(source):
                return texture
    return None


def choose(part_name: str, colour: str, model_text: str = "") -> TextureChoice | None:
    """The texture and UV projection for one part, or None to stay flat.

    *part_name* decides whether a part is wall, roof or bark at all.
    The material then comes from the part name, else *model_text* (the
    model's slug, description and part names), else the texture whose
    average colour is nearest the part's resolved *colour*.
    """
    name = part_name.lower().replace("_", "-").replace(" ", "-")
    text = model_text.lower()
    if _NOT_TEXTURED.search(name):
        return None
    if _BARK_PART.search(name):
        both = f"{name} {text}"
        if _BIRCH.search(both):
            family = "bark_birch"
        elif _PALM.search(both):
            family = "bark_palm"
        elif _CONIFER.search(both):
            family = "bark_coniferous"
        else:
            family = "bark_deciduous"
        return TextureChoice(family, "cylindrical")
    if _ROOF_PART.search(name):
        texture = _material(name, text, _ROOF_MATERIALS) or _nearest(
            colour, ("roof_slate", "roof_tile")
        )
        return TextureChoice(texture, "planar")
    if _WALL_PART.search(name):
        texture = (
            _material(name, "", _WALL_MATERIALS)
            or _material("", text, _WALL_MATERIALS)
            or _nearest(colour, tuple(s.name for s in _SPECS if s.group == "facade"))
        )
        return TextureChoice(texture, "planar")
    return None


# ----------------------------------------------------------------------
# Encoding and writing the set
# ----------------------------------------------------------------------

#: Overrides the ``ktx`` binary found on PATH.
KTX_ENV = "LLM_CAD_KTX"


@dataclass(frozen=True)
class KtxEncoder:
    """KhronosGroup's ``ktx`` CLI (KTX-Software 4.3+)."""

    path: str
    version: str

    def encode(self, src: Path, dst: Path, *, srgb: bool) -> None:
        cmd = [
            self.path,
            "create",
            "--format",
            "R8G8B8_SRGB" if srgb else "R8G8B8_UNORM",
            "--encode",
            "uastc",
            "--uastc-quality",
            "2",
            "--zstd",
            "18",
            "--generate-mipmap",
            "--mipmap-wrap",
            "wrap",
            str(src),
            str(dst),
        ]
        done = subprocess.run(
            cmd, capture_output=True, text=True, timeout=300, check=False
        )
        if done.returncode != 0:
            raise RuntimeError(
                f"ktx create failed for {src.name} (exit {done.returncode}): "
                f"{done.stderr.strip()[:500]}"
            )


def find_encoder() -> KtxEncoder | None:
    """The ``ktx`` CLI from ``$LLM_CAD_KTX`` or PATH, or None."""
    configured = os.environ.get(KTX_ENV, "").strip()
    path = configured if configured else shutil.which("ktx")
    if not path or not os.path.isfile(path) or not os.access(path, os.X_OK):
        return None
    try:
        out = subprocess.run(
            [path, "--version"], capture_output=True, text=True, timeout=30, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0:
        return None
    version = (out.stdout.strip() or out.stderr.strip()).splitlines()
    return KtxEncoder(path=path, version=version[0] if version else "ktx")


@dataclass
class TextureSet:
    """What :func:`write_set` wrote, for ``report.json``."""

    files: list[str]
    ktx2: bool
    encoder: str | None
    manifest: dict[str, Any]
    #: Set by a caller that had to fall back from KTX2 to PNG only.
    warning: str | None = None


def _png(pixels: NDArray[np.uint8], *, srgb: bool) -> bytes:
    """A deterministic PNG: no timestamp, and the colour space stated (sRGB
    for albedo, linear gamma for normal maps) so encoders need not guess."""
    from PIL import Image as PILImage
    from PIL.PngImagePlugin import PngInfo

    info = PngInfo()
    if srgb:
        info.add(b"sRGB", b"\x00")  # perceptual rendering intent
    else:
        info.add(b"gAMA", struct.pack(">I", 100000))  # gamma 1.0: linear
    buf = io.BytesIO()
    PILImage.fromarray(pixels, mode="RGB").save(
        buf, format="PNG", pnginfo=info, compress_level=9
    )
    return buf.getvalue()


def write_set(out_dir: Path, encoder: KtxEncoder | None) -> TextureSet:
    """Write every texture into *out_dir* with its manifest and licence rows."""
    out_dir.mkdir(parents=True, exist_ok=True)
    entries: list[dict[str, Any]] = []
    bark_ktx2 = 0
    for spec in _SPECS:
        for suffix, pixels, srgb in (
            ("", albedo(spec.name), True),
            ("_normal", normal_map(spec.name), False),
        ):
            stem = f"{spec.name}{suffix}"
            png = safe_output_path(out_dir, f"{stem}.png")
            png.write_bytes(_png(pixels, srgb=srgb))
            files = [png]
            if encoder is not None:
                ktx2 = safe_output_path(out_dir, f"{stem}.ktx2")
                encoder.encode(png, ktx2, srgb=srgb)
                files.append(ktx2)
                if spec.group == "bark":
                    bark_ktx2 += ktx2.stat().st_size
            for path in files:
                data = path.read_bytes()
                entries.append(
                    {
                        "file": path.name,
                        "texture": spec.name,
                        "map": "albedo" if srgb else "normal",
                        "group": spec.group,
                        "width": spec.size,
                        "height": spec.size,
                        "bytes": len(data),
                        "sha256": hashlib.sha256(data).hexdigest(),
                        "licence": LICENCE,
                        "author": AUTHOR,
                        "source": _source(spec),
                    }
                )

    manifest: dict[str, Any] = {
        "tileSizeMetres": TILE_METRES,
        "encoder": encoder.version if encoder else None,
        "format": {
            "ktx2": (
                "UASTC, Zstandard level 18, full mip chain, via KHR_texture_basisu"
                if encoder
                else None
            ),
            "fallback": "PNG, sRGB albedo / linear normal",
        },
        "budgets": {
            "facadeMaxPx": FACADE_MAX_PX,
            "barkBudgetBytes": BARK_BUDGET_BYTES,
            "barkKtx2Bytes": bark_ktx2 if encoder else None,
        },
        "textures": entries,
    }
    _write_text(out_dir, "SOURCES.json", json.dumps(manifest, indent=2) + "\n")
    _write_text(out_dir, "LICENSES.md", licence_fragment(entries))
    names = sorted([e["file"] for e in entries] + ["LICENSES.md", "SOURCES.json"])
    return TextureSet(
        files=names,
        ktx2=encoder is not None,
        encoder=encoder.version if encoder else None,
        manifest=manifest,
    )


def _source(spec: TextureSpec) -> str:
    recipe = spec.recipe.__name__
    return f"procedural: cad_mcp.scenery_textures.{recipe} (seed {spec.seed})"


def licence_fragment(entries: list[dict[str, Any]]) -> str:
    """``LICENSES.md`` rows for virtualrow to credit the shared textures."""
    lines = [
        "<!-- llm-cad scenery textures: licence fragment -->",
        "| Files | Texture | Licence | Author / source |",
        "|---|---|---|---|",
    ]
    by_texture: dict[str, list[dict[str, Any]]] = {}
    for entry in entries:
        by_texture.setdefault(entry["texture"], []).append(entry)
    for texture, group in by_texture.items():
        files = ", ".join(f"`{e['file']}`" for e in group)
        lines.append(
            f"| {files} | {texture} ({group[0]['group']}) | {group[0]['licence']} | "
            f"{group[0]['author']}; {group[0]['source']} |"
        )
    return "\n".join(lines) + "\n"


def _write_text(out_dir: Path, name: str, text: str) -> None:
    safe_output_path(out_dir, name).write_text(text, encoding="utf-8", newline="\n")
