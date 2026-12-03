"""Texture coordinates for textured scenery parts (issue #45).

Two projections, both in tiles of :data:`TILE_MM` so a texture repeats
at a real-world scale whatever the model's size:

* :func:`planar` -- walls and roofs. Faces are grouped by plane
  orientation and each group is projected onto its own plane, with ``u``
  running horizontally along the face and ``v`` up it (up the slope on a
  pitched roof), so neither walls nor roofs are stretched.
* :func:`cylindrical` -- trunks and branches. Each connected piece is
  unrolled around its own principal axis, so a leaning branch is mapped
  along its length and ``u`` is arc length round the circumference. End
  caps get a planar map.

Both return a new ``(vertices, faces, uv)``: a vertex is duplicated
wherever two faces need different UVs at it (a box edge, the trunk's
seam), so ``vertices[faces]`` is unchanged triangle for triangle.

Input is in millimetres, as everything out of the sandbox is. ``v`` is
measured upwards here; the glTF exporter flips it into glTF's top-left
image origin, so the top of a texture is the top of a wall.
"""

from __future__ import annotations

import numpy as np
from numpy.typing import NDArray

#: One texture tile, in mm: textures are authored for 2.5 m squares.
TILE_MM = 2500.0

Floats = NDArray[np.float64]
Ints = NDArray[np.int64]

_UP = np.array([0.0, 0.0, 1.0])
# Normals closer than this (as a quantised direction) count as one plane.
_PLANE_QUANTUM = 20.0
# A face this aligned with a trunk's axis is an end cap, not bark.
_CAP_COS = 0.7


def _face_normals(verts: Floats, faces: Ints) -> Floats:
    tri = verts[faces]
    n = np.cross(tri[:, 1] - tri[:, 0], tri[:, 2] - tri[:, 0])
    length = np.linalg.norm(n, axis=1, keepdims=True)
    out: Floats = np.where(length > 0, n / np.where(length > 0, length, 1.0), _UP)
    return out


def _plane_basis(normal: Floats) -> tuple[Floats, Floats]:
    """(u, v) axes in the plane of *normal*: u horizontal, v up the face."""
    u = np.cross(_UP, normal)
    if np.linalg.norm(u) < 1e-6:  # a floor or ceiling: map it like a plan
        u = np.array([1.0, 0.0, 0.0])
    u = u / np.linalg.norm(u)
    v = np.cross(normal, u)
    return u, v / np.linalg.norm(v)


def _split(
    faces: Ints, keys: Ints, verts: Floats, corner_uv: Floats
) -> tuple[Floats, Ints, Floats]:
    """One output vertex per distinct (input vertex, key) at a corner."""
    flat = faces.reshape(-1)
    pairs = np.stack([flat, keys.reshape(-1)], axis=1)
    unique, first, inverse = np.unique(
        pairs, axis=0, return_index=True, return_inverse=True
    )
    new_verts = verts[unique[:, 0]]
    new_uv = corner_uv.reshape(-1, 2)[first]
    new_faces = inverse.reshape(faces.shape).astype(np.int64)
    return new_verts, new_faces, new_uv


def planar(verts: Floats, faces: Ints) -> tuple[Floats, Ints, Floats]:
    """Per-plane projection for walls and roofs; see the module docstring."""
    verts = np.asarray(verts, dtype=np.float64)
    faces = np.asarray(faces, dtype=np.int64)
    normals = _face_normals(verts, faces)
    quantised = np.round(normals * _PLANE_QUANTUM).astype(np.int64)
    _, group = np.unique(quantised, axis=0, return_inverse=True)
    group = group.reshape(-1)

    corner_uv = np.zeros((len(faces), 3, 2))
    areas = np.linalg.norm(
        np.cross(
            verts[faces[:, 1]] - verts[faces[:, 0]],
            verts[faces[:, 2]] - verts[faces[:, 0]],
        ),
        axis=1,
    )
    for g in np.unique(group):
        members = group == g
        # The group's plane is its area-weighted mean normal, so every
        # face of one flat wall shares exactly one basis.
        mean = (normals[members] * (areas[members, None] + 1e-12)).sum(axis=0)
        normal = mean / np.linalg.norm(mean)
        u_axis, v_axis = _plane_basis(normal)
        pts = verts[faces[members]]
        corner_uv[members, :, 0] = pts @ u_axis
        corner_uv[members, :, 1] = pts @ v_axis

    keys = np.repeat(group[:, None], 3, axis=1)
    return _split(faces, keys, verts, corner_uv / TILE_MM)


def _components(verts: Floats, faces: Ints) -> Ints:
    """A label per face; faces touching at a position share a label.

    Positions are welded first: the tessellator emits each B-rep face
    with its own vertices, and a trunk's side and caps are one piece.
    """
    import trimesh

    _, welded = np.unique(np.round(verts, 3), axis=0, return_inverse=True)
    welded_faces = welded.reshape(-1)[faces]
    mesh = trimesh.Trimesh(
        vertices=np.zeros((int(welded.max()) + 1, 3)),
        faces=welded_faces,
        process=False,
    )
    labels: Ints = np.asarray(
        trimesh.graph.connected_component_labels(
            mesh.face_adjacency, node_count=len(faces)
        ),
        dtype=np.int64,
    )
    return labels


def _axis(points: Floats) -> Floats:
    """The long axis of a piece, pointing up where that means anything."""
    centred = points - points.mean(axis=0)
    _, values, vectors = np.linalg.svd(centred, full_matrices=False)
    axis = vectors[0] if values[0] > 1.2 * values[1] else _UP
    return axis if axis @ _UP >= 0 else -axis


def cylindrical(verts: Floats, faces: Ints) -> tuple[Floats, Ints, Floats]:
    """Unroll each piece around its own axis; see the module docstring."""
    verts = np.asarray(verts, dtype=np.float64)
    faces = np.asarray(faces, dtype=np.int64)
    normals = _face_normals(verts, faces)
    labels = _components(verts, faces)

    corner_uv = np.zeros((len(faces), 3, 2))
    # 0: bark, 1: bark across the seam (u shifted a full turn), 2: cap.
    mode = np.zeros((len(faces), 3), dtype=np.int64)
    for label in np.unique(labels):
        members = np.flatnonzero(labels == label)
        used = np.unique(faces[members])
        centre = verts[used].mean(axis=0)
        axis = _axis(verts[used])
        ref = (
            np.array([1.0, 0.0, 0.0])
            if abs(axis[0]) < 0.9
            else np.array([0.0, 1.0, 0.0])
        )
        e1 = np.cross(axis, ref)
        e1 /= np.linalg.norm(e1)
        e2 = np.cross(axis, e1)

        d = verts[faces[members]] - centre  # (n, 3, 3)
        along = d @ axis
        x, y = d @ e1, d @ e2
        cap = np.abs(normals[members] @ axis) > _CAP_COS
        side = ~cap

        radius = float(np.hypot(x[side], y[side]).mean()) if side.any() else 1.0
        theta = np.arctan2(y, x)
        wraps = side[:, None] & (np.ptp(theta, axis=1) > np.pi)[:, None] & (theta < 0)
        theta = np.where(wraps, theta + 2 * np.pi, theta)

        uv = np.stack([theta * radius, along], axis=-1)
        uv[cap] = np.stack([x[cap], y[cap]], axis=-1)
        corner_uv[members] = uv
        mode[members] = np.where(wraps, 1, 0)
        mode[members[cap]] = 2

    # Vertices are already distinct per piece, so (vertex, mode) is enough.
    return _split(faces, mode, verts, corner_uv / TILE_MM)
