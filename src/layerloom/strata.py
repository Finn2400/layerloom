#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
layerloom.strata
----------------
Robust Z-band slicer for LayerLoom.

Slicing logic:
  - Repeats every `groups` bands (e.g. 3 → C/M/Y cycle; 4 → C/M/Y/K; 5 → C/M/Y/K/W)
  - Cuts along two planes and closes the cut faces, looking only at nearby triangles
  - Cuts a closed part again as a solid where that leaves open edges

Output:
  bands[g] = list of trimesh.Trimesh objects belonging to color group g

Notes
-----
- This slicer is token-agnostic. To “support K and W” you typically just set
  `groups=4` (adds K) or `groups=5` (adds K and W) in the caller.
"""

from __future__ import annotations
from typing import List, Optional, Tuple
import math
import numpy as np
import trimesh

from layerloom.negative_parts import closed_solid

# ---------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------

def _clean(m: Optional[trimesh.Trimesh]) -> Optional[trimesh.Trimesh]:
    if m is None or not isinstance(m, trimesh.Trimesh) or m.faces.size == 0:
        return None
    try:
        m.remove_infinite_values()
        m.remove_unreferenced_vertices()
    except Exception:
        pass
    return m


def _unique_mesh_edges(mesh: trimesh.Trimesh) -> np.ndarray:
    faces = np.asarray(mesh.faces, dtype=np.int64)
    if faces.size == 0:
        return np.zeros((0, 2), dtype=np.int64)
    edges = np.vstack((faces[:, [0, 1]], faces[:, [1, 2]], faces[:, [2, 0]]))
    edges = np.sort(edges, axis=1)
    return np.unique(edges, axis=0)


def _slice_convex_between(mesh: trimesh.Trimesh,
                          zL_eff: float,
                          zU_eff: float,
                          *,
                          eps: float = 1e-9) -> Optional[trimesh.Trimesh]:
    """
    Deterministic fallback for convex meshes when trimesh's capped plane
    clipping fails. For a convex source mesh, the intersection with a horizontal
    slab is the convex hull of source vertices inside the slab plus mesh-edge
    intersections with the two slab planes.
    """
    if not bool(getattr(mesh, "is_convex", False)):
        return None

    vertices = np.asarray(mesh.vertices, dtype=np.float64)
    if vertices.size == 0:
        return None

    points: List[np.ndarray] = []
    z = vertices[:, 2]
    inside = (z >= zL_eff - eps) & (z <= zU_eff + eps)
    if np.any(inside):
        points.extend(vertices[inside])

    for a_idx, b_idx in _unique_mesh_edges(mesh):
        a = vertices[int(a_idx)]
        b = vertices[int(b_idx)]
        za = float(a[2])
        zb = float(b[2])
        dz = zb - za
        if abs(dz) < eps:
            continue
        for plane_z in (zL_eff, zU_eff):
            t = (plane_z - za) / dz
            if -eps <= t <= 1.0 + eps:
                points.append(a + np.clip(t, 0.0, 1.0) * (b - a))

    if len(points) < 4:
        return None

    pts = np.unique(np.round(np.asarray(points, dtype=np.float64), decimals=12), axis=0)
    if len(pts) < 4:
        return None

    try:
        band = trimesh.Trimesh(vertices=pts, faces=[], process=False).convex_hull
    except Exception:
        return None
    return _clean(band)


def _repair_band_volume(source_mesh: trimesh.Trimesh,
                        band: Optional[trimesh.Trimesh]) -> Optional[trimesh.Trimesh]:
    """
    Try a narrow set of repairs for sliced slabs. For convex source meshes, a
    convex-hull rebuild is geometrically safe and fixes occasional non-manifold
    cap artifacts at fine layer heights.
    """
    band = _clean(band)
    if band is None:
        return None
    if band.is_volume:
        return band

    probe = band.copy()
    try:
        probe.process(validate=True)
        probe.remove_unreferenced_vertices()
    except Exception:
        pass
    if probe.is_volume:
        return probe

    try:
        trimesh.repair.fix_normals(probe)
    except Exception:
        pass
    if probe.is_volume:
        return probe

    if bool(getattr(source_mesh, "is_convex", False)):
        try:
            hull = band.convex_hull
            hull = _clean(hull)
        except Exception:
            hull = None
        if hull is not None and hull.is_volume:
            return hull

    return band


def _face_heights(mesh: trimesh.Trimesh) -> Tuple[np.ndarray, np.ndarray]:
    """The lowest and highest Z of every triangle."""
    z = np.asarray(mesh.vertices)[:, 2][np.asarray(mesh.faces)]
    return z.min(axis=1), z.max(axis=1)


def _quick_cut(mesh: trimesh.Trimesh,
               near: np.ndarray,
               lower: float,
               upper: float) -> Optional[trimesh.Trimesh]:
    """
    Cut the triangles ``near`` a band along both of its planes and close the cut
    faces. The result is the same as from the whole mesh, however large that is,
    but it can have open edges, for example where outlines touch.
    """
    used, corners = np.unique(np.asarray(mesh.faces)[near], return_inverse=True)
    part = trimesh.Trimesh(vertices=np.asarray(mesh.vertices)[used], faces=corners.reshape(-1, 3), process=False)
    try:
        for height, side in ((lower, 1), (upper, -1)):
            # The default triangulation, earcut, can leave out corners on a straight
            # line, which the walls still use. That opened every band with a hole.
            part = part.slice_plane([0, 0, height], [0, 0, side], cap=True, engine="manifold")
            if not isinstance(part, trimesh.Trimesh) or not len(part.faces):
                return None
    except Exception:
        return None
    return _clean(part)


def _cut_solid(mesh: trimesh.Trimesh,
               cuts: List[Tuple[float, float]]) -> Optional[List[Optional[trimesh.Trimesh]]]:
    """
    Cut a closed mesh as a solid, or return None if it is not closed. Every band
    comes out closed, but this takes several times the work of a quick cut.
    Halving the solid again and again keeps the pieces that are cut small.
    """
    solid, _ = closed_solid(mesh.vertices, mesh.faces)
    if solid is None:
        return None

    def halve(solid, cuts):
        if solid.is_empty():  # Asking also makes manifold3d finish this cut before it is cut again.
            return [None] * len(cuts)
        if len(cuts) == 1:
            data = solid.to_mesh64()
            return [trimesh.Trimesh(vertices=np.array(data.vert_properties)[:, :3],
                                    faces=np.array(data.tri_verts, dtype=np.int64), process=False)]
        half = len(cuts) // 2
        return (halve(solid.trim_by_plane((0, 0, -1), -cuts[half - 1][1]), cuts[:half])
                + halve(solid.trim_by_plane((0, 0, 1), cuts[half][0]), cuts[half:]))

    return halve(solid.trim_by_plane((0, 0, 1), cuts[0][0]).trim_by_plane((0, 0, -1), -cuts[-1][1]), cuts)


def _cut_bands(mesh: trimesh.Trimesh,
               spans: List[Tuple[float, float]],
               *,
               z_gap: float) -> List[Optional[trimesh.Trimesh]]:
    """
    Cut a mesh between pairs of absolute heights, given from the bottom up. Each
    band loses half of a small gap at both ends, so that its neighbors do not
    touch it. None stands for a band with nothing in it.
    """
    cuts = [(zL + 0.5 * z_gap, max(zU - 0.5 * z_gap, zL + 0.5 * z_gap + 1e-6)) for zL, zU in spans]
    low, high = _face_heights(mesh)
    bands: List[Optional[trimesh.Trimesh]] = []
    not_closed = []
    for lower, upper in cuts:
        near = (high >= lower - 1e-6) & (low <= upper + 1e-6)
        band = _quick_cut(mesh, near, lower, upper) if near.any() else None
        if near.any() and not (band is not None and band.is_volume):
            not_closed.append(len(bands))
        bands.append(band)
    if not_closed:
        again = _cut_solid(mesh, [cuts[index] for index in not_closed])
        for place, index in enumerate(not_closed):
            if again is not None:
                bands[index] = again[place]
                continue
            band = bands[index]  # The source is open itself, so make the best of it.
            if band is None:
                band = _slice_convex_between(mesh, *cuts[index])
            bands[index] = _repair_band_volume(mesh, band)
    for band in bands:
        if band is not None:
            band._cache.clear()  # The checks leave arrays many times the size of the band itself.
    return bands


# ---------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------

def slice_repeating(mesh: trimesh.Trimesh,
                    z0: float,
                    step: float,
                    groups: int,
                    *,
                    z_gap: float = 1e-3) -> List[List[trimesh.Trimesh]]:
    """
    Slice a mesh into repeating Z-bands. The bands of a closed mesh are closed.

    Args
    ----
    mesh   : trimesh.Trimesh input
    z0     : starting Z reference for the first band
    step   : band height
    groups : number of repeating groups (3→CMY, 4→CMYK, 5→CMYKW, etc.)
    z_gap  : small vertical gap deducted from each band's top/bottom to avoid
             coincident caps (default 1e-3)

    Returns
    -------
    bands[g] = list of meshes for group g
    """
    if groups <= 0:
        raise ValueError("groups must be > 0")
    if step <= 0:
        raise ValueError("step must be > 0")

    minz, maxz = mesh.bounds[:, 2]
    if maxz <= minz:
        return [[] for _ in range(groups)]

    k_min = math.floor((minz - z0) / step)
    k_max = math.ceil((maxz - z0) / step) - 1

    bands: List[List[trimesh.Trimesh]] = [[] for _ in range(groups)]
    spans = [(z0 + k * step, z0 + (k + 1) * step) for k in range(k_min, k_max + 1)]
    for k, band in enumerate(_cut_bands(mesh, spans, z_gap=z_gap), k_min):
        if band is not None:
            bands[k % groups].append(band)

    return bands


def slice_interval(
    mesh: trimesh.Trimesh,
    z_lower: float,
    z_upper: float,
    *,
    z_gap: float = 1e-3,
) -> Optional[trimesh.Trimesh]:
    """Return the closed portion of ``mesh`` inside one absolute Z interval."""
    if z_upper <= z_lower:
        raise ValueError("z_upper must be greater than z_lower")
    min_z, max_z = (float(value) for value in mesh.bounds[:, 2])
    if max_z <= z_lower or min_z >= z_upper:
        return None
    return _cut_bands(mesh, [(z_lower, z_upper)], z_gap=z_gap)[0]
