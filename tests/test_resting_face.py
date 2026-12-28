"""Place finds the flat face a whole model can rest on, wherever the pointer is."""
import numpy as np
import pytest
import trimesh

from layerloom.resting_face import RestingFaces

DOWN = (0.0, 0.0, -1.0)


def box(size, center):
    return trimesh.creation.box(size, trimesh.transformations.translation_matrix(center)).vertices


def test_flat_side_under_the_pointer():
    faces = RestingFaces(box((30, 20, 10), (0, 0, 0)))
    for start, direction in (((3, 4, 50), DOWN), ((3, 4, -50), (0, 0, 2)), ((90, 1, 1), (-1, 0, 0))):
        normal, triangles = faces.under_ray(start, direction)
        np.testing.assert_allclose(normal, -np.asarray(direction) / np.linalg.norm(direction), atol=1e-12)
        assert len(triangles) == 2
        np.testing.assert_allclose(np.ptp(triangles.reshape(-1, 3) @ normal), 0, atol=1e-12)


@pytest.mark.parametrize("start, direction", [
    ((16, 0, 50), DOWN),  # beside the box
    ((0, 0, 50), (0, 0, 1)),  # looking away
    ((0, 0, 0), DOWN),  # from inside
])
def test_nothing_under_the_pointer(start, direction):
    assert RestingFaces(box((30, 20, 10), (0, 0, 0))).under_ray(start, direction) is None


def test_two_parts_rest_on_the_face_they_share():
    large, small = box((20, 20, 20), (0, 0, 10)), box((10, 20, 10), (15, 0, 5))
    # Over the small part, the model can only lean from one part to the other.
    normal, triangles = RestingFaces(np.vstack([large, small])).under_ray((15, 0, 50), DOWN)
    np.testing.assert_allclose(normal, np.array([1, 0, 1]) / np.sqrt(2), atol=1e-12)
    heights = np.unique(triangles.reshape(-1, 3)[:, 2])
    np.testing.assert_allclose(heights, [10, 20])


def test_rounded_edge_leads_to_the_flat_face_beside_it():
    angle = np.linspace(0, np.pi / 2, 40)
    arc = np.column_stack([9 + np.sin(angle), 9 + np.cos(angle)])
    outline = np.vstack([[[-10, -10], [-10, 10]], arc, [[10, -10]]])
    points = np.vstack([np.column_stack([np.full(len(outline), y), outline]) for y in (-10.0, 10.0)])[:, [1, 0, 2]]
    faces = RestingFaces(points)
    normal, triangles = faces.under_ray((9.2, 0, 50), DOWN)
    np.testing.assert_allclose(normal, (0, 0, 1), atol=1e-4)
    assert np.ptp(triangles.reshape(-1, 3)[:, 0]) >= 19


def test_flat_points_have_no_resting_face():
    with pytest.raises(RuntimeError):
        RestingFaces([[0, 0, 0], [1, 0, 0], [0, 1, 0], [1, 1, 0]])
