"""Fast reading and writing must give what an ordinary XML tree gives, however a file is written."""

import io
import re
import xml.etree.ElementTree as ET
import zipfile

import numpy as np
import pytest

from layerloom import mesh_xml
from layerloom.mesh_xml import (ABSENT, CORE, count_entries, point_entries, read_model, read_outline, root_model_name,
                                triangle_entries, write_model)

SLIC3R = "http://schemas.slic3r.org/3mf/2017/06"
POINTS = ['<vertex x="0" y="-1.5" z="2e-3"/>', '<vertex x="1E5" y="+3." z=".5"/>',
          '<vertex x="0.1" y="-0.0" z="12.700000000000003"/>', '<vertex x="7" y="8" z="9"/>']
CORNERS = ['<triangle v1="0" v2="1" v3="2"/>', '<triangle v1="3" v2="2" v3="1"/>', '<triangle v1="0" v2="3" v3="1"/>']


def entries(name, *attributes):
    return [f'<{name} {text}/>' for text in attributes]


# How files write their lists: points, triangles, and the text between two entries.
PLAIN = {
    "compact": (POINTS, CORNERS, ""),
    "one entry per line": (POINTS, CORNERS, "\n      "),
    "Windows line ends": (POINTS, CORNERS, "\r\n\t"),
    "space before the end": ([p.replace("/>", " />") for p in POINTS], [c.replace("/>", " />") for c in CORNERS], "\n"),
    "another order": (entries("vertex", 'z="3" x="1" y="2"', 'z="6" x="4" y="5"'),
                      entries("triangle", 'v2="1" v1="0" v3="1"', 'v2="0" v1="1" v3="1"'), ""),
    "a color for every triangle": (POINTS, entries("triangle", 'v1="0" v2="1" v3="2" pid="5" p1="1"',
                                                   'v1="1" v2="2" v3="3" pid="6" p1="0"'), "\n"),
    "three colors per triangle": (POINTS, entries("triangle", 'pid="5" v1="0" v2="1" v3="2" p1="1" p2="22" p3="3"'), ""),
    "slicer paint": (POINTS, entries("triangle", 'v1="0" v2="1" v3="2"', 'v1="1" v2="2" v3="3" paint_color="0C"',
                                     'v1="0" v2="2" v3="3" paint_supports="4" paint_color="8" paint_seam=""',
                                     'v1="0" v2="1" v3="3" s:mmu_segmentation="1C"'), "\n"),
}
UNUSUAL = {
    "order changes": (["<vertex x=\"1\" y=\"2\" z=\"3\"/>", "<vertex x=\"4\" z=\"6\" y=\"5\"/>", *POINTS],
                      [*CORNERS, '<triangle v1="0" v3="3" v2="1"/>'], ""),
    "some triangles have a color": (POINTS, [*CORNERS, '<triangle v1="1" v2="2" v3="3" pid="5" p1="2"/>',
                                             '<triangle v1="1" v2="2" v3="3" p2="4"/>'], ""),
    "two kinds of paint": (POINTS, [*CORNERS, '<triangle v1="1" v2="2" v3="3" s:mmu_segmentation="8" paint_color="4"/>'], ""),
    "comments": ([*POINTS, '<!-- <vertex x="9" y="9" z="9"/> </vertices> -->', *POINTS],
                 [*CORNERS, '<!--', *CORNERS, '-->', *CORNERS], "\n"),
    "instructions": ([POINTS[0], "<?note vertices?>", *POINTS], [CORNERS[0], "<![CDATA[ <triangle/> ]]>", *CORNERS], ""),
    "character codes": (['<vertex x="&#49;" y="2" z="3"/>', *POINTS], ['<triangle v1="&#x31;" v2="0" v3="2"/>'], ""),
    "separate end tags": ([p.replace("/>", "></vertex>") for p in POINTS], [c.replace("/>", "> </triangle>") for c in CORNERS], ""),
    "foreign entries": ([*POINTS, '<s:vertex x="1" y="1" z="1"/>'], [*CORNERS, "<s:note><triangle/></s:note>"], ""),
    "uneven spaces": ([POINTS[0], "\n", *POINTS, " "], [" ", *CORNERS, "\n\n", CORNERS[0]], ""),
    "single quotes": ([p.replace('"', "'") for p in POINTS], CORNERS, ""),
    "empty": ([], [], ""),
}


def model(points, corners, between="", prefix=""):
    lists = "".join(f"<{name}>{between}{between.join(rows)}{between}</{name}>"
                    for name, rows in (("vertices", points), ("triangles", corners)))
    text = (f'<model unit="millimeter"><metadata name="Title">a &lt; b</metadata><resources>'
            f'<object id="1"><mesh>{lists}</mesh></object><object id="2"><mesh>{lists}</mesh>'
            f'<components/></object></resources><build><item objectid="1"/></build></model>')
    if prefix:
        text = re.sub(r"<(/?)(?!s:)(?=[a-z])", rf"<\1{prefix}:", text)
    declared = f'xmlns:{prefix}="{CORE}"' if prefix else f'xmlns="{CORE}"'
    return ('<?xml version="1.0" encoding="UTF-8"?>\n' + text.replace(" unit", f' {declared} xmlns:s="{SLIC3R}" unit', 1)).encode()


def check(content, block):
    root, meshes = read_model(io.BytesIO(content), block=block)
    plain = ET.fromstring(content)
    for mesh, element in zip([meshes[m] for m in root.iter(f"{{{CORE}}}mesh")], plain.iter(f"{{{CORE}}}mesh"), strict=True):
        points = element.findall(f"{{{CORE}}}vertices/{{{CORE}}}vertex")
        corners = element.findall(f"{{{CORE}}}triangles/{{{CORE}}}triangle")
        assert mesh.vertices.tolist() == [[float(p.get(k)) for k in "xyz"] for p in points]
        assert mesh.vertices.shape == (len(points), 3)
        assert mesh.triangles.tolist() == [[int(c.get(k)) for k in ("v1", "v2", "v3")] for c in corners]
        properties = [[int(c.get(k, ABSENT)) for k in ("pid", "p1", "p2", "p3")] for c in corners]
        given = np.array(properties).reshape(-1, 4) != ABSENT
        assert mesh.properties is None if not given.any() else mesh.properties.tolist() == properties
        paint = {}
        for number, corner in enumerate(corners):
            code = next((v for k, v in corner.items() if v and k in ("paint_color", f"{{{SLIC3R}}}mmu_segmentation")), None)
            if code:
                paint.setdefault(code, []).append(number)
        assert {code: rows.tolist() for code, rows in mesh.paint.items()} == paint
        # What is left of the file is the same tree.
        for name in ("vertices", "triangles"):
            element.find(f"{{{CORE}}}{name}").clear()
    for left, right in zip(root.iter(), plain.iter(), strict=True):
        assert (left.tag, left.attrib, left.text, left.tail) == (right.tag, right.attrib, right.text, right.tail)


@pytest.mark.parametrize("block", [1, 7, 100, 1 << 20])
@pytest.mark.parametrize("prefix", ["", "ns0"])
@pytest.mark.parametrize("layout", [*PLAIN, *UNUSUAL])
def test_same_numbers_as_an_xml_tree(layout, prefix, block):
    points, corners, between = {**PLAIN, **UNUSUAL}[layout]
    check(model(points, corners, between, prefix), block)


@pytest.mark.parametrize("encoding", ["utf-16", "latin-1"])
def test_other_encodings(encoding):
    text = model(POINTS, CORNERS).decode().replace("UTF-8", encoding).replace("a &lt;", "\xe4")
    check(text.encode(encoding), 64)


@pytest.mark.parametrize("block", [33, 1 << 20])
@pytest.mark.parametrize("prefix", ["", "ns0"])
@pytest.mark.parametrize("layout", PLAIN)
def test_plain_lists_are_read_in_bulk(monkeypatch, layout, prefix, block):
    def slow(*_args):
        raise AssertionError("read one entry at a time")
    monkeypatch.setattr(mesh_xml._Points, "add", slow)
    monkeypatch.setattr(mesh_xml._Triangles, "add", slow)
    check(model(*PLAIN[layout], prefix), block)


def test_every_decimal_is_read_exactly():
    values = np.random.default_rng(1).standard_normal((3000, 3)) * 10. ** np.arange(-150, 150).repeat(10)[:, None]
    points = [f'<vertex x="{x!r}" y="{y!r}" z="{z!r}"/>' for x, y, z in values.tolist()]
    _root, meshes = read_model(io.BytesIO(model(points, CORNERS)))
    assert all(np.array_equal(mesh.vertices, values) for mesh in meshes.values())


@pytest.mark.parametrize("point", ['<vertex x="1" y="2"/>', '<vertex x="" y="2" z="3"/>', '<vertex x="1-2" y="" z="3"/>',
                                   '<vertex x="1-2" y="2" z="3"/>', '<vertex x="one" y="2" z="3"/>', '<vertex x="1 2" y="2" z="3"/>',
                                   '<vertex x="1" y="2" z="3">', '<vertex x="1" y="2" z="3"/></mesh>', '\f', '<v3rtex x="1" y="2" z="3"/',
                                   '<vertex x="1" x="1" y="2" z="3"/>', '<vertex x="1" y="2" z="--3"/>', '<vertex x="1" y="2" z="."/>'])
@pytest.mark.parametrize("block", [40, 1 << 20])
def test_broken_points_are_refused(point, block):
    for points in ([*POINTS, point, *POINTS], [*POINTS, point]):
        with pytest.raises((ValueError, ET.ParseError)):
            read_model(io.BytesIO(model(points, CORNERS)), block=block)


@pytest.mark.parametrize("corner", ['<triangle v1="1" v2="2"/>', '<triangle v1="1.0" v2="2" v3="3"/>', '<triangle v1="" v2="2" v3="3"/>',
                                    '<triangle v1="1" v2="2" v3="99999999999999999999"/>', '<triangle v1="1" v2="2" v2="3"/>',
                                    '<triangle v1="1" v22="2" v3="3"/>', '<triangle v1="1" v2="2" v3="3" paint_seam="4" paint_color="8" paint_seam="4"/>',
                                    '<triangle v1="1" v2="2" v3="3" other:mmu_segmentation="4"/>'])
def test_broken_triangles_are_refused(corner):
    with pytest.raises((ValueError, ET.ParseError)):
        read_model(io.BytesIO(model(POINTS, [*CORNERS, corner, *CORNERS])))


def test_a_file_that_ends_early_is_refused():
    content = model(POINTS, CORNERS)
    for end in range(0, len(content), 13):
        with pytest.raises(ET.ParseError):
            read_model(io.BytesIO(content[:end]), block=50)


def flat(element):
    """An element with everything in it, apart from the space between elements."""
    return element.tag, element.attrib, (element.text or "").strip(), [flat(child) for child in element]


def written(root, lists):
    package = io.BytesIO()
    with zipfile.ZipFile(package, "w") as archive:
        write_model(archive, "3D/3dmodel.model", root, lists)
    with zipfile.ZipFile(package) as archive:
        return archive.read("3D/3dmodel.model")


@pytest.mark.parametrize("prefix", ["", "ns0", "m"])
@pytest.mark.parametrize("name", [*PLAIN, *UNUSUAL])
def test_an_outline_can_be_changed_and_written_again(name, prefix, monkeypatch):
    # Another file may have changed ElementTree's table of prefixes.
    monkeypatch.setattr(ET, "_namespace_map", {**ET._namespace_map})
    ET.register_namespace("other", CORE)
    content = model(*{**PLAIN, **UNUSUAL}[name], prefix)
    for block in (30, 1 << 20):
        root, lists = read_outline(io.BytesIO(content), block=block)
        assert bool(lists) == (name in PLAIN and name != "slicer paint" or name in (
            "order changes", "some triangles have a color", "uneven spaces", "single quotes", "empty"))
        plain = ET.fromstring(content)
        for changed in (root, plain):
            changed.find(f"{{{CORE}}}metadata").text = "new title"
            changed.find(f"{{{CORE}}}resources/{{{CORE}}}object").set("name", "\u00e9 & <b>")
        for _again in range(2):
            result = written(root, lists)
            assert flat(ET.fromstring(result)) == flat(plain)
            # Slicers do not find the model if its tags have a prefix.
            tags = set(re.findall(rb"<([\w.:-]+)", result))
            assert {b"model", b"mesh", b"vertices", b"triangles"} | ({b"vertex", b"triangle"} if name != "empty" else set()) <= tags


@pytest.mark.parametrize("name", [*PLAIN, *UNUSUAL])
def test_an_outline_counts_points_and_triangles(name):
    content = model(*{**PLAIN, **UNUSUAL}[name])
    for text in (True, False):
        root, lists = read_outline(io.BytesIO(content), text=text, block=30)
        for new, old in zip(root.iter(), (e for e in ET.fromstring(content).iter()
                                          if lists == {} or e.tag not in (f"{{{CORE}}}vertex", f"{{{CORE}}}triangle")), strict=True):
            assert new.tag == old.tag
            if new.tag.endswith(("}vertices", "}triangles")):
                assert count_entries(new, lists) == len(old)
    assert count_entries(None, lists) == 0


@pytest.mark.parametrize("name", [*PLAIN, *UNUSUAL])
def test_an_outline_without_colors_keeps_the_corners(name):
    content = model(*{**PLAIN, **UNUSUAL}[name], prefix="m")
    root, lists = read_outline(io.BytesIO(content), colors=False)
    if not lists:
        pytest.skip("read as an ordinary tree")
    new = [e.attrib for e in ET.fromstring(written(root, lists)).iter(f"{{{CORE}}}triangle")]
    old = [e.attrib for e in ET.fromstring(content).iter(f"{{{CORE}}}triangle")]
    assert [list(e) for e in new] == [["v1", "v2", "v3"]] * len(old)
    assert [[int(e[k]) for k in e] for e in new] == [[int(e[k]) for k in ("v1", "v2", "v3")] for e in old]


def test_arrays_are_written_and_read_back_exactly():
    rng = np.random.default_rng(5)
    points = np.vstack((rng.integers(-99, 99, (5000, 3)) / 8, np.round(rng.normal(0, 300, (5000, 3)), 9), [[-0.0, 1e-9, 1e-12]]))
    triangles = rng.integers(0, len(points), (9000, 3)).astype(np.uint32)
    root = ET.fromstring(model([], []))
    lists = {element: point_entries(points) if element.tag.endswith("vertices") else triangle_entries(triangles)
             for element in root.iter() if element.tag.endswith(("}vertices", "}triangles"))}
    assert [count_entries(element, lists) for element in lists] == [len(points), len(triangles)] * 2
    for _again in range(2):
        _root, meshes = read_model(io.BytesIO(written(root, lists)))
        for mesh in meshes.values():
            np.testing.assert_array_equal(mesh.vertices, np.vstack((points[:-1], [[0, 1e-9, 0]])))
            np.testing.assert_array_equal(mesh.triangles, triangles)


def test_empty_arrays_are_written_as_empty_lists():
    root = ET.fromstring(model([], []))
    lists = {element: point_entries(np.zeros((0, 3))) for element in root.iter(f"{{{CORE}}}vertices")}
    assert flat(ET.fromstring(written(root, lists))) == flat(ET.fromstring(model([], [])))


def test_lists_in_an_older_namespace_are_read():
    content = model(POINTS, CORNERS).replace(CORE.encode(), b"http://schemas.microsoft.com/3dmanufacturing/2013/01/older")
    _root, meshes = read_model(io.BytesIO(content))
    assert [(len(mesh.vertices), len(mesh.triangles)) for mesh in meshes.values()] == [(4, 3)] * 2


def test_an_outline_of_a_file_that_ends_early_is_refused():
    content = model(POINTS, CORNERS)
    for end in range(0, len(content), 13):
        with pytest.raises(ET.ParseError):
            read_outline(io.BytesIO(content[:end]), block=50)


LINKS = ('<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
         '<Relationship Id="t" Type="http://schemas.openxmlformats.org/package/2006/relationships/metadata/thumbnail"'
         ' Target="/Metadata/plate_1.png"/><Relationship Id="m" Target="{}"'
         ' Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/></Relationships>')
MAIN, PART = "3D/3dmodel.model", "3D/Objects/object_1.model"


@pytest.mark.parametrize("names, links, expected", [
    ([PART, MAIN], LINKS.format("/" + MAIN), MAIN),  # LayerLoom's painted exports store the parts first.
    ([PART, MAIN], None, MAIN),
    ([MAIN, "3D/other.model"], LINKS.format("/3D/other.model"), "3D/other.model"),
    ([MAIN, "Models/a.model"], LINKS.format("Models/a.model"), "Models/a.model"),
    ([PART, MAIN], LINKS.format("/3D/missing.model"), MAIN),
    ([PART, MAIN], "<Relationships", MAIN),
    (["3D/a.MODEL", "3D/b.model"], None, "3D/a.MODEL"),
    (["readme.txt"], None, None),
])
def test_the_main_model_is_the_one_that_the_package_names(names, links, expected):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as package:
        for name in names:
            package.writestr(name, "")
        if links is not None:
            package.writestr("_rels/.rels", links)
    with zipfile.ZipFile(stream) as package:
        assert root_model_name(package) == expected
