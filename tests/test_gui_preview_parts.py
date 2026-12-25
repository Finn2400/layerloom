"""Every part of a file reaches the 3D preview, whatever it is called and however it is placed."""
from __future__ import annotations

import zipfile

import numpy as np
import pytest

pytestmark = pytest.mark.gui

CORE = "http://schemas.microsoft.com/3dmanufacturing/core/2015/02"
WEDGE = (
    '<mesh><vertices><vertex x="0" y="0" z="0"/><vertex x="4" y="0" z="0"/><vertex x="0" y="3" z="0"/>'
    '<vertex x="0" y="0" z="2"/></vertices><triangles><triangle v1="0" v2="2" v3="1"/>'
    '<triangle v1="0" v2="1" v3="3"/><triangle v1="1" v2="2" v3="3"/><triangle v1="0" v2="3" v3="2"/>'
    "</triangles></mesh>"
)


@pytest.fixture
def preview(tmp_path):
    """Write the preview files of a 3MF, and return each part's mesh as the viewer reads it."""
    pytest.importorskip("PyQt5.QtWidgets")
    pyvista = pytest.importorskip("pyvista")
    pytest.importorskip("pyvistaqt")
    from layerloom.gui_app import _load_current_gui_module

    v58 = _load_current_gui_module()._V58

    class Window:
        _clear_ply_cache = v58.QtAssignColorsApp._clear_ply_cache
        _export_ply_cache = v58.QtAssignColorsApp._export_ply_cache
        _ply_cache_signature = None
        temp_ply_dir = str(tmp_path / "preview")

        def _error(self, title, message):
            raise AssertionError(message)

    def export(path):
        window = Window()
        window.current_file = v58._stamp_ids_only(str(path), output_path=str(tmp_path / "stamped.3mf"))
        with zipfile.ZipFile(window.current_file) as package:
            root = v58._read_model_root(package, v58._find_model_xml_name(package))
        window.oid_to_name = v58._oid_to_name_map(root)
        window._names_in_build_order = [name for oid, name in window.oid_to_name.items() if oid in v58._mesh_oid_set(root)]
        window._export_ply_cache()
        return [pyvista.read(v58._preview_file(window.temp_ply_dir, name)) for name in window._names_in_build_order]

    return export


def test_part_names_that_no_file_could_have_are_shown(preview, tmp_path):
    trimesh = pytest.importorskip("trimesh")
    from layerloom.export import write_basic_3mf

    names = ["left/right", "gear: small", 'pin "A"?', "a:b", "a/b", "same", "same", "Größe 5 µm", "long " * 80]
    boxes = [trimesh.creation.box((4, 5, 6)).apply_translation((10 * i, 0, 3)) for i in range(len(names))]
    write_basic_3mf(list(zip(names, boxes)), str(tmp_path / "names.3mf"))
    shown = preview(tmp_path / "names.3mf")
    assert len(shown) == len(names)
    for mesh, box in zip(shown, boxes):
        np.testing.assert_allclose(np.reshape(mesh.bounds, (3, 2)).T, box.bounds, atol=1e-5)
        assert mesh.n_cells == 12


def test_repeated_and_mirrored_copies_are_shown_together(preview, tmp_path):
    path = tmp_path / "copies.3mf"
    with zipfile.ZipFile(path, "w") as package:
        package.writestr("3D/3dmodel.model", (
            f'<model unit="millimeter" xmlns="{CORE}"><resources><object id="1" type="model">{WEDGE}</object>'
            '<object id="2" type="model"><components><component objectid="1" transform="-1 0 0 0 1 0 0 0 1 0 0 0"/>'
            '</components></object></resources><build><item objectid="1"/>'
            '<item objectid="1" transform="1 0 0 0 1 0 0 0 1 20 0 0"/>'
            '<item objectid="2" transform="1 0 0 0 1 0 0 0 1 50 0 0"/></build></model>'
        ))
    (mesh,) = preview(path)
    assert mesh.n_cells == 12
    np.testing.assert_allclose(mesh.bounds, (0, 50, 0, 3, 0, 2))
    corners = np.asarray(mesh.points, float)[np.asarray(mesh.faces).reshape(-1, 4)[:, 1:]]
    signed = np.einsum("ij,ij->i", corners[:, 0], np.cross(corners[:, 1], corners[:, 2])) / 6
    np.testing.assert_allclose(signed.reshape(3, 4).sum(axis=1), 4, rtol=1e-6)   # none is inside out
