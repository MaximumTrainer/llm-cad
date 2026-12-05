"""``llm-cad generate-course`` (SPEC 10.5, issue #42).

The model is always stubbed here: the point is that everything *after*
the model reply -- sandboxing, tessellation, the size cap, placements,
the report and their bytes -- is correct and reproducible. Live model
quality is out of scope for #42.
"""
from __future__ import annotations

import base64
import gzip
import json
import math
import re
from pathlib import Path
from typing import Any

import httpx
import numpy as np
import pytest

from cad_mcp import cli, course_gen, scenery_palette, scenery_rubric, scenery_shading
from cad_mcp.llm_client import (
    API_KEY_ENV,
    Message,
    ModelError,
    OpenAICompatibleClient,
    image_block,
    text_block,
    text_of,
)

from .ktx_fake import make_fake_ktx

FIXTURE = Path(__file__).parent / "fixtures" / "rownative-course-1.json"

BOATHOUSE_WALLS = (
    'result = cq.Workplane("XY").box(12000, 8000, 6000).translate((0, 0, 3000))\n'
)
BOATHOUSE_ROOF = """\
result = (
    cq.Workplane("YZ").polyline([(-4200, 6000), (4200, 6000), (0, 8500)])
    .close().extrude(12400).translate((-6200, 0, 0))
)
"""
BOATHOUSE_DOORS = (
    'result = cq.Workplane("XY").box(8000, 100, 3000).translate((0, 4050, 1500))\n'
)

REEDS = """\
result = cq.Workplane("XY")
for i in range(8):
    result = result.union(
        cq.Workplane("XY").cylinder(1500, 60).translate((i * 400 - 1400, 0, 750))
    )
"""

# Deliberately broken: the repair round must fix it.
BROKEN_HILLS = 'result = cq.Workplane("XY").box(30000, 5000)\n'
FIXED_HILLS = (
    'result = cq.Workplane("XY").box(30000, 5000, 4000).translate((0, 0, 2000))\n'
)

PLAN = {
    "models": [
        {
            "slug": "Lake Quinsig Boathouse",
            "role": "hero-landmark",
            "description": "Two-storey clapboard boathouse.",
            "parts": [
                # A colour from the model, in lower case and without '#'.
                {"name": "walls", "colour": "c9bfa8", "code": BOATHOUSE_WALLS},
                {"name": "roof", "colour": "#4A3F35", "code": BOATHOUSE_ROOF},
                # No colour: the part name picks the palette entry.
                {"name": "boat bay doors", "code": BOATHOUSE_DOORS},
            ],
            "placement": {
                "distanceAlongRouteMeters": 1500,
                "bankSide": "right",
                "lateralOffsetMeters": 4.5,
                "orientationDegrees": 0,
                "scale": 1,
            },
        },
        {
            "slug": "reed-bank",
            "role": "bank-material",
            "description": "A clump of reeds.",
            "colour": "not-a-colour",  # invalid: falls back to the name
            "code": REEDS,
            "placement": {
                "distanceAlongRouteMeters": 99999,  # clamped to the route
                "bankSide": "left",
                "lateralOffsetMeters": 1.25,
                "orientationDegrees": -90,
                "scale": 1.5,
            },
        },
        {
            "slug": "hills",
            "role": "backdrop",
            "description": "Low wooded hills.",
            "code": BROKEN_HILLS,
            "placement": {
                "distanceAlongRouteMeters": 2600,
                "bankSide": "center",  # US spelling is accepted
                "lateralOffsetMeters": 0,
                "orientationDegrees": 0,
                "scale": 2,
            },
        },
    ]
}


# The self-critique round's revision of the boathouse (issue #57 FR4):
# the same three parts on a plinth, with a round chimney and a lit window.
BOATHOUSE_PLINTH = (
    'result = cq.Workplane("XY").box(12600, 8600, 400).translate((0, 0, -200))\n'
)
BOATHOUSE_CHIMNEY = (
    'result = cq.Workplane("XY").circle(350).extrude(3000)'
    ".translate((3000, 0, 6500))\n"
)
BOATHOUSE_WINDOW = (
    'result = cq.Workplane("XY").box(1500, 100, 1200).translate((-3500, 4050, 4200))\n'
)
REVISED_BOATHOUSE = [
    {"name": "walls", "colour": "#C9BFA8", "code": BOATHOUSE_WALLS},
    {"name": "roof", "colour": "#4A3F35", "code": BOATHOUSE_ROOF},
    {"name": "boat bay doors", "code": BOATHOUSE_DOORS},
    {"name": "foundation", "colour": "#7E7A72", "code": BOATHOUSE_PLINTH},
    {"name": "chimney", "colour": "#8A4B3A", "code": BOATHOUSE_CHIMNEY},
    {"name": "upper window", "code": BOATHOUSE_WINDOW, "lit": True},
]
PRE_SCORES = {key: 2 for key in scenery_rubric.CRITERIA}
POST_SCORES = {key: 4 for key in scenery_rubric.CRITERIA}


def _has_image(message: Message) -> bool:
    content = message["content"]
    return isinstance(content, list) and any(b["type"] == "image" for b in content)


class StubClient:
    """Answers the plan request, then any repair, critique or grading
    request, from fixtures. The critique revises the boathouse only."""

    def __init__(
        self,
        plan: dict[str, Any] | str = PLAN,
        critique: dict[str, Any] | str | None = None,
    ) -> None:
        self.plan = plan
        self.critique = critique
        self.calls: list[tuple[list[Message], str, int]] = []

    def complete(self, messages: list[Message], *, model: str, seed: int) -> str:
        self.calls.append((messages, model, seed))
        last = messages[-1]
        text = text_of(last)
        if "failed in the sandbox" in text:
            return "```json\n" + json.dumps({"code": FIXED_HILLS}) + "\n```"
        if _has_image(last) and "Grade it on the same criteria" in text:
            return json.dumps({"scores": POST_SCORES, "notes": "Better."})
        if _has_image(last):
            if self.critique is not None:
                return (
                    self.critique
                    if isinstance(self.critique, str)
                    else json.dumps(self.critique)
                )
            reply: dict[str, Any] = {"scores": PRE_SCORES, "notes": "Too boxy."}
            if "'lake-quinsig-boathouse'" in text:
                reply["parts"] = REVISED_BOATHOUSE
            return json.dumps(reply)
        return self.plan if isinstance(self.plan, str) else json.dumps(self.plan)


def _run(out: Path, client: StubClient | None = None, *extra: str) -> int:
    argv = [
        "generate-course",
        "--course-json", str(FIXTURE),
        "--out", str(out),
        "--model", "stub/model-1",
        "--seed", "7",
        *extra,
    ]
    return cli.main(argv, client=client or StubClient())


# ----------------------------------------------------------------------
# Fast tier: no sandbox, no tessellation
# ----------------------------------------------------------------------


def test_help_lists_every_flag(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        cli.main(["generate-course", "--help"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    for flag in ("--course-json", "--out", "--model", "--seed", "--max-models"):
        assert flag in out


def test_console_script_is_declared() -> None:
    pyproject = (Path(__file__).parents[1] / "pyproject.toml").read_text()
    assert 'llm-cad = "cad_mcp.cli:entrypoint"' in pyproject


def test_without_api_key_exits_nonzero_and_writes_nothing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv(API_KEY_ENV, raising=False)
    out = tmp_path / "out"
    code = cli.main(
        ["generate-course", "--course-json", str(FIXTURE), "--out", str(out)]
    )
    assert code == cli.EXIT_USAGE
    assert not out.exists()
    assert API_KEY_ENV in capsys.readouterr().err


def test_unreadable_course_exits_nonzero_and_writes_nothing(tmp_path: Path) -> None:
    bad = tmp_path / "course.json"
    bad.write_text("not json")
    out = tmp_path / "out"
    code = cli.main(
        ["generate-course", "--course-json", str(bad), "--out", str(out)],
        client=StubClient(),
    )
    assert code == cli.EXIT_USAGE
    assert not out.exists()


def test_unusable_model_reply_exits_1_with_a_report(tmp_path: Path) -> None:
    out = tmp_path / "out"
    assert _run(out, StubClient(plan="I cannot help with that.")) == 1
    assert sorted(p.name for p in out.iterdir()) == ["report.json"]
    report = json.loads((out / "report.json").read_text())
    assert report["planError"]
    assert report["models"] == []


def test_load_course_reads_the_rownative_shape() -> None:
    course = course_gen.load_course(FIXTURE)
    assert course.id == "1"
    assert course.distance_m == 5306
    assert course.polygon_names[0] == "Start"
    assert "Quinsig" in course_gen.course_prompt(course, 3)


def test_parse_plan_handles_fences_duplicates_and_the_cap() -> None:
    reply = "Here you go:\n```json\n" + json.dumps(
        {"models": [{"slug": "Tower!"}, {"slug": "tower"}, {"slug": "x"}]}
    ) + "\n```"
    plans = course_gen.parse_plan(reply, max_models=2)
    assert [p.slug for p in plans] == ["tower", "tower-2"]
    with pytest.raises(ModelError):
        course_gen.parse_plan('{"models": []}', 3)


def test_normalise_placement_clamps_and_rejects() -> None:
    norm = course_gen.normalise_placement(
        {"distanceAlongRouteMeters": -5, "bankSide": "center", "scale": 2}, 100.0
    )
    assert norm == {
        "distanceAlongRouteMeters": 0.0,
        "bankSide": "centre",
        "lateralOffsetMeters": 0.0,
        "orientationDegrees": 0.0,
        "scale": 2.0,
    }
    assert course_gen.normalise_placement(
        {
            "distanceAlongRouteMeters": 500,
            "bankSide": "left",
            "orientationDegrees": 450,
        },
        100.0,
    )["distanceAlongRouteMeters"] == 100.0
    for bad in (
        {"distanceAlongRouteMeters": 1, "bankSide": "middle"},
        {"distanceAlongRouteMeters": 1, "bankSide": "left", "scale": 0},
        {"distanceAlongRouteMeters": "far", "bankSide": "left"},
    ):
        with pytest.raises(ValueError):
            course_gen.normalise_placement(bad, None)


def test_every_part_gets_a_colour() -> None:
    resolve = scenery_palette.resolve_colour
    assert resolve("#4a3f35", "roof", "backdrop") == ("#4A3F35", "model")
    assert resolve(None, "front-windows", "") == ("#2A3A44", "part-name")
    assert resolve("red", "upper-roof", "") == ("#4A3F35", "part-name")
    assert resolve(None, "thing", "bank-material") == ("#5E8A46", "role")
    assert resolve(None, "thing", "Hero-Landmark") == ("#C9BFA8", "role")
    assert resolve(None, "thing", "mystery") == (
        scenery_palette.FALLBACK_COLOUR,
        "fallback",
    )
    assert scenery_palette.rgba("#FF0000") == [1.0, 0.0, 0.0, 1.0]


def test_single_code_model_becomes_one_coloured_part() -> None:
    plans = course_gen.parse_plan(json.dumps(PLAN), 3)
    boathouse, reeds, hills = plans
    assert [(p.name, p.colour, p.colour_source) for p in boathouse.parts] == [
        ("walls", "#C9BFA8", "model"),
        ("roof", "#4A3F35", "model"),
        ("boat-bay-doors", "#241E18", "part-name"),
    ]
    assert [(p.name, p.colour_source) for p in reeds.parts] == [
        ("reed-bank", "part-name")
    ]
    assert reeds.parts[0].colour == "#A89A6E"
    assert hills.parts[0].colour == "#3E6B32"


def test_system_prompt_offers_the_palette() -> None:
    assert "#4A3F35" in course_gen.SYSTEM_PROMPT
    assert "{palette}" not in course_gen.SYSTEM_PROMPT


def test_http_client_sends_seed_and_never_leaks_the_key() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if len(seen) == 1:
            return httpx.Response(
                200, json={"choices": [{"message": {"content": "hi"}}]}
            )
        return httpx.Response(401, json={"error": "bad key"})

    client = OpenAICompatibleClient(
        "sk-secret-123",
        base_url="https://llm.example/v1",
        transport=httpx.MockTransport(handler),
    )
    msgs: list[Message] = [{"role": "user", "content": "x"}]
    assert client.complete(msgs, model="m", seed=7) == "hi"
    body = json.loads(seen[0].content)
    assert body["seed"] == 7 and body["temperature"] == 0 and body["model"] == "m"
    assert seen[0].url == "https://llm.example/v1/chat/completions"
    assert seen[0].headers["authorization"] == "Bearer sk-secret-123"

    with pytest.raises(ModelError) as exc:
        client.complete(msgs, model="m", seed=7)
    assert "401" in str(exc.value)
    assert "sk-secret-123" not in str(exc.value)


# ----------------------------------------------------------------------
# Full pipeline: real sandbox and tessellation, stubbed model
# ----------------------------------------------------------------------

_MODEL_ID_RE = re.compile(r"^r-[A-Za-z0-9_-]{1,196}$")
_PLACEMENT_KEYS = {
    "modelId",
    "filename",
    "distanceAlongRouteMeters",
    "bankSide",
    "lateralOffsetMeters",
    "orientationDegrees",
    "scale",
    "seed",
}


def _glb_colours(path: Path) -> dict[str, str]:
    """Part name -> #RRGGBB read back from the GLB's baseColorFactor."""
    data = path.read_bytes()
    length = int.from_bytes(data[12:16], "little")
    gltf = json.loads(data[20 : 20 + length])
    colours: dict[str, str] = {}
    for mesh in gltf["meshes"]:
        for prim in mesh["primitives"]:
            pbr = gltf["materials"][prim["material"]]["pbrMetallicRoughness"]
            r, g, b, _ = pbr["baseColorFactor"]
            colours[mesh["name"]] = "#{:02X}{:02X}{:02X}".format(
                *(round(c * 255) for c in (r, g, b))
            )
    return colours


def _vertex_colours(path: Path) -> dict[str, np.ndarray[Any, Any]]:
    """Part name -> its COLOR_0 as an (N, 4) uint8 array."""
    data = path.read_bytes()
    length = int.from_bytes(data[12:16], "little")
    gltf = json.loads(data[20 : 20 + length])
    binary = data[20 + length + 8 :]
    out: dict[str, np.ndarray[Any, Any]] = {}
    for mesh in gltf["meshes"]:
        prim = mesh["primitives"][0]
        acc = gltf["accessors"][prim["attributes"]["COLOR_0"]]
        assert (acc["componentType"], acc["type"], acc["normalized"]) == (
            5121,
            "VEC4",
            True,
        )
        view = gltf["bufferViews"][acc["bufferView"]]
        start = view.get("byteOffset", 0) + acc.get("byteOffset", 0)
        raw = binary[start : start + acc["count"] * 4]
        out[mesh["name"]] = np.frombuffer(raw, dtype=np.uint8).reshape(-1, 4)
    return out


@pytest.fixture(scope="module")
def two_runs(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path, StubClient]:
    base = tmp_path_factory.mktemp("generate-course")
    first_client = StubClient()
    assert _run(base / "a", first_client) == cli.EXIT_OK
    assert _run(base / "b") == cli.EXIT_OK
    return base / "a", base / "b", first_client


@pytest.mark.geometry
@pytest.mark.slow
def test_writes_glbs_placements_and_report(
    two_runs: tuple[Path, Path, StubClient],
) -> None:
    out, _, client = two_runs
    names = sorted(p.name for p in out.iterdir())
    assert names == [
        "critique",
        "hills.glb",
        "lake-quinsig-boathouse.glb",
        "placements.json",
        "reed-bank.glb",
        "report.json",
        "textures",
    ]

    report = json.loads((out / "report.json").read_text())
    by_slug = {m["slug"]: m for m in report["models"]}
    for glb in out.glob("*.glb"):
        data = glb.read_bytes()
        assert data[:4] == b"glTF"
        cap = by_slug[glb.stem]["gzipCapBytes"]
        assert len(gzip.compress(data, mtime=0)) <= cap

    # FR2/FR3: every factor is white and the colour the report chose is
    # baked into COLOR_0, scaled by jitter and AO; a textured part's
    # COLOR_0 is the jitter and AO alone, modulating its texture.
    lo = scenery_shading.JITTER_MIN * scenery_shading.AO_FLOOR
    hi = scenery_shading.JITTER_MAX
    for m in report["models"]:
        path = out / m["filename"]
        assert set(_glb_colours(path).values()) == {"#FFFFFF"}
        baked = _vertex_colours(path)
        for p in m["parts"]:
            base = np.array(
                [1.0, 1.0, 1.0]
                if p["texture"]
                else scenery_palette.rgba(p["colour"])[:3]
            )
            rgb = baked[p["name"]][:, :3] / 255.0
            assert np.all(rgb <= np.minimum(base * hi, 1.0) + 1 / 255), p["name"]
            assert np.all(rgb >= base * lo - 1 / 255), p["name"]
            # Not one paint chip: the jitter varies across the part.
            assert len(np.unique(rgb, axis=0)) > 1, p["name"]

    boathouse = by_slug["lake-quinsig-boathouse"]
    # The critique's revision shipped: a plinth, a chimney, a lit window.
    assert [p["texture"] for p in boathouse["parts"]] == [
        "wall_clapboard",
        "roof_slate",
        None,
        None,
        None,
        None,
    ]

    placements = json.loads((out / "placements.json").read_text())
    assert isinstance(placements, list) and len(placements) == 3
    for entry in placements:
        assert set(entry) == _PLACEMENT_KEYS
        assert _MODEL_ID_RE.match(entry["modelId"])
        assert (out / entry["filename"]).is_file()
        assert entry["bankSide"] in ("left", "right", "centre")
        assert 0 <= entry["distanceAlongRouteMeters"] <= 5306
        assert -360 <= entry["orientationDegrees"] <= 360
        assert entry["scale"] > 0
        assert isinstance(entry["lateralOffsetMeters"], float)
    by_id = {p["modelId"]: p for p in placements}
    assert by_id["r-1-reed-bank"]["distanceAlongRouteMeters"] == 5306.0
    assert by_id["r-1-hills"]["bankSide"] == "centre"

    assert report["model"] == "stub/model-1"
    assert report["seed"] == 7
    assert report["llmCadSha"]
    assert report["failures"] == []
    hills = next(m for m in report["models"] if m["slug"] == "hills")
    assert hills["repaired"] is True
    for m in report["models"]:
        assert m["glbBytes"] == (out / m["filename"]).stat().st_size
        assert 0 < m["glbGzipBytes"] <= m["gzipCapBytes"]

    # The seed and model reach the model on every call, repair included.
    assert {(model, seed) for _, model, seed in client.calls} == {("stub/model-1", 7)}


@pytest.mark.geometry
@pytest.mark.slow
def test_same_seed_gives_identical_bytes(
    two_runs: tuple[Path, Path, StubClient],
) -> None:
    a, b, _ = two_runs

    def files(root: Path) -> list[str]:
        found = (p for p in root.rglob("*") if p.is_file())
        return sorted(p.relative_to(root).as_posix() for p in found)

    names = files(a)
    assert names == files(b)
    assert "textures/SOURCES.json" in names
    for name in names:
        assert (a / name).read_bytes() == (b / name).read_bytes(), name


@pytest.mark.geometry
@pytest.mark.slow
def test_max_models_and_per_model_failures(tmp_path: Path) -> None:
    plan = json.loads(json.dumps(PLAN))
    plan["models"][0]["placement"]["bankSide"] = "upstream"  # unusable
    out = tmp_path / "out"
    assert _run(out, StubClient(plan), "--max-models", "2") == cli.EXIT_OK
    report = json.loads((out / "report.json").read_text())
    assert report["maxModels"] == 2
    slugs = [m["slug"] for m in report["models"]]
    assert slugs == ["lake-quinsig-boathouse", "reed-bank"]
    assert report["failures"][0]["modelId"] == "r-1-lake-quinsig-boathouse"
    assert "InvalidPlacement" in report["failures"][0]["error"]
    assert not (out / "lake-quinsig-boathouse.glb").exists()
    placements = json.loads((out / "placements.json").read_text())
    assert [p["modelId"] for p in placements] == ["r-1-reed-bank"]


# ----------------------------------------------------------------------
# Textured scenery (issue #45): UVs, shared KTX2 materials and bark
# ----------------------------------------------------------------------

OAK_TRUNK = 'result = cq.Workplane("XY").circle(400).extrude(5000)\n'
OAK_CANOPY = (
    'result = cq.Workplane("XY").sphere(3000).translate((0, 0, 7000))\n'
)

TEXTURED_PLAN = {
    "models": [
        {
            "slug": "brick-boathouse",
            "role": "hero-landmark",
            "description": "A red-brick boathouse with a slate roof.",
            "parts": [
                {"name": "brick walls", "code": BOATHOUSE_WALLS},
                {"name": "roof", "colour": "#4A3F35", "code": BOATHOUSE_ROOF},
                {"name": "boat bay doors", "code": BOATHOUSE_DOORS},
            ],
            "placement": {
                "distanceAlongRouteMeters": 800,
                "bankSide": "left",
                "lateralOffsetMeters": 6,
            },
        },
        {
            "slug": "oak",
            "role": "backdrop",
            "description": "A single mature oak on the bank.",
            "parts": [
                {"name": "trunk", "code": OAK_TRUNK},
                {"name": "canopy", "code": OAK_CANOPY},
            ],
            "placement": {
                "distanceAlongRouteMeters": 1200,
                "bankSide": "right",
                "lateralOffsetMeters": 8,
            },
        },
    ]
}


def _gltf(path: Path) -> dict[str, Any]:
    data = path.read_bytes()
    length = int.from_bytes(data[12:16], "little")
    gltf: dict[str, Any] = json.loads(data[20 : 20 + length])
    return gltf


def _texture_uris(gltf: dict[str, Any], mesh_name: str) -> dict[str, Any] | None:
    """The base-colour texture a mesh's material samples, as image uris
    (``png`` is the plain ``source``, ``ktx2`` the KHR_texture_basisu one),
    or None when the mesh is flat-coloured."""
    mesh = next(m for m in gltf["meshes"] if m["name"] == mesh_name)
    prim = mesh["primitives"][0]
    pbr = gltf["materials"][prim["material"]]["pbrMetallicRoughness"]
    ref = pbr.get("baseColorTexture")
    if ref is None:
        assert "TEXCOORD_0" not in prim["attributes"]
        return None
    assert "TEXCOORD_0" in prim["attributes"]
    tex = gltf["textures"][ref["index"]]
    uris: dict[str, Any] = {"png": gltf["images"][tex["source"]]["uri"]}
    basisu = tex.get("extensions", {}).get("KHR_texture_basisu")
    if basisu is not None:
        uris["ktx2"] = gltf["images"][basisu["source"]]["uri"]
    return uris


def _uv_extent(path: Path, gltf: dict[str, Any], mesh_name: str) -> list[float]:
    """Max - min of each UV component, from the TEXCOORD_0 accessor bounds."""
    mesh = next(m for m in gltf["meshes"] if m["name"] == mesh_name)
    acc = gltf["accessors"][mesh["primitives"][0]["attributes"]["TEXCOORD_0"]]
    return [hi - lo for lo, hi in zip(acc["min"], acc["max"], strict=True)]


@pytest.fixture(scope="module")
def textured_run(
    tmp_path_factory: pytest.TempPathFactory,
) -> Path:
    base = tmp_path_factory.mktemp("textured-course")
    fake, _ = make_fake_ktx(base / "bin")
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("LLM_CAD_KTX", str(fake))
        assert _run(base / "out", StubClient(TEXTURED_PLAN)) == cli.EXIT_OK
    return base / "out"


@pytest.mark.geometry
@pytest.mark.slow
def test_course_has_a_textured_building_and_a_textured_tree(
    textured_run: Path,
) -> None:
    out = textured_run
    report = json.loads((out / "report.json").read_text())
    assert report["failures"] == []

    house = _gltf(out / "brick-boathouse.glb")
    assert _texture_uris(house, "brick-walls") == {
        "png": "textures/wall_brick.png",
        "ktx2": "textures/wall_brick.ktx2",
    }
    assert _texture_uris(house, "roof") == {
        "png": "textures/roof_slate.png",
        "ktx2": "textures/roof_slate.ktx2",
    }
    # Doors have no texture family: they keep their flat colour.
    assert _texture_uris(house, "boat-bay-doors") is None
    assert "KHR_texture_basisu" in house["extensionsUsed"]
    assert "KHR_texture_basisu" not in house.get("extensionsRequired", [])
    # Textures are shared by uri, never embedded in the GLB.
    assert all("uri" in img and "bufferView" not in img for img in house["images"])

    # UVs are metres / 2.5: the 12 m-long wall spans 4.8 tiles across and
    # its 6 m height at least 2.4 tiles up.
    # The walls are a hero part, so they are rounded (issue #57 FR1): the
    # fillet strips are projected on their own planes and can reach a
    # little past the flat faces, never short of them.
    u, v = _uv_extent(out / "brick-boathouse.glb", house, "brick-walls")
    walls = next(
        p for m in report["models"] if m["slug"] == "brick-boathouse"
        for p in m["parts"] if p["name"] == "brick-walls"
    )
    if walls["filletMm"]:
        assert 12 / 2.5 - 0.05 <= u <= 15 / 2.5
    else:
        assert u == pytest.approx(12 / 2.5, abs=0.05)
    assert v >= 6 / 2.5 - 0.05

    tree = _gltf(out / "oak.glb")
    assert _texture_uris(tree, "trunk") == {
        "png": "textures/bark_deciduous.png",
        "ktx2": "textures/bark_deciduous.ktx2",
    }
    assert _texture_uris(tree, "canopy") is None
    # Cylindrical: u wraps the 0.8 m-diameter trunk, v runs up its 5 m.
    u, v = _uv_extent(out / "oak.glb", tree, "trunk")
    assert u == pytest.approx(math.pi * 0.8 / 2.5, rel=0.1)
    assert v == pytest.approx(5 / 2.5, rel=0.05)

    # The shared set sits beside the GLBs, with a licence manifest.
    textures = out / "textures"
    for name in ("wall_brick", "roof_slate", "bark_deciduous"):
        assert (textures / f"{name}.png").is_file()
        assert (textures / f"{name}.ktx2").read_bytes()[:12] == (
            b"\xabKTX 20\xbb\r\n\x1a\n"
        )
    sources = json.loads((textures / "SOURCES.json").read_text())
    assert {t["licence"] for t in sources["textures"]} <= {"CC0-1.0", "CC-BY-4.0"}
    assert "bark_deciduous.ktx2" in (textures / "LICENSES.md").read_text()

    by_slug = {m["slug"]: m for m in report["models"]}
    parts = {p["name"]: p for p in by_slug["oak"]["parts"]}
    assert parts["trunk"]["texture"] == "bark_deciduous"
    assert parts["trunk"]["uv"] == "cylindrical"
    assert parts["canopy"]["texture"] is None
    assert report["textures"]["encoder"] == "ktx version: fake-1.0"

    # The per-GLB budget excludes the shared textures and still holds.
    for glb in out.glob("*.glb"):
        assert len(gzip.compress(glb.read_bytes(), mtime=0)) <= (
            course_gen.GZIP_CAP_BYTES
        )


# ----------------------------------------------------------------------
# Visual quality pass (issue #57)
# ----------------------------------------------------------------------


def test_prompt_states_the_authoring_rules() -> None:
    prompt = course_gen.SYSTEM_PROMPT
    # FR7: the rules the measured rubric checks are the rules the model
    # is given, and the blanket fillet ban is gone.
    assert "No fillets" not in prompt
    for rule in (
        "material seam",
        "curved primitive",
        "never a pure box",
        "overhangs its walls",
        '"foundation" or "plinth"',
        '"lit": true',
    ):
        assert rule in prompt, rule


def test_fillet_goes_to_hero_parts_and_roofs_only() -> None:
    assert course_gen.wants_fillet("hero-landmark", "walls")
    assert course_gen.wants_fillet("Hero-Landmark", "boat-bay-doors")
    for name in ("roof", "upper-roof", "eaves", "parapet", "stone-coping"):
        assert course_gen.wants_fillet("backdrop", name), name
    assert not course_gen.wants_fillet("backdrop", "walls")
    assert not course_gen.wants_fillet("bank-material", "reeds")


def test_two_tier_budget_by_role() -> None:
    from cad_mcp import detail

    high = detail.resolve_scenery("high", tail=course_gen.TESS_TAIL)
    hero = course_gen.budget_for("hero-landmark", high)
    assert (hero.tier, hero.gzip_cap) == ("hero", 1200 * 1024)
    assert hero.tessellation is high
    for role in ("backdrop", "bank-material", ""):
        other = course_gen.budget_for(role, high)
        assert (other.tier, other.gzip_cap) == ("standard", 500 * 1024)
        assert other.tessellation.preset == "medium"
    # A run already coarser than medium keeps its own ladder everywhere.
    low = detail.resolve_scenery("low", tail=course_gen.TESS_TAIL)
    assert course_gen.budget_for("backdrop", low).tessellation is low


def test_placement_seed_is_stable_and_distinct() -> None:
    seed = course_gen.placement_seed
    assert seed("1", "boathouse", 7) == seed("1", "boathouse", 7)
    assert 0 <= seed("1", "boathouse", 7) < 2**32
    assert len({seed("1", "a", 7), seed("1", "b", 7), seed("2", "a", 7),
                seed("1", "a", 8)}) == 4


def test_lit_flag_is_parsed() -> None:
    plans = course_gen.parse_plan(
        json.dumps(
            {
                "models": [
                    {
                        "slug": "x",
                        "parts": [
                            {"name": "window", "code": "r", "lit": True},
                            {"name": "door", "code": "r", "lit": "yes"},
                        ],
                    }
                ]
            }
        ),
        3,
    )
    assert [p.lit for p in plans[0].parts] == [True, False]


def test_jitter_is_seeded_bounded_and_per_octant() -> None:
    verts = np.array(
        [[x, y, z] for x in (-1.0, 1.0) for y in (-1.0, 1.0) for z in (-1.0, 1.0)]
    )
    a = scenery_shading.jitter(verts, "boathouse", "walls")
    assert np.array_equal(a, scenery_shading.jitter(verts, "boathouse", "walls"))
    assert np.all((a >= 0.92) & (a <= 1.08))
    assert len(np.unique(a)) > 1
    assert not np.array_equal(a, scenery_shading.jitter(verts, "boathouse", "roof"))


def test_ambient_occlusion_darkens_under_the_eaves() -> None:
    import trimesh

    walls = trimesh.creation.box((12000, 8000, 6000))
    walls.apply_translation((0, 0, 3000))
    roof = trimesh.creation.box((14000, 10000, 500))
    roof.apply_translation((0, 0, 6250))
    scene = trimesh.util.concatenate([walls, roof])
    # Two points on the front wall, facing +Y: one just under the eave,
    # one at mid height.
    points = np.array([[0.0, 4000.0, 5600.0], [0.0, 4000.0, 2500.0]])
    normals = np.array([[0.0, 1.0, 0.0], [0.0, 1.0, 0.0]])
    under, middle = scenery_shading.ambient_occlusion(
        points, normals, np.asarray(scene.vertices), np.asarray(scene.faces)
    )
    assert scenery_shading.AO_FLOOR <= under < middle <= 1.0


def test_scores_are_clamped_to_the_known_criteria() -> None:
    scores = scenery_rubric.parse_scores(
        {"silhouetteVariety": 9, "edgeSoftness": 0.4, "notPureBox": True,
         "made-up": 3, "roofOverhang": "5"}
    )
    assert scores == {"silhouetteVariety": 5, "edgeSoftness": 1}
    assert scenery_rubric.parse_scores("nope") == {}
    assert scenery_rubric.mean_score({"a": 2, "b": 5}) == 3.5


def test_openai_client_sends_images_as_data_urls() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"choices": [{"message": {"content": "{}"}}]})

    client = OpenAICompatibleClient(
        "k", base_url="https://llm.example/v1", transport=httpx.MockTransport(handler)
    )
    msgs: list[Message] = [
        {"role": "user", "content": [image_block("QUJD"), text_block("grade it")]}
    ]
    client.complete(msgs, model="m", seed=0)
    content = json.loads(seen[0].content)["messages"][0]["content"]
    assert content == [
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,QUJD"}},
        {"type": "text", "text": "grade it"},
    ]


@pytest.mark.geometry
@pytest.mark.slow
def test_critique_revises_and_records_the_rubric(
    two_runs: tuple[Path, Path, StubClient],
) -> None:
    out, _, client = two_runs
    report = json.loads((out / "report.json").read_text())
    assert report["critique"] is True
    by_slug = {m["slug"]: m for m in report["models"]}

    # FR4: one critique call per model with its render, plus one grading
    # call for the model that was revised.
    critiques = [m for m, _, _ in client.calls if _has_image(m[-1])]
    assert len(critiques) == 3 + 1
    first = critiques[0][-1]["content"]
    png = next(b for b in first if b["type"] == "image")
    assert base64.b64decode(png["data"])[:8] == b"\x89PNG\r\n\x1a\n"

    boathouse = by_slug["lake-quinsig-boathouse"]
    assert boathouse["critique"]["status"] == "revised"
    assert [p["name"] for p in boathouse["parts"]] == [
        "walls", "roof", "boat-bay-doors", "foundation", "chimney", "upper-window",
    ]
    for slug in ("reed-bank", "hills"):
        assert by_slug[slug]["critique"]["status"] == "kept"

    # FR8: the rubric and the renders it graded sit beside the GLB.
    folder = out / "critique" / "lake-quinsig-boathouse"
    assert sorted(p.name for p in folder.iterdir()) == [
        "post.png", "pre.png", "rubric.json",
    ]
    rubric = json.loads((folder / "rubric.json").read_text())
    assert rubric["graded"]["pre"] == PRE_SCORES
    assert rubric["graded"]["post"] == POST_SCORES
    assert rubric["graded"]["postMean"] > rubric["graded"]["preMean"]
    # The measured half improved with the revision: a curved chimney, a
    # plinth under a building over 6 m, the roof's 200 mm overhang.
    before, after = rubric["measuredBeforeRevision"], rubric["measured"]
    assert before["checks"]["curvedPrimitive"] is False
    assert before["checks"]["plinth"] is False
    assert after["checks"]["curvedPrimitive"] is True
    assert after["checks"]["plinth"] is True
    assert after["checks"]["roofOverhang"] is True
    assert after["roofOverhangMm"] == pytest.approx(200.0, abs=1.0)
    assert after["passed"] > before["passed"]
    assert after["litParts"] == 1
    assert boathouse["rubric"]["measured"] == after
    assert sorted(p.name for p in (out / "critique" / "hills").iterdir()) == [
        "pre.png", "rubric.json",
    ]


@pytest.mark.geometry
@pytest.mark.slow
def test_hero_parts_and_roofs_are_filleted_and_stay_watertight(
    two_runs: tuple[Path, Path, StubClient], tmp_path: Path
) -> None:
    out, _, _ = two_runs
    report = json.loads((out / "report.json").read_text())
    by_slug = {m["slug"]: m for m in report["models"]}
    boathouse = by_slug["lake-quinsig-boathouse"]
    assert boathouse["filleted"] is True
    assert boathouse["budgetTier"] == "hero" and boathouse["detail"] == "high"
    parts = {p["name"]: p for p in boathouse["parts"]}
    # Every hero part is rounded, at most 1% of its own diagonal: the
    # 12 x 8 x 6 m walls' diagonal is 15.6 m.
    assert 0 < parts["walls"]["filletMm"] <= 156.3
    assert all(p["filletMm"] for p in boathouse["parts"]), boathouse["parts"]
    # Reeds and hills are neither hero nor roof: no fillet, standard tier.
    for slug in ("reed-bank", "hills"):
        m = by_slug[slug]
        assert m["filleted"] is False and m["budgetTier"] == "standard"
        assert m["detail"] == "medium"
        assert all(p["filletMm"] is None for p in m["parts"])

    # validate_mesh is still green on a filleted output.
    import cadquery as cq

    from cad_mcp import geometry, validate

    brep = tmp_path / "walls.brep"
    cq.Workplane("XY").box(12000, 8000, 6000).val().exportBrep(str(brep))
    rounded = tmp_path / "walls-rounded.brep"
    assert geometry.fillet_edges(brep, rounded, course_gen.FILLET_FRACTION) > 0
    checked = validate.validate(rounded)
    assert checked["watertight"] is True
    assert checked["manifold"] is True


@pytest.mark.geometry
@pytest.mark.slow
def test_lit_window_is_emissive_with_strength(
    two_runs: tuple[Path, Path, StubClient],
) -> None:
    out, _, _ = two_runs
    gltf = _gltf(out / "lake-quinsig-boathouse.glb")
    assert "KHR_materials_emissive_strength" in gltf["extensionsUsed"]
    assert "KHR_materials_emissive_strength" not in gltf.get(
        "extensionsRequired", []
    )
    for mesh in gltf["meshes"]:
        material = gltf["materials"][mesh["primitives"][0]["material"]]
        ext = material.get("extensions", {}).get("KHR_materials_emissive_strength")
        if mesh["name"] == "upper-window":
            assert material["emissiveFactor"] == list(course_gen.LIT_EMISSIVE)
            assert ext == {"emissiveStrength": course_gen.LIT_EMISSIVE_STRENGTH}
        else:
            assert ext is None
            assert material.get("emissiveFactor", [0, 0, 0]) == [0, 0, 0]


@pytest.mark.geometry
@pytest.mark.slow
def test_placements_carry_a_per_instance_seed(
    two_runs: tuple[Path, Path, StubClient],
) -> None:
    out, _, _ = two_runs
    placements = json.loads((out / "placements.json").read_text())
    for entry in placements:
        slug = entry["filename"].removesuffix(".glb")
        assert entry["seed"] == course_gen.placement_seed("1", slug, 7)


@pytest.mark.geometry
@pytest.mark.slow
def test_no_critique_no_shading_is_the_flat_pipeline(tmp_path: Path) -> None:
    out = tmp_path / "out"
    client = StubClient()
    assert _run(out, client, "--no-critique", "--no-shading", "--no-textures") == 0
    assert not (out / "critique").exists()
    assert not any(_has_image(m[-1]) for m, _, _ in client.calls)
    report = json.loads((out / "report.json").read_text())
    assert report["critique"] is False and report["shading"] is None
    for m in report["models"]:
        assert m["critique"] is None and m["rubric"]["graded"] is None
        expected = {p["name"]: p["colour"] for p in m["parts"]}
        assert _glb_colours(out / m["filename"]) == expected
        gltf = _gltf(out / m["filename"])
        assert all(
            "COLOR_0" not in mesh["primitives"][0]["attributes"]
            for mesh in gltf["meshes"]
        )


@pytest.mark.geometry
@pytest.mark.slow
def test_a_failed_critique_keeps_the_first_export(tmp_path: Path) -> None:
    out = tmp_path / "out"
    broken = {"scores": PRE_SCORES, "parts": [{"name": "walls", "code": "1/0"}]}
    assert _run(out, StubClient(critique=broken)) == cli.EXIT_OK
    report = json.loads((out / "report.json").read_text())
    for m in report["models"]:
        assert m["critique"]["status"] == "revision-rejected"
        assert "ZeroDivisionError" in m["critique"]["error"]
    assert [p["name"] for p in report["models"][0]["parts"]] == [
        "walls", "roof", "boat-bay-doors",
    ]

    out2 = tmp_path / "out2"
    assert _run(out2, StubClient(critique="no json here")) == cli.EXIT_OK
    report = json.loads((out2 / "report.json").read_text())
    assert {m["critique"]["status"] for m in report["models"]} == {"failed"}
    assert report["failures"] == []


@pytest.mark.geometry
@pytest.mark.slow
def test_the_fillet_is_dropped_before_the_model_is(tmp_path: Path) -> None:
    import cadquery as cq

    from cad_mcp import geometry

    brep = tmp_path / "roof.brep"
    cq.Workplane("XY").cylinder(6000, 3000).val().exportBrep(str(brep))
    rounded = tmp_path / "roof-rounded.brep"
    radius = geometry.fillet_edges(brep, rounded, course_gen.FILLET_FRACTION)
    assert radius > 0
    part = course_gen.BuiltPart("roof", brep, "#4A3F35", filleted=rounded,
                                fillet_mm=radius)
    bbox = {"xmin": -3000.0, "xmax": 3000.0, "ymin": -3000.0, "ymax": 3000.0,
            "zmin": -3000.0, "zmax": 3000.0}
    ladder = ((0.0005, 0.1),)
    roomy = course_gen._glb_for([part], [bbox], tmp_path / "a.glb", ladder=ladder)
    assert roomy.filleted is True
    # A cap the rounded mesh cannot meet but the plain one can.
    plain = course_gen._glb_for(
        [part._replace(filleted=None)], [bbox], tmp_path / "b.glb", ladder=ladder
    )
    tight = course_gen._glb_for(
        [part], [bbox], tmp_path / "c.glb", ladder=ladder,
        gzip_cap=plain.gzip_bytes,
    )
    assert roomy.gzip_bytes > plain.gzip_bytes
    assert tight.filleted is False


GOLDENS = Path(__file__).parent / "goldens" / "course"
#: Same budget as the bracket golden (tests/test_render.py).
GOLDEN_MAX_HAMMING = 10


@pytest.mark.geometry
@pytest.mark.slow
def test_critique_renders_match_the_goldens(
    two_runs: tuple[Path, Path, StubClient],
) -> None:
    """The 4-view renders the critique grades, against the committed
    golden set. A miss is a question -- did the geometry, the fillet or
    the render change on purpose? -- answered by looking at the PNGs and
    then running scripts/refresh_course_goldens.py."""
    import imagehash  # type: ignore[import-untyped]
    from PIL import Image

    out, _, _ = two_runs
    renders = sorted((out / "critique").glob("*/*.png"))
    goldens = sorted(GOLDENS.glob("*.png"))
    assert [f"{p.parent.name}.{p.name}" for p in renders] == [
        p.name for p in goldens
    ]
    for render, golden in zip(renders, goldens, strict=True):
        dist = imagehash.phash(Image.open(render), hash_size=16) - imagehash.phash(
            Image.open(golden), hash_size=16
        )
        assert dist <= GOLDEN_MAX_HAMMING, (
            f"{golden.name}: perceptual hash distance {dist}. Inspect "
            f"{render}, then: uv run python scripts/refresh_course_goldens.py"
        )


def test_rubric_regressions_compare_measured_checks_only() -> None:
    def report(**models: tuple[dict[str, bool | None], int, bool]) -> dict[str, Any]:
        return {
            "models": [
                {
                    "modelId": model_id,
                    "filename": f"{model_id}.glb" if written else None,
                    "rubric": {
                        "measured": {"checks": checks, "passed": passed},
                        "graded": {"preMean": 1.0},
                    },
                }
                for model_id, (checks, passed, written) in models.items()
            ]
        }

    old = report(
        a=({"curvedPrimitive": True, "plinth": None}, 1, True),
        b=({"notPureBox": True}, 1, True),
        c=({"notPureBox": False}, 0, True),
    )
    same = report(
        a=({"curvedPrimitive": True, "plinth": True}, 2, True),
        b=({"notPureBox": True}, 1, True),
        c=({"notPureBox": False}, 0, True),
    )
    assert scenery_rubric.regressions(old, same) == []
    worse = report(
        a=({"curvedPrimitive": False, "plinth": None}, 0, True),
        b=({"notPureBox": True}, 1, False),
    )
    assert scenery_rubric.regressions(old, worse) == [
        "a: curvedPrimitive passed before and fails now",
        "a: 0 measured checks pass, down from 1",
        "b: no longer written",
        "c: no longer written",
    ]
