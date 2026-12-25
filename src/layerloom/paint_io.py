"""Paint-aware input and lossless editable projects, separate from weaving.

The .llpaint format is a ZIP with a versioned JSON manifest and NumPy arrays;
loading never enables pickle.  3MF import reads color and vendor painting before
the legacy geometry normalizer can discard it. Slicer split annotations are
decoded as planar subdivisions, with adjacent faces refined to avoid T-junctions.
"""

from __future__ import annotations

import io
import itertools
import json
import math
import os
from pathlib import Path
import posixpath
import re
from typing import Callable
import zipfile
import xml.etree.ElementTree as ET

import numpy as np

from .mesh_xml import ABSENT, read_model
from .negative_parts import NEGATIVE, PART, NegativeParts, part_kind
from .paint_model import PaintDocument, PaintMesh
from .publish import atomic_output

CORE = "http://schemas.microsoft.com/3dmanufacturing/core/2015/02"
MAT = "http://schemas.microsoft.com/3dmanufacturing/material/2015/02"
PROD = "http://schemas.microsoft.com/3dmanufacturing/production/2015/06"
REL = "http://schemas.openxmlformats.org/package/2006/relationships"
DEFAULT_RGBA = np.array([180, 180, 180, 255], dtype=np.uint8)
NS = {"c": CORE}
_FORMAT = "layerloom-paint"
_VERSION = 1


def gltf_up_to_z(points) -> np.ndarray:
    """Turn glTF points, which point up along Y, so that they point up along Z."""
    return np.asarray(points)[:, [0, 2, 1]] * [1., -1., 1.]


def _load_stage(stage: Callable[[str], None] | None, message: str) -> None:
    if stage is not None:
        stage(message)


def _tag(elem: ET.Element) -> str:
    return elem.tag.rsplit("}", 1)[-1]


def _hex_rgba(value: str) -> np.ndarray:
    value = str(value).strip().lstrip("#")
    if not re.fullmatch(r"[0-9a-fA-F]{6}([0-9a-fA-F]{2})?", value):
        raise ValueError(f"Invalid paint color: {value!r}")
    if len(value) == 6:
        value += "ff"
    return np.frombuffer(bytes.fromhex(value), dtype=np.uint8).copy()


def _rgba_hex(rgba: np.ndarray) -> str:
    return "#" + bytes(np.asarray(rgba, dtype=np.uint8)).hex().upper()


def _warn(warnings: list[str], message: str) -> None:
    if message not in warnings:
        warnings.append(message)


def _linear_to_srgb(rgb):
    rgb = np.clip(np.asarray(rgb, dtype=float), 0., 1.)
    return np.where(rgb <= .0031308, rgb * 12.92, 1.055 * rgb ** (1. / 2.4) - .055)


def _srgb_to_linear(rgb):
    rgb = np.clip(np.asarray(rgb, dtype=float), 0., 1.)
    return np.where(rgb <= .04045, rgb / 12.92, ((rgb + .055) / 1.055) ** 2.4)


def _atomic_write(path: Path, writer) -> None:
    path = path.expanduser().resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    with atomic_output(path) as staged:
        writer(staged)


def save_paint_document(document: PaintDocument, path: str | os.PathLike) -> None:
    """Save an editable .llpaint project, retaining original colors for erase.

    Printable 3MF output is generated only by paint_export as material geometry.
    """
    document.validate()
    path = Path(path)
    if path.suffix.lower() != ".llpaint":
        raise ValueError("Editable paint projects use the .llpaint extension")
    manifest = {"format": _FORMAT, "version": _VERSION, "units": "millimeter",
                "source_path": document.source_path, "metadata": document.metadata,
                "meshes": [{"key": m.key, "name": m.name, "array_file": f"meshes/{i:06d}.npz"}
                           for i, m in enumerate(document.meshes)]}
    encoded = json.dumps(manifest, ensure_ascii=False, allow_nan=False).encode("utf-8")

    def write(tmp):
        with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("manifest.json", encoded)
            for info, mesh in zip(manifest["meshes"], document.meshes):
                buf = io.BytesIO()
                np.savez(buf, vertices=mesh.vertices, faces=mesh.faces,
                         face_rgba=mesh.face_rgba, source_rgba=mesh.source_rgba)
                archive.writestr(info["array_file"], buf.getvalue())
    _atomic_write(path, write)


def _finite_project_number(value: str) -> float:
    """Reject JSON constants and numeric overflow before loading any arrays."""
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("Paint project JSON numbers must be finite")
    return number


def _load_project(path: Path, *, stage: Callable[[str], None] | None = None) -> PaintDocument:
    _load_stage(stage, "Reading paint project…")
    with zipfile.ZipFile(path) as archive:
        manifest = json.loads(archive.read("manifest.json"),
                              parse_float=_finite_project_number,
                              parse_constant=_finite_project_number)
        if (not isinstance(manifest, dict) or manifest.get("format") != _FORMAT or
                type(manifest.get("version")) is not int or manifest.get("version") != _VERSION):
            raise ValueError("Unsupported LayerLoom paint project format or version")
        if manifest.get("units") != "millimeter":
            raise ValueError("Paint project coordinates must be millimeters")
        if not isinstance(manifest.get("meshes"), list):
            raise ValueError("Paint project meshes must be a list")
        meshes = []
        for i, info in enumerate(manifest["meshes"]):
            _load_stage(stage, f"Reading project part {i + 1} of {len(manifest['meshes'])}…")
            member = f"meshes/{i:06d}.npz"
            if not isinstance(info, dict) or info.get("array_file") != member:
                raise ValueError("Invalid paint project array member")
            if not isinstance(info.get("key"), str) or not isinstance(info.get("name"), str):
                raise ValueError("Paint project mesh key and name must be text")
            with np.load(io.BytesIO(archive.read(member)), allow_pickle=False) as data:
                meshes.append(PaintMesh(info["key"], info["name"], data["vertices"],
                                        data["faces"], data["face_rgba"], data["source_rgba"]))
        doc = PaintDocument(meshes, manifest.get("source_path"), manifest.get("metadata", {}))
    _load_stage(stage, "Checking model geometry and colors…")
    doc.validate()
    return doc



def _package_member(base: str, target: str) -> str:
    target = target.replace("\\", "/")
    if ":" in target:
        raise ValueError("External 3MF resource URLs are unsupported")
    name = posixpath.normpath(target.lstrip("/") if target.startswith("/")
                             else posixpath.join(posixpath.dirname(base), target))
    if name == ".." or name.startswith("../"):
        raise ValueError("3MF resource escapes the package")
    return name


def _transform(value: str | None, unit: float) -> np.ndarray:
    if not value:
        return np.eye(4)
    vals = np.asarray([float(x) for x in value.split()], dtype=np.float64)
    if vals.shape != (12,) or not np.isfinite(vals).all():
        raise ValueError("Invalid 3MF transform")
    out = np.eye(4)
    out[:3] = vals.reshape(4, 3).T
    out[:3, 3] *= unit
    return out


def _units(value: str) -> float:
    factors = {"micron": .001, "millimeter": 1., "centimeter": 10., "inch": 25.4,
               "foot": 304.8, "meter": 1000.}
    if value not in factors:
        raise ValueError(f"Unsupported 3MF unit: {value}")
    return factors[value]


def _vendor_settings(z: zipfile.ZipFile) -> tuple[list[np.ndarray], dict]:
    palette = []
    if "Metadata/project_settings.config" in z.namelist():
        config = json.loads(z.read("Metadata/project_settings.config"))
        colors = config.get("filament_colour") or config.get("extruder_colour") or []
        if isinstance(colors, str):
            colors = colors.split(";")
        palette = [_hex_rgba(c) for c in colors]
    if not palette:
        for name in ("Metadata/Slic3r_PE.config", "Metadata/Slic3r.config"):
            if name in z.namelist():
                text = z.read(name).decode("utf-8", errors="replace")
                for key in ("filament_colour", "extruder_colour"):
                    match = re.search(rf"(?m)^\s*;?\s*{key}\s*=\s*(.+)$", text)
                    if match:
                        palette = [_hex_rgba(c.strip().strip('"')) for c in match.group(1).split(";") if c.strip().strip('"')]
                        if palette:
                            break
    settings = {}
    for name in ("Metadata/model_settings.config", "Metadata/Slic3r_PE_model.config"):
        if name not in z.namelist():
            continue
        root = ET.fromstring(z.read(name))
        for obj in root.findall("object"):
            info = {m.get("key"): m.get("value", "") for m in obj.findall("metadata") if m.get("key")}
            info["parts"] = {}
            info["ranges"] = []
            for part in obj.findall("part"):
                pinfo = {m.get("key"): m.get("value", "") for m in part.findall("metadata") if m.get("key")}
                pinfo["subtype"] = part.get("subtype", "normal_part")
                info["parts"][part.get("id")] = pinfo
            for volume in obj.findall("volume"):
                vinfo = {m.get("key"): m.get("value", "") for m in volume.findall("metadata") if m.get("key")}
                if "firstid" not in volume.attrib or "lastid" not in volume.attrib:
                    raise ValueError("Missing 3MF volume triangle range")
                info["ranges"].append((int(volume.get("firstid")), int(volume.get("lastid")), vinfo))
            settings[obj.get("id")] = info
    return palette, settings


def _volume_ranges(ranges, triangle_count, warnings):
    """Prusa stores inclusive triangle indices in the original, unsplit mesh.

    Returns the printable and the negative volumes, in file order.
    """
    if not ranges:
        return [(0, triangle_count - 1, {})]
    kept = []
    start = 0
    for first, last, info in sorted(ranges, key=lambda row: row[0]):
        if first != start or last < first or last >= triangle_count:
            raise ValueError("Invalid 3MF volume triangle ranges: expected a complete, non-overlapping partition")
        start = last + 1
        kind = info.get("volume_type", "ModelPart")
        if part_kind(kind) not in (PART, NEGATIVE) or info.get("modifier", "").lower() in ("1", "true"):
            _warn(warnings, f"Excluded slicer modifier/support or unsupported volume {info.get('name', first)} ({kind}).")
            continue
        kept.append((first, last, info))
    if start != triangle_count:
        raise ValueError("Incomplete 3MF volume triangle ranges")
    return kept


def _own_color(mesh: PaintMesh, declared: np.ndarray) -> np.ndarray:
    """The filament color a file declares for a part, else the color covering most of it."""
    if not np.array_equal(declared, DEFAULT_RGBA):
        return declared
    corners = mesh.vertices[mesh.faces]
    area = np.linalg.norm(np.cross(corners[:, 1] - corners[:, 0], corners[:, 2] - corners[:, 0]), axis=1)
    colors, index = np.unique(mesh.face_rgba, axis=0, return_inverse=True)
    return colors[np.argmax(np.bincount(index.reshape(-1), weights=area))]


def _split_children(face: tuple[int, int, int], splits: int, special: int, midpoint) -> list[tuple[int, int, int]]:
    if special > 2 or (splits == 3 and special != 0):
        raise ValueError("Invalid slicer paint split side")
    a, b, c = face[special:] + face[:special]
    if splits == 1:
        m = midpoint(b, c)
        return [(a, b, m), (m, c, a)]
    if splits == 2:
        ab, ca = midpoint(a, b), midpoint(c, a)
        return [(a, ab, ca), (ab, b, ca), (b, c, ca)]
    ab, bc, ca = midpoint(a, b), midpoint(b, c), midpoint(c, a)
    return [(a, ab, ca), (ab, b, bc), (bc, c, ca), (ab, bc, ca)]


def decode_paint_annotation(code: str, face: tuple[int, int, int], midpoint) -> list[tuple[tuple[int, int, int], int]]:
    """Decode Prusa/Bambu/Orca reversed-nibble triangle paint trees.

    Encoding reference: TriangleSelector::serialize/deserialize/perform_split,
    FacetsAnnotation::set_triangle_from_string in those slicers. A leaf has
    low two bits zero; high bits store state, with base-15 extension chunks.
    Children are visited in reverse geometric child order. No slicer code is
    executed or imported here.
    """
    if not code:
        return [(face, 0)]
    if not re.fullmatch(r"[0-9a-fA-F]+", code):
        raise ValueError("Invalid hexadecimal slicer paint annotation")
    nibbles = [int(c, 16) for c in reversed(code)]
    cursor = 0
    pending = [(face, 0)]
    leaves = []
    while pending:
        tri, depth = pending.pop()
        if cursor >= len(nibbles):
            raise ValueError("Truncated slicer paint tree")
        value = nibbles[cursor]
        cursor += 1
        splits = value & 3
        if splits:
            if depth >= 48:
                raise ValueError("Slicer paint tree exceeds supported depth")
            children = _split_children(tri, splits, value >> 2, midpoint)
            pending.extend((child, depth + 1) for child in children)
        else:
            state = value >> 2
            if state == 3:
                while True:
                    if cursor >= len(nibbles):
                        raise ValueError("Truncated slicer paint state")
                    value = nibbles[cursor]
                    cursor += 1
                    state += value
                    if value != 15:
                        break
            leaves.append((tri, state))
    if cursor != len(nibbles):
        raise ValueError("Trailing data in slicer paint annotation")
    return leaves


def _with_pieces(faces, colors, pieces):
    """Put the pieces of split faces in the places of those faces.

    ``pieces`` gives the new faces and their colors for each row that was split.
    """
    if not pieces:
        return faces, colors
    rows = np.array(sorted(pieces))
    count = np.ones(len(faces), np.int64)
    count[rows] = [len(pieces[row][0]) for row in rows]
    split = np.zeros(len(faces), bool)
    split[rows] = True
    split = np.repeat(split, count)
    faces, colors = np.repeat(faces, count, axis=0), np.repeat(colors, count, axis=0)
    faces[split] = np.concatenate([pieces[row][0] for row in rows])
    colors[split] = np.concatenate([pieces[row][1] for row in rows])
    return faces, colors


def _conform_faces(faces, colors, midpoints, point_count):
    """Refine neighboring faces using existing edge midpoints; preserve shape."""
    edges = np.sort(faces[:, [[0, 1], [1, 2], [2, 0]]], axis=2)
    known = np.array(list(midpoints)) @ [point_count, 1]
    touched = np.isin(edges @ [point_count, 1], known).any(axis=1)
    pieces = {}
    for row in np.flatnonzero(touched).tolist():
        pending, done = [tuple(faces[row].tolist())], []
        while pending:
            face = pending.pop()
            sides = [tuple(sorted((face[i], face[(i + 1) % 3]))) in midpoints for i in range(3)]
            count = sum(sides)
            if not count:
                done.append(face)
                continue
            special = ((sides.index(True) + 2) % 3 if count == 1 else
                       (sides.index(False) + 2) % 3 if count == 2 else 0)
            pending.extend(_split_children(face, count, special, lambda a, b: midpoints[tuple(sorted((a, b)))]))
        pieces[row] = done, np.repeat(colors[row:row + 1], len(done), axis=0)
    return _with_pieces(faces, colors, pieces)


def _load_3mf(path: Path, *, stage: Callable[[str], None] | None = None) -> PaintDocument:
    _load_stage(stage, "Reading 3MF package and material settings…")
    warnings: list[str] = []
    meshes = []
    statistics = {"paint_annotations": 0, "paint_split_annotations": 0}
    source_volumes = {}
    source_object_names: dict[str, str] = {}
    with zipfile.ZipFile(path) as z:
        palette, settings = _vendor_settings(z)
        root_member = "3D/3dmodel.model"
        if "_rels/.rels" in z.namelist():
            for relation in ET.fromstring(z.read("_rels/.rels")):
                if relation.get("Type", "").endswith("/3dmodel"):
                    if relation.get("TargetMode") == "External":
                        raise ValueError("External 3MF root models are unsupported")
                    root_member = _package_member("", relation.get("Target", ""))
                    break
        models = {}
        image_cache = {}
        declared_colors = {}
        keys = itertools.count()

        def model(member):
            if member not in models:
                _load_stage(stage, "Reading 3MF geometry…")
                with z.open(member) as stream:
                    root, geometry = read_model(stream)
                resources = root.find("c:resources", NS)
                if resources is None:
                    raise ValueError(f"No 3MF resources in {member}")
                models[member] = (root, {r.get("id"): r for r in resources},
                                  _units(root.get("unit", "millimeter")), geometry)
            return models[member]

        def slot_color(slot, fallback):
            slot = int(slot or 0)
            if slot <= 0:
                return fallback
            if slot > len(palette):
                raise ValueError(f"Paint references filament slot {slot}, but the 3MF contains only {len(palette)} filament colors. Save a full slicer project including its settings.")
            return palette[slot - 1]

        def property_colors(member, pid, corners):
            """One color per triangle, from the properties at its three corners."""
            resources = model(member)[1]
            resource = resources.get(str(pid))
            if resource is None:
                raise ValueError(f"Missing 3MF color property resource {pid}")
            kind = _tag(resource)
            if corners.min() < 0 or corners.max() >= len(resource):
                raise ValueError("3MF color property index is invalid")
            used = np.zeros(len(resource), bool)
            used[corners] = True
            entries = [resource[i] for i in np.flatnonzero(used)]
            corners = (np.cumsum(used) - 1)[corners]
            if kind in ("colorgroup", "basematerials"):
                attribute = "color" if kind == "colorgroup" else "displaycolor"
                colors = np.array([_hex_rgba(entry.get(attribute)) for entry in entries])[corners]
                if (colors != colors[:, :1]).any():
                    _warn(warnings, "Per-corner 3MF gradients were sampled to one average color per triangle.")
                return np.rint(colors.mean(axis=1)).astype(np.uint8)
            if kind == "texture2dgroup":
                from PIL import Image
                texture = resources.get(resource.get("texid"))
                if texture is None:
                    raise ValueError("Missing 3MF texture resource")
                tex_member = _package_member(member, texture.get("path", ""))
                if tex_member not in image_cache:
                    image_cache[tex_member] = np.asarray(Image.open(io.BytesIO(z.read(tex_member))).convert("RGBA"))
                image = image_cache[tex_member]
                uv = np.array([[float(entry.get("u", "0")), float(entry.get("v", "0"))] for entry in entries])
                if not np.isfinite(uv).all():
                    raise ValueError("3MF texture coordinates must be finite numbers")
                uv = uv[corners].mean(axis=1)
                for axis, name in enumerate(("tilestyleu", "tilestylev")):
                    style = texture.get(name, "wrap")
                    if style == "wrap":
                        uv[:, axis] %= 1.
                    elif style == "mirror":
                        uv[:, axis] = 1. - abs((uv[:, axis] % 2.) - 1.)
                    else:
                        uv[:, axis] = np.clip(uv[:, axis], 0., 1.)
                y = np.rint((1 - uv[:, 1]) * (image.shape[0] - 1)).astype(np.int64)
                x = np.rint(uv[:, 0] * (image.shape[1] - 1)).astype(np.int64)
                _warn(warnings, "3MF textures were sampled at triangle centers; texture detail smaller than a triangle is not retained.")
                return image[y, x]
            raise ValueError(f"Unsupported 3MF surface property {kind!r}; export flat colors or a texture first")

        def surface_colors(member, obj, properties, count, fallback):
            """One color per triangle: from its own property, else its object's, else the filament's."""
            if properties is None:
                properties = np.full((1, 4), ABSENT)
            pid, p1, p2, p3 = properties.T
            if obj.get("pid") is not None:
                pid = np.where(pid == ABSENT, int(obj.get("pid")), pid)
            p1 = np.where(p1 == ABSENT, int(obj.get("pindex", "0")), p1)
            corners = np.column_stack((p1, np.where(p2 == ABSENT, p1, p2), np.where(p3 == ABSENT, p1, p3)))
            colors = np.tile(fallback, (len(pid), 1))
            for number in np.unique(pid[pid != ABSENT]).tolist():
                chosen = pid == number
                colors[chosen] = property_colors(member, number, corners[chosen])
            return colors if len(colors) == count else np.repeat(colors, count, axis=0)

        def check_corners(triangles, mesh):
            if triangles.min() < 0 or triangles.max() >= len(mesh.vertices):
                raise ValueError("3MF triangle references an invalid vertex")

        def bare_geometry(member, oid, world, chain):
            """Points and triangles of an object that is cut out, not printed."""
            if (member, oid) in chain:
                raise ValueError("Cyclic 3MF component reference")
            _root, resources, unit, geometry = model(member)
            obj = resources.get(oid)
            if obj is None or _tag(obj) != "object":
                raise ValueError(f"Missing 3MF object {oid} in {member}")
            for component in obj.iterfind("c:components/c:component", NS):
                target = component.get(f"{{{PROD}}}path") or component.get("path")
                yield from bare_geometry(_package_member(member, target) if target else member, component.get("objectid"),
                                         world @ _transform(component.get("transform"), unit), chain + ((member, oid),))
            mesh = geometry.get(obj.find("c:mesh", NS))
            if mesh is not None and len(mesh.triangles):
                check_corners(mesh.triangles, mesh)
                yield mesh.vertices * unit @ world[:3, :3].T + world[:3, 3], mesh.triangles

        def cut_out(negatives, first):
            """Cut negative parts out of the parts this object added from ``first`` on."""
            added = meshes[first:]
            del meshes[first:]
            for index, mesh in enumerate(added):
                result = negatives.cut(mesh.name, mesh.vertices, mesh.faces, index=index)
                if result is not None:
                    vertices, faces, source = result
                    if not len(faces):
                        source_volumes.pop(mesh.key, None)
                        source_object_names.pop(mesh.key, None)
                        continue
                    # New walls are unpainted, so they show the part's own filament.
                    wall = _own_color(mesh, declared_colors[mesh.key])
                    colors = np.where(source[:, None] < 0, wall, mesh.face_rgba[source])
                    mesh = PaintMesh(mesh.key, mesh.name, vertices, faces, colors)
                meshes.append(mesh)
            negatives.report()

        def visit(member, oid, world, inherited, chain):
            identity = (member, oid)
            if identity in chain:
                raise ValueError("Cyclic 3MF component reference")
            _root, resources, unit, geometry = model(member)
            obj = resources.get(oid)
            if obj is None or _tag(obj) != "object":
                raise ValueError(f"Missing 3MF object {oid} in {member}")
            if obj.get("type", "model") not in ("model", ""):
                _warn(warnings, "Non-model 3MF resources were excluded from the paint document.")
                return
            own = dict(settings.get(oid, {}))
            config = dict(inherited)
            config.update({k: v for k, v in own.items() if k not in ("parts", "ranges")})
            if part_kind(config.get("subtype")) != PART:
                _warn(warnings, "Slicer modifier/support volumes were excluded from paintable model geometry.")
                return
            parts = own.get("parts", {})
            components = obj.find("c:components", NS)
            if components is not None:
                first, negatives = len(meshes), NegativeParts(warnings)
                for component in components:
                    target = component.get(f"{{{PROD}}}path") or component.get("path")
                    child_member = _package_member(member, target) if target else member
                    child_id = component.get("objectid")
                    child_info = dict(config)
                    child_info.update(parts.get(child_id, {}))
                    placed = world @ _transform(component.get("transform"), unit)
                    if part_kind(child_info.get("subtype")) == NEGATIVE:
                        for solid in bare_geometry(child_member, child_id, placed, chain + (identity,)):
                            negatives.add(parts.get(child_id, {}).get("name"), *solid, after=len(meshes) - first)
                        continue
                    visit(child_member, child_id, placed, child_info, chain + (identity,))
                if negatives:
                    cut_out(negatives, first)
            mesh = geometry.get(obj.find("c:mesh", NS))
            if mesh is None or not len(mesh.vertices) or not len(mesh.triangles):
                return
            _load_stage(stage, f"Reading part {len(meshes) + 1}: {len(mesh.triangles):,} triangles…")
            vertices = mesh.vertices * unit
            midpoints, added = {}, []

            def midpoint(a, b):
                key = tuple(sorted((a, b)))
                if key not in midpoints:
                    midpoints[key] = len(vertices) + len(added)
                    ends = [vertices[i] if i < len(vertices) else added[i - len(vertices)] for i in (a, b)]
                    added.append((ends[0] + ends[1]) * .5)
                return midpoints[key]

            base = DEFAULT_RGBA
            for md in obj.iter():
                if _tag(md) == "metadata" and (md.get("name") or "").split(":")[-1] == "source_hex" and md.text:
                    base = _hex_rgba(md.text)
            base = slot_color(config.get("extruder"), base)
            ranges = own.get("ranges", [])
            groups, cutters = [], []
            for first, last, info in _volume_ranges(ranges, len(mesh.triangles), warnings):
                faces = mesh.triangles[first:last + 1]
                if part_kind(info.get("volume_type")) == NEGATIVE:
                    cutters.append((info.get("name"), faces, len(groups)))
                    continue
                check_corners(faces, mesh)
                properties = None if mesh.properties is None else mesh.properties[first:last + 1]
                colors = surface_colors(member, obj, properties, len(faces), slot_color(info.get("extruder"), base))
                split = []
                for code, numbers in mesh.paint.items():
                    rows = numbers[(numbers >= first) & (numbers <= last)] - first
                    statistics["paint_annotations"] += len(rows)
                    if code[-1] not in "048Cc":  # The last digit describes the whole triangle.
                        split.extend((row, code) for row in rows.tolist())
                    elif len(rows):
                        [(_face, state)] = decode_paint_annotation(code, (0, 1, 2), None)
                        if state:
                            colors[rows] = slot_color(state, base)
                pieces = {}
                for row, code in sorted(split):
                    leaves = decode_paint_annotation(code, tuple(faces[row].tolist()), midpoint)
                    pieces[row] = ([leaf for leaf, _state in leaves],
                                   [slot_color(state, colors[row]) for _leaf, state in leaves])
                statistics["paint_split_annotations"] += len(pieces)
                groups.append((first, last, info, *_with_pieces(faces, colors, pieces)))
            if midpoints:
                _load_stage(stage, f"Preparing painted triangle boundaries for part {len(meshes) + 1}…")
                vertices = np.concatenate((vertices, added))
            # Volume matrices describe source placement already baked into
            # the mesh. Apply only the component/build transform, once.
            world_vertices = vertices @ world[:3, :3].T + world[:3, 3]
            if not np.isfinite(world_vertices).all():
                raise ValueError("3MF vertices contain non-finite values")
            mirrored = np.linalg.det(world[:3, :3]) < 0
            parent = config.get("name") or obj.get("name") or f"Object {oid}"
            first_mesh = len(meshes)
            for number, (first, last, info, faces, colors) in enumerate(groups, 1):
                # Share edge splits across ranges, keeping colors with their leaves.
                if midpoints:
                    faces, colors = _conform_faces(faces, colors, midpoints, len(vertices))
                v, f = world_vertices, faces
                name = parent
                if len(ranges) > 1:
                    name = info.get("name") or f"{parent} (volume {number})"
                    used, inverse = np.unique(f.ravel(), return_inverse=True)
                    v, f = v[used], inverse.reshape(f.shape)
                if mirrored:
                    f = f[:, ::-1]
                key = f"mesh-{next(keys):06d}"
                source_object_names[key] = obj.get("name", "")
                if ranges:
                    source_volumes[key] = {
                        "member": member, "object_id": oid, "parent": parent,
                        "firstid": first, "lastid": last, "volume": info,
                        "extruder": int(info.get("extruder") or 0) or int(config.get("extruder") or 0),
                    }
                declared_colors[key] = slot_color(info.get("extruder"), base)
                meshes.append(PaintMesh(key, name, v, f, colors))
            if cutters:
                negatives = NegativeParts(warnings)
                for name, faces, after in cutters:
                    check_corners(faces, mesh)
                    negatives.add(name, world_vertices, faces, after=after)
                cut_out(negatives, first_mesh)

        root, _resources, unit, _geometry = model(root_member)
        build = root.find("c:build", NS)
        if build is None:
            raise ValueError("3MF has no build section")
        for item in build:
            if item.get("printable", "1").lower() in ("0", "false", "no"):
                continue
            target = item.get(f"{{{PROD}}}path") or item.get("path")
            member = _package_member(root_member, target) if target else root_member
            visit(member, item.get("objectid"), _transform(item.get("transform"), unit), {}, ())
    doc = PaintDocument(meshes, str(path.resolve()), {"format": "3mf", "units": "millimeter", "warnings": warnings,
                                                     "3mf_source_object_names": source_object_names, **statistics})
    if source_volumes:
        doc.metadata["3mf_source_volumes"] = source_volumes
    _load_stage(stage, "Checking model geometry and colors…")
    doc.validate()
    return doc


def _load_mesh(path: Path, *, stage: Callable[[str], None] | None = None) -> PaintDocument:
    """Read generic meshes without remeshing; sample appearance per triangle."""
    import trimesh
    warnings = []
    _load_stage(stage, "Reading model geometry and materials…")
    scene = trimesh.load(str(path), force="scene", process=False)
    if not isinstance(scene, trimesh.Scene):
        scene = trimesh.Scene(scene)
    meshes = []
    is_gltf = path.suffix.lower() in (".glb", ".gltf")
    nodes = list(scene.graph.nodes_geometry)
    for index, node in enumerate(nodes):
        transform, geometry_name = scene.graph[node]
        mesh = scene.geometry[geometry_name]
        if not isinstance(mesh, trimesh.Trimesh) or not len(mesh.faces):
            continue
        _load_stage(stage, f"Preparing part {index + 1} of {len(nodes)}: {len(mesh.faces):,} triangles…")
        v = np.asarray(mesh.vertices, dtype=np.float64).copy()
        v = v @ transform[:3, :3].T + transform[:3, 3]
        if is_gltf:
            v = gltf_up_to_z(v) * 1000.  # The glTF standard uses meters and Y-up.
        faces = np.asarray(mesh.faces, dtype=np.int64).copy()
        if np.linalg.det(transform[:3, :3]) < 0:
            faces = faces[:, ::-1]
        visual = mesh.visual
        kind = visual.kind
        if kind == "face":
            rgba = np.asarray(visual.face_colors, dtype=np.uint8).copy()
        elif kind == "vertex":
            values = np.asarray(visual.vertex_colors)[faces].mean(axis=1) / 255.
            if is_gltf:
                values[:, :3] = _linear_to_srgb(values[:, :3])
            rgba = np.rint(values * 255.).astype(np.uint8)
            _warn(warnings, "Vertex colors were sampled to one average color per triangle.")
        elif kind == "texture":
            material = visual.material
            if getattr(material, "materials", None):
                raise ValueError("MultiMaterial meshes must be split by material before paint import")
            image = getattr(material, "baseColorTexture", None)
            if image is None:
                image = getattr(material, "image", None)
            factor = getattr(material, "baseColorFactor", None)
            if factor is None:
                factor = getattr(material, "diffuse", None)
            factor = np.array([255, 255, 255, 255] if factor is None else factor, dtype=float)
            if factor.max(initial=0) <= 1:
                factor *= 255.
            if len(factor) == 3:
                factor = np.r_[factor, 255.]
            multiplier = np.tile(factor / 255., (len(faces), 1))
            if is_gltf:
                vertex_color = getattr(visual, "vertex_attributes", {}).get("color")
                if vertex_color is not None:
                    raw = np.asarray(vertex_color)
                    values = raw.astype(float)
                    if np.issubdtype(raw.dtype, np.integer):
                        values /= np.iinfo(raw.dtype).max
                    if values.shape[1] == 3:
                        values = np.column_stack((values, np.ones(len(values))))
                    multiplier *= values[faces].mean(axis=1)
            if image is not None:
                if visual.uv is None:
                    raise ValueError("Textured mesh has no UV coordinates")
                uv = np.asarray(visual.uv)[faces].mean(axis=1)
                sampled = trimesh.visual.uv_to_color(uv, image)
                values = sampled.astype(float) / 255.
                if is_gltf:
                    values[:, :3] = _srgb_to_linear(values[:, :3])
                values *= multiplier
                if is_gltf:
                    values[:, :3] = _linear_to_srgb(values[:, :3])
                rgba = np.rint(values * 255.).clip(0, 255).astype(np.uint8)
                _warn(warnings, "Textures were sampled at triangle centers; texture detail smaller than a triangle is not retained.")
            else:
                if is_gltf:
                    multiplier[:, :3] = _linear_to_srgb(multiplier[:, :3])
                rgba = np.rint(multiplier * 255.).clip(0, 255).astype(np.uint8)
        else:
            rgba = np.tile(DEFAULT_RGBA, (len(faces), 1))
        meshes.append(PaintMesh(f"mesh-{len(meshes):06d}", str(node), v, faces, rgba))
    if is_gltf:
        _warn(warnings, "GLB/GLTF files use meters and Y-up; the model was converted to millimeters and Z-up. "
                        "Check its size and orientation before export. If it lies on its side, turn it with Rotate in Arrange.")
        _warn(warnings, "glTF appearance is sampled through trimesh; advanced material extensions and texture transforms are not supported.")
    doc = PaintDocument(meshes, str(path.resolve()), {"format": path.suffix.lower().lstrip("."), "units": "millimeter", "warnings": warnings})
    _load_stage(stage, "Checking model geometry and colors…")
    doc.validate()
    return doc


def load_paint_document(path: str | os.PathLike, *,
                        stage: Callable[[str], None] | None = None) -> PaintDocument:
    """Load a model, optionally reporting coarse stages on the caller's thread."""
    path = Path(path).expanduser()
    if path.suffix.lower() == ".llpaint":
        return _load_project(path, stage=stage)
    if path.suffix.lower() == ".3mf":
        return _load_3mf(path, stage=stage)
    if path.suffix.lower() in (".glb", ".gltf", ".stl", ".obj", ".ply"):
        return _load_mesh(path, stage=stage)
    raise ValueError(f"Unsupported paint input format: {path.suffix}")
