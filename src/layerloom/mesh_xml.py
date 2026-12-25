"""Read 3MF model files with their points and triangles as arrays.

Nearly all of a model file is two long lists per mesh: points and triangles. In an ordinary XML tree
every entry is an object of its own, which takes about twenty times the memory of its numbers. Here
the lists become arrays and only the rest of the file becomes a tree.

A list normally repeats one element with other numbers, and such text is read in bulk. Everything
else goes through the XML parser, so unusual files are read as well, only more slowly.
"""

from __future__ import annotations

from array import array
from dataclasses import dataclass, field
import re
import xml.etree.ElementTree as ET

import numpy as np

CORE = "http://schemas.microsoft.com/3dmanufacturing/core/2015/02"
ABSENT = np.iinfo(np.int64).min
"""Stands for a triangle property that the file does not give."""

_BLOCK = 1 << 20
_MESH = f"{{{CORE}}}mesh"
_LIST = re.compile(rb"<(([\w.-]+:)?(?:vertices|triangles))\b[^<>]*>")
_SPACE = b" \t\r\n"
_ENTRY = re.compile(rb'[ \t\r\n]*(<([\w.:-]+)(?: \w+="[^"\s]+")+ ?/>)([ \t\r\n]*)')
_PROPERTIES = ("pid", "p1", "p2", "p3")
_PAINT = ("paint_color", "mmu_segmentation")
_NOTE = re.compile(rb' ((?:(\w+):)?(paint_\w+|mmu_segmentation|custom_\w+))="')


@dataclass
class Mesh:
    """Points and triangles of one mesh, as the file gives them."""

    vertices: np.ndarray = field(default_factory=lambda: np.zeros((0, 3)))
    """Coordinates in the file's unit."""
    triangles: np.ndarray = field(default_factory=lambda: np.zeros((0, 3), np.int64))
    """Vertex numbers. They are not checked against the number of points."""
    properties: np.ndarray | None = None
    """pid, p1, p2 and p3 of every triangle, or ``ABSENT``. None if no triangle has any."""
    paint: dict[str, np.ndarray] = field(default_factory=dict)
    """Slicer paint: every annotation with the numbers of the triangles that carry it."""


def _bulk(text: bytes, element: bytes, digits: bytes) -> tuple[list[str], np.ndarray, np.ndarray, np.ndarray] | None:
    """Find the values in text that repeats one element with other numbers.

    Returns the attribute names, the text's bytes, and where the values start and end, with one row
    per element. Returns None for any other text.
    """
    first = _ENTRY.match(text)
    if first is None or first[2] != element:
        return None
    # Moving the start of the first element to the end makes the text repeat evenly:
    # each value is followed by the same fixed text up to the next value.
    head, *middle, tail = first[1].split(b'"')
    fixed = middle[1::2] + [tail + first[3] + head]
    names = [piece.split()[-1].rstrip(b"=").decode() for piece in [head, *middle[1::2]]]
    body = text.strip(_SPACE)[len(head):] + first[3] + head
    data = np.frombuffer(body, np.uint8)
    quotes = np.flatnonzero(data == ord('"'))
    if len(quotes) % (2 * len(names)):
        return None
    opening, closing = quotes[::2].reshape(-1, len(names)), quotes[1::2].reshape(-1, len(names))
    # Without digits, the text must be the fixed text over and over. The digits
    # that belong to the fixed text, as in v1, must be in their places.
    pattern = b"".join(b'""' + piece for piece in fixed).translate(None, digits)
    if body.translate(None, digits) != pattern * len(opening) or not (closing - opening > 1).all():
        return None
    following = np.append(quotes[2::2], len(body)).reshape(-1, len(names))
    for column, piece in enumerate(fixed):
        after = closing[:, column] + 1
        if not (following[:, column] - after == len(piece)).all():
            return None
        if any((data[after + place] != byte).any() for place, byte in enumerate(piece) if byte in digits):
            return None
    return names, data, opening + 1, closing


def _take_out(text: bytes, attribute: bytes) -> tuple[bytes, list[bytes], np.ndarray] | None:
    """Remove an attribute from every entry that has it.

    Returns the remaining text, the values and the rows they belong to. Returns None unless all
    values are hexadecimal digits and no entry has the attribute twice.
    """
    first, *rest = text.split(b" " + attribute + b'="')
    values = [piece[:piece.find(b'"')] for piece in rest]
    pieces = [first] + [piece[len(value) + 1:] for piece, value in zip(rest, values)]
    rows = np.cumsum([piece.count(b"<") for piece in pieces[:-1]]) - 1
    if ({piece[-1:] for piece in pieces[:-1]} != {b'"'} or not {piece[:1] for piece in pieces[1:]} <= {b" ", b"/"}
            or b"".join(values).translate(None, b"0123456789ABCDEFabcdef") or (np.diff(rows) == 0).any()):
        return None
    return b"".join(pieces), values, rows


class _Points:
    tag = f"{{{CORE}}}vertex"

    def __init__(self):
        self.blocks = []
        self.loose = array("d")

    def read(self, text: bytes, prefix: bytes, declared: list[str]) -> bool:
        """Read many points at once. False if the text is not that simple."""
        found = _bulk(text, prefix + b"vertex", b"0123456789+-.eE")
        if found is None or sorted(found[0]) != ["x", "y", "z"]:
            return False
        names, data, start, end = found
        inside = np.zeros(len(data) + 1, np.int8)
        inside[start.ravel()], inside[end.ravel()] = 1, -1
        numbers = np.where(np.cumsum(inside[:-1], dtype=np.int8), data, ord(" ")).astype(np.uint8)
        try:
            values = np.fromstring(numbers.tobytes(), sep=" ")
        except ValueError:
            return False
        if len(values) != start.size:
            return False
        self._keep_loose()
        self.blocks.append(values.reshape(start.shape)[:, [names.index(name) for name in "xyz"]])
        return True

    def add(self, attributes: dict[str, str]) -> None:
        try:
            self.loose.extend((float(attributes["x"]), float(attributes["y"]), float(attributes["z"])))
        except KeyError as exc:
            raise ValueError(f"A 3MF vertex has no {exc.args[0]} coordinate") from None

    def _keep_loose(self) -> None:
        if self.loose:
            self.blocks.append(np.array(self.loose).reshape(-1, 3))
            self.loose = array("d")

    def store(self, mesh: Mesh) -> None:
        self._keep_loose()
        if self.blocks:
            mesh.vertices = np.concatenate(self.blocks)


class _Triangles:
    tag = f"{{{CORE}}}triangle"

    def __init__(self):
        self.count = 0
        self.blocks = []  # Corners and properties; the latter may be None.
        self.loose = array("q")
        self.paint = {}

    def read(self, text: bytes, prefix: bytes, declared: list[str]) -> bool:
        """Read many triangles at once. False if the text is not that simple."""
        found, paint = _bulk(text, prefix + b"triangle", b"0123456789"), []
        if found is None:
            # Slicers note paint, supports and seams on some triangles, which interrupts the repeating text.
            while note := _NOTE.search(text):
                taken = _take_out(text, note[1])
                if taken is None or note[2] and note[2].decode() not in declared:
                    return False
                text, codes, rows = taken
                if note[3].decode() in _PAINT:
                    paint += zip(rows.tolist(), codes)
            found = _bulk(text, prefix + b"triangle", b"0123456789")
        if found is None or len({row for row, _code in paint}) < len(paint):
            return False
        names, data, start, end = found
        size = end - start
        if len(set(names)) != len(names) or not {"v1", "v2", "v3"} <= set(names) <= {"v1", "v2", "v3", *_PROPERTIES}:
            return False
        if size.max() > 18:
            return False
        values = np.zeros(size.shape, np.int64)
        for place in range(size.max()):
            digit = data[np.minimum(start + place, len(data) - 1)].astype(np.int64) - ord("0")
            values = np.where(size > place, values * 10 + digit, values)
        properties = None
        if len(names) > 3:
            properties = np.full((len(values), 4), ABSENT)
            for column, name in enumerate(_PROPERTIES):
                if name in names:
                    properties[:, column] = values[:, names.index(name)]
        self._keep_loose()
        corners = values[:, [names.index(name) for name in ("v1", "v2", "v3")]]
        self.blocks.append((corners, properties))
        for row, code in sorted(paint):
            if code:
                self.paint.setdefault(code.decode(), []).append(self.count + row)
        self.count += len(corners)
        return True

    def add(self, attributes: dict[str, str]) -> None:
        try:
            row = [int(attributes["v1"]), int(attributes["v2"]), int(attributes["v3"])]
            row += [int(attributes[name]) if name in attributes else ABSENT for name in _PROPERTIES]
            self.loose.extend(row)
        except KeyError as exc:
            raise ValueError(f"A 3MF triangle has no {exc.args[0]}") from None
        except OverflowError:
            raise ValueError("A 3MF triangle has an impossible number") from None
        if len(attributes) > 3:
            for name, value in attributes.items():
                if value and name.rsplit("}", 1)[-1] in _PAINT:
                    self.paint.setdefault(value, []).append(self.count)
                    break
        self.count += 1

    def _keep_loose(self) -> None:
        if self.loose:
            rows = np.array(self.loose).reshape(-1, 7)
            given = (rows[:, 3:] != ABSENT).any()
            self.blocks.append((rows[:, :3], rows[:, 3:] if given else None))
            self.loose = array("q")

    def store(self, mesh: Mesh) -> None:
        self._keep_loose()
        if self.blocks:
            mesh.triangles = np.concatenate([corners for corners, _properties in self.blocks])
        if any(properties is not None for _corners, properties in self.blocks):
            mesh.properties = np.concatenate([np.full((len(corners), 4), ABSENT) if properties is None else properties
                                              for corners, properties in self.blocks])
        mesh.paint = {code: np.array(numbers) for code, numbers in self.paint.items()}


class _Model:
    """Parser target: builds a tree, except for the entries of the lists."""

    def __init__(self):
        self.tree = ET.TreeBuilder()
        self.path = []  # Open elements.
        self.meshes = {}
        self.list = None  # The list whose entries come next.
        self.inside = 0  # Open elements in that list.
        self.just_opened = False
        self.declared = []  # Namespace prefixes that may be used now.

    def start_ns(self, prefix, uri):
        self.declared.append(prefix)

    def end_ns(self, prefix):
        self.declared.remove(prefix)

    def start(self, tag, attributes):
        self.just_opened = False
        if self.list is not None:
            self.inside += 1
            if self.inside == 1 and tag == self.list.tag:
                self.list.add(attributes)
            return
        parent = self.path[-1] if self.path else None
        self.path.append(self.tree.start(tag, attributes))
        kind = {f"{{{CORE}}}vertices": _Points, f"{{{CORE}}}triangles": _Triangles}.get(tag)
        if kind is not None and parent is not None and parent.tag == _MESH and parent.find(tag) is self.path[-1]:
            self.meshes.setdefault(parent, Mesh())
            self.list, self.just_opened = kind(), True

    def end(self, tag):
        self.just_opened = False
        if self.inside:
            self.inside -= 1
            return
        self.path.pop()
        self.tree.end(tag)
        if self.list is not None:
            self.list.store(self.meshes[self.path[-1]])
            self.list = None

    def data(self, text):
        if self.list is None:
            self.tree.data(text)

    def close(self):
        return self.tree.close(), self.meshes


def read_model(stream, *, block: int = _BLOCK) -> tuple[ET.Element, dict[ET.Element, Mesh]]:
    """Read a 3MF model file: its tree, with empty lists, and the ``Mesh`` of every mesh element."""
    model = _Model()
    parser = ET.XMLParser(target=model)
    text, end_tag, prefix = b"", None, b""
    while True:
        more = stream.read(block)
        text += more
        at = 0
        while True:
            if end_tag is None:
                tag = _LIST.search(text, at)
                if tag is None:
                    # Keep a tag back until all of it has arrived.
                    cut = text.rfind(b"<", at)
                    stop = len(text) if cut < 0 or text.find(b">", cut) >= 0 else cut
                    parser.feed(text[at:stop])
                    at = stop
                    break
                parser.feed(text[at:tag.end()])
                at = tag.end()
                if model.just_opened:
                    end_tag, prefix = b"</" + tag[1], tag[2] or b""
            else:
                end = text.find(end_tag, at)
                stop = max(at, end if end >= 0 else text.rfind(b">", at) + 1)
                entries = text[at:stop]
                at = stop
                if end >= 0:
                    end_tag = None
                if entries.strip(_SPACE) and not model.list.read(entries, prefix, model.declared):
                    parser.feed(entries)
                    if b"<!" in entries or b"<?" in entries:
                        end_tag = None  # A comment may continue in the next block.
                if end < 0 and end_tag is not None:
                    break
        text = text[at:]
        if not more:
            break
    parser.feed(text)
    return parser.close()
