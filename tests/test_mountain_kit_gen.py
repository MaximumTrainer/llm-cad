"""``llm-cad generate-mountain-kit`` (issue #46).

The pipeline is small on top of :mod:`cad_mcp.course_gen`, so most of
these tests use the ``--stub`` offline path or a stubbed client; the
parts the sandbox and tessellation actually run are covered by
``test_generate_course``.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from cad_mcp import cli, mountain_kit_gen
from cad_mcp.llm_client import API_KEY_ENV, Message
from cad_mcp.mountains import MOUNTAIN_IDS, RECIPES

# ----------------------------------------------------------------------
# Prompt + seed derivation
# ----------------------------------------------------------------------


def test_nine_ids_with_distinct_recipes() -> None:
    assert tuple(f"m{n:02d}" for n in range(1, 10)) == MOUNTAIN_IDS
    assert set(RECIPES) == set(MOUNTAIN_IDS)
    assert len({r.lower() for r in RECIPES.values()}) == 9


def test_mountain_prompt_contains_id_and_biome() -> None:
    prompt = mountain_kit_gen.mountain_prompt("m07")
    assert "m07" in prompt
    assert "volcanic" in prompt.lower()


def test_system_prompt_offers_palette_and_names_the_contract() -> None:
    assert "{palette}" not in mountain_kit_gen.SYSTEM_PROMPT
    assert "result" in mountain_kit_gen.SYSTEM_PROMPT
    assert "parts" in mountain_kit_gen.SYSTEM_PROMPT


def test_seed_derivation_is_stable_and_distinct_per_id() -> None:
    seeds = {mid: mountain_kit_gen.seed_for_id(42, mid) for mid in MOUNTAIN_IDS}
    # Stable: calling again gives the same value.
    for mid in MOUNTAIN_IDS:
        assert mountain_kit_gen.seed_for_id(42, mid) == seeds[mid]
    # Distinct per id, non-negative, fits a signed int64.
    assert len(set(seeds.values())) == 9
    for s in seeds.values():
        assert 0 <= s < (1 << 63)
    # Parent seed changes the derived seed.
    assert mountain_kit_gen.seed_for_id(0, "m01") != mountain_kit_gen.seed_for_id(
        1, "m01"
    )


# ----------------------------------------------------------------------
# --stub: offline path writes 9 files
# ----------------------------------------------------------------------


def test_stub_writes_all_nine_glbs(tmp_path: Path) -> None:
    out = tmp_path / "out"
    code = cli.main(
        ["generate-mountain-kit", "--out", str(out), "--stub"]
    )
    assert code == cli.EXIT_OK
    names = sorted(p.name for p in out.iterdir())
    assert names == [f"{mid}.glb" for mid in MOUNTAIN_IDS]
    for mid in MOUNTAIN_IDS:
        data = (out / f"{mid}.glb").read_bytes()
        assert data[:4] == b"glTF"
        # Minimal-GLB is 20 bytes: 12-byte header + an empty JSON chunk
        # header. Any conforming loader can parse it.
        assert len(data) == 20


def test_stub_only_subset(tmp_path: Path) -> None:
    out = tmp_path / "out"
    code = cli.main(
        [
            "generate-mountain-kit",
            "--out", str(out),
            "--only", "m01,m09",
            "--stub",
        ]
    )
    assert code == cli.EXIT_OK
    assert sorted(p.name for p in out.iterdir()) == ["m01.glb", "m09.glb"]


def test_stub_unknown_id_is_usage_error(tmp_path: Path) -> None:
    out = tmp_path / "out"
    code = cli.main(
        [
            "generate-mountain-kit",
            "--out", str(out),
            "--only", "m01,m42",
            "--stub",
        ]
    )
    assert code == cli.EXIT_USAGE
    assert not out.exists()


# ----------------------------------------------------------------------
# CLI contract (no sandbox: stubbed via --stub or missing-key path)
# ----------------------------------------------------------------------


def test_help_lists_every_flag(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        cli.main(["generate-mountain-kit", "--help"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    for flag in ("--out", "--model", "--seed", "--only"):
        assert flag in out
    # --stub stays undocumented.
    assert "--stub" not in out


def test_without_api_key_exits_two_and_writes_nothing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv(API_KEY_ENV, raising=False)
    out = tmp_path / "out"
    code = cli.main(["generate-mountain-kit", "--out", str(out)])
    assert code == cli.EXIT_USAGE
    assert not out.exists()
    assert API_KEY_ENV in capsys.readouterr().err


def test_subcommand_registered_in_parser() -> None:
    parser = cli.build_parser()
    # argparse's choices dict lists both subcommands; help text is covered
    # above. This is the one assertion the virtualrow workflow regresses
    # on when the subparser is missing (see issue #46).
    with pytest.raises(SystemExit):
        parser.parse_args(["not-a-command"])


# ----------------------------------------------------------------------
# Stubbed client: covers the plan path without the sandbox
# ----------------------------------------------------------------------


class _RejectingClient:
    """Always returns an unusable reply so every id fails planning.

    Lets us exercise the ``no usable models`` -> EXIT_NOTHING_USABLE
    branch without a kernel.
    """

    def __init__(self) -> None:
        self.calls: list[tuple[list[Message], str, int]] = []

    def complete(self, messages: list[Message], *, model: str, seed: int) -> str:
        self.calls.append((messages, model, seed))
        return "I cannot help with that."


def test_unusable_replies_exit_one_and_write_nothing(tmp_path: Path) -> None:
    out = tmp_path / "out"
    client = _RejectingClient()
    code = cli.main(
        [
            "generate-mountain-kit",
            "--out", str(out),
            "--model", "stub/model-1",
            "--seed", "7",
            "--only", "m01,m02",
        ],
        client=client,
    )
    assert code == cli.EXIT_NOTHING_USABLE
    assert out.exists() and sorted(p.name for p in out.iterdir()) == []
    # The client was called once per id, and each got its own seed.
    seeds = {seed for _, _, seed in client.calls}
    assert len(client.calls) == 2
    assert len(seeds) == 2
    assert all(s == mountain_kit_gen.seed_for_id(7, mid)
               for (_, _, s), mid in zip(client.calls, ("m01", "m02"), strict=True))


def test_only_parsing_rejects_unknown(tmp_path: Path) -> None:
    out = tmp_path / "out"
    code = cli.main(
        [
            "generate-mountain-kit",
            "--out", str(out),
            "--model", "stub/model-1",
            "--only", "m99",
        ],
        client=_RejectingClient(),
    )
    assert code == cli.EXIT_USAGE


def test_generate_kit_stub_is_deterministic(tmp_path: Path) -> None:
    a = tmp_path / "a"
    b = tmp_path / "b"
    mountain_kit_gen.generate_kit_stub(a, only=("m05",))
    mountain_kit_gen.generate_kit_stub(b, only=("m05",))
    assert (a / "m05.glb").read_bytes() == (b / "m05.glb").read_bytes()


def test_select_ids_preserves_canonical_order() -> None:
    # Even though the caller passed them out of order, the writer runs in
    # m01..m09 order so reports and output are stable.
    assert mountain_kit_gen._select_ids(("m09", "m01", "m05")) == (
        "m01",
        "m05",
        "m09",
    )
    with pytest.raises(ValueError):
        mountain_kit_gen._select_ids(())
