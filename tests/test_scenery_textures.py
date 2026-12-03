"""Shared scenery textures and UV projection (issue #45).

Fast tier: the textures are numpy, the UVs are numpy, and the KTX2
encoder is either a stand-in script or, when KhronosGroup's ``ktx`` CLI
is on PATH (CI installs it), the real thing.
"""

from __future__ import annotations

import hashlib
import json
import math
import shutil
import struct
from pathlib import Path

import numpy as np
import pytest

from cad_mcp import scenery_textures as st
from cad_mcp import scenery_uv

KTX2_MAGIC = b"\xabKTX 20\xbb\r\n\x1a\n"

FAKE_KTX = """\
#!/usr/bin/env python3
import sys
if "--version" in sys.argv:
    print("ktx version: fake-1.0")
    sys.exit(0)
with open(sys.argv[0] + ".log", "a") as log:
    log.write(" ".join(sys.argv[1:]) + "\\n")
src, dst = sys.argv[-2], sys.argv[-1]
with open(src, "rb") as f, open(dst, "wb") as g:
    g.write(b"\\xabKTX 20\\xbb\\r\\n\\x1a\\n" + f.read())
"""


@pytest.fixture
def fake_ktx(tmp_path: Path) -> Path:
    path = tmp_path / "bin" / "ktx"
    path.parent.mkdir()
    path.write_text(FAKE_KTX, encoding="utf-8")
    path.chmod(0o755)
    return path


# ----------------------------------------------------------------------
# The texture set
# ----------------------------------------------------------------------


def test_the_set_has_facades_roofs_and_four_bark_families() -> None:
    groups: dict[str, set[str]] = {}
    for spec in st.TEXTURES.values():
        groups.setdefault(spec.group, set()).add(spec.name)
    assert {"wall_brick", "wall_stone", "wall_render", "wall_clapboard"} <= groups[
        "facade"
    ]
    assert {"roof_slate", "roof_tile"} <= groups["roof"]
    assert groups["bark"] == {
        "bark_deciduous",
        "bark_coniferous",
        "bark_birch",
        "bark_palm",
    }


@pytest.mark.parametrize("name", sorted(st.TEXTURES))
def test_each_texture_is_deterministic_tileable_and_within_budget(name: str) -> None:
    spec = st.TEXTURES[name]
    img = st.albedo(name)
    assert img.dtype == np.uint8 and img.shape == (spec.size, spec.size, 3)
    assert np.array_equal(img, st.albedo(name))
    if spec.group in ("facade", "roof"):
        assert spec.size <= st.FACADE_MAX_PX

    # Seamless: the step across the wrap looks like a step somewhere
    # inside the tile (a mortar line is a big step, but so is every
    # other mortar line).
    f = img.astype(np.float64)
    for axis in (0, 1):
        steps = np.abs(np.diff(f, axis=axis)).mean(axis=(1 - axis, 2))
        wrap = np.abs(np.take(f, 0, axis=axis) - np.take(f, -1, axis=axis)).mean()
        assert wrap <= 1.2 * steps.max() + 1.0, axis

    # The average colour is the family's base hex, so a texture reads as
    # the same material as the flat colour it replaces.
    base = np.array(st.hex_rgb(spec.base))
    assert np.abs(f.reshape(-1, 3).mean(axis=0) - base).max() < 20

    normal = st.normal_map(name)
    assert normal.shape == img.shape and normal.dtype == np.uint8
    # Tangent-space: +Z (blue) dominates.
    assert normal[..., 2].mean() > 200


@pytest.mark.parametrize("name", st.BARK)
def test_bark_keeps_contrast_when_seen_from_ten_metres(name: str) -> None:
    """virtualrow #847 AC wants trunk luma variance at 10 m to be at least
    3x a flat trunk's. From 10 m a 2.5 m tile covers a few dozen pixels,
    so the variation has to survive a deep mip, not just mip 0."""
    img = st.albedo(name).astype(np.float64)
    luma = img @ np.array([0.2126, 0.7152, 0.0722])
    n = luma.shape[0] // 16
    mip = luma.reshape(16, n, 16, n).mean(axis=(1, 3))
    assert mip.std() >= 4.0


# ----------------------------------------------------------------------
# Choosing a texture for a part
# ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("part", "colour", "text", "expected"),
    [
        ("walls", "#C9BFA8", "clapboard boathouse", ("wall_clapboard", "planar")),
        ("brick-walls", "#9A9184", "", ("wall_brick", "planar")),
        ("facade", "#8B4A3A", "", ("wall_brick", "planar")),
        ("rendered-walls", "#C9BFA8", "", ("wall_render", "planar")),
        ("quay-wall", "#9A9184", "", ("wall_stone", "planar")),
        ("roof", "#4A3F35", "", ("roof_slate", "planar")),
        ("roof", "#9A4A32", "terracotta", ("roof_tile", "planar")),
        ("trunk", "#5A4A3A", "an oak tree", ("bark_deciduous", "cylindrical")),
        ("trunk", "#5A4A3A", "silver birch", ("bark_birch", "cylindrical")),
        ("trunks", "#5A4A3A", "scots pine stand", ("bark_coniferous", "cylindrical")),
        ("stem", "#5A4A3A", "date palm", ("bark_palm", "cylindrical")),
        ("windows", "#2A3A44", "", None),
        ("door", "#241E18", "", None),
        ("wall-trim", "#F0EDE4", "", None),
        ("canopy", "#3E6B32", "oak", None),
        ("post", "#4A3B2A", "", None),
        ("deck", "#B0ACA4", "", None),
    ],
)
def test_choose_texture(
    part: str, colour: str, text: str, expected: tuple[str, str] | None
) -> None:
    choice = st.choose(part, colour, text)
    assert (choice and (choice.texture, choice.projection)) == expected


# ----------------------------------------------------------------------
# UVs
# ----------------------------------------------------------------------


def _box(sx: float, sy: float, sz: float) -> tuple[np.ndarray, np.ndarray]:
    import trimesh

    m = trimesh.creation.box(extents=(sx, sy, sz))
    m.apply_translation((0, 0, sz / 2))
    return np.asarray(m.vertices), np.asarray(m.faces)


def _cylinder(r: float, h: float, sections: int = 32) -> tuple[np.ndarray, np.ndarray]:
    import trimesh

    m = trimesh.creation.cylinder(radius=r, height=h, sections=sections)
    m.apply_translation((0, 0, h / 2))
    return np.asarray(m.vertices), np.asarray(m.faces)


def test_planar_uvs_are_metres_over_tile_size_with_v_up_on_walls() -> None:
    verts, faces = _box(10000, 5000, 7500)  # mm
    v2, f2, uv = scenery_uv.planar(verts, faces)
    assert uv.shape == (len(v2), 2) and f2.shape == faces.shape
    # Same triangles, same positions.
    assert np.allclose(v2[f2], verts[faces])

    tile = st.TILE_METRES * 1000
    normals = np.cross(v2[f2[:, 1]] - v2[f2[:, 0]], v2[f2[:, 2]] - v2[f2[:, 0]])
    for i, n in enumerate(normals):
        n = n / np.linalg.norm(n)
        tri, tuv = v2[f2[i]], uv[f2[i]]
        # Distances in the plane map to UV distances / tile size.
        for a, b in ((0, 1), (1, 2), (0, 2)):
            assert np.linalg.norm(tuv[a] - tuv[b]) == pytest.approx(
                np.linalg.norm(tri[a] - tri[b]) / tile
            )
        if abs(n[2]) < 0.1:  # a wall: v is height
            assert np.allclose(tuv[:, 1], tri[:, 2] / tile)


def test_planar_handles_a_pitched_roof_without_stretch() -> None:
    # One 30-degree roof plane, 4 m up the slope.
    run, rise = 4000 * math.cos(math.radians(30)), 4000 * math.sin(math.radians(30))
    verts = np.array(
        [[0, 0, 0], [6000, 0, 0], [6000, run, rise], [0, run, rise]], float
    )
    faces = np.array([[0, 1, 2], [0, 2, 3]])
    _, _, uv = scenery_uv.planar(verts, faces)
    span = uv.max(axis=0) - uv.min(axis=0)
    assert span == pytest.approx([6000 / 2500, 4000 / 2500])


def test_cylindrical_uvs_wrap_the_trunk_and_run_up_it() -> None:
    r, h = 400.0, 5000.0
    verts, faces = _cylinder(r, h)
    v2, f2, uv = scenery_uv.cylindrical(verts, faces)
    assert np.allclose(v2[f2], verts[faces])
    tile = st.TILE_METRES * 1000

    side = (
        np.abs(np.cross(v2[f2[:, 1]] - v2[f2[:, 0]], v2[f2[:, 2]] - v2[f2[:, 0]])[:, 2])
        < 1e-6
    )
    side_uv = uv[f2[side]]
    span = side_uv.reshape(-1, 2).max(axis=0) - side_uv.reshape(-1, 2).min(axis=0)
    # A 32-gon's perimeter is a touch under the circle's.
    assert span[0] == pytest.approx(2 * math.pi * r / tile, rel=0.02)
    assert span[1] == pytest.approx(h / tile)
    # No side triangle straddles the seam.
    assert (np.ptp(side_uv[:, :, 0], axis=1) < 0.5 * span[0]).all()


def test_cylindrical_follows_a_leaning_branch() -> None:
    verts, faces = _cylinder(150.0, 3000.0)
    angle = math.radians(40)
    rot = np.array(
        [
            [1, 0, 0],
            [0, math.cos(angle), -math.sin(angle)],
            [0, math.sin(angle), math.cos(angle)],
        ]
    )
    _, _, uv = scenery_uv.cylindrical(verts @ rot.T, faces)
    assert np.ptp(uv[:, 1]) == pytest.approx(3000 / 2500, rel=0.02)


# ----------------------------------------------------------------------
# Writing the shared set
# ----------------------------------------------------------------------


def test_write_set_without_an_encoder_writes_pngs_and_the_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LLM_CAD_KTX", str(tmp_path / "missing"))
    monkeypatch.setenv("PATH", str(tmp_path))
    assert st.find_encoder() is None
    result = st.write_set(tmp_path / "textures", encoder=None)
    assert result.encoder is None and not result.ktx2

    manifest = json.loads((tmp_path / "textures" / "SOURCES.json").read_text())
    assert manifest["tileSizeMetres"] == st.TILE_METRES
    files = {t["file"]: t for t in manifest["textures"]}
    for name in st.TEXTURES:
        for suffix in ("", "_normal"):
            png = tmp_path / "textures" / f"{name}{suffix}.png"
            entry = files[png.name]
            assert entry["sha256"] == hashlib.sha256(png.read_bytes()).hexdigest()
            assert entry["licence"] == "CC0-1.0"
            assert entry["source"]
    assert not list((tmp_path / "textures").glob("*.ktx2"))


def test_write_set_is_byte_identical_across_runs(tmp_path: Path) -> None:
    a = st.write_set(tmp_path / "a", encoder=None)
    b = st.write_set(tmp_path / "b", encoder=None)
    assert a.files == b.files
    for name in a.files:
        assert (tmp_path / "a" / name).read_bytes() == (
            tmp_path / "b" / name
        ).read_bytes()


def test_write_set_encodes_uastc_mipmapped_ktx2(
    tmp_path: Path, fake_ktx: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LLM_CAD_KTX", str(fake_ktx))
    encoder = st.find_encoder()
    assert encoder is not None and encoder.version == "ktx version: fake-1.0"
    result = st.write_set(tmp_path / "t", encoder=encoder)
    assert result.ktx2
    for name in st.TEXTURES:
        assert (tmp_path / "t" / f"{name}.ktx2").read_bytes()[:12] == KTX2_MAGIC

    calls = Path(str(fake_ktx) + ".log").read_text().splitlines()
    albedo = next(c for c in calls if c.endswith("wall_brick.ktx2"))
    normal = next(c for c in calls if c.endswith("wall_brick_normal.ktx2"))
    for call in (albedo, normal):
        assert call.startswith("create ")
        assert "--encode uastc" in call
        assert "--generate-mipmap" in call
    assert "--format R8G8B8_SRGB" in albedo
    assert "--format R8G8B8_UNORM" in normal

    manifest = json.loads((tmp_path / "t" / "SOURCES.json").read_text())
    assert manifest["encoder"] == "ktx version: fake-1.0"
    assert manifest["budgets"]["barkKtx2Bytes"] > 0


def test_licence_fragment_credits_every_file(tmp_path: Path) -> None:
    st.write_set(tmp_path, encoder=None)
    text = (tmp_path / "LICENSES.md").read_text()
    for name in st.TEXTURES:
        assert f"`{name}.png`" in text
    assert "CC0-1.0" in text


@pytest.mark.skipif(shutil.which("ktx") is None, reason="KTX-Software not installed")
def test_real_encoder_writes_zstd_uastc_with_a_mip_chain(tmp_path: Path) -> None:
    encoder = st.find_encoder()
    assert encoder is not None
    result = st.write_set(tmp_path, encoder=encoder)
    bark = 0
    for name, spec in st.TEXTURES.items():
        for suffix in ("", "_normal"):
            data = (tmp_path / f"{name}{suffix}.ktx2").read_bytes()
            assert data[:12] == KTX2_MAGIC
            (
                vk_format,
                _type_size,
                width,
                height,
                _depth,
                _layers,
                _faces,
                levels,
                supercompression,
            ) = struct.unpack_from("<9I", data, 12)
            assert vk_format == 0  # VK_FORMAT_UNDEFINED: a Basis payload
            assert (width, height) == (spec.size, spec.size)
            assert levels == int(math.log2(spec.size)) + 1
            assert supercompression == 2  # Zstandard
            dfd_offset = struct.unpack_from("<I", data, 48)[0]
            colour_model = data[dfd_offset + 4 + 8]
            assert colour_model == 166  # KHR_DF_MODEL_UASTC
            if spec.group == "bark":
                bark += len(data)
    assert bark <= st.BARK_BUDGET_BYTES
    assert result.ktx2


# ----------------------------------------------------------------------
# CLI
# ----------------------------------------------------------------------


def test_generate_textures_writes_the_shared_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_ktx: Path
) -> None:
    from cad_mcp import cli

    monkeypatch.setenv("LLM_CAD_KTX", str(fake_ktx))
    out = tmp_path / "textures"
    assert cli.main(["generate-textures", "--out", str(out)]) == cli.EXIT_OK
    assert (out / "SOURCES.json").is_file()
    assert (out / "bark_birch.ktx2").is_file()

    assert (
        cli.main(["generate-textures", "--out", str(tmp_path / "p"), "--png-only"]) == 0
    )
    assert not list((tmp_path / "p").glob("*.ktx2"))


def test_generate_course_can_opt_out_of_textures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cad_mcp import cli, course_gen

    seen: dict[str, object] = {}

    def fake_generate(*args: object, **kwargs: object) -> course_gen.GenerationResult:
        seen.update(kwargs)
        return course_gen.GenerationResult("1", "m", 0, 1, "sha")

    monkeypatch.setattr(course_gen, "generate", fake_generate)
    course = Path(__file__).parent / "fixtures" / "rownative-course-1.json"
    argv = ["generate-course", "--course-json", str(course), "--out", str(tmp_path)]

    class Client:
        def complete(self, *a: object, **k: object) -> str:
            raise AssertionError("not called")

    cli.main([*argv, "--no-textures"], client=Client())  # type: ignore[arg-type]
    assert seen["textures"] is False
    cli.main(argv, client=Client())  # type: ignore[arg-type]
    assert seen["textures"] is True
