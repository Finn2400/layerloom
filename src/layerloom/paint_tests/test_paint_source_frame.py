"""Source precision regressions independent of the compiled paint search."""
import hashlib
import os
from pathlib import Path

import numpy as np
import pytest
import trimesh

from layerloom.paint_export import _source_geometry, assign_palette
from layerloom.paint_io import load_paint_document
from layerloom.paint_model import PaintDocument, PaintMesh, center_document_on_plate
from layerloom.surface_field_weave import mesh_defects


def split_box(distance=2**-19):
    """Split one edge close to an endpoint, like the Bunny's short edge."""
    box = trimesh.creation.box((2, 2, 2))
    a, b = np.flatnonzero((box.vertices[:, 1:] == 1).all(axis=1))
    point = box.vertices[b].copy()
    point[0] -= distance
    faces = []
    for face in box.faces:
        if a in face and b in face:
            k = next(i for i, v in enumerate(face) if v not in (a, b))
            x, y, z = np.roll(face, -k)
            faces.extend([[x, y, 8], [x, 8, z]])
        else:
            faces.append(face)
    return trimesh.Trimesh(np.vstack([box.vertices, point]), faces, process=False)


def painted(*meshes):
    items = []
    for i, mesh in enumerate(meshes):
        colors = np.tile([40, 50, 60, 255], (len(mesh.faces), 1))
        colors[:, 0] = np.arange(len(mesh.faces)) + i * 100
        items.append(PaintMesh(str(i), f"part {i}", mesh.vertices, mesh.faces,
                               colors, colors[::-1].copy()))
    return PaintDocument(items)


def prepare(doc):
    return _source_geometry(doc, assign_palette(doc, mode="source"))


def test_local_conversion_keeps_world_alignment_cavity_and_face_paint():
    outer = split_box(2**-17)
    outer.apply_scale(.3)
    outer.apply_translation([128, 128, 1])
    cavity = trimesh.creation.box((.5, .5, .5)).apply_translation([128, 128, 1])
    cavity.invert()
    other = trimesh.creation.box().apply_translation([134, 126, 3])
    doc = painted(trimesh.util.concatenate([outer, cavity]), other)
    before = doc.copy()
    assert mesh_defects(outer)["zero_area_triangles"] == 2
    surface, solid, recipes, rows = prepare(doc)
    assert rows[0]["negative_cavity_shells"] == 1
    assert solid.volume() == pytest.approx(.6**3 - .5**3 + 1)
    assert solid.slice(1).area() == pytest.approx(.6**2 - .5**2)
    np.testing.assert_allclose(solid.bounding_box(), [127.7, 125.5, .7, 134.5, 128.3, 3.5])
    np.testing.assert_array_equal(surface.triangles, np.vstack([
        m.vertices[m.faces] for m in before.meshes]))
    assert recipes.tolist() == ["#%02X%02X%02X" % tuple(rgb[:3])
                                for m in before.meshes for rgb in m.face_rgba]
    for old, new in zip(before.meshes, doc.meshes):
        for key in ("vertices", "faces", "face_rgba", "source_rgba"):
            np.testing.assert_array_equal(getattr(old, key), getattr(new, key))


def test_retry_joins_overlapping_parts_in_world_coordinates():
    first = split_box().apply_translation([128, 128, 1])
    _, solid, _, rows = prepare(painted(first, trimesh.creation.box().apply_translation([129, 128, 1])))
    assert "local_float32_origin_mm" in rows[0]  # The retry was really needed.
    assert [row["volume_mm3"] for row in rows] == pytest.approx([8, 1])
    assert solid.volume() == pytest.approx(8.5)
    np.testing.assert_allclose(solid.bounding_box(), [127, 127, 0, 129.5, 129, 2])


@pytest.mark.parametrize("kind", ["points too close for single precision", "corners on one line"])
def test_what_single_precision_cannot_hold_becomes_a_solid_in_double_precision(kind):
    mesh = split_box(2**-30).apply_translation([128, 128, 1])
    if kind == "corners on one line":
        face = mesh.faces[(mesh.faces == 8).any(axis=1)][0]
        mesh.vertices[8] = mesh.vertices[face[face != 8]].mean(axis=0)
        assert mesh.is_volume and np.any(mesh.area_faces == 0)
    doc = painted(mesh)
    surface, solid, recipes, rows = prepare(doc)
    assert rows[0]["repaired_surface"] and solid.volume() == pytest.approx(mesh.volume)
    np.testing.assert_allclose(solid.bounding_box(), [127, 127, 0, 129, 129, 2])
    np.testing.assert_array_equal(surface.triangles, mesh.triangles)
    assert recipes.tolist() == ["#%02X%02X%02X" % tuple(rgb[:3]) for rgb in doc.meshes[0].face_rgba]


def test_wall_without_thickness_is_left_out():
    box = trimesh.creation.box()
    pair = trimesh.Trimesh([[0, 0, 0], [1, 0, 0], [0, 1, 0]],
                           [[0, 1, 2], [2, 1, 0]], process=False)
    doc = painted(trimesh.util.concatenate([pair, box]))
    surface, solid, recipes, _ = prepare(doc)
    assert solid.volume() == pytest.approx(1)
    np.testing.assert_array_equal(surface.triangles, box.triangles)
    assert recipes.tolist() == ["#%02X%02X%02X" % tuple(rgb[:3]) for rgb in doc.meshes[0].face_rgba[2:]]


def test_stanford_bunny_plate_centered_030():
    path = os.environ.get("LAYERLOOM_BUNNY_STL")
    if not path:
        pytest.skip("Set LAYERLOOM_BUNNY_STL to the Wikimedia Stanford_Bunny.stl")
    assert hashlib.sha256(Path(path).read_bytes()).hexdigest() == (
        "e1ff1293a49eb066de3c02cde6ccd260835e9da8544d43b1411f83f2d55c2eba")
    doc = load_paint_document(path)
    center_document_on_plate(doc)
    item, = doc.meshes
    origin = np.array([128., 128., 0.])
    item.vertices = origin + .3 * (item.vertices - origin)
    item.face_rgba[:] = [169, 149, 123, 255]
    vertices, inverse = np.unique(item.vertices, axis=0, return_inverse=True)
    world = trimesh.Trimesh(vertices, inverse[item.faces], process=False)
    assert np.all(world.area_faces > 0)
    assert mesh_defects(world) == dict(zero_area_triangles=2, duplicate_faces=0,
                                       nonmanifold_edges=2, not_closed_oriented_volume=0)
    assignments = assign_palette(doc, recipe_overrides={"#A9957B": "cmy"})
    surface, solid, recipes, rows = _source_geometry(doc, assignments)
    assert solid.num_tri() == len(surface.faces) == len(recipes) == 112402
    assert set(recipes) == {"cmy"}
    assert solid.volume() == pytest.approx(world.volume, rel=1e-6)
    np.testing.assert_allclose(solid.bounding_box(), world.bounds.ravel(), rtol=0, atol=2e-6)
    np.testing.assert_array_equal(surface.triangles, world.triangles)
    assert rows[0]["positive_components"] == 1
    assert rows[0]["local_float32_origin_mm"] == pytest.approx(origin)
    assert rows[0]["world_float32_defects"] == mesh_defects(world)


def test_pieces_are_the_same_as_trimesh_finds():
    from layerloom.paint_export import _bounds_and_volume, _shells

    cavity = trimesh.creation.icosphere(subdivisions=2, radius=2)
    cavity.invert()
    far = trimesh.creation.box(extents=[1, 2, 3])
    far.apply_translation([50, 0, 0])
    touching = trimesh.creation.box(extents=[2, 2, 2])  # Shares one corner with ``far``, but no edge.
    touching.apply_translation([51.5, 2, 2.5])
    mesh = trimesh.util.concatenate([trimesh.creation.icosphere(subdivisions=3, radius=3), cavity, far, touching])
    mesh.merge_vertices()
    shuffled = np.random.default_rng(1).permutation(len(mesh.faces))
    mesh = trimesh.Trimesh(mesh.vertices, mesh.faces[shuffled], process=False)
    pieces = _shells(mesh.vertices, mesh.faces)
    expected = trimesh.graph.connected_components(mesh.face_adjacency, nodes=np.arange(len(mesh.faces)), min_len=1)
    assert len(pieces) == 4 and [ids.tolist() for ids in pieces] == [sorted(ids) for ids in expected]
    for ids in pieces:
        part = mesh.submesh([ids], append=True, repair=False)
        bounds, volume = _bounds_and_volume(mesh.vertices, mesh.faces[ids])
        np.testing.assert_array_equal(bounds, part.bounds)
        assert volume == pytest.approx(part.volume, rel=1e-12)
