"""Cutting a band out of a mesh looks only at the triangles near it."""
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


MESHES = {
    "ball": trimesh.creation.icosphere(subdivisions=3, radius=5),
    "ring": trimesh.creation.torus(4, 1.5, major_sections=40, minor_sections=24),
    "corners exactly on the cuts": _box(-.5, 0, .1, .2, .3, 1),
    "hollow ball": trimesh.creation.icosphere(subdivisions=2, radius=3),
}
_cavity = trimesh.creation.icosphere(subdivisions=2, radius=2)
_cavity.invert()
MESHES["hollow ball"] = trimesh.util.concatenate([MESHES["hollow ball"], _cavity])


@pytest.mark.parametrize("name", MESHES)
@pytest.mark.parametrize("gap", [0, 1e-3])
def test_same_band_as_from_the_whole_mesh(name, gap, monkeypatch):
    mesh = MESHES[name]
    cuts = [(z, z + .1) for z in np.arange(-.3, .3, .1).round(1)]
    near = [strata._slice_between(mesh, *cut, z_gap=gap) for cut in cuts]
    monkeypatch.setattr(strata, "_faces_near", lambda mesh, *_: mesh)
    whole = [strata._slice_between(mesh, *cut, z_gap=gap) for cut in cuts]
    assert len(near) == 6 and all(band is not None and band.is_volume for band in near)
    for a, b in zip(near, whole):
        np.testing.assert_array_equal(a.vertices, b.vertices)
        np.testing.assert_array_equal(a.faces, b.faces)


def test_only_a_few_triangles_are_cut(monkeypatch):
    mesh, seen, real = MESHES["ball"], [], strata._faces_near
    monkeypatch.setattr(strata, "_faces_near", lambda *a: seen.append(real(*a)) or seen[-1])
    bands = strata.slice_repeating(mesh, z0=-5, step=.1, groups=3)
    assert sum(map(len, bands)) == len(seen) == 100
    assert max(len(near.faces) for near in seen) < len(mesh.faces) / 8
    height = 10 - 100 * 1e-3  # Every band leaves a gap of a thousandth of a millimeter.
    assert sum(band.volume for group in bands for band in group) == pytest.approx(mesh.volume * height / 10, rel=1e-3)
