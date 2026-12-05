"""The scenery visual-quality rubric (issue #57 FR4, FR7, FR8).

Two halves, recorded side by side in ``report.json`` and in each model's
``critique/<slug>/rubric.json``:

* **Measured** (:func:`measure`): checks computed from the built meshes,
  with no model in the loop -- is there a curved primitive, is the whole
  thing one box, does the roof overhang the walls, does a tall building
  stand on a plinth, how far apart are the part colours. They are a pure
  function of the geometry, so the nightly scenery run can compare them
  across model releases and fail on a regression the eye would miss.
* **Graded** (:data:`CRITERIA`): the model's own 1-5 scores of its 4-view
  render, asked for in the self-critique round. Useful as a trend, never
  as a gate: a model grading itself is not a measurement.

The authoring rules of the system prompt (FR7) and the measured checks
are the same list, so a rule the prompt states is a rule the report can
show was met.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Any

import numpy as np
from numpy.typing import NDArray

#: The graded criteria, in the order they are asked for.
CRITERIA: dict[str, str] = {
    "silhouetteVariety": "the outline is varied, not one block",
    "edgeSoftness": "edges read as built, not as sharp plastic prisms",
    "materialContrast": "parts in different materials are visibly different",
    "distinguishable10m": "the parts are distinguishable from 10 m",
    "distinguishable50m": "the parts are distinguishable from 50 m",
    "distinguishable200m": "the model is recognisable from 200 m",
    "roofOverhang": "a building's roof overhangs its walls",
    "notPureBox": "the model is not a plain box",
}
SCORE_MIN, SCORE_MAX = 1, 5

#: Above this many distinct face normals a part has a curved surface (a
#: box has 6, a gable prism 5; a cylinder at the coarsest scenery step
#: already has about 13 sides).
CURVED_NORMALS = 12
#: A building taller than this needs its own plinth part (FR7).
PLINTH_HEIGHT_MM = 6000.0

_ROOF = re.compile(r"roof|eave")
_WALL = re.compile(r"wall|facade|façade|body|house|building|hall")
_PLINTH = re.compile(r"foundation|plinth|footing|base")


@dataclass(frozen=True)
class PartGeometry:
    """One built part, in the model's frame (millimetres)."""

    name: str
    verts: NDArray[np.float64]
    faces: NDArray[np.int64] | NDArray[np.int32]
    colour: str
    filleted: bool = False
    lit: bool = False


def _normals(part: PartGeometry) -> NDArray[np.float64]:
    tri = part.verts[part.faces]
    n = np.cross(tri[:, 1] - tri[:, 0], tri[:, 2] - tri[:, 0])
    length = np.linalg.norm(n, axis=1)
    keep = length > 1e-9
    out: NDArray[np.float64] = n[keep] / length[keep, None]
    return out


def _distinct_normals(part: PartGeometry) -> int:
    n = _normals(part)
    if len(n) == 0:
        return 0
    return len(np.unique(np.round(n, 2), axis=0))


def _is_box(part: PartGeometry) -> bool:
    """Every face axis-aligned, and the part fills its bounding box."""
    n = _normals(part)
    if len(n) == 0:
        return False
    if not np.all(np.isclose(np.abs(n).max(axis=1), 1.0, atol=1e-3)):
        return False
    lo, hi = part.verts.min(axis=0), part.verts.max(axis=0)
    box = float(np.prod(hi - lo))
    if box <= 0:
        return False
    tri = part.verts[part.faces]
    signed = np.einsum("ij,ij->i", tri[:, 0], np.cross(tri[:, 1], tri[:, 2]))
    volume = abs(float(signed.sum())) / 6.0
    return volume >= 0.98 * box


def _luminance(hex_colour: str) -> float:
    h = hex_colour.lstrip("#")
    r, g, b = (int(h[i : i + 2], 16) / 255.0 for i in (0, 2, 4))
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def _bbox(parts: list[PartGeometry]) -> tuple[NDArray[np.float64], NDArray[np.float64]]:
    verts = np.vstack([p.verts for p in parts])
    return verts.min(axis=0), verts.max(axis=0)


def roof_overhang_mm(parts: list[PartGeometry]) -> float | None:
    """How far the roof reaches past the walls on its eaves side, or
    ``None`` when the model has no roof and walls to compare.

    Measured per horizontal axis as the smaller of the two sides, and the
    better axis kept: a gable roof overhangs its eaves, not its gables.
    """
    roofs = [p for p in parts if _ROOF.search(p.name) and len(p.verts)]
    walls = [p for p in parts if _WALL.search(p.name) and len(p.verts)]
    if not roofs or not walls:
        return None
    r_lo, r_hi = _bbox(roofs)
    w_lo, w_hi = _bbox(walls)
    per_axis = [
        float(min(w_lo[a] - r_lo[a], r_hi[a] - w_hi[a])) for a in (0, 1)
    ]
    return round(max(per_axis), 1) + 0.0


def measure(parts: list[PartGeometry], role: str) -> dict[str, Any]:
    """The measured half of the rubric for one built model."""
    built = [p for p in parts if len(p.verts) and len(p.faces)]
    if not built:
        return {"partCount": 0, "checks": {}, "passed": 0, "applicable": 0}
    lo, hi = _bbox(built)
    height = float(hi[2] - lo[2])
    lum = [_luminance(p.colour) for p in built]
    overhang = roof_overhang_mm(built)
    is_building = any(_ROOF.search(p.name) or _WALL.search(p.name) for p in built)
    hero = role.strip().lower() == "hero-landmark"

    checks: dict[str, bool | None] = {
        "curvedPrimitive": any(_distinct_normals(p) > CURVED_NORMALS for p in built),
        "notPureBox": not all(_is_box(p) for p in built),
        "roofOverhang": None if overhang is None else overhang > 0,
        "plinth": (
            any(_PLINTH.search(p.name) for p in built)
            if is_building and height > PLINTH_HEIGHT_MM
            else None
        ),
        "splitAtMaterialSeams": len(built) >= 2 if hero else None,
    }
    applicable = [v for v in checks.values() if v is not None]
    return {
        "partCount": len(built),
        "heightM": round(height / 1000.0, 3) + 0.0,
        "footprintM": [round(float(hi[a] - lo[a]) / 1000.0, 3) + 0.0 for a in (0, 1)],
        "roofOverhangMm": overhang,
        "materialContrast": round(max(lum) - min(lum), 3) + 0.0,
        "filletedParts": sum(p.filleted for p in built),
        "litParts": sum(p.lit for p in built),
        "checks": checks,
        "passed": sum(bool(v) for v in applicable),
        "applicable": len(applicable),
    }


def critique_prompt(slug: str, measured: dict[str, Any]) -> str:
    """The self-critique request that goes with the 4-view render."""
    rubric = "\n".join(f"- {key}: {text}" for key, text in CRITERIA.items())
    failed = [k for k, v in measured.get("checks", {}).items() if v is False]
    measured_line = (
        "Measured checks that failed: " + ", ".join(failed) + "."
        if failed
        else "Every measured check passed."
    )
    return (
        f"Above is a 4-view render (front, right, top, iso) of '{slug}' as "
        "it was exported. Grade it from 1 (poor) to 5 (excellent) on each "
        f"criterion:\n{rubric}\n\n{measured_line}\n\n"
        "Then revise the model once to fix its weakest criteria. Keep the "
        "same conventions, palette and part naming rules as before.\n"
        'Reply with one JSON object and nothing else: {"scores": {criterion: '
        'integer}, "notes": "one or two sentences", "parts": [the complete '
        "revised parts list, each {name, colour, code, lit?}]}. Omit "
        '"parts" to keep the model as it is.'
    )


def grade_prompt(slug: str) -> str:
    """The follow-up that grades the revision's render, with no revision."""
    rubric = "\n".join(f"- {key}: {text}" for key, text in CRITERIA.items())
    return (
        f"Above is the 4-view render of your revised '{slug}'. Grade it on "
        f"the same criteria, 1 to 5:\n{rubric}\n\n"
        'Reply with one JSON object and nothing else: {"scores": {criterion: '
        'integer}, "notes": "one sentence"}.'
    )


def parse_scores(raw: object) -> dict[str, int]:
    """The model's scores, clamped to 1-5, for the known criteria only."""
    if not isinstance(raw, dict):
        return {}
    scores: dict[str, int] = {}
    for key in CRITERIA:
        value = raw.get(key)
        if isinstance(value, bool) or not isinstance(value, int | float):
            continue
        if not math.isfinite(value):
            continue
        scores[key] = int(min(SCORE_MAX, max(SCORE_MIN, round(value))))
    return scores


def mean_score(scores: dict[str, int]) -> float | None:
    if not scores:
        return None
    return round(float(sum(scores.values())) / len(scores), 3) + 0.0


def regressions(old_report: dict[str, Any], new_report: dict[str, Any]) -> list[str]:
    """Measured-rubric regressions between two ``report.json`` files (FR8).

    Models are matched by ``modelId``. A regression is a measured check
    that passed before and fails now, or fewer checks passed overall. The
    graded scores are deliberately not compared: a model grading itself
    is a trend line, not a gate. A model that was written before and is
    not written now is a regression too.
    """

    def measured(report: dict[str, Any]) -> dict[str, dict[str, Any] | None]:
        out: dict[str, dict[str, Any] | None] = {}
        for model in report.get("models", []):
            rubric = model.get("rubric") or {}
            out[str(model.get("modelId"))] = (
                rubric.get("measured") if model.get("filename") else None
            )
        return out

    before, after = measured(old_report), measured(new_report)
    found: list[str] = []
    for model_id, old in sorted(before.items()):
        if old is None:
            continue
        new = after.get(model_id)
        if new is None:
            found.append(f"{model_id}: no longer written")
            continue
        for check, passed in sorted(old.get("checks", {}).items()):
            if passed is True and new.get("checks", {}).get(check) is False:
                found.append(f"{model_id}: {check} passed before and fails now")
        if new.get("passed", 0) < old.get("passed", 0):
            found.append(
                f"{model_id}: {new.get('passed', 0)} measured checks pass, "
                f"down from {old.get('passed', 0)}"
            )
    return found
