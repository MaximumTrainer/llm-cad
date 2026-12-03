"""Mesh detail: named presets and explicit tessellation overrides (issue #53).

Every mesh this project produces comes from tessellating a B-rep at a
linear and an angular deflection. Both used to be constants in code, so
a curved surface was as faceted as the constant said and no caller could
ask for better. This module is the one place those numbers live now.

Two scales, one vocabulary:

* **MCP path** (``render_views``, ``validate_mesh``, ``export_model``):
  printable parts in millimetres, so the linear deflection is absolute.
* **Scenery** (``generate-course``, ``generate-mountain-kit``): models
  metres to kilometres across, so the linear deflection is a *fraction of
  the model's bounding-box diagonal*, floored at 1 mm by the caller.

``medium`` is exactly what shipped before presets existed, on both scales,
so ``detail="medium"`` reproduces the earlier output byte for byte. The
default is ``high``.

Precedence, highest first: an explicit tolerance argument, the caller's
``detail``, the ``CAD_MCP_TESS_LINEAR`` / ``CAD_MCP_TESS_ANGULAR``
server-wide overrides (MCP path only, and only when the caller named no
preset), the ``CAD_MCP_DETAIL`` preset, and finally ``high``.

Guard rails: a linear deflection under 0.01 mm or an angular one under
0.02 rad asks OCCT for a mesh that can run to millions of triangles and
past ``CAD_MCP_GEOMETRY_TIMEOUT_S``; both are refused with a structured
error before any tessellation starts.
"""
from __future__ import annotations

import os
from dataclasses import dataclass

PRESETS: tuple[str, ...] = ("low", "medium", "high", "ultra")
DEFAULT_PRESET = "high"
#: The preset that reproduces the output from before presets existed.
LEGACY_PRESET = "medium"

DETAIL_ENV = "CAD_MCP_DETAIL"
LINEAR_ENV = "CAD_MCP_TESS_LINEAR"
ANGULAR_ENV = "CAD_MCP_TESS_ANGULAR"

#: Guard rails (issue #53 §6). Below these OCCT's triangle count grows
#: faster than any budget this project has.
MIN_LINEAR_MM = 0.01
MIN_ANGULAR_RAD = 0.02
#: Above ~90 degrees per segment a cylinder is a triangle: not a mesh
#: anyone asked for, and almost certainly a degrees/radians mix-up.
MAX_ANGULAR_RAD = 1.6
#: Scenery linear deflection as a fraction of the bounding-box diagonal.
MIN_SCENERY_FRACTION = 0.0002
MAX_SCENERY_FRACTION = 0.1

# (linear mm, angular rad). medium = the old render.TESS_LINEAR/ANGULAR.
_MCP: dict[str, tuple[float, float]] = {
    "low": (0.2, 0.2),
    "medium": (0.1, 0.1),
    "high": (0.05, 0.05),
    "ultra": (0.02, 0.03),
}

# (fraction of diagonal, angular rad). medium = the old course_gen
# _TESS_STEPS[0] and _TESS_ANGULAR_RAD. high is 0.2 rad (about 11 deg):
# a cylinder goes from about 13 segments to about 32.
_SCENERY: dict[str, tuple[float, float]] = {
    "low": (0.004, 0.8),
    "medium": (0.002, 0.5),
    "high": (0.001, 0.2),
    "ultra": (0.0005, 0.1),
}

# gen_ai_mesh target_polycount per preset. medium is the old default.
# ultra is the sewing ceiling (mesh_to_brep.MAX_SEW_TRIANGLES default):
# Meshy will build more, but anything above it is simplified back down
# before it becomes a B-rep, so asking for more only costs time.
_POLYCOUNT: dict[str, int] = {
    "low": 2000,
    "medium": 4000,
    "high": 10000,
    "ultra": 20000,
}


class DetailError(ValueError):
    """A preset name or tolerance that cannot be used.

    Carries a ``hint`` so tools can return it as a structured error.
    """

    def __init__(self, message: str, hint: str) -> None:
        super().__init__(message)
        self.hint = hint


@dataclass(frozen=True)
class Tessellation:
    """A resolved request: which preset, and the deflections to use."""

    preset: str
    linear: float
    angular: float

    def as_report(self) -> dict[str, float | str]:
        """For tool responses: what was actually used."""
        return {
            "detail": self.preset,
            "linear_mm": self.linear,
            "angular_rad": self.angular,
        }


def _check_preset(name: str, source: str) -> str:
    preset = name.strip().lower()
    if preset not in PRESETS:
        raise DetailError(
            f"Unknown detail preset {name!r} (from {source}).",
            hint=f"Use one of: {', '.join(PRESETS)}.",
        )
    return preset


def default_preset() -> str:
    """``CAD_MCP_DETAIL`` when set, else ``high``."""
    raw = os.environ.get(DETAIL_ENV, "").strip()
    return _check_preset(raw, DETAIL_ENV) if raw else DEFAULT_PRESET


def _env_float(name: str) -> float | None:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError:
        raise DetailError(
            f"{name}={raw!r} is not a number.",
            hint=f"Set {name} to a number, or unset it.",
        ) from None


def check_angular(angular: float) -> float:
    if not MIN_ANGULAR_RAD <= angular <= MAX_ANGULAR_RAD:
        raise DetailError(
            f"angular_tolerance {angular} rad is out of range.",
            hint=(
                f"Use {MIN_ANGULAR_RAD}-{MAX_ANGULAR_RAD} rad. Finer than "
                f"{MIN_ANGULAR_RAD} explodes the triangle count; values are "
                "radians, not degrees."
            ),
        )
    return angular


def check_linear(linear: float) -> float:
    if not linear >= MIN_LINEAR_MM:
        raise DetailError(
            f"tolerance {linear} mm is below the {MIN_LINEAR_MM} mm minimum.",
            hint=(
                f"Use at least {MIN_LINEAR_MM} mm, or a preset "
                f"({', '.join(PRESETS)}). Finer meshes run to millions of "
                "triangles."
            ),
        )
    return linear


def check_fraction(fraction: float) -> float:
    if not MIN_SCENERY_FRACTION <= fraction <= MAX_SCENERY_FRACTION:
        raise DetailError(
            f"linear tessellation fraction {fraction} is out of range.",
            hint=(
                f"Use {MIN_SCENERY_FRACTION}-{MAX_SCENERY_FRACTION} "
                "(a fraction of the model's bounding-box diagonal)."
            ),
        )
    return fraction


def resolve(
    detail: str | None = None,
    tolerance: float | None = None,
    angular_tolerance: float | None = None,
) -> Tessellation:
    """The MCP-path tessellation for a tool call.

    Raises :class:`DetailError` for an unknown preset or a tolerance
    outside the guard rails.
    """
    if detail is not None:
        preset = _check_preset(detail, "detail")
        linear, angular = _MCP[preset]
    else:
        preset = default_preset()
        linear, angular = _MCP[preset]
        env_linear = _env_float(LINEAR_ENV)
        env_angular = _env_float(ANGULAR_ENV)
        if env_linear is not None:
            linear = env_linear
        if env_angular is not None:
            angular = env_angular
    if tolerance is not None:
        linear = tolerance
    if angular_tolerance is not None:
        angular = angular_tolerance
    return Tessellation(preset, check_linear(linear), check_angular(angular))


@dataclass(frozen=True)
class SceneryTessellation:
    """Scenery request: the preset, the first step, and the ladder.

    ``ladder`` is ``(fraction, angular)`` steps from the requested
    density downwards; the GLB writer keeps the first that fits the size
    budget.
    """

    preset: str
    fraction: float
    angular: float
    ladder: tuple[tuple[float, float], ...]

    def as_report(self) -> dict[str, float | str]:
        return {
            "detail": self.preset,
            "linearFraction": self.fraction,
            "angularRad": self.angular,
        }


def resolve_scenery(
    detail: str | None = None,
    fraction: float | None = None,
    angular: float | None = None,
    *,
    tail: tuple[float, ...] = (),
) -> SceneryTessellation:
    """The scenery tessellation ladder for one run.

    The ladder starts at the requested density and steps down: through
    each coarser preset as far as ``medium``, then through *tail*, the
    command's existing coarser fractions. Every step is at least as
    coarse as the one before in both deflections, so falling back never
    makes a mesh denser. With ``detail="medium"`` and no overrides the
    ladder is exactly ``medium`` followed by *tail*, the old behaviour.
    """
    preset = _check_preset(detail, "--detail") if detail else default_preset()
    base_fraction, base_angular = _SCENERY[preset]
    first = (
        check_fraction(fraction if fraction is not None else base_fraction),
        check_angular(angular if angular is not None else base_angular),
    )

    steps: list[tuple[float, float]] = [first]

    def push(f: float, a: float) -> None:
        last_f, last_a = steps[-1]
        step = (max(f, last_f), max(a, last_a))
        if step != steps[-1]:
            steps.append(step)

    order = list(PRESETS)
    legacy = order.index(LEGACY_PRESET)
    for name in reversed(order[legacy : order.index(preset)]):
        push(*_SCENERY[name])
    for f in tail:
        if f > steps[-1][0]:
            push(f, _SCENERY[LEGACY_PRESET][1])
    return SceneryTessellation(preset, first[0], first[1], tuple(steps))


def target_polycount(detail: str | None = None) -> int:
    """gen_ai_mesh's default ``target_polycount`` for a preset."""
    preset = _check_preset(detail, "detail") if detail else default_preset()
    return _POLYCOUNT[preset]


def mcp_preset(preset: str) -> tuple[float, float]:
    """``(linear mm, angular rad)`` for a preset on the MCP path."""
    return _MCP[_check_preset(preset, "preset")]


def scenery_preset(preset: str) -> tuple[float, float]:
    """``(fraction, angular rad)`` for a preset on the scenery path."""
    return _SCENERY[_check_preset(preset, "preset")]
