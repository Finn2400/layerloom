"""Touching, overlapping and very thin parts: each keeps its own space and paint."""
import itertools

import numpy as np
import pytest
import shapely
import trimesh

from layerloom.paint_export import _assign_interfaces, export_painted_3mf
from layerloom.paint_io import load_paint_document
from layerloom.paint_model import PaintDocument, PaintMesh
from layerloom.paint_parts import divided_faces, faces_within

COLORS = {"a": (58, 200, 220), "b": (195, 25, 150), "c": (250, 220, 0)}


def block(low, high):
    low, high = np.asarray(low, dtype=float), np.asarray(high, dtype=float)
    mesh = trimesh.creation.box(high - low)
    return mesh.apply_translation((low + high) / 2)


def export(parts, path, *, colors=COLORS, **options):
    """Export named meshes, each in one color; return volume per part and the report."""
    document = PaintDocument([PaintMesh(name, name, mesh.vertices, mesh.faces, np.tile(
        [*colors[name], 255], (len(mesh.faces), 1)).astype(np.uint8)) for name, mesh in parts])
    settings = {"layer_height": .2, "pitch": .5, "mode": "source", **options}
    report = export_painted_3mf(document, path, **settings)
    assert report["maximum_internal_layer_gap_mm2"] < 1e-7
    assert report["maximum_layer_overlap_mm2"] < 1e-7
    assert report["output_overlap_mm3"] < 1e-5
    names = {"#%02X%02X%02X" % tuple(colors[name]): name for name, _ in reversed(parts)}
    return {names[row["token"]]: row["volume_mm3"] for row in report["filaments"]}, report


def output_bounds(path, report):
    """Bounds per output color, in source coordinates."""
    shift = np.asarray(report["shared_translation_mm"]) + [128, 128, 0]
    result = {}
    for mesh in load_paint_document(path).meshes:
        color = tuple(int(value) for value in mesh.face_rgba[0][:3])
        name = next(key for key, value in COLORS.items() if value == color)
        result[name] = np.stack([mesh.vertices.min(axis=0), mesh.vertices.max(axis=0)]) - shift
    return result


@pytest.mark.parametrize("order", [("a", "b"), ("b", "a")])
@pytest.mark.parametrize("seam", [4.0, 4.23])
def test_touching_parts_meet_exactly_at_their_shared_wall(tmp_path, order, seam):
    """The nearest-paint tie on a shared wall used to run into the neighbor."""
    parts = {"a": block((0, 0, 0), (seam, 4, 4)), "b": block((seam, 0, 0), (8, 4, 4))}
    path = tmp_path / "touching.3mf"
    volumes, report = export([(name, parts[name]) for name in order], path)
    # The seam may move by the declared interface offset and one grid step.
    for name, mesh in parts.items():
        assert volumes[name] == pytest.approx(mesh.volume, abs=.0021 * 16)
    bounds = output_bounds(path, report)
    assert bounds["a"][1, 0] == pytest.approx(seam, abs=.0021)
    assert bounds["b"][0, 0] == pytest.approx(seam, abs=.0021)
    assert "warnings" not in report and report["source_overlap_mm3"] == 0


@pytest.mark.parametrize("order", [("a", "b"), ("b", "a")])
def test_stacked_parts_change_color_at_the_real_height(tmp_path, order):
    parts = {"a": block((0, 0, 0), (4, 4, 2)), "b": block((0, 0, 2), (4, 4, 3))}
    path = tmp_path / "stacked.3mf"
    volumes, report = export([(name, parts[name]) for name in order], path)
    assert volumes == {"a": pytest.approx(32), "b": pytest.approx(16)}
    bounds = output_bounds(path, report)
    assert bounds["a"][1, 2] == bounds["b"][0, 2] == pytest.approx(2)


@pytest.mark.parametrize("order", [("a", "b"), ("b", "a")])
def test_small_overlap_exports_and_the_later_part_keeps_it(tmp_path, order):
    parts = {"a": block((0, 0, 0), (4.01, 4, 4)), "b": block((3.99, 0, 0), (8, 4, 4))}
    volumes, report = export([(name, parts[name]) for name in order], tmp_path / "overlap.3mf")
    shared, later, earlier = .02 * 16, order[1], order[0]
    assert volumes[later] == pytest.approx(parts[later].volume, abs=.0021 * 16)
    assert volumes[earlier] == pytest.approx(parts[earlier].volume - shared, abs=.0021 * 16)
    assert report["source_overlap_mm3"] == pytest.approx(shared)
    assert len(report["warnings"]) == 1 and "overlap" in report["warnings"][0]


def test_inlay_inside_a_solid_body_follows_the_part_order(tmp_path):
    body, inlay = block((0, 0, 0), (6, 6, 2)), block((2, 2, 1), (4, 4, 2))
    volumes, _ = export([("a", body), ("b", inlay)], tmp_path / "inlay.3mf")
    assert volumes["b"] == pytest.approx(4, abs=.02) and volumes["a"] == pytest.approx(68, abs=.02)
    path = tmp_path / "hidden.3mf"
    with pytest.raises(ValueError, match="b: this would disappear.*No output was written"):
        export([("b", inlay), ("a", body)], path)
    assert not path.exists()


@pytest.mark.parametrize("angle", [0, .7])
def test_curved_wall_with_different_triangles_on_each_side(tmp_path, angle):
    """Extra vertices on one side of a wall must not open gaps or move paint."""
    import manifold3d as mf
    pin = mf.Manifold.cylinder(8, 1.7, circular_segments=32, center=True)
    cube = mf.Manifold.cube((6, 6, 3), center=True)

    def mesh_of(solid):
        data = solid.to_mesh64()
        return trimesh.Trimesh(data.vert_properties[:, :3], data.tri_verts, process=False)

    hole, plug = mesh_of(cube - pin), mesh_of(cube ^ pin).subdivide()
    turn = trimesh.transformations.rotation_matrix(angle, (1, .4, 0))
    for mesh in (hole, plug):
        mesh.apply_transform(turn)
    wall = 2 * np.pi * 1.7 * 3
    for order in itertools.permutations([("a", hole), ("b", plug)]):
        volumes, report = export(order, tmp_path / "pin.3mf", layer_height=.25)
        stepped = .02 if angle else 0  # Tilted walls become layer steps.
        for name, mesh in order:
            assert volumes[name] == pytest.approx(mesh.volume, abs=.0025 * wall + stepped * mesh.volume)
        assert report["source_overlap_mm3"] == 0


def test_same_color_on_both_sides_makes_one_plain_region(tmp_path):
    _, report = export([("a", block((0, 0, 0), (4.23, 4, 4))), ("b", block((4.23, 0, 0), (8, 4, 4)))],
                       tmp_path / "one_color.3mf", colors={**COLORS, "b": COLORS["a"]})
    row, = report["filaments"]
    assert row["components"] == 1
    assert row["volume_mm3"] == pytest.approx(128)


BODY = ("a", block((0, 0, 0), (10, 10, 5)))
THIN = {
    "resting on the body": ([BODY, ("b", block((2, 2, 5), (8, 8, 5.1)))], {"a": 500, "b": 3.6}),
    # 0.2 mm layers are read at 5.1 mm: exactly where this label starts.
    "starts at a layer's middle": ([("a", block((0, 0, 0), (10, 10, 5.1))),
                                    ("b", block((2, 2, 5.1), (8, 8, 5.2)))], {"a": 500, "b": 7.2}),
    "between two readings": ([("a", block((0, 0, 0), (10, 10, 5.1))),
                              ("b", block((2, 2, 5.12), (8, 8, 5.2)))], {"a": 500, "b": 2.88}),
    "sunk into the body": ([BODY, ("b", block((2, 2, 4.95), (8, 8, 5.1)))], {"a": 500, "b": 3.6}),
    "half inside": ([BODY, ("b", block((5, 2, 2.02), (15, 8, 2.08)))], {"a": 500, "b": 1.8}),
    "two crossing": ([BODY, ("b", block((9, 2, 2.02), (15, 8, 2.06))),
                      ("c", block((12, 2, 2.04), (18, 8, 2.08)))], {"a": 500, "b": .84, "c": 1.44}),
    "flush and too thin": ([BODY, ("b", block((2, 2, 4.95), (8, 8, 5)))], {"a": 500}),
}


@pytest.mark.parametrize("name", THIN)
def test_parts_thinner_than_a_layer(tmp_path, name):
    parts, expected = THIN[name]
    volumes, report = export(parts, tmp_path / "thin.3mf")
    assert volumes == {key: pytest.approx(value, abs=.01) for key, value in expected.items()}
    left_out = [key for key, _ in parts if key not in expected]
    assert report["parts_too_thin_to_print"] == left_out
    assert any("Left out: b" in warning for warning in report.get("warnings", [])) == bool(left_out)


def test_speck_thinner_than_the_seam_offset_joins_its_neighbor():
    outline, speck = shapely.box(0, 0, 2, 2), shapely.box(1, 0, 1.001, 2)
    result = _assign_interfaces({"c": outline.difference(speck), "m": speck}, outline, .001, .001)
    assert set(result) == {"c"} and result["c"].equals(outline)
    wider = shapely.box(1, 0, 1.01, 2)
    result = _assign_interfaces({"c": outline.difference(wider), "m": wider}, outline, .001, .001)
    assert result["m"].area == pytest.approx(.008 * 2) and result["c"].area == pytest.approx(4 - .008 * 2)


def test_faces_beside_a_hairline_crack_still_belong_to_the_region():
    """The crack is thinner than the grid, and the strip's middle lies in it."""
    region = shapely.Polygon([(0, 0), (2, 0), (2, 2), (1.00001, 2), (1, .5), (.99999, 2), (0, 2)])
    walls = [shapely.LineString([(x, 0), (x, 2)]) for x in (.999, 1.001)]
    faces = divided_faces([region.boundary, *walls], .001)
    strip = [face for face in faces if face.area < .01]
    assert len(faces) == 3 and len(strip) == 1
    assert not region.covers(strip[0].point_on_surface())
    assert faces_within(faces, region, .001).all()
    beside = divided_faces([region.boundary, shapely.box(3, 0, 4, 1).boundary], .001)
    assert sorted(faces_within(beside, region, .001).tolist()) == [False, True]
