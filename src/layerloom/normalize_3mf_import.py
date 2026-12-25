#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
normalize_3mf_import.py
-----------------------

Canonical 3MF import normalizer for LayerLoom.

This module accepts generic and vendor-saved 3MF packages, resolves reachable
geometry across assemblies and production-extension child-model references, and
writes a temporary LayerLoom-friendly generic 3MF where every editable part is
its own concrete mesh object.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple
from collections import Counter, deque
import hashlib
import json
import os
import posixpath
import re
import tempfile
import zipfile
import xml.etree.ElementTree as ET

import numpy as np

try:
    from layerloom.bake_in_memory_stlroundtrip import (
        CORE_NS,
        PROD_NS,
        XML_NS,
        _strip_ns,
        _unit_to_mm,
        mul_tf,
        parse_tf_3mf,
        scale_tf_translation,
    )
except Exception:
    from bake_in_memory_stlroundtrip import (
        CORE_NS,
        PROD_NS,
        XML_NS,
        _strip_ns,
        _unit_to_mm,
        mul_tf,
        parse_tf_3mf,
        scale_tf_translation,
    )


try:
    from layerloom.mesh_xml import Mesh, point_entries, read_model, read_outline, triangle_entries, write_model
except Exception:
    from mesh_xml import Mesh, point_entries, read_model, read_outline, triangle_entries, write_model

try:
    from layerloom.negative_parts import (HELPER, HELPER_NOTE, NEGATIVE, PART, NegativeParts,
                                          printable_mesh, read_part_kinds)
except Exception:
    from negative_parts import (HELPER, HELPER_NOTE, NEGATIVE, PART, NegativeParts,
                                printable_mesh, read_part_kinds)

try:
    from layerloom.tokens import PAT_TAG_RE, token_is_valid
except Exception:
    from tokens import PAT_TAG_RE, token_is_valid


REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
CORE_REL_TYPE = "http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"
NS = {"m": CORE_NS}
M = lambda tag: f"{{{CORE_NS}}}{tag}"
R = lambda tag: f"{{{REL_NS}}}{tag}"

ET.register_namespace("", CORE_NS)

IDENTITY_12 = [1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0]
HEX_RE = re.compile(r"#?[0-9a-fA-F]{6}$")
CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]+")
PAT_RE = PAT_TAG_RE
NORMALIZED_FORMAT_VERSION = "2"
# Change this when the same source file would give a different result, so that
# files an older version left in the temporary folder are not used again.
_CACHE_VERSION = "negative-parts"


@dataclass(frozen=True)
class NormalizedPartRecord:
    label: str
    source_member: str
    source_object_id: str
    source_hex: Optional[str]
    stack_token: Optional[str]


@dataclass(frozen=True)
class NormalizedImportResult:
    normalized_path: str
    parts: List[NormalizedPartRecord]
    warnings: List[str]


def _normalize_hex(value: Optional[str]) -> Optional[str]:
    s = str(value or "").strip()
    if not s or not HEX_RE.fullmatch(s):
        return None
    if not s.startswith("#"):
        s = "#" + s
    return s.lower()


def _metadata_key(name: Optional[str]) -> str:
    s = str(name or "").strip()
    return s.split(":")[-1] if s else ""


def _truthy(value: Optional[str]) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes"}


def _extract_pat_token(value: Optional[str]) -> Optional[str]:
    m = PAT_RE.search(str(value or ""))
    if not m:
        return None
    token = m.group(1).lower()
    return token if token_is_valid(token) else None


def _sanitize_label(label: str) -> str:
    s = CONTROL_RE.sub("", str(label or "")).strip()
    s = s.replace("\r", " ").replace("\n", " ")
    s = re.sub(r"\s+", " ", s).strip()
    return s or "part"


def _resolve_package_target(base_member: str, target: str) -> Optional[str]:
    raw = str(target or "").strip().replace("\\", "/")
    if not raw:
        return None
    if raw.startswith("/"):
        resolved = raw[1:]
    elif base_member == "_rels/.rels":
        resolved = raw
    else:
        resolved = posixpath.normpath(posixpath.join(posixpath.dirname(base_member), raw))
    if resolved.startswith("../"):
        resolved = posixpath.normpath(resolved)
    return resolved.lstrip("./")


def _find_root_model_member(zf: zipfile.ZipFile) -> Optional[str]:
    if "_rels/.rels" in zf.namelist():
        try:
            root = ET.fromstring(zf.read("_rels/.rels"))
            for rel in root.findall(R("Relationship")):
                rel_type = str(rel.get("Type") or "")
                if rel_type == CORE_REL_TYPE or rel_type.endswith("/3dmodel"):
                    target = _resolve_package_target("_rels/.rels", rel.get("Target") or "")
                    if target and target in zf.namelist():
                        return target
        except Exception:
            pass
    if "3D/3dmodel.model" in zf.namelist():
        return "3D/3dmodel.model"
    for name in zf.namelist():
        if name.startswith("3D/") and name.lower().endswith(".model"):
            return name
    return None


def _is_layerloom_normalized(path: str) -> bool:
    try:
        with zipfile.ZipFile(path, "r") as zf:
            member = _find_root_model_member(zf)
            if not member:
                return False
            normalized = False
            version = None
            with zf.open(member, "r") as fp:
                for event, elem in ET.iterparse(fp, events=("start", "end")):
                    tag = _strip_ns(elem.tag)
                    if event == "start" and tag == "resources":
                        break
                    if event != "end" or tag != "metadata":
                        continue
                    key = _metadata_key(elem.get("name"))
                    if key == "LayerLoomNormalized" and _truthy(elem.text):
                        normalized = True
                    elif key == "LayerLoomNormalizedVersion":
                        version = (elem.text or "").strip()
                    elem.clear()
    except Exception:
        return False
    return normalized and version == NORMALIZED_FORMAT_VERSION


def _read_normalized_records(path: str) -> List[NormalizedPartRecord]:
    out: List[NormalizedPartRecord] = []
    try:
        with zipfile.ZipFile(path, "r") as zf, zf.open(_find_root_model_member(zf) or "") as fp:
            root, _lists = read_outline(fp, text=False)
    except Exception:
        return []
    for obj in root.iter():
        oid = obj.get("id")
        if _strip_ns(obj.tag) != "object" or not oid:
            continue
        if not any(_strip_ns(element.tag) == "mesh" for element in obj):
            continue
        notes = {_metadata_key(element.get("name")): (element.text or "").strip()
                 for element in obj.iter() if _strip_ns(element.tag) == "metadata" and (element.text or "").strip()}
        label = notes.get("Name") or notes.get("Title") or obj.get("name") or f"object_{oid}"
        out.append(
            NormalizedPartRecord(
                label=label,
                source_member=notes.get("import_source_member", ""),
                source_object_id=notes.get("import_source_oid", ""),
                source_hex=_normalize_hex(notes.get("source_hex")),
                stack_token=notes.get("stack_token", "").lower() or _extract_pat_token(label),
            )
        )
    return out


def _read_import_notes(path: str) -> List[str]:
    """The messages that were stored when this file was normalized."""
    try:
        with zipfile.ZipFile(path, "r") as zf, zf.open(_find_root_model_member(zf) or "") as fp:
            for event, elem in ET.iterparse(fp, events=("start", "end")):
                tag = _strip_ns(elem.tag)
                if tag == "resources":
                    break
                if event == "end" and tag == "metadata" and _metadata_key(elem.get("name")) == "LayerLoomImportNotes":
                    return [str(note) for note in json.loads(elem.text or "[]")]
    except Exception:
        pass
    return []


def _parse_component_path(elem: ET.Element, current_member: str) -> Optional[str]:
    path = elem.get(f"{{{PROD_NS}}}path")
    if not path:
        path = elem.get("path")
    if not path:
        for key, value in elem.attrib.items():
            if key.endswith("}path") and value:
                path = value
                break
    if not path:
        return None
    return _resolve_package_target(current_member, path)


def _read_vendor_model_settings(zf: zipfile.ZipFile) -> Dict[str, Dict[str, object]]:
    name = "Metadata/model_settings.config"
    if name not in zf.namelist():
        return {}
    try:
        root = ET.fromstring(zf.read(name))
    except Exception:
        return {}
    if _strip_ns(root.tag) != "config":
        return {}

    out: Dict[str, Dict[str, object]] = {}
    for obj in root.findall("object"):
        oid = str(obj.get("id") or "").strip()
        if not oid:
            continue
        obj_name = ""
        for md in obj.findall("metadata"):
            if (md.get("key") or "").strip().lower() == "name":
                obj_name = _sanitize_label(md.get("value") or "")
                break
        part_names: Dict[str, str] = {}
        for part in obj.findall("part"):
            pid = str(part.get("id") or "").strip()
            if not pid:
                continue
            part_name = ""
            for md in part.findall("metadata"):
                if (md.get("key") or "").strip().lower() == "name":
                    part_name = _sanitize_label(md.get("value") or "")
                    break
            if part_name:
                part_names[pid] = part_name
        out[oid] = {"name": obj_name, "parts": part_names}
    return out


def _read_model_member(zf: zipfile.ZipFile, member: str) -> Dict[str, object]:
    """Objects, build items and geometry of one model file."""
    with zf.open(member) as stream:
        root, geometry = read_model(stream)
    objects: Dict[str, Dict[str, object]] = {}
    build_items: List[Dict[str, object]] = []
    meshes: Dict[str, Mesh] = {}
    child_models: set[str] = set()

    for element in root.iter():
        tag = _strip_ns(element.tag)
        if tag == "item" and element.get("objectid"):
            build_items.append(
                {
                    "objectid": element.get("objectid"),
                    "transform": parse_tf_3mf(element.get("transform")),
                    "partnumber": (element.get("partnumber") or "").strip(),
                    "printable": str(element.get("printable", "1")).strip().lower() not in {"0", "false", "no"},
                }
            )
        if tag != "object" or not element.get("id"):
            continue

        name = element.get("name") or ""
        metadata: Dict[str, str] = {}
        info = {
            "id": element.get("id"),
            "name": name,
            "label": name,
            "components": [],
            "has_mesh": False,
            "type": (element.get("type") or "").strip().lower(),
            "metadata": metadata,
        }
        objects[element.get("id")] = info
        for inner in element.iter():
            tag = _strip_ns(inner.tag)
            if tag == "metadata":
                key = _metadata_key(inner.get("name"))
                text = (inner.text or "").strip()
                if key in {"Title", "Name"} and not info["label"]:
                    info["label"] = text
                elif key == "source_hex" and _normalize_hex(text):
                    metadata["source_hex"] = _normalize_hex(text)
                elif key == "stack_token" and text:
                    metadata["stack_token"] = text.lower()
            elif tag == "components":
                for component in inner:
                    if _strip_ns(component.tag) != "component" or not component.get("objectid"):
                        continue
                    child_path = _parse_component_path(component, member)
                    if child_path:
                        child_models.add(child_path)
                    info["components"].append(
                        {
                            "objectid": component.get("objectid"),
                            "transform": parse_tf_3mf(component.get("transform")),
                            "path": child_path,
                        }
                    )
            elif tag == "mesh":
                info["has_mesh"] = True
                meshes[element.get("id")] = geometry.get(inner) or Mesh()
        if not metadata.get("stack_token"):
            token = _extract_pat_token(info["label"])
            if token:
                metadata["stack_token"] = token

    return {
        "member": member,
        "unit_scale_mm": _unit_to_mm(root.get("unit")),
        "objects": objects,
        "build_items": build_items,
        "meshes": meshes,
        "child_models": child_models,
    }


def _ensure_root_build_items(root_meta: Dict[str, object]) -> None:
    build_items = root_meta["build_items"]
    if build_items:
        return
    objects = root_meta["objects"]
    for oid, info in objects.items():
        if info.get("has_mesh") and (info.get("type") in {"", "model"}):
            build_items.append(
                {
                    "objectid": oid,
                    "transform": IDENTITY_12[:],
                    "partnumber": str(info.get("label") or info.get("name") or f"part_{oid}"),
                    "printable": True,
                }
            )


def _pick_label(leaf_label: str, build_label: str, source_member: str, oid: str) -> str:
    for candidate in (leaf_label, build_label):
        clean = _sanitize_label(candidate)
        if clean and not clean.lower().startswith("id_"):
            return clean
    return _sanitize_label(leaf_label or build_label or f"{posixpath.basename(source_member)}_{oid}")


def _iter_reachable_leaves(
    models: Dict[str, Dict[str, object]],
    current_member: str,
    obj_id: str,
    tf_mm: List[float],
    build_label: str,
    warnings: List[str],
):
    model_meta = models.get(current_member)
    if model_meta is None:
        warnings.append(f"Referenced model member not found during flatten: {current_member}")
        return
    obj = model_meta["objects"].get(obj_id)
    if obj is None:
        warnings.append(f"Referenced object {obj_id} not found in {current_member}")
        return

    if obj.get("has_mesh"):
        yield {
            "member": current_member,
            "object_id": obj_id,
            "tf_mm_total": tf_mm,
            "leaf_label": str(obj.get("label") or obj.get("name") or f"id_{obj_id}"),
            "build_label": build_label,
            "metadata": dict(obj.get("metadata") or {}),
        }
        return

    for comp in obj.get("components", []):
        child_member = comp.get("path") or current_member
        local_tf_mm = scale_tf_translation(comp.get("transform") or IDENTITY_12, float(model_meta["unit_scale_mm"]))
        next_tf = mul_tf(tf_mm, local_tf_mm)
        yield from _iter_reachable_leaves(
            models,
            child_member,
            str(comp.get("objectid") or ""),
            next_tf,
            build_label or str(obj.get("label") or obj.get("name") or f"id_{obj_id}"),
            warnings,
        )


def _flatten_parts(
    models: Dict[str, Dict[str, object]],
    root_member: str,
    warnings: List[str],
    vendor_settings: Optional[Dict[str, Dict[str, object]]] = None,
    part_kinds: Optional[Dict[str, Dict[str, object]]] = None,
) -> List[Dict[str, object]]:
    root_meta = models[root_member]
    _ensure_root_build_items(root_meta)
    parts_raw: List[Dict[str, object]] = []
    vendor_settings = vendor_settings or {}
    part_kinds = part_kinds or {}

    for idx, item in enumerate(root_meta["build_items"], start=1):
        if not item.get("printable", True):
            continue
        base_oid = str(item.get("objectid") or "")
        root_obj = root_meta["objects"].get(base_oid, {})
        sidecar = vendor_settings.get(base_oid, {})
        build_label = _sanitize_label(
            str(item.get("partnumber") or "")
            or str(sidecar.get("name") or "")
            or str(root_obj.get("label") or "")
            or f"part_{idx:03d}"
        )
        base_tf_mm = scale_tf_translation(
            item.get("transform") or IDENTITY_12,
            float(root_meta["unit_scale_mm"]),
        )

        def _append_leaf(leaf: Dict[str, object], applied_build_label: str) -> None:
            label = _pick_label(
                str(leaf.get("leaf_label") or ""),
                str(applied_build_label or leaf.get("build_label") or ""),
                str(leaf["member"]),
                str(leaf["object_id"]),
            )
            metadata = dict(leaf.get("metadata") or {})
            metadata["import_source_member"] = str(leaf["member"])
            metadata["import_source_oid"] = str(leaf["object_id"])
            if applied_build_label:
                metadata["import_source_build_label"] = applied_build_label
            parts_raw.append(
                {
                    "label": label,
                    "leaf_obj_id": str(leaf["object_id"]),
                    "leaf_member": str(leaf["member"]),
                    "tf_mm_total": leaf["tf_mm_total"],
                    "metadata": metadata,
                }
            )

        direct_components = list(root_obj.get("components") or [])
        direct_part_names = dict(sidecar.get("parts") or {})
        direct_kinds = part_kinds.get(base_oid, {}).get("parts", {})
        if direct_components and (direct_part_names or direct_kinds):
            first_part, negatives = len(parts_raw), []
            for comp in direct_components:
                comp_oid = str(comp.get("objectid") or "")
                kind = direct_kinds.get(comp_oid, (PART, ""))[0]
                if kind == HELPER:
                    if HELPER_NOTE not in warnings:
                        warnings.append(HELPER_NOTE)
                    continue
                comp_label = _sanitize_label(direct_part_names.get(comp_oid) or build_label)
                child_member = comp.get("path") or root_member
                local_tf_mm = scale_tf_translation(
                    comp.get("transform") or IDENTITY_12,
                    float(root_meta["unit_scale_mm"]),
                )
                comp_tf_mm = mul_tf(base_tf_mm, local_tf_mm)
                for leaf in _iter_reachable_leaves(models, child_member, comp_oid, comp_tf_mm, comp_label, warnings):
                    if kind == NEGATIVE:
                        negatives.append((direct_kinds[comp_oid][1], leaf, len(parts_raw) - first_part))
                    else:
                        _append_leaf(leaf, comp_label)
            for position, part in enumerate(parts_raw[first_part:]):
                part["negatives"], part["position"] = negatives, position
        else:
            for leaf in _iter_reachable_leaves(models, root_member, base_oid, base_tf_mm, build_label, warnings):
                _append_leaf(leaf, build_label)

    if not parts_raw:
        raise RuntimeError("No printable mesh leaves were found after flattening the 3MF package.")

    counts = Counter(part["label"] for part in parts_raw)
    seen = Counter()
    for part in parts_raw:
        label = part["label"]
        if counts[label] > 1:
            seen[label] += 1
            member_stem = os.path.splitext(posixpath.basename(str(part["leaf_member"])))[0]
            part["label"] = f"{label}__{member_stem}_{part['leaf_obj_id']}__inst_{seen[label]:03d}"
    return parts_raw


def _leaf_arrays(models, member: str, oid: str, tf12: List[float]) -> Tuple[np.ndarray, np.ndarray]:
    """Placed points and triangles of one stored mesh, in millimeters."""
    mesh = models[member]["meshes"][oid]
    points = (mesh.vertices * models[member]["unit_scale_mm"]).astype(np.float32).astype(np.float64)
    faces = mesh.triangles
    if len(faces) and not 0 <= faces.min() <= faces.max() < len(points):
        raise RuntimeError(f"Object {oid} in {member} has a triangle without all of its corners.")
    if not np.isfinite(points).all():
        raise RuntimeError(f"Object {oid} in {member} has a point without a usable position.")
    matrix = np.asarray(tf12, dtype=np.float64).reshape(4, 3)
    if np.linalg.det(matrix[:3]) < 0:
        faces = faces[:, ::-1]  # Mirroring turns a surface inside out.
    return points @ matrix[:3] + matrix[3], faces


def _apply_part_kinds(parts, models, part_kinds, notes: List[str]):
    """Leave out helper shapes and cut out negative parts, as slicers do.

    A part that changes gets a ``mesh`` of its own.
    Parts keep their order, because the later one wins where two overlap.
    """
    cutters: Dict[int, NegativeParts] = {}
    kept = []
    for part in parts:
        negatives = None
        if part.get("negatives"):  # All parts of one placed object share this list.
            listed = part["negatives"]
            negatives = cutters.get(id(listed))
            if negatives is None:
                negatives = cutters[id(listed)] = NegativeParts(notes)
                for name, leaf, after in listed:
                    negatives.add(name, *_leaf_arrays(models, str(leaf["member"]), str(leaf["object_id"]),
                                                      leaf["tf_mm_total"]), after=after)
        member, oid = str(part["leaf_member"]), str(part["leaf_obj_id"])
        ranges = part_kinds.get(oid, {}).get("ranges", [])
        changes = any(kind != PART for *_, kind, _name in ranges)
        if not (negatives or changes):
            kept.append(part)
            continue
        label = str(part["label"])
        points, faces = _leaf_arrays(models, member, oid, part["tf_mm_total"])
        if changes:
            points, faces = part["mesh"] = printable_mesh(points, faces, ranges, notes, name=label)
        result = negatives.cut(label, points, faces, index=part["position"]) if negatives and len(faces) else None
        if result is not None:
            points, faces = part["mesh"] = result[:2]
        if len(faces):
            kept.append(part)
    for negatives in cutters.values():
        negatives.report()
    if not kept:
        raise RuntimeError("Nothing is left to print: helper shapes or negative parts take up the whole model.")
    return kept


def _write_normalized_3mf(
    out_path: str,
    *,
    title: str,
    source_name: str,
    parts: List[Dict[str, object]],
    models: Dict[str, Dict[str, object]],
    notes: Optional[List[str]] = None,
) -> None:
    root = ET.Element(M("model"), {"unit": "millimeter", f"{{{XML_NS}}}lang": "en-US"})

    def add_metadata(parent: ET.Element, name: str, text: object) -> None:
        ET.SubElement(parent, M("metadata"), {"name": name}).text = str(text)

    add_metadata(root, "Title", title)
    add_metadata(root, "LayerLoomNormalized", 1)
    add_metadata(root, "LayerLoomNormalizedVersion", NORMALIZED_FORMAT_VERSION)
    add_metadata(root, "LayerLoomNormalizedSource", source_name)
    if notes:
        add_metadata(root, "LayerLoomImportNotes", json.dumps(notes))
    resources = ET.SubElement(root, M("resources"))
    build = ET.SubElement(root, M("build"))
    lists = {}
    for out_id, part in enumerate(parts, start=1):
        label = str(part["label"])
        obj = ET.SubElement(resources, M("object"), {"id": str(out_id), "type": "model", "name": label})
        add_metadata(obj, "Title", label)
        add_metadata(obj, "Name", label)
        group = ET.SubElement(obj, M("metadatagroup"))
        for key, value in part["metadata"].items():
            if str(value or "").strip():
                add_metadata(group, key, value)
        points, faces = part.get("mesh") or _leaf_arrays(
            models, str(part["leaf_member"]), str(part["leaf_obj_id"]), part["tf_mm_total"])
        mesh = ET.SubElement(obj, M("mesh"))
        lists[ET.SubElement(mesh, M("vertices"))] = point_entries(points)
        lists[ET.SubElement(mesh, M("triangles"))] = triangle_entries(faces)
        ET.SubElement(build, M("item"), {"objectid": str(out_id), "printable": "1", "partnumber": label})

    # This is a working copy, so quick compression is worth more than a small file.
    with zipfile.ZipFile(out_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=1) as zf:
        zf.writestr(
            "[Content_Types].xml",
            b'<?xml version="1.0"?>'
            b'<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            b'<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            b'<Default Extension="model" ContentType="application/vnd.ms-package.3dmanufacturing-3dmodel+xml"/>'
            b'</Types>',
        )
        zf.writestr(
            "_rels/.rels",
            b'<?xml version="1.0"?>'
            b'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            b'<Relationship Id="rel0" Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel" Target="3D/3dmodel.model"/>'
            b"</Relationships>",
        )
        write_model(zf, "3D/3dmodel.model", root, lists)
        zf.writestr(
            "3D/_rels/3dmodel.model.rels",
            b'<?xml version="1.0"?>'
            b'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"/>',
        )


def normalize_3mf_import(path: str, *, cache_dir: str | None = None) -> NormalizedImportResult:
    source_path = os.path.abspath(path)
    if not os.path.exists(source_path):
        raise FileNotFoundError(source_path)
    if _is_layerloom_normalized(source_path):
        return NormalizedImportResult(source_path, _read_normalized_records(source_path), [])

    st = os.stat(source_path)
    token = hashlib.md5(
        f"{source_path}|{int(st.st_size)}|{int(getattr(st, 'st_mtime_ns', int(st.st_mtime * 1_000_000_000)))}|{_CACHE_VERSION}".encode("utf-8")
    ).hexdigest()[:12]
    base = os.path.splitext(os.path.basename(source_path))[0]
    output_dir = tempfile.gettempdir() if cache_dir is None else os.path.abspath(cache_dir)
    os.makedirs(output_dir, exist_ok=True)
    out_path = os.path.join(output_dir, f"layerloom_normalized_{base}_{token}.3mf")
    if os.path.exists(out_path) and _is_layerloom_normalized(out_path):
        return NormalizedImportResult(out_path, _read_normalized_records(out_path), _read_import_notes(out_path))

    warnings: List[str] = []
    with zipfile.ZipFile(source_path, "r") as zf:
        root_member = _find_root_model_member(zf)
        if not root_member:
            raise RuntimeError("No 3D model member could be found in the 3MF package.")
        vendor_settings = _read_vendor_model_settings(zf)
        part_kinds = read_part_kinds(zf)

        models: Dict[str, Dict[str, object]] = {}
        queue: deque[str] = deque([root_member])
        while queue:
            member = queue.popleft()
            if member in models:
                continue
            if member not in zf.namelist():
                warnings.append(f"Referenced child model is missing from package: {member}")
                continue
            models[member] = _read_model_member(zf, member)
            queue.extend(sorted(models[member]["child_models"]))

    parts = _flatten_parts(models, root_member, warnings, vendor_settings=vendor_settings, part_kinds=part_kinds)
    parts = _apply_part_kinds(parts, models, part_kinds, warnings)
    _write_normalized_3mf(
        out_path,
        title=f"LayerLoom normalized import: {os.path.basename(source_path)}",
        source_name=os.path.basename(source_path),
        parts=parts,
        models=models,
        notes=warnings,
    )
    records = [
        NormalizedPartRecord(
            label=str(part["label"]),
            source_member=str(part["leaf_member"]),
            source_object_id=str(part["leaf_obj_id"]),
            source_hex=_normalize_hex(part["metadata"].get("source_hex")),
            stack_token=str(part["metadata"].get("stack_token") or "").lower() or None,
        )
        for part in parts
    ]
    return NormalizedImportResult(out_path, records, warnings)


def normalize_3mf_path(path: str) -> str:
    return normalize_3mf_import(path).normalized_path
