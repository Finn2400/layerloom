"""Surfaces without a hole become solids of the right shape, even if they touch themselves or face the wrong way."""
from __future__ import annotations

import numpy as np
import pytest
import trimesh

from layerloom import strata
from layerloom.closed_solids import ROUNDING, closed_solid, distance, facing_outward, separate_bodies


def _block(low, high, turn=0):
    """The triangles of a box whose walls are divided into unit squares. ``turn`` picks one of their two diagonals."""
    triangles = []
    for axis in range(3):
        u, v = (axis + 1) % 3, (axis + 2) % 3
        for i in range(low[u], high[u]):
            for j in range(low[v], high[v]):
                square = np.zeros((4, 3))
                square[:, u], square[:, v] = np.roll([i, i + 1, i + 1, i], turn), np.roll([j, j, j + 1, j + 1], turn)
                for height, step in ((low, -1), (high, 1)):
                    square[:, axis] = height[axis]
                    triangles += [square[[0, 1, 2]][::step], square[[0, 2, 3]][::step]]
    return np.array(triangles)


def _welded(*parts):
    triangles = np.concatenate(parts)
    points, index = np.unique(triangles.reshape(-1, 3), axis=0, return_inverse=True)
    return points, index.reshape(-1, 3)


def _turned(triangles, *numbers):
    triangles = triangles.copy()
    triangles[list(numbers)] = triangles[list(numbers), ::-1]
    return triangles


# Two cubes side by side with a longer box on top. manifold3d alone makes 3.67 of these 4 mm³.
STACK = _block((0, 0, 0), (1, 1, 1)), _block((0, 1, 0), (1, 2, 1), 1), _block((0, 0, 1), (1, 2, 2), 1)
CUBE, NEXT, EDGE = _block((0, 0, 0), (1, 1, 1)), _block((1, 0, 0), (2, 1, 1)), _block((1, 1, 0), (2, 2, 1))
HOLLOW = _block((0, 0, 0), (3, 3, 3)), _block((1, 1, 1), (2, 2, 2))[:, ::-1]
FLAP = np.array([[[1, 1, 0], [1, 1, 1], [3, 3, 1.]]])
FLAP = np.concatenate((FLAP, FLAP[:, ::-1]))


@pytest.mark.parametrize("shared_corners", [True, False])
def test_a_solid_keeps_its_shape_where_boxes_touch(shared_corners):
    points, faces = _welded(*STACK)
    if not shared_corners:  # As in STL files.
        points, faces = points[faces].reshape(-1, 3), np.arange(faces.size).reshape(-1, 3)
    solid, _ = closed_solid(points, faces)
    assert solid.volume() == pytest.approx(4)
    assert [solid.slice(z).area() for z in (.5, 1.5)] == pytest.approx([2, 2])
    # Every triangle still knows which one of the part it comes from.
    mesh = solid.to_mesh64()
    corners = np.asarray(mesh.vert_properties)[:, :3][np.asarray(mesh.tri_verts).astype(int)]
    source = points[faces][np.asarray(mesh.face_id).astype(int)]
    normal = np.cross(source[:, 1] - source[:, 0], source[:, 2] - source[:, 0])
    assert np.abs(np.einsum("ijk,ik->ij", corners - source[:, :1], normal)).max() < 1e-9


def test_layers_keep_their_shape_where_boxes_touch():
    bands = strata._cut_bands(trimesh.Trimesh(*_welded(*STACK), process=False),
                              [(z / 5, (z + 1) / 5) for z in range(10)], z_gap=0)
    assert all(band.is_volume for band in bands)
    assert [band.volume for band in bands] == pytest.approx([.4] * 10)


def test_random_boxes_keep_their_shape():
    """Boxes that touch, overlap, or are inside out, with triangles in any order."""
    rng = np.random.default_rng(1)
    for _ in range(200):
        parts = []
        for _ in range(rng.integers(2, 6)):
            low = rng.integers(0, 3, 3)
            box = _block(low, low + rng.integers(1, 3, 3), rng.integers(2))
            parts.append(box[:, ::-1] if rng.random() < .15 else box)
        points, faces = _welded(rng.permutation(np.concatenate(parts)))
        expected = abs(sum(trimesh.Trimesh(*_welded(part), process=False).volume for part in parts))
        if expected > .5:  # Boxes that face different ways can cancel each other out.
            assert closed_solid(points, faces)[0].volume() == pytest.approx(expected)


@pytest.mark.parametrize("parts, bodies, volume", [
    ([_turned(CUBE, 0, 5, 7)], 1, 1),
    ([CUBE[:, ::-1]], 1, 1),
    ([CUBE, EDGE], 2, 2),
    ([CUBE, EDGE[:, ::-1]], 2, 2),
    ([CUBE[:, ::-1], NEXT], 2, 2),
    (STACK, 3, 4),
    ([STACK[0], STACK[1][:, ::-1], STACK[2]], 3, 4),
    (HOLLOW, 2, 26),
    ([_turned(HOLLOW[0], 4), _turned(HOLLOW[1], 2)], 2, 26),
    ([*(part[:, ::-1] for part in HOLLOW), _block((3, 3, 0), (4, 4, 1))[:, ::-1]], 3, 27),
    ([CUBE, FLAP], 1, 1),
    ([CUBE, FLAP + [5, 0, 0]], 1, 1),
], ids=["turned triangles", "inside out", "shared edge", "shared edge, one inside out", "shared wall, one inside out",
        "stack", "stack, one inside out", "hollow", "hollow, turned triangles", "hollow, shared edge, all inside out",
        "wall without thickness", "wall without thickness, apart"])
def test_bodies_are_separated_and_face_outward(parts, bodies, volume):
    points, faces = _welded(np.random.default_rng(2).permutation(np.concatenate(parts)))
    outward = facing_outward(points, faces)
    mesh_points, mesh_faces, numbers = separate_bodies(points, outward)
    mesh = trimesh.Trimesh(mesh_points, mesh_faces, process=False)
    assert mesh.is_volume and mesh.volume == pytest.approx(volume) and mesh.body_count == bodies
    solid, _ = closed_solid(points, outward)
    assert solid.volume() == pytest.approx(volume) and distance(solid, mesh_points, mesh_faces) <= ROUNDING
    # Together, the triangles with the same number cover the original triangle, so that it can keep its color.
    kept = np.unique(numbers)
    areas = trimesh.triangles.area(points[faces])
    np.testing.assert_allclose(np.bincount(numbers, mesh.area_faces)[kept], areas[kept])
    centers = np.stack([np.bincount(numbers, mesh.area_faces * axis)[kept] for axis in mesh.triangles_center.T], axis=1)
    np.testing.assert_allclose(centers / areas[kept, None], points[faces][kept].mean(axis=1))


@pytest.mark.parametrize("points, faces", [_welded(FLAP), (np.eye(3), np.array([[0, 0, 1], [2, 2, 2]]))],
                         ids=["back to back", "without an area"])
def test_flat_parts_have_no_bodies(points, faces):
    assert not len(separate_bodies(points, facing_outward(points, faces))[1])


ONE_SIDED = [[0, 1, 2], [0, 2, 3], [0, 3, 4], [0, 4, 5], [0, 5, 1],
             [1, 2, 4], [2, 3, 5], [3, 4, 1], [4, 5, 2], [5, 1, 3]]  # Every edge has two triangles.


@pytest.mark.parametrize("points, faces", [
    _welded(CUBE[1:]),
    _welded(_turned(CUBE, 0), EDGE),
    (np.random.default_rng(3).random((6, 3)), np.array(ONE_SIDED)),
    # A box with two upright edges swapped: one half faces outward and the other half inward.
    (_welded(CUBE)[0][[0, 1, 2, 3, 6, 7, 4, 5]], _welded(CUBE)[1]),
], ids=["a hole", "touching and partly turned", "only one side", "two halves that face different ways"])
def test_unclear_surfaces_are_not_guessed(points, faces):
    assert facing_outward(points, faces) is None
