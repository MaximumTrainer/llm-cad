"""Prompt recipes for ``llm-cad generate-mountain-kit`` (issue #46).

Nine distant-mountain silhouettes keyed by id. Each recipe is one
sentence that gets appended to the shared system prompt in
:mod:`cad_mcp.mountain_kit_gen` so the model knows which biome it is
sculpting. Virtualrow #891 §2 uses them as a 1-2 km-wide ridge card plus
a 150 m LOD1 silhouette plane.
"""
from __future__ import annotations

# Nine biomes per #46 FR1. Order is stable: m01..m09.
MOUNTAIN_IDS: tuple[str, ...] = (
    "m01",
    "m02",
    "m03",
    "m04",
    "m05",
    "m06",
    "m07",
    "m08",
    "m09",
)

RECIPES: dict[str, str] = {
    "m01": (
        "Alpine granite: a sharp, glacier-carved horn with bare grey rock "
        "above a pale snowfield shoulder and dark conifer treeline below."
    ),
    "m02": (
        "Rockies conifer: a long rounded ridge of dark forested slopes with "
        "exposed scree near the summit, suggesting a Colorado Front Range."
    ),
    "m03": (
        "Scottish highland: a weathered, heather-brown massif with rounded "
        "shoulders and a steep buttress on one flank, no trees above the glen."
    ),
    "m04": (
        "Scandinavian fjord: a steep granite cliff dropping almost vertically "
        "into water, with patches of dark green moss and a flat summit plateau."
    ),
    "m05": (
        "Appalachian haze: layered, rolling blue-green ridges receding into a "
        "soft haze, each lower than the last, no sharp peaks."
    ),
    "m06": (
        "Mediterranean sun-bleached: a pale limestone massif with dry ochre "
        "slopes and sparse olive-green scrub; sharp karstic ridges."
    ),
    "m07": (
        "Volcanic cone: a symmetric stratovolcano with a narrow snow cap, "
        "dark basaltic flanks and a faint lava-flow fan at the base."
    ),
    "m08": (
        "Southwest mesa: a flat-topped red-rock mesa with vertical sandstone "
        "cliffs and a sloping talus apron of lighter debris."
    ),
    "m09": (
        "UK rolling moor: a low, grassy ridge with gentle swells and a single "
        "rounded tor near the crest; open, treeless, muted green-brown."
    ),
}

assert set(RECIPES) == set(MOUNTAIN_IDS)
