"""Layer-profile weaving for a scalar field on an already printable surface.

The molecular outline is sampled at each printer layer's midpoint. Color regions
are partitioned in 2D before triangulation, avoiding coincident internal faces
from independently clipping and concatenating 3D color masks. This intentionally
produces layer-stepped geometry, not a replacement smooth molecular surface.
"""
from __future__ import annotations

import numpy as np
import shapely
from shapely.geometry import Polygon
import trimesh
from trimesh.path.polygons import enclosure_tree


def polygons(geometry):
    if isinstance(geometry, Polygon):
        if not geometry.is_empty:
            yield geometry
    elif hasattr(geometry, "geoms"):
        for child in geometry.geoms:
            yield from polygons(child)


def planar_region(cross_section, precision=0.001):
    """Recover holes and islands from an oriented solid cross section."""
    rings = [Polygon(p) for p in cross_section.to_polygons() if len(p) >= 3]
    if not rings:
        return Polygon()
    roots, tree = enclosure_tree(rings)
    regions = [Polygon(rings[r].exterior.coords,
                       [rings[h].exterior.coords for h in tree.successors(r)])
               for r in roots]
    # Hairline cracks between touching parts give rings that touch themselves.
    # GEOS cannot join those, so repair every region before the union.
    valid = [polygon for region in shapely.make_valid(regions) for polygon in polygons(region)]
    return shapely.set_precision(shapely.union_all(valid), precision)


def field_regions(field, cover, origin, pitch, levels, runs, z, layer_index,
                  domain, precision=0.001):
    """Disjoint physical-filament regions at one globally indexed layer."""
    import manifold3d as mf
    from skimage.measure import find_contours

    if len(levels) != len(runs) or np.any(np.diff(levels) <= 0):
        raise ValueError("Field levels must increase and have one recipe each")
    if any(not run for run in runs):
        raise ValueError("Empty weave recipe")
    iz = (z - origin[2]) / pitch
    j = int(np.floor(iz))
    if not 0 <= j < field.shape[2] - 1:
        raise ValueError("Layer outside the sampled scalar field")
    t = iz - j
    section = field[:, :, j] * (1 - t) + field[:, :, j + 1] * t
    section = np.where(cover[:, :, j] | cover[:, :, j + 1], section,
                       min(levels) - 1)
    colors = [run[layer_index % len(run)] for run in runs]
    remaining = shapely.set_precision(domain, precision)
    grouped = {c: [] for c in set(colors)}
    for i in range(len(runs) - 1, -1, -1):
        if i and colors[i] == colors[i - 1]:
            continue
        if i == 0:
            piece = remaining
        else:
            paths = find_contours(section, (levels[i] + levels[i - 1]) / 2,
                                  fully_connected="high")
            region = planar_region(mf.CrossSection(
                [np.asarray(p) * pitch + origin[:2] for p in paths],
                mf.FillRule.EvenOdd), precision)
            piece = shapely.intersection(region, remaining, grid_size=precision)
            piece = shapely.union_all(list(polygons(piece)), grid_size=precision)
        grouped[colors[i]].append(piece)
        remaining = shapely.difference(remaining, piece, grid_size=precision)
        remaining = shapely.union_all(list(polygons(remaining)), grid_size=precision)
    return {c: shapely.union_all(p, grid_size=precision)
            for c, p in grouped.items()}


def extrude_profile(geometry, low, high):
    """Use GEOS constrained triangulation, including holes, for closed bands."""
    if high <= low:
        raise ValueError("A band must have positive thickness")
    parts = []
    for polygon in polygons(geometry):
        triangles = shapely.constrained_delaunay_triangles(polygon)
        if triangles.is_empty:
            continue
        points = np.asarray([np.asarray(t.exterior.coords)[:3]
                             for t in triangles.geoms]).reshape(-1, 2)
        vertices, ids = np.unique(points, axis=0, return_inverse=True)
        faces = ids.reshape(-1, 3)
        mesh = trimesh.creation.extrude_triangulation(vertices, faces, high - low)
        mesh.apply_translation([0, 0, low])
        parts.append(mesh)
    return trimesh.util.concatenate(parts) if parts else None


_POINT_HASH = np.array([0x9E3779B97F4A7C15, 0xC2B2AE3D27D4EB4F, 0x165667B19E3779F9], dtype=np.uint64)


def equal_points(points):
    """Number float32 points so that equal ones share a number.

    Sorting whole rows, as ``np.unique(axis=0)`` does, was the slowest part of
    a large export. One hash per point is enough, because points that differ
    but share a hash are noticed and then sorted after all.
    """
    points = np.asarray(points, dtype=np.float32) + 0.0  # Turns -0.0 into 0.0.
    bits = points.view(np.uint32).astype(np.uint64)
    keys = (bits * _POINT_HASH).sum(axis=1)
    if np.all(np.diff(np.sort(keys))):
        return np.arange(len(points))
    ids = np.unique(keys, return_inverse=True)[1].reshape(-1)
    example = np.empty(ids.max(initial=-1) + 1, dtype=np.int64)
    example[ids] = np.arange(len(ids))
    if np.array_equal(points[example[ids]], points):
        return ids
    return np.unique(points, axis=0, return_inverse=True)[1].reshape(-1)


def stored_defects(vertices, faces):
    """Triangles and edges that single-precision coordinates spoil."""
    vertices = np.asarray(vertices).astype(np.float32).astype(float)
    faces = np.asarray(faces)
    a, b, c = (vertices[faces[:, corner]] for corner in range(3))
    cross = np.cross(b - a, c - a)
    ids = equal_points(vertices)
    count = int(ids.max(initial=0)) + 1
    a, b, c = (ids[faces[:, corner]] for corner in range(3))
    low, high = np.minimum(np.minimum(a, b), c), np.maximum(np.maximum(a, b), c)
    pair = low * count + (a + b + c - low - high)
    if count >= 2 ** 21:  # Three numbers this large no longer fit in one.
        pair = np.unique(pair, return_inverse=True)[1].reshape(-1)
    triangles = np.sort(pair * count + high)
    edges = np.sort(np.concatenate([np.minimum(p, q) * count + np.maximum(p, q)
                                    for p, q in ((a, b), (b, c), (c, a))]))
    uses = np.diff(np.flatnonzero(np.concatenate(([True], np.diff(edges) != 0, [True]))))
    return {
        "zero_area_triangles": int(np.sum(np.all(cross == 0, axis=1))),
        "duplicate_faces": int(np.sum(np.diff(triangles) == 0)),
        "nonmanifold_edges": int(np.sum(uses != 2)),
    }


def mesh_defects(mesh, translation=(0, 0, 0)):
    """Check exported single-precision geometry, not just indexed topology."""
    return {**stored_defects(np.asarray(mesh.vertices) + translation, mesh.faces),
            "not_closed_oriented_volume": int(not mesh.is_volume)}
