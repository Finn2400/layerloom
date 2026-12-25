"""The array reader must give the numbers an ordinary XML tree gives, however a file is written."""

import io
import re
import xml.etree.ElementTree as ET

import numpy as np
import pytest

from layerloom import mesh_xml
from layerloom.mesh_xml import ABSENT, CORE, read_model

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
