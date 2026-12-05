"""Per-vertex colour for scenery GLBs: seeded jitter and baked AO (issue #57).

Two build-time passes that make a flat-painted model read as a real one
without costing the renderer anything. Both end up in ``COLOR_0``, four
normalised bytes per vertex, so virtualrow draws the same vertex count
with no extra texture and no extra draw call:

* **Jitter (FR2).** Each part is split into the eight octants of its
  bounding box, and each octant gets a brightness factor in
  ``[JITTER_MIN, JITTER_MAX]`` hashed from the model's slug, the part's
  name and the octant. A long wall stops being one uniform paint chip.
  The hash is BLAKE2b, never Python's ``hash()``, which is salted per
  process and would break byte-identical output (SPEC §10.5 H7).
* **Ambient occlusion (FR3).** Every vertex (in practice, every small
  cell of vertices facing one way) casts a fixed fan of rays over the
  hemisphere about its normal against the *whole model*, so
  eaves darken the wall under them and an arch darkens its own soffit.
  The occluded fraction, counting only hits nearer than
  ``AO_REACH`` of the model's diagonal, darkens the vertex down to at
  most ``AO_FLOOR``. The directions are a Fibonacci spiral, not random,
  so the result is a pure function of the mesh.

The two compose multiplicatively with the part's base colour:
``COLOR_0 = baseColour * jitter * ao``. A textured part uses white as its
base colour, so its texture is modulated by jitter and AO alone.
"""

from __future__ import annotations

import hashlib
import math

import numpy as np
from numpy.typing import NDArray

JITTER_MIN = 0.92
JITTER_MAX = 1.08

#: Darkest a fully enclosed vertex gets. Real ambient light never reaches
#: zero, and a black crease reads as a hole at distance.
AO_FLOOR = 0.55
#: Occluders farther than this fraction of the model's diagonal do not
#: count: a distant tree does not shade a wall's corner.
AO_REACH = 0.25
#: Rays per vertex at most, and the total ray budget per model. The pure
#: numpy intersector costs about 30 us a ray, so a dense model gets fewer
#: rays per vertex rather than a longer run.
AO_RAYS = 16
AO_MIN_RAYS = 4
AO_RAY_BUDGET = 120_000
#: Occlusion is sampled once per cell of a grid this many cells across the
#: model's diagonal (and per coarse normal direction); see
#: :func:`clustered_occlusion`.
AO_CELLS = 64

Floats = NDArray[np.float64]


def jitter(verts: Floats, slug: str, part: str) -> Floats:
    """Brightness factor per vertex, from the part's bounding-box octant."""
    if len(verts) == 0:
        return np.ones(0)
    centre = (verts.min(axis=0) + verts.max(axis=0)) / 2.0
    octant = (
        (verts[:, 0] >= centre[0]).astype(int)
        | ((verts[:, 1] >= centre[1]).astype(int) << 1)
        | ((verts[:, 2] >= centre[2]).astype(int) << 2)
    )
    table = np.array([_factor(slug, part, i) for i in range(8)])
    factors: Floats = table[octant]
    return factors


def _factor(slug: str, part: str, octant: int) -> float:
    digest = hashlib.blake2b(
        f"{slug}\x00{part}\x00{octant}".encode(), digest_size=8
    ).digest()
    unit = int.from_bytes(digest, "little") / float(2**64 - 1)
    return JITTER_MIN + (JITTER_MAX - JITTER_MIN) * unit


def _hemisphere(n: int) -> Floats:
    """*n* fixed directions spread over the +Z hemisphere, cosine-weighted
    so rays near the horizon (which hit the ground plane of every model)
    do not dominate."""
    golden = math.pi * (3.0 - math.sqrt(5.0))
    i = np.arange(n, dtype=np.float64)
    r = np.sqrt((i + 0.5) / n)
    theta = golden * i
    z = np.sqrt(np.maximum(0.0, 1.0 - r * r))
    dirs: Floats = np.stack([r * np.cos(theta), r * np.sin(theta), z], axis=1)
    return dirs


def _frames(normals: Floats) -> tuple[Floats, Floats]:
    """Two unit tangents per normal, completing a right-handed frame."""
    helper = np.where(
        (np.abs(normals[:, 2]) < 0.9)[:, None],
        np.array([0.0, 0.0, 1.0]),
        np.array([1.0, 0.0, 0.0]),
    )
    t1 = np.cross(helper, normals)
    t1 /= np.linalg.norm(t1, axis=1, keepdims=True)
    t2 = np.cross(normals, t1)
    return t1, t2


def ambient_occlusion(
    verts: Floats,
    normals: Floats,
    occluder_verts: Floats,
    occluder_faces: NDArray[np.int64] | NDArray[np.int32],
    *,
    ray_budget: int = AO_RAY_BUDGET,
) -> Floats:
    """Light reaching each vertex, in ``[AO_FLOOR, 1]``.

    *occluder_verts* / *occluder_faces* is the whole model, the part
    itself included, in the same frame as *verts*.
    """
    import trimesh
    from trimesh.ray.ray_triangle import RayMeshIntersector

    n = len(verts)
    if n == 0 or len(occluder_faces) == 0:
        return np.ones(n)
    rays = max(AO_MIN_RAYS, min(AO_RAYS, ray_budget // max(n, 1)))
    lo, hi = occluder_verts.min(axis=0), occluder_verts.max(axis=0)
    diagonal = float(np.linalg.norm(hi - lo)) or 1.0
    reach = diagonal * AO_REACH
    eps = diagonal * 1e-4

    norms = np.linalg.norm(normals, axis=1, keepdims=True)
    unit = np.where(norms > 0, normals / np.maximum(norms, 1e-12), [0.0, 0.0, 1.0])
    t1, t2 = _frames(unit)
    local = _hemisphere(rays)
    dirs = (
        local[None, :, 0:1] * t1[:, None, :]
        + local[None, :, 1:2] * t2[:, None, :]
        + local[None, :, 2:3] * unit[:, None, :]
    ).reshape(-1, 3)
    origins = np.repeat(verts + unit * eps, rays, axis=0)

    scene = trimesh.Trimesh(
        vertices=occluder_verts, faces=occluder_faces, process=False
    )
    _, hit_ray, where = RayMeshIntersector(scene).intersects_id(
        origins, dirs, multiple_hits=False, return_locations=True
    )
    blocked = np.zeros(len(origins), dtype=bool)
    if len(hit_ray):
        dist = np.linalg.norm(where - origins[hit_ray], axis=1)
        near = hit_ray[(dist > eps) & (dist <= reach)]
        blocked[near] = True
    occluded = blocked.reshape(n, rays).mean(axis=1)
    light: Floats = 1.0 - (1.0 - AO_FLOOR) * occluded
    return light


def clustered_occlusion(
    verts: Floats,
    normals: Floats,
    occluder_verts: Floats,
    occluder_faces: NDArray[np.int64] | NDArray[np.int32],
    *,
    cells: int = AO_CELLS,
) -> Floats:
    """:func:`ambient_occlusion` for a whole model's vertices, sampled once
    per cell of a grid ``diagonal / cells`` on a side and per coarse
    normal direction, then shared by every vertex in that cell.

    A dense hero landmark has tens of thousands of vertices, most of them
    a few millimetres from a neighbour that sees the same sky; casting a
    fan from each costs minutes and changes nothing a rower can see.
    Clustering bounds the work by surface area, not by triangle count.
    """
    n = len(verts)
    if n == 0:
        return np.ones(0)
    lo, hi = occluder_verts.min(axis=0), occluder_verts.max(axis=0)
    cell = (float(np.linalg.norm(hi - lo)) or 1.0) / cells
    norms = np.linalg.norm(normals, axis=1, keepdims=True)
    unit = np.where(norms > 0, normals / np.maximum(norms, 1e-12), [0.0, 0.0, 1.0])
    keys = np.concatenate(
        [np.floor(verts / cell).astype(np.int64), np.round(unit * 2).astype(np.int64)],
        axis=1,
    )
    _, inverse, counts = np.unique(
        keys, axis=0, return_inverse=True, return_counts=True
    )
    inverse = inverse.reshape(-1)
    groups = len(counts)
    centre = np.zeros((groups, 3))
    facing = np.zeros((groups, 3))
    np.add.at(centre, inverse, verts)
    np.add.at(facing, inverse, unit)
    centre /= counts[:, None]
    facing /= np.maximum(np.linalg.norm(facing, axis=1, keepdims=True), 1e-12)
    light = ambient_occlusion(centre, facing, occluder_verts, occluder_faces)
    out: Floats = light[inverse]
    return out


def vertex_colours(
    base_rgb: tuple[float, float, float], factors: Floats
) -> NDArray[np.uint8]:
    """``COLOR_0`` as RGBA bytes: *base_rgb* (0-1) scaled per vertex."""
    rgb = np.clip(np.asarray(base_rgb)[None, :] * factors[:, None], 0.0, 1.0)
    rgba = np.concatenate([rgb, np.ones((len(factors), 1))], axis=1)
    out: NDArray[np.uint8] = np.round(rgba * 255.0).astype(np.uint8)
    return out
