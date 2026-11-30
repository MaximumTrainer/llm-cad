"""``llm-cad generate-mountain-kit`` (SPEC 10.6, issue #46).

The model is stubbed except in the one live test, which is gated on
``LLM_CAD_MODEL_API_KEY`` (AC2). As in ``test_generate_course.py`` the
point is everything after the reply: the bundle, the seeds, sandboxing,
both LODs, the kit budgets, the report and the licence fragment.
"""

from __future__ import annotations

import gzip
import json
import os
import struct
from pathlib import Path
from typing import Any

import pytest

from cad_mcp import cli, mountain_kit
from cad_mcp.llm_client import API_KEY_ENV, Message, ModelError

ALL_IDS = [f"m0{i}" for i in range(1, 10)]
ALL_FILES = sorted([f"{i}.glb" for i in ALL_IDS] + [f"{i}.lod1.glb" for i in ALL_IDS])

# A seeded skyline on the XZ plane, the shape the system prompt asks for.
RIDGE = """\
rng = random.Random(SEED)
xs = numpy.linspace(-750000, 750000, 40)
jitter = numpy.array([rng.uniform(0, 60000) for _ in xs])
zs = 300000 + 200000 * numpy.sin(xs / 300000) + jitter
pts = [(-750000, 0)] + [(float(x), float(z)) for x, z in zip(xs, zs)] + [(750000, 0)]
result = cq.Workplane("XZ").polyline(pts).close().extrude(200000)
"""
SNOW = """\
result = (
    cq.Workplane("XZ")
    .polyline([(-80000, 420000), (80000, 420000), (0, 560000)])
    .close().extrude(20000).translate((0, 5000, 0))
)
"""
SILHOUETTE = """\
rng = random.Random(SEED)
xs = numpy.linspace(-750000, 750000, 40)
jitter = numpy.array([rng.uniform(0, 60000) for _ in xs])
zs = 300000 + 200000 * numpy.sin(xs / 300000) + jitter
pts = [(-750000, 0)] + [(float(x), float(z)) for x, z in zip(xs, zs)] + [(750000, 0)]
result = cq.Workplane("XZ").polyline(pts).close().extrude(100000)
"""
# Deliberately broken (a 2-D box): the repair round must fix it.
BROKEN = 'result = cq.Workplane("XY").box(1000, 1000)\n'

REPLY: dict[str, Any] = {
    "lod0": [
        {"name": "main-ridge", "colour": "#8a8580", "code": RIDGE},
        {"name": "snow-cap", "code": SNOW},  # no colour: palette keyword
    ],
    "lod1": [{"name": "silhouette", "code": BROKEN}],  # no keyword: recipe default
}


class StubClient:
    def __init__(self, reply: dict[str, Any] | str = REPLY) -> None:
        self.reply = reply
        self.calls: list[tuple[list[Message], str, int]] = []

    def complete(self, messages: list[Message], *, model: str, seed: int) -> str:
        self.calls.append((messages, model, seed))
        if "failed in the sandbox" in messages[-1]["content"]:
            return json.dumps({"code": SILHOUETTE})
        return self.reply if isinstance(self.reply, str) else json.dumps(self.reply)


def _run(out: Path, client: StubClient | None, *extra: str) -> int:
    return cli.main(["generate-mountain-kit", "--out", str(out), *extra], client=client)


# ----------------------------------------------------------------------
# Fast tier: bundle, CLI, stub
# ----------------------------------------------------------------------


def test_bundle_has_nine_complete_recipes() -> None:
    bundle = mountain_kit.load_bundle()
    assert bundle.ids == tuple(ALL_IDS)
    names = [r.name for r in bundle.recipes]
    assert names == [
        "Alpine granite",
        "Rockies conifer",
        "Scottish highland",
        "Scandinavian fjord",
        "Appalachian haze",
        "Mediterranean sun-bleached",
        "Volcanic cone",
        "South-west mesa",
        "UK rolling moor",
    ]
    for r in bundle.recipes:
        assert r.palette
        assert all(h.startswith("#") and len(h) == 7 for _, h in r.palette)
        assert r.width_m[0] >= 1000 and r.width_m[1] <= 2000
        assert r.silhouette
    assert "{lod" not in bundle.system_prompt
    assert "1 000-2 000 m wide" in bundle.system_prompt
    assert bundle.licence in ("CC0-1.0", "CC-BY-4.0")


def test_help_lists_every_flag(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        cli.main(["generate-mountain-kit", "--help"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    for flag in ("--out", "--model", "--seed", "--only", "--stub"):
        assert flag in out


def test_model_seed_is_a_stable_hash_of_the_id() -> None:
    seed = mountain_kit.model_seed
    assert seed(0, "m01") == seed(0, "m01")
    assert seed(0, "m01") != seed(0, "m02")
    assert seed(0, "m01") != seed(1, "m01")
    # Pinned: a change here changes every silhouette in the kit.
    assert seed(0, "m01") == 0x7FFFFFFF & int(
        __import__("hashlib").sha256(b"0:m01").hexdigest()[:8], 16
    )
    assert all(0 <= seed(s, i) < 2**31 for s in (0, 7, -3) for i in ALL_IDS)


def test_stub_writes_eighteen_valid_glbs(tmp_path: Path) -> None:
    """AC1: offline, no key, 18 GLBs."""
    out = tmp_path / "out"
    assert _run(out, None, "--stub") == cli.EXIT_OK
    names = sorted(p.name for p in out.iterdir())
    assert names == sorted([*ALL_FILES, "LICENSES.md", "report.json"])
    for name in ALL_FILES:
        data = (out / name).read_bytes()
        magic, version, total = struct.unpack("<4sII", data[:12])
        assert (magic, version, total) == (b"glTF", 2, len(data))
        length, kind = struct.unpack("<I4s", data[12:20])
        assert kind == b"JSON"
        assert json.loads(data[20 : 20 + length])["asset"]["version"] == "2.0"
    report = json.loads((out / "report.json").read_text())
    assert report["stub"] is True and report["failures"] == []
    licences = (out / "LICENSES.md").read_text()
    assert licences.count("| `m0") == 9 and "CC0-1.0" in licences


def test_stub_is_byte_identical_across_runs(tmp_path: Path) -> None:
    _run(tmp_path / "a", None, "--stub")
    _run(tmp_path / "b", None, "--stub")
    for name in (*ALL_FILES, "LICENSES.md"):
        a, b = (tmp_path / run / name for run in ("a", "b"))
        assert a.read_bytes() == b.read_bytes(), name


def test_only_writes_just_those_models(tmp_path: Path) -> None:
    """AC3."""
    out = tmp_path / "out"
    assert _run(out, None, "--stub", "--only", "m01,m02") == cli.EXIT_OK
    assert sorted(p.name for p in out.glob("*.glb")) == [
        "m01.glb",
        "m01.lod1.glb",
        "m02.glb",
        "m02.lod1.glb",
    ]
    report = json.loads((out / "report.json").read_text())
    assert [m["id"] for m in report["models"]] == ["m01", "m02"]
    # A subset keeps each model's seed.
    assert report["models"][1]["seed"] == mountain_kit.model_seed(0, "m02")


def test_unknown_only_id_exits_2_and_writes_nothing(tmp_path: Path) -> None:
    out = tmp_path / "out"
    assert _run(out, None, "--stub", "--only", "m01,m10") == cli.EXIT_USAGE
    assert not out.exists()


def test_without_api_key_fails_fast_and_writes_nothing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """AC4: the same behaviour as generate-course."""
    monkeypatch.delenv(API_KEY_ENV, raising=False)
    out = tmp_path / "out"
    assert _run(out, None) == cli.EXIT_USAGE
    assert not out.exists()
    assert API_KEY_ENV in capsys.readouterr().err


def test_recipe_prompt_carries_seed_palette_and_note() -> None:
    recipe = mountain_kit.load_bundle().recipes[0]
    prompt = mountain_kit.recipe_prompt(recipe, 1234)
    assert "SEED = 1234" in prompt
    assert recipe.palette[0][1] in prompt
    assert recipe.silhouette in prompt


def test_parse_reply_resolves_colours_and_needs_both_lods() -> None:
    recipe = mountain_kit.load_bundle().recipes[0]  # m01: granite, shadow-rock, snow
    lods = mountain_kit.parse_reply(json.dumps(REPLY), recipe)
    assert [(p.name, p.colour, p.colour_source) for p in lods["lod0"]] == [
        ("main-ridge", "#8A8580", "model"),
        ("snow-cap", "#EEF1F4", "part-name"),
    ]
    lod1 = [(p.colour, p.colour_source) for p in lods["lod1"]]
    assert lod1 == [("#8A8580", "recipe")]
    with pytest.raises(ModelError):
        mountain_kit.parse_reply(json.dumps({"lod0": REPLY["lod0"]}), recipe)


def test_unusable_reply_exits_1_with_a_report(tmp_path: Path) -> None:
    out = tmp_path / "out"
    client = StubClient("no.")
    assert _run(out, client, "--only", "m01") == cli.EXIT_NOTHING_USABLE
    assert not list(out.glob("*.glb"))
    report = json.loads((out / "report.json").read_text())
    assert report["failures"][0]["id"] == "m01"
    assert "PlanFailed" in report["failures"][0]["error"]


# ----------------------------------------------------------------------
# Full pipeline: real sandbox and tessellation, stubbed model
# ----------------------------------------------------------------------


@pytest.fixture(scope="module")
def two_runs(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path, StubClient]:
    base = tmp_path_factory.mktemp("mountain-kit")
    client = StubClient()
    args = ("--only", "m01", "--model", "stub/model-1", "--seed", "7")
    assert _run(base / "a", client, *args) == cli.EXIT_OK
    assert _run(base / "b", StubClient(), *args) == cli.EXIT_OK
    return base / "a", base / "b", client


@pytest.mark.geometry
@pytest.mark.slow
def test_writes_both_lods_within_the_kit_budgets(
    two_runs: tuple[Path, Path, StubClient],
) -> None:
    out, _, client = two_runs
    assert sorted(p.name for p in out.iterdir()) == [
        "LICENSES.md",
        "m01.glb",
        "m01.lod1.glb",
        "report.json",
    ]
    lod0 = (out / "m01.glb").read_bytes()
    lod1 = (out / "m01.lod1.glb").read_bytes()
    assert lod0[:4] == lod1[:4] == b"glTF"
    assert len(lod0) <= mountain_kit.LOD0_RAW_CAP_BYTES
    assert len(gzip.compress(lod0, mtime=0)) <= mountain_kit.LOD0_GZIP_CAP_BYTES
    assert len(lod1) <= mountain_kit.LOD1_RAW_CAP_BYTES

    report = json.loads((out / "report.json").read_text())
    (m01,) = report["models"]
    assert m01["files"] == {"lod0": "m01.glb", "lod1": "m01.lod1.glb"}
    assert m01["glbBytes"] == {"lod0": len(lod0), "lod1": len(lod1)}
    assert m01["repaired"] is True
    assert m01["error"] is None
    assert report["model"] == "stub/model-1" and report["seed"] == 7

    # Every call for m01 carries m01's seed, which also reaches the code.
    seed = mountain_kit.model_seed(7, "m01")
    assert {(model, s) for _, model, s in client.calls} == {("stub/model-1", seed)}
    assert f"SEED = {seed}" in client.calls[0][0][1]["content"]


@pytest.mark.geometry
@pytest.mark.slow
def test_same_seed_gives_identical_bytes(
    two_runs: tuple[Path, Path, StubClient],
) -> None:
    a, b, _ = two_runs
    for name in ("m01.glb", "m01.lod1.glb", "report.json", "LICENSES.md"):
        assert (a / name).read_bytes() == (b / name).read_bytes(), name


@pytest.mark.geometry
@pytest.mark.slow
def test_a_lod_over_budget_rejects_the_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FR5: neither file of a model is written when one LOD is too big."""
    monkeypatch.setattr(mountain_kit, "LOD1_RAW_CAP_BYTES", 100)
    reply = json.loads(json.dumps(REPLY))
    reply["lod1"][0]["code"] = SILHOUETTE
    out = tmp_path / "out"
    assert _run(out, StubClient(reply), "--only", "m01") == cli.EXIT_NOTHING_USABLE
    assert not list(out.glob("*.glb"))
    report = json.loads((out / "report.json").read_text())
    assert "SizeCapExceeded (lod1)" in report["failures"][0]["error"]
    assert "| `m01" not in (out / "LICENSES.md").read_text()


# ----------------------------------------------------------------------
# Live: one real model through the pipeline (AC2)
# ----------------------------------------------------------------------


@pytest.mark.llm
@pytest.mark.integration
@pytest.mark.geometry
@pytest.mark.slow
@pytest.mark.skipif(not os.environ.get(API_KEY_ENV), reason=f"{API_KEY_ENV} not set")
def test_live_model_round_trips_within_the_caps(tmp_path: Path) -> None:
    out = tmp_path / "out"
    assert cli.main(["generate-mountain-kit", "--out", str(out), "--only", "m07"]) == 0
    assert len((out / "m07.glb").read_bytes()) <= mountain_kit.LOD0_RAW_CAP_BYTES
    assert len((out / "m07.lod1.glb").read_bytes()) <= mountain_kit.LOD1_RAW_CAP_BYTES
