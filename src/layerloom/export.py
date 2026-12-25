#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
layerloom.export
----------------
3MF writers for LayerLoom.

Writers in this module:
  • write_basic_3mf(...)      - legacy one-object-per-mesh export
  • write_metadata_assembly_3mf(...) - named meshes with notes in one assembly
  • write_orca_multipart_3mf(...) - one Orca object whose parts are filaments
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Sequence, Tuple
import logging
import os
import io
import sys
import uuid
import zipfile
import numpy as np
import xml.etree.ElementTree as ET
from xml.sax.saxutils import quoteattr
import trimesh

from layerloom.mesh_xml import Entries, point_entries, triangle_entries, write_model

CORE_NS = "http://schemas.microsoft.com/3dmanufacturing/core/2015/02"
PROD_NS = "http://schemas.microsoft.com/3dmanufacturing/production/2015/06"
REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
XML_NS = "http://www.w3.org/XML/1998/namespace"
M = lambda tag: f"{{{CORE_NS}}}{tag}"
P = lambda tag: f"{{{PROD_NS}}}{tag}"

ET.register_namespace("", CORE_NS)
ET.register_namespace("p", PROD_NS)



def _print_status(message: str) -> None:
    """Keep status output safe for redirected Windows consoles and Unicode paths."""
    encoding = getattr(sys.stdout, "encoding", None)
    if encoding:
        message = message.encode(encoding, errors="backslashreplace").decode(encoding)
    print(message)


@dataclass(frozen=True)
class LeafMeshSpec:
    label: str
    mesh: trimesh.Trimesh
    metadata: Dict[str, str]


def _copy_mesh(mesh: trimesh.Trimesh) -> trimesh.Trimesh:
    return trimesh.Trimesh(
        vertices=np.asarray(mesh.vertices, dtype=np.float64),
        faces=np.asarray(mesh.faces, dtype=np.int64),
        process=False,
    )


def _validated_volume_mesh(mesh: trimesh.Trimesh, *, label: str) -> trimesh.Trimesh:
    """
    Make a best effort to coerce a mesh into a clean solid volume and raise if
    it still isn't valid.
    """
    candidate = _copy_mesh(mesh)
    try:
        candidate.remove_infinite_values()
        candidate.remove_unreferenced_vertices()
    except Exception:
        pass

    if candidate.faces.size == 0:
        raise RuntimeError(f"Leaf mesh '{label}' is empty after cleanup.")
    if candidate.is_volume:
        return candidate

    try:
        nondegenerate = getattr(candidate, "nondegenerate_faces", None)
        if callable(nondegenerate):
            candidate.update_faces(nondegenerate())
            candidate.remove_unreferenced_vertices()
    except Exception:
        pass

    if candidate.faces.size == 0:
        raise RuntimeError(f"Leaf mesh '{label}' is empty after cleanup.")
    if candidate.is_volume:
        return candidate

    for repair_fn in (
        lambda m: trimesh.repair.fix_normals(m),
        lambda m: m.process(validate=True),
    ):
        probe = _copy_mesh(candidate)
        try:
            repair_fn(probe)
        except Exception:
            pass
        try:
            probe.remove_unreferenced_vertices()
        except Exception:
            pass
        if probe.is_volume:
            return probe
        if probe.is_watertight:
            flipped = _copy_mesh(probe)
            try:
                flipped.invert()
            except Exception:
                pass
            if flipped.is_volume:
                return flipped

    raise RuntimeError(
        f"Leaf mesh '{label}' is not a valid solid volume "
        f"(watertight={candidate.is_watertight}, is_volume={candidate.is_volume})."
    )


def _add_name_metadata(parent: ET.Element, name: str) -> None:
    # Core 3MF already defines object@name. Direct <metadata> children under
    # <object> are rejected by strict lib3mf readers.
    parent.set("name", name)


def _add_metadatagroup(parent: ET.Element, metadata: Dict[str, str]) -> None:
    if not metadata:
        return
    mg = ET.SubElement(parent, M("metadatagroup"))
    for key, value in metadata.items():
            ET.SubElement(mg, M("metadata"), {"name": str(key)}).text = str(value)


def _xml_bytes(root: ET.Element) -> bytes:
    buf = io.BytesIO()
    ET.ElementTree(root).write(buf, encoding="utf-8", xml_declaration=True)
    return buf.getvalue()


def _append_mesh_object(resources: ET.Element,
                        lists: Dict[ET.Element, Entries],
                        object_id: int,
                        name: str,
                        mesh: trimesh.Trimesh,
                        metadata: Optional[Dict[str, str]] = None) -> ET.Element:
    """Add an object to the tree, and its points and triangles to ``lists`` for ``write_model``."""
    obj_el = ET.SubElement(
        resources,
        M("object"),
        {"id": str(object_id), "type": "model", "name": name},
    )
    _add_name_metadata(obj_el, name)
    if metadata:
        _add_metadatagroup(obj_el, metadata)

    mesh_el = ET.SubElement(obj_el, M("mesh"))
    lists[ET.SubElement(mesh_el, M("vertices"))] = point_entries(mesh.vertices)
    lists[ET.SubElement(mesh_el, M("triangles"))] = triangle_entries(mesh.faces)
    return obj_el


def _content_types_xml() -> bytes:
    return (
        b'<?xml version="1.0" encoding="utf-8"?>'
        b'<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        b'<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        b'<Default Extension="model" ContentType="application/vnd.ms-package.3dmanufacturing-3dmodel+xml"/>'
        b"</Types>"
    )


def _rels_root_xml() -> bytes:
    return (
        b'<?xml version="1.0" encoding="utf-8"?>'
        b'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        b'<Relationship Id="rel0" Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel" '
        b'Target="/3D/3dmodel.model"/>'
        b"</Relationships>"
    )


def write_basic_3mf(
    items: List[Tuple[str, trimesh.Trimesh]],
    out_path: str,
    title: str | None = None,
) -> None:
    """
    Write a minimal 3MF file containing one <object> per mesh.
    """
    if not items:
        raise ValueError("No meshes provided to export.")

    title = title or os.path.splitext(os.path.basename(out_path))[0]
    root = ET.Element(M("model"), {"unit": "millimeter", f"{{{XML_NS}}}lang": "en-US"})
    ET.SubElement(root, M("metadata"), {"name": "Title"}).text = title
    resources = ET.SubElement(root, M("resources"))
    build = ET.SubElement(root, M("build"))

    lists: Dict[ET.Element, Entries] = {}
    obj_id = 1
    for label, mesh in items:
        if not isinstance(mesh, trimesh.Trimesh) or mesh.faces.size == 0:
            continue
        _append_mesh_object(resources, lists, obj_id, label, mesh, metadata={})
        ET.SubElement(
            build,
            M("item"),
            {"objectid": str(obj_id), "partnumber": label},
        )
        obj_id += 1

    with zipfile.ZipFile(out_path, "w", compression=zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", _content_types_xml())
        z.writestr("_rels/.rels", _rels_root_xml())
        write_model(z, "3D/3dmodel.model", root, lists)

    _print_status(f"[export] wrote {obj_id - 1} object(s) → {out_path}")


def _display_hex(value: object) -> Optional[str]:
    """
    Normalize a 3MF base-material display color to ``#RRGGBBFF``.
    """
    raw = str(value or "").strip().lstrip("#")
    if len(raw) == 8:
        raw = raw[:6]
    if len(raw) != 6 or any(ch not in "0123456789abcdefABCDEF" for ch in raw):
        return None
    return f"#{raw.upper()}FF"


def write_metadata_assembly_3mf(
    items: Sequence[LeafMeshSpec | Tuple[str, trimesh.Trimesh, Dict[str, str]]],
    out_path: str,
    *,
    title: Optional[str] = None,
    validate_solids: bool = False,
    include_display_colors: bool = True,
) -> None:
    """
    Write one named, metadata-bearing mesh object per input and expose them
    through a single top-level assembly.

    ``source_hex`` metadata is also emitted as a 3MF base material when
    ``include_display_colors`` is true.  The metadata remains authoritative for
    LayerLoom palette assignment; the base material simply makes source files
    easier to inspect in ordinary 3MF viewers and slicers.
    """
    if not items:
        raise ValueError("No meshes provided to export.")

    specs: List[LeafMeshSpec] = []
    for item in items:
        if isinstance(item, LeafMeshSpec):
            spec = item
        else:
            label, mesh, metadata = item
            spec = LeafMeshSpec(str(label), mesh, dict(metadata))
        if not isinstance(spec.mesh, trimesh.Trimesh) or spec.mesh.faces.size == 0:
            continue
        solid = (
            _validated_volume_mesh(spec.mesh, label=spec.label)
            if validate_solids
            else _copy_mesh(spec.mesh)
        )
        specs.append(LeafMeshSpec(spec.label, solid, dict(spec.metadata)))

    if not specs:
        raise ValueError("No non-empty meshes provided to export.")

    resolved_title = title or os.path.splitext(os.path.basename(out_path))[0]
    root = ET.Element(M("model"), {"unit": "millimeter", f"{{{XML_NS}}}lang": "en-US"})
    ET.SubElement(root, M("metadata"), {"name": "Title"}).text = resolved_title
    resources = ET.SubElement(root, M("resources"))
    build = ET.SubElement(root, M("build"))

    color_to_index: Dict[str, int] = {}
    base_material_id: Optional[int] = None
    if include_display_colors:
        display_colors = []
        for spec in specs:
            display = _display_hex(spec.metadata.get("source_hex"))
            if display and display not in color_to_index:
                color_to_index[display] = len(display_colors)
                display_colors.append(display)
        if display_colors:
            base_material_id = 1
            bases = ET.SubElement(resources, M("basematerials"), {"id": str(base_material_id)})
            for display in display_colors:
                ET.SubElement(
                    bases,
                    M("base"),
                    {
                        "name": display[:7],
                        "displaycolor": display,
                    },
                )

    next_id = 2 if base_material_id is not None else 1
    leaf_ids: List[int] = []
    lists: Dict[ET.Element, Entries] = {}
    for spec in specs:
        object_id = next_id
        next_id += 1
        leaf_ids.append(object_id)
        obj_el = _append_mesh_object(
            resources,
            lists,
            object_id,
            spec.label,
            spec.mesh,
            metadata=spec.metadata,
        )
        if base_material_id is not None:
            display = _display_hex(spec.metadata.get("source_hex"))
            if display in color_to_index:
                obj_el.set("pid", str(base_material_id))
                obj_el.set("pindex", str(color_to_index[display]))

    assembly_id = next_id
    assembly = ET.SubElement(
        resources,
        M("object"),
        {"id": str(assembly_id), "type": "model", "name": resolved_title},
    )
    _add_name_metadata(assembly, resolved_title)
    components = ET.SubElement(assembly, M("components"))
    for object_id in leaf_ids:
        ET.SubElement(components, M("component"), {"objectid": str(object_id)})
    ET.SubElement(
        build,
        M("item"),
        {"objectid": str(assembly_id), "partnumber": resolved_title},
    )

    with zipfile.ZipFile(out_path, "w", compression=zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", _content_types_xml())
        z.writestr("_rels/.rels", _rels_root_xml())
        write_model(z, "3D/3dmodel.model", root, lists)

    _print_status(f"[export] wrote {len(specs)} metadata object(s) → {out_path}")


def _orca_transform_3mf(x: float, y: float, z: float) -> str:
    return f"1 0 0 0 1 0 0 0 1 {x:.9f} {y:.9f} {z:.9f}"


def _orca_transform_4x4(x: float, y: float, z: float) -> str:
    return f"1 0 0 {x:.9f} 0 1 0 {y:.9f} 0 0 1 {z:.9f} 0 0 0 1"


def _stream_multipart_child(stream, centered_specs, checkpoint):
    """Serialize immutable input meshes in bounded chunks, without an XML tree."""
    stream.write((f'<?xml version="1.0" encoding="utf-8"?>\n'
                  f'<model xmlns="{CORE_NS}" xmlns:p="{PROD_NS}" unit="millimeter" '
                  'xml:lang="en-US" requiredextensions="p">'
                  '<metadata name="BambuStudio:3mfVersion">1</metadata><resources>').encode())
    for index, (spec, center) in enumerate(centered_specs, start=1):
        checkpoint()
        stream.write((f'<object id="{index}" type="model" name={quoteattr(spec.label)} '
                      f'p:UUID="000100{index - 1:02x}-81cb-4c03-9d28-80fed5dfa1dc">').encode())
        metadata = ET.Element(M("object"))
        _add_metadatagroup(metadata, spec.metadata)
        for child in metadata:
            stream.write(ET.tostring(child, encoding="utf-8"))
        stream.write(b'<mesh><vertices>')
        for start in range(0, len(spec.mesh.vertices), 4096):
            checkpoint()
            vertices = np.asarray(spec.mesh.vertices[start:start + 4096], dtype=np.float64) - center
            stream.write(''.join(f'<vertex x="{x:.9f}" y="{y:.9f}" z="{z:.9f}"/>'
                                 for x, y, z in vertices).encode())
        stream.write(b'</vertices><triangles>')
        for start in range(0, len(spec.mesh.faces), 4096):
            checkpoint()
            stream.write(''.join(f'<triangle v1="{int(a)}" v2="{int(b)}" v3="{int(c)}"/>'
                                 for a, b, c in spec.mesh.faces[start:start + 4096]).encode())
        stream.write(b'</triangles></mesh></object>')
    stream.write(b'</resources><build/></model>')
    checkpoint()


def write_orca_multipart_3mf(
    items: Sequence[LeafMeshSpec],
    out_path: str,
    *,
    title: Optional[str] = None,
    extruder_by_token: Optional[Dict[str, int]] = None,
    checkpoint: Optional[Callable[[], None]] = None,
) -> None:
    """Write one Orca/Snapmaker object containing material-assigned mesh parts."""
    if not items:
        raise ValueError("No meshes provided to export.")

    token_extruders = {
        "c": 1,
        "m": 2,
        "y": 3,
        "k": 4,
        "w": 5,
        **(extruder_by_token or {}),
    }
    checkpoint = checkpoint or (lambda: None)
    checkpoint()
    # The caller owns these arrays for the duration of this synchronous write.
    # Coordinate centering happens per chunk and never mutates input meshes.
    specs = [spec for spec in items if isinstance(spec.mesh, trimesh.Trimesh) and spec.mesh.faces.size]
    if not specs:
        raise ValueError("No non-empty meshes provided to export.")

    resolved_title = title or os.path.splitext(os.path.basename(out_path))[0]
    package_name = os.path.basename(out_path)
    child_path = "/3D/Objects/object_1.model"
    root_object_id = len(specs) + 1
    namespace_seed = f"layerloom:{package_name}:{resolved_title}"
    plate_x = 128.0
    plate_y = 128.0

    centered_specs: List[Tuple[LeafMeshSpec, np.ndarray]] = []
    for spec in specs:
        center = np.asarray(spec.mesh.bounds, dtype=np.float64).mean(axis=0)
        centered_specs.append((spec, center))

    root_model = ET.Element(
        M("model"),
        {
            "unit": "millimeter",
            f"{{{XML_NS}}}lang": "en-US",
            "requiredextensions": "p",
        },
    )
    ET.SubElement(root_model, M("metadata"), {"name": "Application"}).text = (
        "BambuStudio-01.09.05.51"
    )
    ET.SubElement(root_model, M("metadata"), {"name": "BambuStudio:3mfVersion"}).text = "1"
    ET.SubElement(root_model, M("metadata"), {"name": "Title"}).text = resolved_title
    root_resources = ET.SubElement(root_model, M("resources"))
    root_object = ET.SubElement(
        root_resources,
        M("object"),
        {
            "id": str(root_object_id),
            "type": "model",
            "name": resolved_title,
            P("UUID"): "00000001-61cb-4c03-9d28-80fed5dfa1dc",
        },
    )
    components = ET.SubElement(root_object, M("components"))
    for index, (_spec, center) in enumerate(centered_specs, start=1):
        ET.SubElement(
            components,
            M("component"),
            {
                "objectid": str(index),
                P("path"): child_path,
                P("UUID"): f"000100{index - 1:02x}-b206-40ff-9872-83e8017abed1",
                "transform": _orca_transform_3mf(*center),
            },
        )
    root_build = ET.SubElement(
        root_model,
        M("build"),
        {P("UUID"): str(uuid.uuid5(uuid.NAMESPACE_URL, f"{namespace_seed}:build"))},
    )
    ET.SubElement(
        root_build,
        M("item"),
        {
            "objectid": str(root_object_id),
            P("UUID"): f"{root_object_id:08x}-b1ec-4553-aec9-835e5b724bb4",
            "transform": _orca_transform_3mf(plate_x, plate_y, 0.0),
        },
    )

    model_settings = ET.Element("config")
    object_config = ET.SubElement(model_settings, "object", {"id": str(root_object_id)})
    ET.SubElement(
        object_config,
        "metadata",
        {"key": "name", "value": resolved_title},
    )
    ET.SubElement(object_config, "metadata", {"key": "extruder", "value": "1"})
    ET.SubElement(
        object_config,
        "metadata",
        {"face_count": str(sum(len(spec.mesh.faces) for spec, _center in centered_specs))},
    )
    for index, (spec, center) in enumerate(centered_specs, start=1):
        token = str(spec.metadata.get("stack_token", "")).strip().lower()
        extruder = token_extruders.get(token, 1)
        part = ET.SubElement(
            object_config,
            "part",
            {"id": str(index), "subtype": "normal_part"},
        )
        ET.SubElement(part, "metadata", {"key": "name", "value": spec.label})
        ET.SubElement(
            part,
            "metadata",
            {"key": "matrix", "value": _orca_transform_4x4(*center)},
        )
        ET.SubElement(part, "metadata", {"key": "source_file", "value": package_name})
        ET.SubElement(part, "metadata", {"key": "source_object_id", "value": str(index - 1)})
        ET.SubElement(part, "metadata", {"key": "source_volume_id", "value": "0"})
        ET.SubElement(
            part,
            "metadata",
            {"key": "source_offset_x", "value": f"{center[0] + plate_x:.9f}"},
        )
        ET.SubElement(
            part,
            "metadata",
            {"key": "source_offset_y", "value": f"{center[1] + plate_y:.9f}"},
        )
        ET.SubElement(part, "metadata", {"key": "source_offset_z", "value": f"{center[2]:.9f}"})
        ET.SubElement(part, "metadata", {"key": "extruder", "value": str(extruder)})
        ET.SubElement(
            part,
            "mesh_stat",
            {
                "face_count": str(len(spec.mesh.faces)),
                "edges_fixed": "0",
                "degenerate_facets": "0",
                "facets_removed": "0",
                "facets_reversed": "0",
                "backwards_edges": "0",
            },
        )

    plate = ET.SubElement(model_settings, "plate")
    ET.SubElement(plate, "metadata", {"key": "plater_id", "value": "1"})
    ET.SubElement(plate, "metadata", {"key": "plater_name", "value": ""})
    ET.SubElement(plate, "metadata", {"key": "locked", "value": "false"})
    ET.SubElement(
        plate,
        "metadata",
        {"key": "filament_map_mode", "value": "Auto For Flush"},
    )
    instance = ET.SubElement(plate, "model_instance")
    ET.SubElement(
        instance,
        "metadata",
        {"key": "object_id", "value": str(root_object_id)},
    )
    ET.SubElement(instance, "metadata", {"key": "instance_id", "value": "0"})
    ET.SubElement(instance, "metadata", {"key": "identify_id", "value": "113"})
    assemble = ET.SubElement(model_settings, "assemble")
    ET.SubElement(
        assemble,
        "assemble_item",
        {
            "object_id": str(root_object_id),
            "instance_id": "0",
            "transform": _orca_transform_3mf(0.0, 0.0, 0.0),
            "offset": "0 0 0",
        },
    )

    root_relationships = (
        b'<?xml version="1.0" encoding="UTF-8"?>\n'
        b'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">\n'
        b' <Relationship Target="/3D/Objects/object_1.model" Id="rel-1" '
        b'Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/>\n'
        b"</Relationships>"
    )
    slice_info = ET.Element("config")
    header = ET.SubElement(slice_info, "header")
    ET.SubElement(header, "header_item", {"key": "X-BBL-Client-Type", "value": "slicer"})
    ET.SubElement(
        header,
        "header_item",
        {"key": "X-BBL-Client-Version", "value": "01.09.05.51"},
    )

    with zipfile.ZipFile(out_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", _content_types_xml())
        zf.writestr("_rels/.rels", _rels_root_xml())
        zf.writestr("3D/3dmodel.model", _xml_bytes(root_model))
        zf.writestr("3D/_rels/3dmodel.model.rels", root_relationships)
        with zf.open(child_path.lstrip("/"), "w", force_zip64=True) as child_stream:
            _stream_multipart_child(child_stream, centered_specs, checkpoint)
        zf.writestr("Metadata/model_settings.config", _xml_bytes(model_settings))
        zf.writestr("Metadata/slice_info.config", _xml_bytes(slice_info))
        zf.writestr(
            "Metadata/filament_sequence.json",
            '{"plate_1":{"nozzle_sequence":[],"optimal_assignment":[],"sequence":[]}}',
        )

    # Reporting must not turn a successful archive write into a failure on
    # Windows consoles which cannot encode Unicode filenames or symbols.
    logging.getLogger(__name__).info("Wrote Orca multipart 3MF with %s parts: %s", len(specs), out_path)


if __name__ == "__main__":
    import sys
    from layerloom.ingest import read_parts

    if len(sys.argv) < 3:
        print("Usage: python -m layerloom.export input.3mf output.3mf")
        raise SystemExit(1)

    input_3mf = sys.argv[1]
    output_3mf = sys.argv[2]

    parts = read_parts([input_3mf])
    write_basic_3mf(items=parts, out_path=output_3mf)
    print(f"[done] wrote {output_3mf}")
