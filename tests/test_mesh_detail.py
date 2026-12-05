"""Mesh detail presets and tessellation overrides (issue #53).

Outside in: the acceptance criteria first (a course's cylinders are
visibly rounder by default and still inside the size budget), then the
MCP tool and CLI contracts, then the preset rules themselves.
"""
from __future__ import annotations

import json
import math
from itertools import pairwise
from pathlib import Path

import pytest

from cad_mcp import cli, session
from cad_mcp.server import mcp

from .envelope_helpers import flat, part_report

CYLINDER_CODE = """\
import cadquery as cq
result = cq.Workplane("XY").cylinder(40, 15)
"""


def _glb_triangles(path: Path) -> dict[str, int]:
    """Mesh name -> triangle count, read from the GLB's JSON chunk."""
    data = path.read_bytes()
    length = int.from_bytes(data[12:16], "little")
    gltf = json.loads(data[20 : 20 + length])
    counts: dict[str, int] = {}
    for mesh in gltf["meshes"]:
        counts[mesh["name"]] = sum(
            gltf["accessors"][p["indices"]]["count"] // 3
            for p in mesh["primitives"]
        )
    return counts


# ----------------------------------------------------------------------
# Ring 1: acceptance -- generate-course
# ----------------------------------------------------------------------


@pytest.fixture(scope="module")
def course_runs(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path]:
    from .test_generate_course import _run

    base = tmp_path_factory.mktemp("detail-course")
    assert _run(base / "default") == cli.EXIT_OK
    assert _run(base / "medium", None, "--detail", "medium") == cli.EXIT_OK
    return base / "default", base / "medium"


@pytest.mark.geometry
@pytest.mark.slow
def test_default_rounds_cylinders_and_stays_in_budget(
    course_runs: tuple[Path, Path],
) -> None:
    """With no settings the hero landmark gets ``high`` detail; every
    other role is held at ``medium`` by the two-tier budget (#57 FR6)."""
    import gzip

    default, medium = course_runs
    report = json.loads((default / "report.json").read_text())
    by_slug = {m["slug"]: m for m in report["models"]}
    hero = by_slug["lake-quinsig-boathouse"]
    assert (hero["budgetTier"], hero["detail"]) == ("hero", "high")
    assert hero["tessellation"]["angularRad"] == pytest.approx(0.2)
    # The reed bank is eight cylinders on the standard tier: the same
    # segments as an explicit --detail medium run, not 2.5x.
    reeds = by_slug["reed-bank"]
    assert (reeds["budgetTier"], reeds["detail"]) == ("standard", "medium")
    reeds_default = sum(_glb_triangles(default / "reed-bank.glb").values())
    reeds_medium = sum(_glb_triangles(medium / "reed-bank.glb").values())
    assert reeds_default == reeds_medium, (reeds_default, reeds_medium)

    for glb in default.glob("*.glb"):
        gz = len(gzip.compress(glb.read_bytes(), compresslevel=9, mtime=0))
        assert gz <= by_slug[glb.stem]["gzipCapBytes"], glb.name


@pytest.mark.geometry
@pytest.mark.slow
def test_report_records_preset_tolerances_and_triangles(
    course_runs: tuple[Path, Path],
) -> None:
    default, medium = course_runs
    report = json.loads((default / "report.json").read_text())
    assert report["tessellation"]["detail"] == "high"
    assert report["tessellation"]["angularRad"] == pytest.approx(0.2)
    for m in report["models"]:
        used = m["tessellation"]
        assert used["linearMm"] > 0 and used["angularRad"] > 0
        tris = _glb_triangles(default / m["filename"])
        assert {p["name"]: p["triangles"] for p in m["parts"]} == tris

    legacy = json.loads((medium / "report.json").read_text())
    assert legacy["tessellation"]["detail"] == "medium"
    assert legacy["tessellation"]["angularRad"] == pytest.approx(0.5)


@pytest.mark.geometry
@pytest.mark.slow
def test_mountain_kit_records_tessellation_per_lod(tmp_path: Path) -> None:
    from .test_generate_mountain_kit import StubClient
    from .test_generate_mountain_kit import _run as run_kit

    out = tmp_path / "kit"
    assert run_kit(out, StubClient(), "--only", "m01", "--detail", "ultra") == 0
    report = json.loads((out / "report.json").read_text())
    assert report["tessellation"]["detail"] == "ultra"
    (model,) = report["models"]
    for lod in ("lod0", "lod1"):
        assert model["tessellation"][lod]["angularRad"] > 0
        tris = _glb_triangles(out / model["files"][lod])
        assert {p["name"]: p["triangles"] for p in model["parts"][lod]} == tris


# ----------------------------------------------------------------------
# Ring 3: contracts -- the CLI
# ----------------------------------------------------------------------


@pytest.mark.parametrize("command", ["generate-course", "generate-mountain-kit"])
def test_cli_help_lists_detail_flags(
    command: str, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit):
        cli.main([command, "--help"])
    text = capsys.readouterr().out
    for flag in ("--detail", "--tess-linear", "--tess-angular"):
        assert flag in text, flag


def test_cli_rejects_an_unknown_preset(tmp_path: Path) -> None:
    with pytest.raises(SystemExit) as exc:
        cli.main(["generate-mountain-kit", "--out", str(tmp_path), "--detail", "max"])
    assert exc.value.code == cli.EXIT_USAGE


@pytest.mark.parametrize(
    "flags",
    [["--tess-angular", "0.001"], ["--tess-linear", "0.00001"]],
)
def test_cli_refuses_tolerances_that_explode_the_mesh(
    flags: list[str], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "out"
    code = cli.main(["generate-mountain-kit", "--out", str(out), "--stub", *flags])
    assert code == cli.EXIT_USAGE
    assert not out.exists()
    assert "Nothing was written" in capsys.readouterr().err


# ----------------------------------------------------------------------
# Ring 3: contracts -- the MCP tools
# ----------------------------------------------------------------------


@pytest.fixture
def _clean() -> None:
    session.cleanup_all()


async def _export_glb_triangles(args: dict[str, object]) -> int:
    payload = flat(await mcp.call_tool("export_model", {"format": "glb", **args}))
    assert payload["ok"], payload
    return sum(_glb_triangles(Path(payload["path"])).values())


@pytest.mark.geometry
@pytest.mark.anyio
@pytest.mark.usefixtures("_clean")
async def test_export_angular_tolerance_reaches_the_exporter() -> None:
    await mcp.call_tool("execute_cad", {"code": CYLINDER_CODE})
    medium = await _export_glb_triangles({"detail": "medium"})
    finer = await _export_glb_triangles(
        {"detail": "medium", "angular_tolerance": 0.05}
    )
    default = await _export_glb_triangles({})
    assert finer > medium
    assert default > medium


@pytest.mark.geometry
@pytest.mark.anyio
@pytest.mark.usefixtures("_clean")
async def test_export_reports_the_tessellation_used() -> None:
    await mcp.call_tool("execute_cad", {"code": CYLINDER_CODE})
    payload = flat(
        await mcp.call_tool(
            "export_model", {"format": "stl", "detail": "low", "tolerance": 0.3}
        )
    )
    assert payload["tessellation"] == {
        "detail": "low",
        "linear_mm": 0.3,
        "angular_rad": 0.2,
    }


@pytest.mark.geometry
@pytest.mark.anyio
@pytest.mark.usefixtures("_clean")
@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("export_model", {"format": "glb", "tolerance": 0.001}),
        ("export_model", {"format": "stl", "angular_tolerance": 0.001}),
        ("export_model", {"format": "stl", "detail": "insane"}),
        ("validate_mesh", {"angular_tolerance": 0.0}),
        ("validate_mesh", {"detail": "insane"}),
    ],
)
async def test_tools_refuse_bad_detail_with_a_structured_error(
    tool: str, args: dict[str, object], tmp_path: Path
) -> None:
    await mcp.call_tool("execute_cad", {"code": CYLINDER_CODE})
    payload = flat(await mcp.call_tool(tool, args))
    assert payload["ok"] is False
    assert payload["error_type"] == "DetailError"
    assert payload["hint"]
    assert not session.get_or_create().exports


@pytest.mark.geometry
@pytest.mark.anyio
@pytest.mark.usefixtures("_clean")
async def test_render_views_takes_detail() -> None:
    await mcp.call_tool("execute_cad", {"code": CYLINDER_CODE})
    bad = await mcp.call_tool("render_views", {"detail": "insane"})
    assert flat(bad)["error_type"] == "DetailError"

    good = await mcp.call_tool(
        "render_views", {"detail": "ultra", "angular_tolerance": 0.05}
    )
    assert any(b.type == "image" for b in good.content)
    assert "Detail: ultra" in text_of_last(good)


def text_of_last(result: object) -> str:
    texts = [b.text for b in result.content if b.type == "text"]  # type: ignore[attr-defined]
    return str(texts[-1])


@pytest.mark.geometry
@pytest.mark.anyio
@pytest.mark.usefixtures("_clean")
async def test_validate_mesh_uses_the_requested_detail() -> None:
    await mcp.call_tool("execute_cad", {"code": CYLINDER_CODE})
    low = part_report(await mcp.call_tool("validate_mesh", {"detail": "low"}))
    ultra = part_report(await mcp.call_tool("validate_mesh", {"detail": "ultra"}))
    assert ultra["triangle_count"] > low["triangle_count"]
    assert ultra["tessellation"]["detail"] == "ultra"
    # The bed tolerance follows the deflection actually used.
    assert ultra["overhangs"]["bed_tolerance_mm"] == pytest.approx(0.02 * 2)


@pytest.mark.anyio
async def test_gen_ai_mesh_polycount_follows_the_preset() -> None:
    """The default target_polycount comes from the preset; the cap is the
    sewing ceiling, since Meshy builds more than can be sewn."""
    import os
    from unittest.mock import AsyncMock, patch

    from cad_mcp.meshy import MeshyError

    with (
        patch.dict(os.environ, {"MESHY_API_KEY": "msy_test"}),
        patch("cad_mcp.tools.gen_ai_mesh.meshy") as mock_meshy,
    ):
        mock_meshy.create_preview = AsyncMock(
            side_effect=MeshyError(400, "stop", "test")
        )
        for detail_name, expected in (("medium", 4000), ("ultra", 20000)):
            await mcp.call_tool(
                "gen_ai_mesh", {"prompt": "a pawn", "detail": detail_name}
            )
            kwargs = mock_meshy.create_preview.call_args.kwargs
            assert kwargs["target_polycount"] == expected

    over = flat(
        await mcp.call_tool(
            "gen_ai_mesh", {"prompt": "a pawn", "target_polycount": 20001}
        )
    )
    assert over["ok"] is False


@pytest.mark.anyio
async def test_meshy_is_asked_to_remesh_so_the_polycount_applies() -> None:
    """Meshy ignores target_polycount unless should_remesh is set."""
    import httpx

    from cad_mcp import meshy

    sent: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return httpx.Response(202, json={"result": "task-1"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        await meshy.create_preview(
            client, "key", prompt="a pawn", target_polycount=10000
        )
    assert sent[0]["should_remesh"] is True
    assert sent[0]["target_polycount"] == 10000


# ----------------------------------------------------------------------
# Ring 4: the preset rules
# ----------------------------------------------------------------------


@pytest.fixture
def no_detail_env(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    for name in ("CAD_MCP_DETAIL", "CAD_MCP_TESS_LINEAR", "CAD_MCP_TESS_ANGULAR"):
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


def test_medium_is_the_old_fixed_tolerance(no_detail_env: pytest.MonkeyPatch) -> None:
    from cad_mcp import detail

    medium = detail.resolve("medium")
    assert (medium.linear, medium.angular) == (0.1, 0.1)


def test_default_is_high_and_finer_than_medium(
    no_detail_env: pytest.MonkeyPatch,
) -> None:
    from cad_mcp import detail

    default = detail.resolve()
    medium = detail.resolve("medium")
    assert default.preset == "high"
    assert default.linear < medium.linear
    assert default.angular < medium.angular


def test_presets_get_finer_in_order(no_detail_env: pytest.MonkeyPatch) -> None:
    from cad_mcp import detail

    resolved = [detail.resolve(p) for p in detail.PRESETS]
    for coarse, fine in pairwise(resolved):
        assert fine.linear < coarse.linear
        assert fine.angular < coarse.angular
    polys = [detail.target_polycount(p) for p in detail.PRESETS]
    assert polys == sorted(polys)
    assert detail.target_polycount("medium") == 4000


def test_precedence(no_detail_env: pytest.MonkeyPatch) -> None:
    from cad_mcp import detail

    no_detail_env.setenv("CAD_MCP_DETAIL", "low")
    assert detail.resolve().preset == "low"

    no_detail_env.setenv("CAD_MCP_TESS_ANGULAR", "0.07")
    assert detail.resolve().angular == 0.07
    # A preset the caller names beats the server-wide overrides, so
    # detail="medium" always means the old output.
    assert detail.resolve("medium").angular == 0.1
    # An explicit value beats everything.
    assert detail.resolve("medium", angular_tolerance=0.3).angular == 0.3
    assert detail.resolve("medium", tolerance=0.5).linear == 0.5


@pytest.mark.parametrize(
    "kwargs",
    [
        {"tolerance": 0.005},
        {"angular_tolerance": 0.01},
        {"angular_tolerance": 30.0},  # degrees, not radians
        {"detail": "extreme"},
    ],
)
def test_guard_rails(
    kwargs: dict[str, object], no_detail_env: pytest.MonkeyPatch
) -> None:
    from cad_mcp import detail

    with pytest.raises(detail.DetailError) as exc:
        detail.resolve(**kwargs)  # type: ignore[arg-type]
    assert exc.value.hint


def test_bad_env_is_a_structured_error(no_detail_env: pytest.MonkeyPatch) -> None:
    from cad_mcp import detail

    no_detail_env.setenv("CAD_MCP_DETAIL", "potato")
    with pytest.raises(detail.DetailError):
        detail.resolve()
    no_detail_env.setenv("CAD_MCP_DETAIL", "high")
    no_detail_env.setenv("CAD_MCP_TESS_LINEAR", "fine")
    with pytest.raises(detail.DetailError):
        detail.resolve()


def test_medium_scenery_ladder_is_the_old_one(
    no_detail_env: pytest.MonkeyPatch,
) -> None:
    from cad_mcp import course_gen, detail, mountain_kit

    course = detail.resolve_scenery("medium", tail=course_gen.TESS_TAIL)
    assert course.ladder == ((0.002, 0.5), (0.008, 0.5))
    kit = detail.resolve_scenery("medium", tail=mountain_kit.TESS_TAIL)
    assert kit.ladder == ((0.002, 0.5), (0.008, 0.5), (0.02, 0.5))


@pytest.mark.parametrize("preset", ["low", "medium", "high", "ultra"])
def test_scenery_ladder_only_ever_coarsens(
    preset: str, no_detail_env: pytest.MonkeyPatch
) -> None:
    from cad_mcp import detail

    ladder = detail.resolve_scenery(preset, tail=(0.008, 0.02)).ladder
    for (f0, a0), (f1, a1) in pairwise(ladder):
        assert f1 >= f0 and a1 >= a0 and (f1, a1) != (f0, a0)
    # Every ladder ends at least as coarse as the old coarsest step, so a
    # higher preset never fails a budget the old code met.
    assert ladder[-1][0] >= 0.02


def test_high_scenery_rounds_a_cylinder_2_5x(
    no_detail_env: pytest.MonkeyPatch,
) -> None:
    from cad_mcp import detail

    high = detail.resolve_scenery()
    medium = detail.resolve_scenery("medium")
    segments = math.ceil(2 * math.pi / high.angular)
    assert segments >= 2.5 * math.ceil(2 * math.pi / medium.angular) - 1


def test_explicit_scenery_overrides_win(no_detail_env: pytest.MonkeyPatch) -> None:
    from cad_mcp import detail

    s = detail.resolve_scenery("low", fraction=0.0005, angular=0.15, tail=(0.008,))
    assert s.ladder[0] == (0.0005, 0.15)
    with pytest.raises(detail.DetailError):
        detail.resolve_scenery(fraction=0.00001)
