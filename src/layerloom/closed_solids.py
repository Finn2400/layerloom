"""Solids from surfaces without a hole, also if they touch themselves or are partly turned inside out.

manifold3d expects two triangles at every edge. Where more of them meet, as at
the common edge of two boxes, it guesses which ones belong together. It can also
change the shape without an error where neighbors are folded flat onto each other.
So this module finds out itself which triangles belong together, and it compares
every solid with the volume that the triangles enclose.
"""

from __future__ import annotations

import numpy as np
from scipy.sparse import coo_matrix
from scipy.sparse.csgraph import connected_components

ROUNDING = 1e-7  # Spread over the whole surface, a solid may be this many mm away from its triangles.
SAME_ANGLE = 1e-4  # Triangles at one edge lie on each other if the angle between them is smaller.


def closed_solid(vertices, faces):
    """A manifold3d solid whose triangles remember their numbers, or None if it is not closed; and its identity.

    In rare cases no way of making it keeps the shape exactly. Then this is the closest one: see ``distance``.
    """
    import manifold3d as mf
    used, index = np.unique(faces, return_inverse=True)
    points, triangles = np.asarray(vertices, dtype=np.float64)[used], index.reshape(-1, 3)
    identity = mf.Manifold.reserve_ids(1)
    if not len(triangles):
        return None, identity

    def build(points, triangles, numbers):
        whole = (triangles != np.roll(triangles, 1, axis=1)).all(axis=1)
        return mf.Manifold(mf.Mesh64(
            np.ascontiguousarray(points), np.ascontiguousarray(triangles[whole], dtype=np.uint64),
            run_index=np.array([0, 3 * whole.sum()], dtype=np.uint64),
            run_original_id=np.array([identity], dtype=np.uint32), face_id=numbers[whole].astype(np.uint64)))

    if _measure(points, triangles)[0].sum() < 0:
        triangles = triangles[:, ::-1]
    closest, least = None, np.inf
    for way in _ways(points, triangles):
        solid = build(*way)
        if not solid.is_empty() and (away := distance(solid, points, triangles)) < least:
            closest, least = solid, away
            if least <= ROUNDING:
                break
    return closest, identity


def distance(solid, points, faces):
    """How many mm a solid is away from its triangles on average, judged by the volume that both enclose."""
    volumes, areas, _ = _measure(points, faces)
    return abs(solid.volume() - volumes.sum()) / max(areas.sum(), 1e-300)


def _ways(points, triangles):
    """The same surface as points, triangles and original numbers, prepared with more and more effort."""
    numbers = np.arange(len(triangles))
    yield points, triangles, numbers
    points, index = np.unique(points, axis=0, return_inverse=True)  # Neighbors may not share their corners.
    triangles = index.reshape(-1)[triangles]
    yield points, triangles, numbers
    numbers = numbers[(triangles != np.roll(triangles, 1, axis=1)).all(axis=1)]
    for kept in (numbers, numbers[_single_walls(triangles[numbers])]):
        pairs = _meeting_sides(points, triangles[kept], fold=False)
        if pairs is None or _same_way(triangles[kept], pairs).any():
            return
        own_points, own_triangles, origin = _own_corners(points, triangles[kept], pairs)
        yield own_points, own_triangles, kept[origin]


def facing_outward(points, faces):
    """The faces of a surface without a hole, with those turned around that face inward; or None if that is unclear.

    Triangles that disagree with their neighbors are turned, as most of the body
    faces. A body that faces inward stays a cavity if it lies in another one, and
    is turned if not. ``points`` must not contain the same point twice.
    """
    whole = np.flatnonzero((faces != np.roll(faces, 1, axis=1)).all(axis=1))
    triangles = faces[whole]
    pairs = _meeting_sides(points, triangles)
    if pairs is None:
        return None
    # Link every triangle as it is, and turned, with the neighbors that would then face the same way.
    count, (one, other) = len(triangles), pairs.T // 3
    turned = count * _same_way(triangles, pairs)
    label = _connected(np.concatenate((one, one + count)),
                       np.concatenate((other + turned, other + count - turned)), 2 * count).reshape(2, -1)
    if (label[0] == label[1]).any():
        return None  # The surface has only one side.
    body = np.unique(label.min(axis=0), return_inverse=True)[1].reshape(-1)
    facing = np.where(label[0] < label[1], 1.0, -1.0)
    facing *= np.where(np.bincount(body, facing) < 0, -1.0, 1.0)[body]

    volumes, areas, moments = _measure(points, triangles)
    volume, limit = np.bincount(body, facing * volumes), ROUNDING * np.bincount(body, areas)
    moment = np.stack([np.bincount(body, facing * values) for values in moments.T], axis=1)
    if (np.abs(moment).max(axis=1) > limit * np.ptp(points, axis=0).max())[np.abs(volume) <= limit].any():
        return None  # Two halves face different ways, so that they only seem to have no volume.
    if volume.sum() < 0:
        facing, volume = -facing, -volume
    corners = points[triangles]
    for number in np.flatnonzero(volume < -limit):
        own = np.flatnonzero(body == number)
        largest = own[np.argmax(areas[own])]
        a, b, c = corners[largest]
        inside = (a + b + c) / 3 + 1e-6 * facing[largest] * np.cross(b - a, c - a) / (2 * areas[largest])
        around = np.bincount(body, turns_around(corners, inside))
        around[number] = 0
        if np.abs(around).max() < 0.5:
            facing[own] *= -1
    result = faces.copy()
    result[whole] = np.where(facing[:, None] < 0, triangles[:, ::-1], triangles)
    return result


def separate_bodies(points, faces):
    """The bodies of a surface from ``facing_outward`` with corners of their own, without those that have no volume.

    Returns points, faces and the original number of every triangle.
    """
    numbers = np.flatnonzero((faces != np.roll(faces, 1, axis=1)).all(axis=1))
    faces = faces[numbers]
    body = _connected(*_meeting_sides(points, faces).T // 3, len(faces))
    volumes, areas, _ = _measure(points, faces)
    kept = np.flatnonzero((np.abs(np.bincount(body, volumes)) > ROUNDING * np.bincount(body, areas))[body])
    if not len(kept):
        return points, faces[kept], numbers[kept]
    points, faces, origin = _own_corners(points, faces[kept], _meeting_sides(points, faces[kept]))
    return points, faces, numbers[kept[origin]]


def turns_around(triangles, point):
    """How far every triangle reaches around a point. For a closed surface, the sum is 1 inside and 0 outside."""
    vectors = triangles - point
    lengths = np.linalg.norm(vectors, axis=2)
    numerator = np.einsum("ij,ij->i", vectors[:, 0], np.cross(vectors[:, 1], vectors[:, 2]))
    denominator = (np.prod(lengths, axis=1) +
        np.einsum("ij,ij->i", vectors[:, 0], vectors[:, 1]) * lengths[:, 2] +
        np.einsum("ij,ij->i", vectors[:, 1], vectors[:, 2]) * lengths[:, 0] +
        np.einsum("ij,ij->i", vectors[:, 2], vectors[:, 0]) * lengths[:, 1])
    return np.arctan2(numerator, denominator) / (2 * np.pi)


def _measure(points, faces):
    """What every triangle adds to the volume, the area and the first moments of the volume."""
    a, b, c = np.moveaxis(points[faces] - (points.min(axis=0) + points.max(axis=0)) / 2, 1, 0)
    across = np.cross(b - a, c - a)
    volumes = np.einsum("ij,ij->i", a, across) / 6
    return volumes, np.linalg.norm(across, axis=1) / 2, volumes[:, None] * (a + b + c) / 4


def _connected(first, second, count):
    links = coo_matrix((np.ones(len(first), dtype=bool), (first, second)), shape=(count, count))
    return connected_components(links, directed=False)[1].astype(np.int64)


def _same_way(faces, pairs):
    """Whether two sides that meet run the same way, so that one of their triangles is turned."""
    starts = faces.ravel()[pairs]
    return starts[:, 0] == starts[:, 1]


def _single_walls(faces):
    """The numbers of the triangles that are left without those that lie back to back on the same corners."""
    facing = np.sign(faces - np.roll(faces, -1, axis=1)).prod(axis=1)  # 1 or -1
    same = np.unique(np.sort(faces, axis=1), axis=0, return_inverse=True)[1].reshape(-1)
    order = np.lexsort((facing, same))
    same = same[order]
    more, size = np.bincount(same, facing[order])[same], np.bincount(same)[same]
    place = np.arange(len(faces)) - np.searchsorted(same, same)
    return np.sort(order[np.where(more < 0, place < -more, place >= size - more)])


def _meeting_sides(points, faces, *, fold=True):
    """Pairs of triangle sides that meet, or None if there is a hole or no telling which belong together.

    Side 3 * t + c runs from corner c of triangle t to the next one. Going around
    an edge with more than two triangles, the solid begins at half of them and
    ends at the others. As with brackets, each end closes the last beginning that
    is still open, which keeps bodies apart. A wall without thickness then meets
    itself there. Without ``fold`` it joins the next body instead, if there is one.
    """
    following = np.roll(faces, -1, axis=1)
    edge = (np.minimum(faces, following) * len(points) + np.maximum(faces, following)).ravel()
    is_end = (faces < following).ravel()
    order = np.argsort(edge, kind="stable")
    uses = np.diff(np.flatnonzero(np.diff(edge[order], prepend=-1)), append=len(edge))
    if (uses % 2).any():
        return None
    many = np.repeat(uses > 2, uses)
    pairs = order[~many].reshape(-1, 2)
    if not many.any():
        return pairs
    if _same_way(faces, pairs).any():
        return None  # Some triangles are turned, so it is unclear where the solid begins and ends.

    side, sizes = order[many], uses[uses > 2]
    last = np.cumsum(sizes) - 1
    group = np.repeat(np.arange(len(sizes)), sizes)
    low, high = np.divmod(edge[side], len(points))
    axis = points[high] - points[low]
    axis /= np.linalg.norm(axis, axis=1)[:, None]
    arm = points[faces[side // 3, (side + 2) % 3]] - points[low]
    across = np.cross(axis, np.eye(3)[np.abs(axis).argmin(axis=1)])
    angle = np.arctan2(np.einsum("ij,ij->i", np.cross(axis, across), arm), np.einsum("ij,ij->i", across, arm))
    angle = (angle - angle[last][group] + SAME_ANGLE) % (2 * np.pi)
    rank = np.lexsort((angle, group))
    side, place = side[rank], np.cumsum((np.diff(angle[rank], prepend=0) > SAME_ANGLE) | (np.diff(group, prepend=0) > 0))
    # Walls that lie on each other: ends come first, and at every edge the same ones belong together.
    patch, end = _connected(*pairs.T // 3, len(faces))[side // 3], is_end[side]
    rank = np.lexsort((np.where(end, patch, -patch), ~end, place, group))
    side, place, end = side[rank], place[rank], end[rank]
    depth = np.cumsum(np.where(end, -1, 1))
    if depth[last].any():
        return None
    lowest = np.flatnonzero(depth == np.minimum.reduceat(depth, last - sizes + 1)[group])
    start = lowest[np.diff(group[lowest], append=len(sizes)) > 0] + 1
    turn = (np.arange(len(side)) - start[group]) % sizes[group]
    rank = np.lexsort((turn, depth + end, group)).reshape(-1, 2)
    if not fold:
        flat, edges = place[rank[:, 0]] == place[rank[:, 1]], group[rank[:, 0]]
        swap = np.flatnonzero(flat[:-1] & ~flat[1:] & (edges[:-1] == edges[1:]))
        rank[swap, 1], rank[swap + 1, 1] = rank[swap + 1, 1], rank[swap, 1]
    return np.concatenate((pairs, side[rank]))


def _own_corners(points, faces, pairs):
    """Let only triangles that belong together share corners. Returns points, faces and original numbers.

    If two pairs of sides still share both ends, each gets a corner of its own
    in the middle, which halves its two triangles.
    """
    one, other = pairs.T
    after = np.arange(faces.size) + np.tile([1, 1, -2], len(faces))
    corner = _connected(np.concatenate((one, after[one])), np.concatenate((after[other], other)), faces.size)
    points = points[faces.ravel()[np.unique(corner, return_index=True)[1]]]
    ends = np.sort(np.stack((corner[one], corner[after[one]]), axis=1), axis=1)
    _, edge, uses = np.unique(ends[:, 0] * len(points) + ends[:, 1], return_inverse=True, return_counts=True)
    shared = np.flatnonzero(uses[edge.reshape(-1)] > 1)
    middle = np.full(faces.size, -1)
    middle[pairs[shared]] = len(points) + np.arange(len(shared))[:, None]
    points = np.concatenate((points, points[ends[shared]].mean(axis=1)))
    faces, middle, numbers = corner.reshape(-1, 3), middle.reshape(-1, 3), np.arange(len(faces))
    for side in range(3):
        split = np.flatnonzero(middle[:, side] >= 0)
        rest, rest_middle = faces[split], middle[split]
        faces[split, (side + 1) % 3] = rest[:, side] = middle[split, side]
        middle[split, (side + 1) % 3] = rest_middle[:, (side + 2) % 3] = -1
        faces, middle = np.concatenate((faces, rest)), np.concatenate((middle, rest_middle))
        numbers = np.concatenate((numbers, numbers[split]))
    return points, faces, numbers
