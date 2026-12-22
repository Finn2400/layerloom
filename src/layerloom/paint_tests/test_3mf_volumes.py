"""Prusa volume boundaries belong to source triangles, before paint subdivision."""
import hashlib
import os
from pathlib import Path
import zipfile

import numpy as np
import pytest
import trimesh

from layerloom.paint_io import CORE, load_paint_document, save_paint_document
from layerloom.paint_model import center_document_on_plate


def test_sheep_project(tmp_path):
    filename = os.environ.get("LAYERLOOM_SHEEP_3MF")
    if not filename:
        pytest.skip("Set LAYERLOOM_SHEEP_3MF to Cipis / Prusa Research Sheep_2PLA_MMU3.3mf")
    path = Path(filename)
    assert hashlib.sha256(path.read_bytes()).hexdigest() == (
        "e608f38775719f08c212d50750f5a6e93271feabed75ff894f64a9d5265ee816")
    doc = load_paint_document(path)
    assert [m.name for m in doc.meshes] == ["2C_Sheep_1.stl", "2C_Sheep_2.stl", "9_support_r.stl"]
    assert [len(m.faces) for m in doc.meshes] == [241854, 152852, 20402]
    volumes = doc.metadata["3mf_source_volumes"]
    assert [volumes[m.key]["extruder"] for m in doc.meshes] == [1, 2, 2]
    for m in doc.meshes:
        assert volumes[m.key]["volume"]["volume_type"] == "ModelPart"
        assert np.all(m.face_rgba == [255, 128, 0, 255])
        assert trimesh.Trimesh(m.vertices, m.faces, process=False).is_volume
    vertices = np.vstack([m.vertices for m in doc.meshes])
    np.testing.assert_allclose(vertices.min(0), [92.36544985, 86.57899975, 0])
    np.testing.assert_allclose(vertices.max(0), [124.85654825, 117.2830012, 29.96484945])
    center_document_on_plate(doc)
    doc.meshes[1].face_rgba[:] = [20, 30, 40, 255]
    saved = tmp_path / "edited.llpaint"
    save_paint_document(doc, saved)
    restored = load_paint_document(saved)
    restored.validate()
    assert restored.metadata == doc.metadata
    for i, (before, after) in enumerate(zip(doc.meshes, restored.meshes, strict=True)):
        assert (after.key, after.name) == (before.key, before.name)
        np.testing.assert_array_equal(after.vertices, before.vertices)
        np.testing.assert_array_equal(after.faces, before.faces)
        assert np.all(after.source_rgba == [255, 128, 0, 255])
        assert np.all(after.face_rgba == ([20, 30, 40, 255] if i == 1 else [255, 128, 0, 255]))


def project(tmp_path, ranges=((0, 11), (12, 23)), *, kind="ModelPart", paint=False):
    boxes = [trimesh.creation.box().apply_translation([x, 0, 0]) for x in (0, 3)]
    mesh = trimesh.util.concatenate(boxes)
    vertices = "".join(f'<vertex x="{x}" y="{y}" z="{z}"/>' for x, y, z in mesh.vertices)
    attrs = {0: 'mmu_segmentation="481"', 12: 'pid="3" p1="0"'} if paint else {}
    triangles = "".join(f'<triangle v1="{a}" v2="{b}" v3="{c}" {attrs.get(i, "")}/>'
                        for i, (a, b, c) in enumerate(mesh.faces))
    model = f"""<model xmlns="{CORE}"><resources>
      <basematerials id="3"><base name="green" displaycolor="#00FF00"/></basematerials>
      <object id="1" name="Source__PAT_cy__"><mesh><vertices>{vertices}</vertices>
      <triangles>{triangles}</triangles></mesh></object>
      <object id="2"><components>
      <component objectid="1" transform="-1 0 0 0 1 0 0 0 1 5 0 0"/>
      </components></object></resources><build>
      <item objectid="2" transform="2 0 0 0 2 0 0 0 2 10 0 0"/>
      <item objectid="2"/></build></model>"""
    volumes = "".join(f"""<volume firstid="{a}" lastid="{b}">
        <metadata key="name" value="part{i}"/>
        <metadata key="extruder" value="{i}"/>
        <metadata key="volume_type" value="{kind if i == 2 else 'ModelPart'}"/>
        </volume>""" for i, (a, b) in enumerate(ranges, 1))
    path = tmp_path / "multi.3mf"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("3D/3dmodel.model", model)
        z.writestr("Metadata/Slic3r_PE.config", "; filament_colour = #FF0000;#0000FF")
        z.writestr("Metadata/Slic3r_PE_model.config", f"""<config><object id="1">
            <metadata key="name" value="Parent"/>{volumes}</object></config>""")
    return load_paint_document(path)


def test_components_reflection_instances_and_paint(tmp_path):
    doc = project(tmp_path, paint=True)
    assert [m.name for m in doc.meshes] == ["part1", "part2"] * 2
    assert len(set(m.key for m in doc.meshes)) == 4
    assert doc.metadata["paint_split_annotations"] == 2
    for i, m in enumerate(doc.meshes):
        assert doc.metadata["3mf_source_object_names"][m.key] == "Source__PAT_cy__"
        solid = trimesh.Trimesh(m.vertices, m.faces, process=False)
        assert solid.is_volume
        assert solid.volume == pytest.approx(8 if i < 2 else 1)
        assert solid.centroid[0] == pytest.approx([20, 14, 5, 2][i])
        np.testing.assert_array_equal(m.source_rgba, m.face_rgba)
        blue = np.all(m.face_rgba == [0, 0, 255, 255], axis=1)
        if i % 2:
            assert blue.sum() == 11
            assert np.all(m.face_rgba[~blue] == [0, 255, 0, 255])
        else:
            assert solid.area_faces[blue].sum() == pytest.approx(1 if i == 0 else .25)
            assert np.all(m.face_rgba[~blue] == [255, 0, 0, 255])


@pytest.mark.parametrize("kind", ["SupportEnforcer", "SupportBlocker", "ParameterModifier", "NegativeVolume"])
def test_exclude_controls_and_their_vertices(tmp_path, kind):
    doc = project(tmp_path, kind=kind)
    assert [m.name for m in doc.meshes] == ["part1"] * 2
    assert all(len(m.vertices) == 8 and len(m.faces) == 12 for m in doc.meshes)
    assert any(kind in warning for warning in doc.metadata["warnings"])


def test_single_range_keeps_object_name_and_geometry(tmp_path):
    doc = project(tmp_path, [(0, 23)])
    assert [m.name for m in doc.meshes] == ["Parent"] * 2
    for m in doc.meshes:
        assert len(m.faces) == 24 and np.all(m.face_rgba == [255, 0, 0, 255])


@pytest.mark.parametrize("ranges", [[(0, 12), (12, 23)], [(0, 10), (12, 23)], [(0, 24)],
                                    [(-1, 23)], [(0, 22)], [(0, -1), (0, 23)]])
def test_invalid_ranges_rejected(tmp_path, ranges):
    with pytest.raises(ValueError, match="volume triangle ranges"):
        project(tmp_path, ranges)
