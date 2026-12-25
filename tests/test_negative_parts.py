"""Helper shapes in slicer projects: cut out or left out, never printed as solid parts."""
import contextlib
import io
import zipfile

import numpy as np
import pytest

trimesh = pytest.importorskip("trimesh")
pytest.importorskip("manifold3d")
pytest.importorskip("lxml")

from layerloom.contour_store import TriangleStore
from layerloom.ingest import read_parts
from layerloom.negative_parts import HELPER_NOTE
from layerloom.normalize_3mf_import import normalize_3mf_import
from layerloom.paint_io import CORE, load_paint_document

READERS = ("app", "command line", "contour")


def box(size, at=(0, 0, 0)):
    return trimesh.creation.box(size).apply_translation(at)


BODY, HOLE, SIDE = box((20, 20, 20), (0, 0, 10)), box((10, 10, 30), (0, 0, 10)), box((20, 20, 20), (12, 0, 10))


def mesh_xml(mesh, attributes=None):
    points = "".join(f'<vertex x="{x}" y="{y}" z="{z}"/>' for x, y, z in mesh.vertices)
    faces = "".join(f'<triangle v1="{a}" v2="{b}" v3="{c}" {(attributes or {}).get(i, "")}/>'
                    for i, (a, b, c) in enumerate(mesh.faces))
    return f"<mesh><vertices>{points}</vertices><triangles>{faces}</triangles></mesh>"


def write(path, objects, item, **files):
    with zipfile.ZipFile(path, "w") as package:
        package.writestr("3D/3dmodel.model", f'<model xmlns="{CORE}"><resources>{objects}</resources>'
                                             f'<build>{item}</build></model>')
        for name, text in files.items():
            package.writestr(f"Metadata/{name}.config", text)
    return path


def orca(path, *parts, paint=None, transforms=None, item='<item objectid="99"/>'):
    """One object made of (name, mesh, kind) parts, as Orca and Bambu Studio save it."""
    transforms = transforms or {}
    objects = "".join(f'<object id="{i}" name="{name}">{mesh_xml(mesh, paint if i == 1 else None)}</object>'
                      for i, (name, mesh, _kind) in enumerate(parts, 1))
    components = "".join(f'<component objectid="{i}" transform="{transforms.get(i, "1 0 0 0 1 0 0 0 1 0 0 0")}"/>'
                         for i in range(1, len(parts) + 1))
    listed = "".join(f'<part id="{i}" subtype="{kind}"><metadata key="name" value="{name}"/></part>'
                     for i, (name, _mesh, kind) in enumerate(parts, 1))
    return write(path, objects + f'<object id="99"><components>{components}</components></object>',
                 item, model_settings=f'<config><object id="99"><metadata key="extruder" value="1"/>{listed}</object></config>',
                 project_settings='{"filament_colour": ["#FF0000", "#0000FF"]}')


def prusa(path, *parts):
    """The same object as PrusaSlicer saves it: one mesh, split by triangle numbers."""
    names = {"normal_part": "ModelPart", "negative_part": "NegativeVolume", "modifier_part": "ParameterModifier",
             "support_blocker": "SupportBlocker", "support_enforcer": "SupportEnforcer"}
    volumes, first = "", 0
    for name, mesh, kind in parts:
        volumes += (f'<volume firstid="{first}" lastid="{first + len(mesh.faces) - 1}"><metadata key="name" value="{name}"/>'
                    f'<metadata key="volume_type" value="{names[kind]}"/></volume>')
        first += len(mesh.faces)
    return write(path, f'<object id="1" name="whole">{mesh_xml(trimesh.util.concatenate([p[1] for p in parts]))}</object>',
                 '<item objectid="1"/>', Slic3r_PE_model=f'<config><object id="1">{volumes}</object></config>')


def read(reader, path, scratch):
    """Name, points and triangles of every part that would be printed, and the notes."""
    if reader == "app":
        document = load_paint_document(path)
        return [(m.name, m.vertices, m.faces) for m in document.meshes], document.metadata["warnings"]
    if reader == "contour":
        with TriangleStore(path, scratch, reserve_disk_bytes=0) as store:
            parts = []
            for part in store.parts:
                corners = np.concatenate(list(store.iter_triangles(part.id))).reshape(-1, 3)
                parts.append((part.label, corners, np.arange(len(corners)).reshape(-1, 3)))
            return parts, store.notes
    with contextlib.redirect_stdout(io.StringIO()):
        notes = normalize_3mf_import(str(path), cache_dir=str(scratch)).warnings
        parts = read_parts([str(path)])
    return [(name, np.asarray(mesh.vertices), np.asarray(mesh.faces)) for name, mesh in parts], notes


def volumes(parts):
    result = {}
    for name, points, faces in parts:
        solid = trimesh.Trimesh(points, faces)
        assert solid.is_volume, f"{name} is not a closed solid"
        result[name] = pytest.approx(solid.volume, abs=1e-2)
    return result


@pytest.mark.parametrize("reader", READERS)
@pytest.mark.parametrize("order,expected,note", [
    ("body hole", {"body": 6000}, "Negative part “hole” was cut out of “body”"),
    ("body hole side", {"body": 6000, "side": 8000}, "was cut out of “body”, as"),
    ("body side hole", {"body": 6000, "side": 7400}, "was cut out of “body”, “side”"),
    ("hole body", {"body": 8000}, "Negative part “hole” removes nothing"),
])
def test_a_negative_part_cuts_the_parts_listed_before_it(tmp_path, reader, order, expected, note):
    parts = {"body": ("body", BODY, "normal_part"), "side": ("side", SIDE, "normal_part"),
             "hole": ("hole", HOLE, "negative_part")}
    chosen = [parts[name] for name in order.split()]
    found, notes = read(reader, orca(tmp_path / "orca.3mf", *chosen), tmp_path / "scratch")
    assert volumes(found) == expected
    assert any(note in text for text in notes), notes
    # PrusaSlicer stores the same object as one mesh. The command line keeps it as one part.
    found, notes = read(reader, prusa(tmp_path / "prusa.3mf", *chosen), tmp_path / "scratch")
    assert any(note in text for text in notes), notes
    total = sum(abs(np.einsum("ij,ij->", points[faces[:, 0]], np.cross(points[faces[:, 1]], points[faces[:, 2]])) / 6)
                for _name, points, faces in found)
    assert total == pytest.approx(sum(expected.values()), abs=1e-2)


@pytest.mark.parametrize("reader", READERS)
@pytest.mark.parametrize("save", [orca, prusa])
@pytest.mark.parametrize("kind", ["modifier_part", "support_blocker", "support_enforcer"])
def test_modifiers_and_supports_are_not_printed(tmp_path, reader, save, kind):
    path = save(tmp_path / "helper.3mf", ("body", BODY, "normal_part"), ("helper", HOLE, kind))
    found, notes = read(reader, path, tmp_path / "scratch")
    assert [volume for volume in volumes(found).values()] == [8000]
    assert HELPER_NOTE in notes if reader != "app" else any("modifier/support" in text for text in notes)


@pytest.mark.parametrize("reader", READERS)
def test_mirrored_and_moved_negative_part(tmp_path, reader):
    path = orca(tmp_path / "mirror.3mf", ("body", BODY, "normal_part"),
                ("hole", HOLE.copy().apply_translation((30, 0, 0)), "negative_part"),
                transforms={1: "-1 0 0 0 1 0 0 0 1 0 0 0", 2: "-1 0 0 0 1 0 0 0 1 30 0 0"})
    found, _notes = read(reader, path, tmp_path / "scratch")
    assert volumes(found) == {"body": 6000}


@pytest.mark.parametrize("reader", READERS)
@pytest.mark.parametrize("broken", ["body", "hole"])
def test_open_surfaces_are_kept_whole_with_a_note(tmp_path, reader, broken):
    shapes = {"body": BODY, "hole": HOLE}
    shapes[broken] = trimesh.Trimesh(shapes[broken].vertices, shapes[broken].faces[1:], process=False)
    path = orca(tmp_path / "open.3mf", ("body", shapes["body"], "normal_part"), ("hole", shapes["hole"], "negative_part"))
    (part,), notes = read(reader, path, tmp_path / "scratch")
    assert part[0] == "body" and len(part[2]) == len(shapes["body"].faces)
    assert any("not closed" in text and f"“{broken}”" in text for text in notes), notes
    assert not any("removes nothing" in text for text in notes)


@pytest.mark.parametrize("reader", READERS)
def test_a_part_that_is_removed_completely_is_left_out(tmp_path, reader):
    small, cover = box((2, 2, 2), (0, 0, 10)), box((4, 4, 4), (0, 0, 10))
    path = orca(tmp_path / "gone.3mf", ("small", small, "normal_part"), ("cover", cover, "negative_part"),
                ("body", BODY, "normal_part"), ("hole", HOLE, "negative_part"))
    found, notes = read(reader, path, tmp_path / "scratch")
    assert volumes(found) == {"body": 6000}
    assert any("“small” was left out" in text for text in notes)
    with pytest.raises((RuntimeError, ValueError)):
        read(reader, orca(tmp_path / "nothing.3mf", ("small", small, "normal_part"), ("cover", cover, "negative_part")),
             tmp_path / "scratch")


def test_paint_survives_a_cut_and_new_walls_show_the_filament(tmp_path):
    top = [i for i, normal in enumerate(BODY.face_normals) if normal[2] > .9]
    path = orca(tmp_path / "painted.3mf", ("body", BODY, "normal_part"), ("hole", HOLE, "negative_part"),
                paint={i: 'paint_color="8"' for i in top})
    mesh, = load_paint_document(path).meshes
    corners = mesh.vertices[mesh.faces]
    area = np.linalg.norm(np.cross(corners[:, 1] - corners[:, 0], corners[:, 2] - corners[:, 0]), axis=1) / 2
    blue = (mesh.face_rgba == [0, 0, 255, 255]).all(axis=1)
    assert np.allclose(corners[blue][:, :, 2], 20)
    assert area[blue].sum() == pytest.approx(20 * 20 - 10 * 10)
    wall = (np.abs(corners[:, :, :2]).max(axis=(1, 2)) < 5.001)
    assert area[wall].sum() == pytest.approx(4 * 10 * 20)
    assert (mesh.face_rgba[~blue] == [255, 0, 0, 255]).all() and wall.any()
    np.testing.assert_array_equal(mesh.source_rgba, mesh.face_rgba)


def test_new_walls_without_a_declared_filament_take_the_main_color(tmp_path):
    green, few = 'pid="5" p1="0"', 'pid="5" p1="1"'
    objects = ('<basematerials id="5"><base name="g" displaycolor="#00FF00"/><base name="k" displaycolor="#000000"/></basematerials>'
               f'<object id="1">{mesh_xml(BODY, {i: few if i == 0 else green for i in range(12)})}</object>'
               f'<object id="2">{mesh_xml(HOLE)}</object>'
               '<object id="3"><components><component objectid="1"/><component objectid="2"/></components></object>')
    path = write(tmp_path / "colors.3mf", objects, '<item objectid="3"/>',
                 model_settings='<config><object id="3"><part id="2" subtype="negative_part"/></object></config>')
    mesh, = load_paint_document(path).meshes
    wall = np.abs(mesh.vertices[mesh.faces][:, :, :2]).max(axis=(1, 2)) < 5.001
    assert wall.any() and (mesh.face_rgba[wall] == [0, 255, 0, 255]).all()


def test_the_command_line_repeats_its_notes_for_a_file_it_already_read(tmp_path):
    path = orca(tmp_path / "again.3mf", ("body__PAT_cm__", BODY, "normal_part"), ("hole", HOLE, "negative_part"))
    first = normalize_3mf_import(str(path), cache_dir=str(tmp_path))
    second = normalize_3mf_import(str(path), cache_dir=str(tmp_path))
    assert first.warnings == second.warnings == ["Negative part “hole” was cut out of “body”, as slicers do."]
    assert first.normalized_path == second.normalized_path
    assert [part.label for part in second.parts] == ["body__PAT_cm__"]


def test_contour_mode_refuses_a_cut_beyond_its_memory_budget(tmp_path):
    ball = trimesh.creation.icosphere(subdivisions=5, radius=10)
    path = orca(tmp_path / "large.3mf", ("ball", ball, "normal_part"), ("hole", HOLE, "negative_part"))
    with pytest.raises(MemoryError, match="memory budget"):
        TriangleStore(path, tmp_path / "small", memory_budget_mib=16, reserve_disk_bytes=0)
    with TriangleStore(path, tmp_path / "enough", memory_budget_mib=64, reserve_disk_bytes=0) as store:
        assert len(store.parts) == 1


@pytest.mark.parametrize("reader", READERS)
def test_parts_keep_their_order(tmp_path, reader):
    """The later part wins where two overlap, so a cut must not reorder the list."""
    names = ["third", "first", "second", "fifth", "fourth"]
    spread = [(name, BODY.copy().apply_translation((0, 40 * i, 0)), "normal_part") for i, name in enumerate(names)]
    plain, _notes = read(reader, orca(tmp_path / "plain.3mf", *spread), tmp_path / "scratch")
    assert [name for name, *_ in plain] == names
    hole = ("hole", HOLE.copy().apply_translation((0, 80, 0)), "negative_part")
    found, _notes = read(reader, orca(tmp_path / "cut.3mf", *spread[:4], hole, *spread[4:]), tmp_path / "scratch")
    assert [name for name, *_ in found] == names
    assert volumes(found) == {name: 6000 if name == "second" else 8000 for name in names}


@pytest.mark.parametrize("reader", READERS)
def test_every_copy_of_an_object_is_cut(tmp_path, reader):
    path = orca(tmp_path / "twice.3mf", ("body", BODY, "normal_part"), ("hole", HOLE, "negative_part"),
                item='<item objectid="99"/><item objectid="99" transform="0 1 0 -1 0 0 0 0 1 50 0 5"/>')
    found, _notes = read(reader, path, tmp_path / "scratch")
    solids = [trimesh.Trimesh(points, faces) for _name, points, faces in found]
    assert [solid.volume for solid in solids] == pytest.approx([6000, 6000], abs=1e-2)
    assert np.allclose([solid.bounds.mean(axis=0) for solid in solids], [(0, 0, 10), (50, 0, 15)], atol=1e-4)
