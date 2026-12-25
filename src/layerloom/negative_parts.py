"""Treat the helper shapes in a slicer project as slicers do.

Orca, Bambu Studio and PrusaSlicer projects can hold more than printable parts.
Modifiers and support shapes only change settings and are never printed. A
negative part is cut out of the normal parts listed before it in the same
object. Slicers do that while slicing, so the file still holds the uncut parts.
"""

from __future__ import annotations

import xml.etree.ElementTree as ET

import numpy as np

try:
    from .tokens import PAT_TAG_RE
except ImportError:
    from tokens import PAT_TAG_RE

PART, NEGATIVE, HELPER = "part", "negative", "helper"
_KINDS = {"": PART, "normal_part": PART, "model_part": PART, "ModelPart": PART,
          "negative_part": NEGATIVE, "NegativeVolume": NEGATIVE}
HELPER_NOTE = "Modifiers and support shapes from the slicer project were left out: they are not printed."


def part_kind(name: str | None) -> str:
    """PART, NEGATIVE, or HELPER for modifiers, supports and anything unknown."""
    return _KINDS.get(name or "", HELPER)


def read_part_kinds(package) -> dict[str, dict]:
    """Part kinds by object id from an open 3MF.

    ``parts`` maps the component ids of an Orca or Bambu object to (kind, name).
    ``ranges`` lists a Prusa object's volumes as (first, last, kind, name), with
    triangle numbers that include both ends.
    """
    found: dict[str, dict] = {}
    for member in ("Metadata/model_settings.config", "Metadata/Slic3r_PE_model.config"):
        if member not in package.namelist():
            continue
        for obj in ET.fromstring(package.read(member)).findall("object"):
            info = found.setdefault(obj.get("id"), {"parts": {}, "ranges": []})
            for part in obj.findall("part"):
                info["parts"][part.get("id")] = (part_kind(part.get("subtype")), _setting(part, "name"))
            for volume in obj.findall("volume"):
                kind = part_kind(_setting(volume, "volume_type"))
                if _setting(volume, "modifier").lower() in ("1", "true"):
                    kind = HELPER
                info["ranges"].append((int(volume.get("firstid", 0)), int(volume.get("lastid", -1)),
                                       kind, _setting(volume, "name")))
            info["ranges"].sort(key=lambda row: row[0])
    return found


def _plain(name: str | None) -> str:
    """A part's name without its color recipe."""
    return PAT_TAG_RE.sub("", name or "").strip(" _") or name or "unnamed part"


def _setting(element, key: str) -> str:
    return next((m.get("value", "") for m in element.findall("metadata") if m.get("key") == key), "")


def closed_solid(vertices, faces):
    """A manifold3d solid whose triangles remember their numbers, or None if it is not closed; and its identity."""
    import manifold3d as mf
    used, index = np.unique(faces, return_inverse=True)
    points, triangles = np.asarray(vertices, dtype=np.float64)[used], index.reshape(-1, 3)
    identity = mf.Manifold.reserve_ids(1)

    def build(points, triangles):
        numbers = np.flatnonzero((triangles != np.roll(triangles, 1, axis=1)).all(axis=1))
        return mf.Manifold(mf.Mesh64(
            np.ascontiguousarray(points), np.ascontiguousarray(triangles[numbers], dtype=np.uint64),
            run_index=np.array([0, 3 * len(numbers)], dtype=np.uint64),
            run_original_id=np.array([identity], dtype=np.uint32), face_id=numbers.astype(np.uint64)))

    solid = build(points, triangles)
    if solid.is_empty():  # Neighboring triangles may not share their corners.
        points, index = np.unique(points, axis=0, return_inverse=True)
        triangles = index.reshape(-1)[triangles]
        solid = build(points, triangles)
    if solid.volume() < 0:
        solid = build(points, triangles[:, ::-1])
    return (None, identity) if solid.is_empty() else (solid, identity)


class NegativeParts:
    """The negative parts of one object. Messages for the user go to ``notes``."""

    def __init__(self, notes: list[str]):
        self.notes = notes
        self._cutters: list[dict] = []

    def __bool__(self) -> bool:
        return bool(self._cutters)

    def note(self, text: str) -> None:
        if text not in self.notes:
            self.notes.append(text)

    def add(self, name: str, vertices, faces, *, after: int) -> None:
        """Add a negative part that is listed after the first ``after`` normal parts."""
        name = _plain(name)
        solid, identity = closed_solid(vertices, faces)
        if solid is None:
            self.note(f"“{name}” is a negative part, but its surface is not closed, so it was not cut out.")
            return
        self._cutters.append({"name": name, "solid": solid, "identity": identity, "after": after, "cut": []})

    def cut(self, name: str, vertices, faces, *, index: int):
        """Part number ``index`` without its negative parts, or None if it stays as it is.

        Returns vertices, faces, and the original number of each face; the walls
        of a cut get -1. There are no faces if nothing of the part is left.
        """
        import manifold3d as mf
        name = _plain(name)
        corners = np.asarray(vertices)[np.asarray(faces)].reshape(-1, 3)
        low, high = corners.min(axis=0), corners.max(axis=0)
        near = []
        for cutter in self._cutters:
            box = np.array(cutter["solid"].bounding_box())
            if cutter["after"] > index and (box[:3] < high).all() and (box[3:] > low).all():
                near.append(cutter)
        if not near:
            return None
        body, identity = closed_solid(vertices, faces)
        if body is None:
            self.note(f"“{name}” was not cut by its negative parts, because its surface is not closed. "
                      "Cut it in the slicer or CAD program first.")
            for cutter in near:
                cutter["cut"].append(None)
            return None
        reached = [cutter for cutter in near if (body ^ cutter["solid"]).volume() > 1e-9]
        if not reached:
            return None
        for cutter in reached:
            cutter["cut"].append(name)
        mesh = mf.Manifold.batch_boolean([body, *(cutter["solid"] for cutter in reached)],
                                         mf.OpType.Subtract).to_mesh64()
        result = np.asarray(mesh.tri_verts).astype(np.int64)
        if not len(result):
            self.note(f"“{name}” was left out, because its negative parts remove all of it.")
        owner = np.repeat(np.asarray(mesh.run_original_id), np.diff(np.asarray(mesh.run_index).astype(np.int64)) // 3)
        source = np.where(owner == identity, np.asarray(mesh.face_id).astype(np.int64), -1)
        return np.asarray(mesh.vert_properties)[:, :3].copy(), result, source

    def report(self) -> None:
        """Say what every negative part did, once all parts have been cut."""
        for cutter in self._cutters:
            names = [name for name in cutter["cut"] if name is not None]
            if names:
                parts = ", ".join(f"“{name}”" for name in names) if len(names) < 4 else f"{len(names)} parts"
                self.note(f"Negative part “{cutter['name']}” was cut out of {parts}, as slicers do.")
            elif not cutter["cut"]:
                self.note(f"Negative part “{cutter['name']}” removes nothing: it reaches no part listed before it.")


def printable_mesh(vertices, faces, ranges, notes: list[str], *, name: str):
    """A Prusa object without its helper volumes and with its negative volumes cut out."""
    faces = np.asarray(faces)
    if not ranges or all(kind == PART for *_, kind, _label in ranges):
        return vertices, faces
    negatives, kept = NegativeParts(notes), []
    for first, last, kind, label in ranges:
        piece = faces[first:last + 1]
        if kind == HELPER:
            negatives.note(HELPER_NOTE)
        elif kind == NEGATIVE:
            negatives.add(label, vertices, piece, after=len(kept))
        else:
            kept.append((label or name, piece))
    points, triangles, count = [], [], 0
    for index, (label, piece) in enumerate(kept):
        result = negatives.cut(label, vertices, piece, index=index)
        if result is None:
            used, inverse = np.unique(piece, return_inverse=True)
            result = np.asarray(vertices)[used], inverse.reshape(-1, 3)
        points.append(result[0])
        triangles.append(result[1] + count)
        count += len(result[0])
    negatives.report()
    if not count:
        return np.empty((0, 3)), np.empty((0, 3), dtype=np.int64)
    return np.concatenate(points), np.concatenate(triangles)
