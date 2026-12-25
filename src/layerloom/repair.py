"""Check that a repaired 3MF still holds the model that went in."""

from __future__ import annotations

import os
import zipfile
from dataclasses import dataclass
from typing import Optional

from layerloom.mesh_xml import count_entries, read_outline, root_model_name


@dataclass(frozen=True)
class MeshGeometryCounts:
    objects: int = 0
    vertices: int = 0
    triangles: int = 0


def _strip_ns(tag: str) -> str:
    return tag.split("}", 1)[-1] if "}" in tag else tag


def count_3mf_mesh_geometry(path: str | os.PathLike[str]) -> MeshGeometryCounts:
    with zipfile.ZipFile(path, "r") as zf:
        model_name = root_model_name(zf)
        if not model_name:
            return MeshGeometryCounts()
        with zf.open(model_name) as stream:
            root, lists = read_outline(stream, text=False)
    objects = vertices = triangles = 0
    for obj in root.findall(".//{*}object"):
        mesh = obj.find("{*}mesh")
        if mesh is None or (obj.get("type") or "model").strip().lower() != "model":
            continue
        objects += 1
        vertices += count_entries(mesh.find("{*}vertices"), lists)
        triangles += count_entries(mesh.find("{*}triangles"), lists)
    return MeshGeometryCounts(objects, vertices, triangles)


def repair_rejection_reason(before: MeshGeometryCounts, after: MeshGeometryCounts) -> Optional[str]:
    if before.objects > 0 and after.objects != before.objects:
        return f"Repair discarded because object count changed ({before.objects}->{after.objects})."
    if before.triangles > 0 and after.triangles <= 0:
        return "Repair discarded because repaired output has no triangles."
    if before.vertices > 0 and after.vertices <= 0:
        return "Repair discarded because repaired output has no vertices."
    if before.triangles >= 1000 and after.triangles / float(before.triangles) < 0.25:
        return (
            "Repair discarded because repair removed too much geometry "
            f"(triangles {before.triangles}->{after.triangles})."
        )
    if before.vertices >= 1000 and after.vertices / float(before.vertices) < 0.20:
        return (
            "Repair discarded because repair removed too many vertices "
            f"(vertices {before.vertices}->{after.vertices})."
        )
    return None
