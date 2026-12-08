"""``llm-cad`` command-line entry point (SPEC 10.5).

Subcommands:

``generate-course``
    Turn a rownative course JSON into scenery GLBs, ``placements.json``
    and ``report.json`` with no MCP host in the loop. Built for
    virtualrow's monthly scenery workflow (issue #42).

``generate-mountain-kit``
    Build the nine distant-mountain silhouettes (``m01``..``m09``, LOD0
    and LOD1 each) from the ``mountains/`` prompt bundle, for
    virtualrow's one-shot mountain-kit workflow (issue #46).

``generate-textures``
    Write the shared scenery texture set (KTX2 + PNG, ``SOURCES.json``,
    ``LICENSES.md``) on its own, for virtualrow to ship once (issue #45).
    No model call. Exit ``0`` on success, ``2`` when it cannot write.

Exit codes, for the two model-driven commands:

* ``0`` -- at least one GLB (for the kit: one LOD0 + LOD1 pair) was
  written;
* ``1`` -- the run completed but produced nothing usable (``report.json``
  says why);
* ``2`` -- the run could not start: bad arguments, no API key, an
  unreadable course file, an unknown ``--only`` id. Nothing is written.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

from cad_mcp import course_gen, detail, mountain_kit, scenery_textures
from cad_mcp.llm_client import (
    ANTHROPIC_FABLE_MODEL,
    ANTHROPIC_OPUS_MODEL,
    API_KEY_ENV,
    OPENROUTER_FABLE_MODEL,
    OPENROUTER_OPUS_MODEL,
    PROVIDER_ANTHROPIC,
    PROVIDER_OPENAI_COMPATIBLE,
    AnthropicClient,
    ModelClient,
    OpenAICompatibleClient,
    api_key_from_env,
    default_model_for,
    provider_for,
)

EXIT_OK = 0
EXIT_NOTHING_USABLE = 1
EXIT_USAGE = 2


def _positive_int(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return value


def _add_detail_flags(cmd: argparse.ArgumentParser) -> None:
    """``--detail`` / ``--tess-linear`` / ``--tess-angular`` (issue #53)."""
    cmd.add_argument(
        "--detail",
        choices=detail.PRESETS,
        default=None,
        help=(
            "mesh detail preset (default: $CAD_MCP_DETAIL, else "
            f"{detail.DEFAULT_PRESET}); 'medium' reproduces the output from "
            "before presets existed. The size budgets still win: a GLB over "
            "budget falls back to coarser steps."
        ),
    )
    cmd.add_argument(
        "--tess-linear",
        type=float,
        default=None,
        metavar="FRACTION",
        help=(
            "linear deflection as a fraction of the model's bounding-box "
            f"diagonal ({detail.MIN_SCENERY_FRACTION}-"
            f"{detail.MAX_SCENERY_FRACTION}, floored at 1 mm); overrides "
            "the preset"
        ),
    )
    cmd.add_argument(
        "--tess-angular",
        type=float,
        default=None,
        metavar="RAD",
        help=(
            f"angular deflection in radians ({detail.MIN_ANGULAR_RAD}-"
            f"{detail.MAX_ANGULAR_RAD}); overrides the preset"
        ),
    )


def _scenery_tessellation(
    args: argparse.Namespace, tail: tuple[float, ...]
) -> detail.SceneryTessellation | None:
    """The run's tessellation ladder; ``None`` (after printing why) when
    a value is out of range."""
    try:
        return detail.resolve_scenery(
            args.detail, args.tess_linear, args.tess_angular, tail=tail
        )
    except detail.DetailError as exc:
        print(f"llm-cad: {exc} {exc.hint} Nothing was written.", file=sys.stderr)
        return None


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="llm-cad",
        description="Headless llm-cad commands. The MCP server is `cad-mcp`.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    gen = sub.add_parser(
        "generate-course",
        help="generate scenery GLBs and placements for one rownative course",
        description=(
            "Generate scenery GLBs, placements.json and report.json for one "
            f"rownative course. Reads the model API key from {API_KEY_ENV}. "
            "Exit 0 when at least one GLB is written, 1 when nothing usable "
            "was produced, 2 when the run could not start."
        ),
    )
    gen.add_argument(
        "--course-json",
        required=True,
        type=Path,
        metavar="PATH",
        help="path to the rownative course JSON",
    )
    gen.add_argument(
        "--out",
        required=True,
        type=Path,
        metavar="DIR",
        help="directory to write <slug>.glb, placements.json and report.json",
    )
    gen.add_argument(
        "--model",
        default=None,
        metavar="ID",
        help=(
            f"model id (default: {ANTHROPIC_FABLE_MODEL} at --detail high or "
            f"ultra, {ANTHROPIC_OPUS_MODEL} at low or medium, with an Anthropic "
            f"key; else {OPENROUTER_FABLE_MODEL} or {OPENROUTER_OPUS_MODEL} "
            "via OpenRouter)"
        ),
    )
    gen.add_argument(
        "--seed",
        type=int,
        default=0,
        metavar="INT",
        help="sampling seed passed to the model (default: 0)",
    )
    gen.add_argument(
        "--max-models",
        type=_positive_int,
        default=3,
        metavar="N",
        help="most models to generate (default: 3)",
    )
    gen.add_argument(
        "--no-textures",
        dest="textures",
        action="store_false",
        help=(
            "export every part flat-coloured, with no UVs and no textures/ "
            "directory (default: walls, roofs and trunks are textured)"
        ),
    )
    gen.add_argument(
        "--no-critique",
        dest="critique",
        action="store_false",
        help=(
            "skip the self-critique round: no 4-view render back to the model, "
            "no revision and no critique/ directory (default: one graded "
            "revise round per model)"
        ),
    )
    gen.add_argument(
        "--no-shading",
        dest="shading",
        action="store_false",
        help=(
            "export flat baseColorFactor colours with no COLOR_0 (default: "
            "colour baked per vertex with seeded jitter and ambient occlusion)"
        ),
    )
    _add_detail_flags(gen)

    kit = sub.add_parser(
        "generate-mountain-kit",
        help="generate the m01..m09 distant-mountain silhouette kit",
        description=(
            "Generate the distant-mountain kit from the mountains/ prompt "
            "bundle: <id>.glb (LOD0 ridge card) and <id>.lod1.glb (LOD1 "
            "silhouette plane) per model, report.json and a LICENSES.md "
            f"fragment. Reads the model API key from {API_KEY_ENV} unless "
            "--stub is given. Exit 0 when at least one model is written, 1 "
            "when none is, 2 when the run could not start."
        ),
    )
    kit.add_argument(
        "--out",
        required=True,
        type=Path,
        metavar="DIR",
        help="directory to write the GLBs, report.json and LICENSES.md",
    )
    kit.add_argument(
        "--model",
        default=None,
        metavar="ID",
        help=(
            f"model id (default: {ANTHROPIC_FABLE_MODEL} at --detail high or "
            f"ultra, {ANTHROPIC_OPUS_MODEL} at low or medium, with an Anthropic "
            f"key; else {OPENROUTER_FABLE_MODEL} or {OPENROUTER_OPUS_MODEL} "
            "via OpenRouter)"
        ),
    )
    kit.add_argument(
        "--seed",
        type=int,
        default=0,
        metavar="INT",
        help=(
            "kit seed (default: 0); each model's seed is a hash of this and "
            "its id, so a model keeps its silhouette across runs"
        ),
    )
    kit.add_argument(
        "--only",
        type=_id_list,
        default=None,
        metavar="ID,ID,...",
        help="build only these model ids, e.g. m01,m02",
    )
    kit.add_argument(
        "--stub",
        action="store_true",
        help="write placeholder GLBs with no model call and no API key",
    )
    _add_detail_flags(kit)

    tex = sub.add_parser(
        "generate-textures",
        help="write the shared scenery texture set",
        description=(
            "Write the shared wall, roof and bark textures that textured "
            "scenery GLBs reference: <name>.png and <name>_normal.png, "
            "<name>.ktx2 (UASTC, mipmapped) when KhronosGroup's ktx CLI is "
            f"on PATH or in ${scenery_textures.KTX_ENV}, SOURCES.json and "
            "LICENSES.md. No model call."
        ),
    )
    tex.add_argument(
        "--out",
        required=True,
        type=Path,
        metavar="DIR",
        help="directory to write the texture set",
    )
    tex.add_argument(
        "--png-only",
        action="store_true",
        help="skip KTX2 even when the ktx CLI is available",
    )
    return parser


def _id_list(text: str) -> list[str]:
    ids = [part.strip() for part in text.split(",") if part.strip()]
    if not ids:
        raise argparse.ArgumentTypeError("expected one or more ids, e.g. m01,m02")
    return ids


def _resolve_client(
    args: argparse.Namespace, client: ModelClient | None, preset: str
) -> ModelClient | None:
    """The model client for a run, filling in ``args.model`` from the
    run's detail *preset* when it was not given; ``None`` (after printing
    why) when the run cannot start."""
    if client is not None:
        if args.model is None:
            args.model = default_model_for(PROVIDER_OPENAI_COMPATIBLE, preset)
        return client
    key = api_key_from_env()
    if key is None:
        print(
            f"llm-cad: {API_KEY_ENV} is not set; refusing to run. "
            "Nothing was written.",
            file=sys.stderr,
        )
        return None
    try:
        provider = provider_for(key)
    except ValueError as exc:
        print(f"llm-cad: {exc}. Nothing was written.", file=sys.stderr)
        return None
    if args.model is None:
        args.model = default_model_for(provider, preset)
    return (
        AnthropicClient(key)
        if provider == PROVIDER_ANTHROPIC
        else OpenAICompatibleClient(key)
    )


def generate_course(args: argparse.Namespace, client: ModelClient | None = None) -> int:
    tess = _scenery_tessellation(args, course_gen.TESS_TAIL)
    if tess is None:
        return EXIT_USAGE
    client = _resolve_client(args, client, tess.preset)
    if client is None:
        return EXIT_USAGE

    try:
        course = course_gen.load_course(args.course_json)
    except course_gen.CourseError as exc:
        print(f"llm-cad: {exc}. Nothing was written.", file=sys.stderr)
        return EXIT_USAGE

    result = course_gen.generate(
        course,
        args.out,
        client=client,
        model=args.model,
        seed=args.seed,
        max_models=args.max_models,
        tessellation=tess,
        textures=args.textures,
        critique=args.critique,
        shading=args.shading,
    )

    for outcome in result.outcomes:
        if outcome.filename:
            print(f"wrote {outcome.filename} ({outcome.glb_gzip_bytes} B gzipped)")
        else:
            print(f"failed {outcome.slug}: {outcome.error}", file=sys.stderr)
    if result.plan_error:
        print(f"llm-cad: no plan from the model: {result.plan_error}", file=sys.stderr)

    if result.written:
        return EXIT_OK
    print(
        "llm-cad: no usable models were produced; see report.json.",
        file=sys.stderr,
    )
    return EXIT_NOTHING_USABLE


def generate_mountain_kit(
    args: argparse.Namespace, client: ModelClient | None = None
) -> int:
    try:
        bundle = mountain_kit.load_bundle()
        mountain_kit.select(bundle, args.only)
    except (OSError, ValueError) as exc:
        print(f"llm-cad: {exc}. Nothing was written.", file=sys.stderr)
        return EXIT_USAGE
    tess = _scenery_tessellation(args, mountain_kit.TESS_TAIL)
    if tess is None:
        return EXIT_USAGE

    if args.stub:
        result = mountain_kit.generate_stub(
            bundle, args.out, seed=args.seed, only=args.only
        )
    else:
        client = _resolve_client(args, client, tess.preset)
        if client is None:
            return EXIT_USAGE
        result = mountain_kit.generate(
            bundle,
            args.out,
            client=client,
            model=args.model,
            seed=args.seed,
            only=args.only,
            tessellation=tess,
        )

    for outcome in result.outcomes:
        if outcome.written:
            sizes = ", ".join(
                f"{outcome.filenames[lod]} ({outcome.glb_gzip_bytes[lod]} B gzipped)"
                for lod in mountain_kit.LODS
            )
            print(f"wrote {sizes}")
        else:
            print(f"failed {outcome.id}: {outcome.error}", file=sys.stderr)

    if result.written:
        return EXIT_OK
    print(
        "llm-cad: no usable models were produced; see report.json.",
        file=sys.stderr,
    )
    return EXIT_NOTHING_USABLE


def generate_textures(args: argparse.Namespace) -> int:
    encoder = None if args.png_only else scenery_textures.find_encoder()
    if encoder is None and not args.png_only:
        print(
            "llm-cad: no ktx CLI found (KTX-Software 4.3+); writing PNG only.",
            file=sys.stderr,
        )
    try:
        written = scenery_textures.write_set(args.out, encoder)
    except (OSError, RuntimeError) as exc:
        print(f"llm-cad: could not write the texture set: {exc}", file=sys.stderr)
        return EXIT_USAGE
    print(f"wrote {len(written.files)} files to {args.out}")
    return EXIT_OK


def main(
    argv: Sequence[str] | None = None, *, client: ModelClient | None = None
) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "generate-course":
        return generate_course(args, client)
    if args.command == "generate-mountain-kit":
        return generate_mountain_kit(args, client)
    if args.command == "generate-textures":
        return generate_textures(args)
    return EXIT_USAGE  # pragma: no cover - argparse enforces the choices


def entrypoint() -> None:
    sys.exit(main())
