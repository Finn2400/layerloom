"""Cutting a part into bands: every band is closed, exact, and takes only the triangles near it."""
from __future__ import annotations

import numpy as np
import pytest
import trimesh

from layerloom import strata


def _box(*heights):
    """A box with an edge loop at every given height."""
    box = trimesh.creation.box(extents=[4, 3, heights[-1] - heights[0]])
    box.apply_translation([0, 0, (heights[0] + heights[-1]) / 2])
    for height in heights[1:-1]:
        parts = [box.slice_plane([0, 0, height], [0, 0, side]) for side in (1, -1)]
        box = trimesh.util.concatenate(parts)
        box.merge_vertices()
    return box


def _with_cavity(outer, inner):
    inner.invert()
    return trimesh.util.concatenate([outer, inner])


def _side_by_side(*places):
    """Boxes that touch each other only along one upright edge."""
    boxes = [trimesh.creation.box(extents=[1, 1, 2]) for _ in places]
    for box, place in zip(boxes, places):
        box.apply_translation([*place, 0])
    return trimesh.util.concatenate(boxes)


MESHES = {
    "ball": trimesh.creation.icosphere(subdivisions=3, radius=5),
    "ring": trimesh.creation.torus(4, 1.5, major_sections=40, minor_sections=24),
    "corners exactly on the cuts": _box(-.5, 0, .1, .2, .3, 1),
    "hollow ball": _with_cavity(trimesh.creation.icosphere(subdivisions=2, radius=3),
                                trimesh.creation.icosphere(subdivisions=2, radius=2)),
    "hollow box": _with_cavity(trimesh.creation.box(extents=[4, 4, 4]), trimesh.creation.box(extents=[2, 2, 2])),
    "boxes touching along an edge": _side_by_side((0, 0), (1, 1), (2, 0)),
}


@pytest.mark.parametrize("name", MESHES)
@pytest.mark.parametrize("gap", [0, 1e-3])
def test_bands_are_closed_and_exact(name, gap):
    mesh = MESHES[name]
    spans = [(z, z + .1) for z in np.arange(-.3, .3, .1).round(1)]
    bands = strata._cut_bands(mesh, spans, z_gap=gap)
    exact = strata._cut_solid(mesh, [(low + gap / 2, high - gap / 2) for low, high in spans])
    assert len(bands) == len(exact) == 6 and all(band.is_volume for band in bands + exact)
    np.testing.assert_allclose([band.volume for band in bands], [band.volume for band in exact], rtol=1e-9)
    for band, (low, high) in zip(bands, spans):
        np.testing.assert_allclose(band.bounds[:, 2], [low + gap / 2, high - gap / 2], atol=1e-9)


def test_a_hole_needs_no_second_cut(monkeypatch):
    """Some triangulations leave out corners on a straight line. That opened every band with a hole."""
    monkeypatch.setattr(strata, "_cut_solid", None)
    bands = strata.slice_repeating(MESHES["hollow box"], z0=-2, step=.2, groups=3)
    assert sum(map(len, bands)) == 20


def test_only_a_few_triangles_are_cut(monkeypatch):
    mesh, seen, real = MESHES["ball"], [], strata._quick_cut
    monkeypatch.setattr(strata, "_quick_cut", lambda mesh, near, *cut: seen.append(near.sum()) or real(mesh, near, *cut))
    bands = strata.slice_repeating(mesh, z0=-5, step=.1, groups=3)
    assert sum(map(len, bands)) == len(seen) == 100
    assert max(seen) < len(mesh.faces) / 8
    height = 10 - 100 * 1e-3  # Every band leaves a gap of a thousandth of a millimeter.
    assert sum(band.volume for group in bands for band in group) == pytest.approx(mesh.volume * height / 10, rel=1e-3)


def test_nothing_comes_from_empty_space():
    """Two boxes above each other: the bands between them stay empty."""
    upper = trimesh.creation.box(extents=[1, 1, 1])
    upper.apply_translation([0, 0, 2])
    stack = trimesh.util.concatenate([trimesh.creation.box(extents=[1, 1, 1]), upper])
    assert [len(group) for group in strata.slice_repeating(stack, z0=-.5, step=.5, groups=6)] == [1, 1, 0, 0, 1, 1]


def test_an_open_part_still_gets_its_bands():
    mesh = trimesh.creation.box(extents=[4, 4, 4])
    mesh.update_faces(np.arange(len(mesh.faces)) != 3)
    assert not mesh.is_volume and strata._cut_solid(mesh, [(0, 1)]) is None
    assert sum(map(len, strata.slice_repeating(mesh, z0=-2, step=.5, groups=2))) == 8
