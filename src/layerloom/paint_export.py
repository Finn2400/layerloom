"""Prototype surface-paint to printable, material-assigned 3MF conversion.

Paint is extended through the source volume from its nearest surface triangle.
Each horizontal layer retains the source midpoint cross-section to the declared
coordinate precision; the material boundary is sampled on an XY grid. The
resulting exterior is layer-stepped. Source meshes stay intact.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from functools import cache
import json
import math
from pathlib import Path
import tempfile
from typing import Any, Callable, Mapping
from xml.etree import ElementTree as ET
import zipfile

import manifold3d as mf
import numpy as np
from scipy.sparse import coo_matrix
from scipy.sparse.csgraph import connected_components
import shapely
import trimesh

from layerloom.closed_solids import ROUNDING, closed_solid, distance, facing_outward, separate_bodies, turns_around
from layerloom.export import LeafMeshSpec, write_orca_multipart_3mf
from layerloom.open_parts import plain_name
from layerloom.palette_assignment import load_palette_entries, nearest_palette_entry
from layerloom.paint_export_control import (
    DEFAULT_MEMORY_BUDGET_BYTES, ExportCancelled, ExportControl,
    estimate_export_resources,
)
from layerloom.paint_parts import SourceParts, divided_faces, faces_within
from layerloom.publish import new_name_note, publish_file
from layerloom.surface_field_weave import mesh_defects, planar_region, polygons
from layerloom.tokens import ALL_TOKENS, COLOR_OBJECT_LABELS, TOKEN_HEX, token_is_valid
from layerloom.unique_rows import unique_rows


def _hex(rgb: np.ndarray) -> str:
    return "#" + "".join(f"{int(c):02X}" for c in rgb[:3])


def _material_order(materials) -> list[str]:
    present = set(materials)
    return [token for token in ALL_TOKENS if token in present] + sorted(present.difference(ALL_TOKENS))


def _material_hex(token: str) -> str:
    return token.upper() if token.startswith("#") else TOKEN_HEX[token]


def _material_label(token: str) -> str:
    return f"source_{token[1:].upper()}" if token.startswith("#") else COLOR_OBJECT_LABELS[token]


def _brand_geometry_archive(path: Path, tokens: list[str], *, control: ExportControl | None = None) -> None:
    """Identify this as geometry with part assignments, without printer presets.

    Advertising a Bambu project version without project_settings.config makes
    current slicer CLIs enter project migration with missing settings and crash.
    Generic application metadata retains multipart/extruder metadata while the
    slicer supplies its own explicit printer, process, and filament profiles.
    """
    rewritten = path.with_suffix(".branded.3mf")
    with zipfile.ZipFile(path) as source, zipfile.ZipFile(rewritten, "w") as target:
        for info in source.infolist():
            if control is not None:
                control.checkpoint()
            if info.filename != "3D/3dmodel.model":
                with source.open(info) as incoming, target.open(info, "w") as outgoing:
                    while chunk := incoming.read(1024 * 1024):
                        if control is not None:
                            control.checkpoint()
                        outgoing.write(chunk)
                continue
            else:
                if control is not None:
                    control.check_memory(info.file_size * 8, stage="3MF metadata serialization")
                content = source.read(info.filename)
                root = ET.fromstring(content)
                for child in list(root):
                    if child.tag.rsplit("}", 1)[-1] != "metadata":
                        continue
                    if child.get("name") == "Application":
                        child.text = "LayerLoom Paint Prototype"
                    elif child.get("name") == "BambuStudio:3mfVersion":
                        root.remove(child)
                content = ET.tostring(root, encoding="utf-8", xml_declaration=True)
            target.writestr(info, content)
        # These arrays describe slot colors only. Printer, process and physical
        # material presets remain a separate slicer choice.
        target.writestr("Metadata/project_settings.config", json.dumps({
            "filament_colour": [_material_hex(token) for token in tokens],
            "filament_settings_id": [f"LayerLoom {_material_label(token)}" for token in tokens],
        }, indent=2))
    # A virus scanner may still be reading the file that was just written.
    publish_file(rewritten, path)


def assign_palette(document: Any, palette_name: str = "Normal", *,
                   mode: str = "woven",
                   recipe_overrides: Mapping[str, str] | None = None) -> dict[str, dict[str, Any]]:
    """Map distinct edited RGB colors to palette entries, without editing paint.

    In ``source`` mode every edited RGB is its own physical filament, with no
    palette conversion. In ``direct`` mode only one-filament entries are eligible. Alpha does not
    change printable material; export rejects non-opaque colors explicitly.
    """
    if mode not in {"woven", "direct", "source"}:
        raise ValueError("mode must be 'woven', 'direct', or 'source'")
    entries = [] if mode == "source" else load_palette_entries(palette_name)
    if mode == "direct":
        entries = [entry for entry in entries if len(str(entry["token"])) == 1]
    if not entries and mode != "source":
        raise ValueError("The selected palette has no eligible print recipes")
    arrays = [np.asarray(mesh.face_rgba, dtype=np.uint8)[:, :3]
              for mesh in document.meshes if len(mesh.faces)]
    if not arrays:
        raise ValueError("The paint document contains no triangle meshes")
    if mode == "source":
        if recipe_overrides:
            raise ValueError("Source-color export preserves each RGB and does not accept recipe overrides")
        return {source: {"token": source, "hex": source, "source_hex": source}
                for source in (_hex(rgb) for rgb in unique_rows(np.concatenate(arrays))[0])}
    overrides = {str(key).upper(): str(value).lower()
                 for key, value in (recipe_overrides or {}).items()}
    by_token = {str(entry["token"]): entry for entry in entries}
    result = {}
    for rgb in unique_rows(np.concatenate(arrays))[0]:
        source = _hex(rgb)
        override = overrides.get(source)
        if override is not None:
            if not token_is_valid(override) or (mode == "direct" and len(override) != 1):
                raise ValueError(f"Invalid {mode} recipe override {override!r} for {source}")
            matched = by_token.get(override)
            if matched is None:
                # Arrange may use a different ordering of the same recipe.
                # The palette loader deduplicates by filament counts. Retain
                # the explicit sequence so layer phase is not silently changed.
                matched = next((item for item in entries
                                if Counter(str(item["token"])) == Counter(override)), None)
            if matched is None:
                raise ValueError(f"Recipe {override!r} is not in the selected {mode} palette")
            entry = dict(matched)
            entry["token"] = override
        else:
            entry = nearest_palette_entry(entries, source)
            if entry is None:
                raise ValueError(f"No palette recipe for {source}")
        result[source] = {**entry, "source_hex": source}
    return result


def _as_manifold(mesh: trimesh.Trimesh, label: str) -> mf.Manifold:
    solid = mf.Manifold(mf.Mesh(
        np.ascontiguousarray(mesh.vertices, dtype=np.float32),
        np.ascontiguousarray(mesh.faces, dtype=np.uint32),
    ))
    if solid.status() != mf.Error.NoError or solid.num_tri() == 0:
        raise ValueError(f"{label}: geometry is not a usable closed solid ({solid.status()})")
    return solid


def _local_source_solid(mesh, label, defects, control):
    """Retry a precision-only edge collapse without changing the paint surface. The solid is None if it is not one."""
    if not defects["zero_area_triangles"] or defects["duplicate_faces"]:
        return None, None

    # Keep Z (layer phase) unchanged. Validate exactly the coordinates fed
    # to Manifold, then restore XY before combining or slicing any solids.
    origin = mesh.bounds.mean(axis=0)
    origin[2] = 0
    vertices = np.asarray(mesh.vertices)
    local = trimesh.Trimesh((vertices - origin).astype(np.float32), mesh.faces, process=False)

    # Require an actual edge collision in world float32. Reject any original
    # zero-area face or flipped local face, even if indexed topology is valid.
    collapsed = False
    for start in range(0, len(mesh.faces), 65536):
        if control is not None:
            control.checkpoint()
        faces = mesh.faces[start:start + 65536]
        a, b, c = vertices[faces.T]
        original = np.cross(b - a, c - a)
        if not collapsed:
            x, y, z = (v.astype(np.float32) for v in (a, b, c))
            collapsed = any(np.any(np.all(u == v, axis=1)) for u, v in ((x, y), (y, z), (z, x)))
        a, b, c = np.asarray(local.vertices)[faces.T]
        rounded = np.cross(b - a, c - a)
        if not np.all(np.einsum("ij,ij->i", original, rounded) > 0):
            return None, None
    if not collapsed:
        return None, None

    local_defects = mesh_defects(local)
    if control is not None:
        control.checkpoint()
    if any(local_defects.values()):
        return None, None
    solid = _as_manifold(local, label).translate(origin)
    if solid.status() != mf.Error.NoError or solid.num_tri() != len(mesh.faces):
        return None, None
    return solid, origin


def _face_recipes(rgba: np.ndarray, assignments: Mapping[str, Mapping[str, Any]]) -> np.ndarray:
    """The recipe of every triangle. Many triangles share a color, so each color is looked up once."""
    colors, index = unique_rows(rgba)
    return np.array([str(assignments[_hex(rgb)]["token"]) for rgb in colors], dtype=object)[index]


def _shells(vertices: np.ndarray, faces: np.ndarray) -> list[np.ndarray]:
    """The triangles of every connected piece of a closed mesh, where each edge belongs to two.

    ``Trimesh.face_adjacency`` tells the same, but needs several times the memory.
    """
    following = np.roll(faces, -1, axis=1)
    edges = np.minimum(faces, following) * len(vertices) + np.maximum(faces, following)
    first, second = (np.argsort(edges, axis=None, kind="stable") // 3).reshape(-1, 2).T
    links = coo_matrix((np.ones(len(first), dtype=bool), (first, second)), shape=(len(faces),) * 2)
    piece = connected_components(links, directed=False)[1]
    return np.split(np.argsort(piece, kind="stable"), np.cumsum(np.bincount(piece))[:-1])


def _bounds_and_volume(vertices: np.ndarray, faces: np.ndarray) -> tuple[np.ndarray, float]:
    """Bounds and signed volume of one connected piece, a block at a time to save memory."""
    blocks = [faces[start:start + 65536] for start in range(0, len(faces), 65536)]
    low = np.min([vertices[block].min(axis=(0, 1)) for block in blocks], axis=0)
    high = np.max([vertices[block].max(axis=(0, 1)) for block in blocks], axis=0)
    volume = 0.0
    for block in blocks:
        a, b, c = np.moveaxis(vertices[block] - (low + high) / 2, 1, 0)
        volume += float(np.einsum("ij,ij->i", a, np.cross(b, c)).sum() / 6)
    return np.array([low, high]), volume


def _repaired_source(mesh: trimesh.Trimesh, vertices: np.ndarray, faces: np.ndarray,
                     label: str) -> tuple[trimesh.Trimesh, np.ndarray, mf.Manifold]:
    """Make a solid from a surface without a hole that is no plain solid as it is.

    It may touch itself along edges, be partly turned inside out, or contain
    triangles without an area. ``vertices`` and ``faces`` are the same surface
    before welding. Returns the mesh of its bodies, the original number of every
    triangle, and the solid. Raises an error in plain words if that fails.
    """
    def refused(problem: str, hint: str = "") -> ValueError:
        return ValueError(f"“{plain_name(label)}” {problem}, so no printable file could be made. "
                          f"Repair the model first, for example in a CAD program{hint}, then weave it again.")

    welded = np.asarray(mesh.faces)
    outward = facing_outward(np.asarray(mesh.vertices), welded)
    if outward is not None:
        points, triangles, numbers = separate_bodies(np.asarray(mesh.vertices), outward)
        if not len(numbers):
            raise refused("is completely flat")
        turned = (outward != welded).any(axis=1)[:, None]
        solid, _ = closed_solid(vertices, np.where(turned, faces[:, ::-1], faces))
        if solid is not None and distance(solid, points, triangles) <= ROUNDING:
            return trimesh.Trimesh(points, triangles, process=False), numbers, solid
    rest = trimesh.Trimesh(mesh.vertices, welded[(welded != np.roll(welded, 1, axis=1)).all(axis=1)], process=False)
    if len(trimesh.grouping.group_rows(rest.edges_sorted, require_count=1)):
        raise refused("does not have a closed surface")
    if rest.is_watertight and not rest.is_winding_consistent:
        raise refused("is partly turned inside out")
    raise refused("touches itself along some edges", ", so that these places overlap a little or stay apart")


def _source_geometry(document: Any, assignments: Mapping[str, Mapping[str, Any]], *,
                     component_details: list | None = None, part_solids: list | None = None,
                     control: ExportControl | None = None):
    """Validate the source solids and combine them; parts may touch or overlap.

    ``part_solids`` receives ``(solid, first_face, last_face + 1)`` per part,
    so later stages can tell which part owns a place where several meet.
    """
    surfaces, solids, recipes = [], [], []
    source_rows = []
    face_count = 0
    for part_index, item in enumerate(document.meshes):
        if control is not None:
            control.checkpoint()
        vertices = np.asarray(item.vertices, dtype=np.float64)
        faces = np.asarray(item.faces, dtype=np.int64)
        rgba = np.asarray(item.face_rgba)
        label = str(item.name or item.key)
        if vertices.ndim != 2 or vertices.shape[1] != 3 or not np.isfinite(vertices).all():
            raise ValueError(f"{label}: vertices must be finite XYZ coordinates")
        if faces.ndim != 2 or faces.shape[1] != 3 or not len(faces):
            raise ValueError(f"{label}: a non-empty triangular mesh is required")
        if np.any(faces < 0) or np.any(faces >= len(vertices)):
            raise ValueError(f"{label}: triangle index outside the vertex array")
        if rgba.shape != (len(faces), 4):
            raise ValueError(f"{label}: one RGBA color is required per triangle")
        if np.any(rgba[:, 3] != 255):
            raise ValueError(f"{label}: transparent paint has no defined printable material; make it opaque")
        vertex_count = len(vertices)
        # Importers may duplicate vertices at paint/UV seams. Welding leaves
        # triangle order intact, so face paint keeps its identity. Only exact
        # coordinate matches are merged: decimal rounding can merge distinct
        # vertices that remain separate at a slicer's float32 boundary.
        welded, inverse = np.unique(vertices, axis=0, return_inverse=True)
        if control is not None:
            control.checkpoint()
        mesh = trimesh.Trimesh(vertices=welded, faces=inverse[faces], process=False)
        mesh.remove_unreferenced_vertices()
        welded_vertices = vertex_count - len(mesh.vertices)
        solid, conversion = None, {}
        closed = mesh.is_watertight and mesh.is_winding_consistent
        if closed and mesh.volume < 0:
            mesh.invert()
        closed = closed and mesh.is_volume
        volume = float(mesh.volume)
        mesh._cache.clear()  # These checks leave arrays several times the size of the mesh.
        if control is not None:
            control.checkpoint()
        if closed:
            defects = mesh_defects(mesh)
            if control is not None:
                control.checkpoint()
            if any(defects.values()):
                solid, origin = _local_source_solid(mesh, label, defects, control)
                if solid is not None:
                    conversion = {"local_float32_origin_mm": origin.tolist(),
                                  "world_float32_defects": defects}
            else:
                solid = _as_manifold(mesh, label)
        if solid is None:
            mesh, numbers, solid = _repaired_source(mesh, vertices, faces, label)
            rgba, volume, conversion = rgba[numbers], float(mesh.volume), {"repaired_surface": True}
            mesh._cache.clear()
            if control is not None:
                control.checkpoint()
        surfaces.append(mesh)
        solids.append(solid)
        if part_solids is not None:
            part_solids.append((solid, face_count, face_count + len(mesh.faces)))
        face_count += len(mesh.faces)
        recipes.append(_face_recipes(rgba, assignments))
        # Surface-connected shells include negative cavity walls. They are
        # retained in the source solid, but are not disconnected positive
        # objects that a layer-midpoint preservation check should reject.
        vertices, faces = np.asarray(mesh.vertices), np.asarray(mesh.faces)
        groups = _shells(vertices, faces)
        shell_rows = []
        for component_index, face_ids in enumerate(groups):
            if control is not None:
                control.checkpoint()
            shell_bounds, signed_volume = _bounds_and_volume(vertices, faces[face_ids])
            shell_rows.append({"component": component_index,
                               "signed_volume_mm3": signed_volume,
                               "bounds_mm": shell_bounds.tolist()})
            if component_details is not None and signed_volume > 0:
                component_details.append({"key": str(item.key), "name": label,
                    "part": part_index, "component": component_index,
                    "mesh": mesh.submesh([face_ids], append=True, repair=False),
                    "signed_volume_mm3": signed_volume,
                    "recipes": sorted(set(recipes[-1][face_ids]))})
        source_rows.append({**conversion, "key": str(item.key), "name": label,
                            "triangles": int(len(mesh.faces)),
                            "components": len(groups),
                            "positive_components": sum(row["signed_volume_mm3"] > 0 for row in shell_rows),
                            "negative_cavity_shells": sum(row["signed_volume_mm3"] < 0 for row in shell_rows),
                            "zero_volume_shells": sum(row["signed_volume_mm3"] == 0 for row in shell_rows),
                            "component_z_bounds_mm": [[row["bounds_mm"][0][2], row["bounds_mm"][1][2]]
                                                      for row in shell_rows if row["signed_volume_mm3"] > 0],
                            "surface_shells": shell_rows,
                            "welded_vertices": int(welded_vertices),
                            "volume_mm3": volume})
    if not surfaces:
        raise ValueError("The paint document contains no solid meshes")
    surface = trimesh.util.concatenate(surfaces)
    if control is not None:
        control.checkpoint()
    source = mf.Manifold.batch_boolean(solids, mf.OpType.Add)
    if control is not None:
        control.checkpoint()
    if source.status() != mf.Error.NoError or source.num_tri() == 0:
        raise ValueError("Could not combine source solids")
    return surface, source, np.concatenate(recipes), source_rows


def _region_solid(region: Any, low: float, high: float) -> mf.Manifold:
    contours = []
    for polygon in polygons(region):
        contours.append(np.asarray(polygon.exterior.coords[:-1], dtype=np.float64))
        contours.extend(np.asarray(ring.coords[:-1], dtype=np.float64)
                        for ring in polygon.interiors)
    if not contours:
        return mf.Manifold()
    return mf.CrossSection(contours, mf.FillRule.EvenOdd).extrude(high - low).translate((0, 0, low))


def _nearest_faces(surface: trimesh.Trimesh, points: np.ndarray, *, control: ExportControl | None = None) -> np.ndarray:
    """Nearest triangles with stable lowest-face-ID ties on interior bisectors."""
    candidates = trimesh.proximity.nearby_faces(surface, points)
    sizes = np.asarray([len(group) for group in candidates], dtype=np.int64)
    if control is not None:
        control.check_candidates(sum(int(size) for size in sizes))
    starts = np.r_[0, np.cumsum(sizes)[:-1]]
    indices = np.concatenate(candidates)
    queries = np.repeat(points, sizes, axis=0)
    closest = trimesh.triangles.closest_point(np.asarray(surface.triangles)[indices], queries)
    squared = np.sum((queries - closest) ** 2, axis=1)
    minimum = np.minimum.reduceat(squared, starts)
    tolerance = max(1e-14, float(np.max(surface.extents)) ** 2 * 1e-14)
    tied = squared <= np.repeat(minimum + tolerance, sizes)
    return np.minimum.reduceat(np.where(tied, indices, len(surface.faces)), starts)


def _polygonal(geometry: Any, precision: float):
    """Drop boundary-only intersections before subsequent GEOS booleans."""
    return shapely.union_all(list(polygons(geometry)), grid_size=precision)


def _layer_domain(cross_section: Any, *, precision: float, layer_index: int,
                  shown_elsewhere: Callable[[Any], bool] | None = None):
    """Snap layer coordinates only after checking that no source solid vanishes.

    Coverage checks against an already-snapped domain cannot detect an island
    that disappeared during snapping. Compare each unsnapped island explicitly;
    otherwise a narrow, separate solid could be omitted from a successful export.
    ``shown_elsewhere`` can allow a loss: see ``_printed_in_other_layers``.
    """
    original = planar_region(cross_section, precision=0.0)
    # Points that only divide a straight edge would become tiny bends.
    domain = shapely.set_precision(shapely.simplify(original, precision / 4), precision)
    if original.is_empty:
        return domain
    # Drop the precision model, not coordinates, for the overlap measurement.
    # This prevents the measurement itself from rounding a tiny island away.
    snapped = shapely.set_precision(domain, 0.0)
    for island in polygons(original):
        if shapely.intersection(island, snapped).area <= 0 and not (shown_elsewhere and shown_elsewhere(island)):
            raise ValueError(
                f"Layer {layer_index}: XY precision {precision:g} mm would remove "
                "a disconnected source component. Reduce the export precision "
                "value to retain it; no output was written."
            )
    return domain


def _printed_in_other_layers(island: Any, layer: int, bodies, midpoints: np.ndarray, precision: float) -> bool:
    """Whether the solid that ends in this tiny ``island`` is printed elsewhere.

    A pointed tip can reach a hair above the middle of a layer. Its section
    there is too small to print, and leaving it out loses nothing visible. A
    separate solid that is this thin in every layer must not vanish unnoticed.
    """
    point = shapely.point_on_surface(island)
    place = np.append(shapely.get_coordinates(point), midpoints[layer])
    for body in bodies:
        low, high = np.reshape(body.bounding_box(), (2, 3))
        if (np.any(place < low - precision) or np.any(place > high + precision) or
                not shapely.dwithin(planar_region(body.slice(place[2]), precision=0), point, precision)):
            continue
        heights = midpoints[(midpoints >= low[2]) & (midpoints < high[2])]
        heights = heights[np.argsort(np.abs(heights - (low[2] + high[2]) / 2))]  # Usually widest near its middle.
        return any(not planar_region(body.slice(z), precision=precision).is_empty for z in heights)
    return False


class _PaintGrid:
    """One region divided by the global paint grid, with one sample per connected piece.

    Squares inside the region are not cut at all, which saves most of the work.
    A square on its outline can contain several disconnected islands. Each gets
    its own sample, so a thin component cannot borrow its neighbor's color.
    """

    def __init__(self, region: Any, *, pitch: float, origin: np.ndarray, precision: float,
                 control: ExportControl | None = None):
        self.region = region
        self.precision = precision
        (xmin, ymin, xmax, ymax), (x0, y0) = region.bounds, origin
        self.xs, self.ys = (self._lines(low, high, start, pitch) for low, high, start in
                            ((xmin, xmax, x0), (ymin, ymax, y0)))
        crossed = self._outline_squares(pitch)
        rows, cols = self._inner_squares(crossed)
        cut_rows, cut_cols = np.nonzero(crossed)
        if control is not None:
            control.live_layer_bytes += crossed.size * 8 + len(rows) * 128 + len(cut_rows) * 6144
            control.check_memory(stage="layer grid")
        squares = shapely.box(self.xs[cut_cols], self.ys[cut_rows], self.xs[cut_cols + 1], self.ys[cut_rows + 1])
        self.pieces, cut = shapely.get_parts(shapely.intersection(squares, region, grid_size=precision), return_index=True)
        kept = shapely.area(self.pieces) > 0
        self.pieces, cut = self.pieces[kept], cut[kept]
        self.whole = len(rows)
        self.rows, self.cols = np.concatenate((rows, cut_rows[cut])), np.concatenate((cols, cut_cols[cut]))
        centers = np.column_stack(((self.xs[cols] + self.xs[cols + 1]) / 2, (self.ys[rows] + self.ys[rows + 1]) / 2))
        self.samples = np.concatenate((centers, shapely.get_coordinates(shapely.point_on_surface(self.pieces))))

    def _lines(self, low: float, high: float, start: float, pitch: float) -> np.ndarray:
        """Grid lines that enclose ``low`` to ``high``, rounded like all layer geometry."""
        steps = np.arange(math.floor((low - start) / pitch), math.ceil((high - start) / pitch) + 1)
        return shapely.get_x(shapely.set_precision(shapely.points(start + steps * pitch, 0.0), self.precision))

    def _outline_squares(self, pitch: float) -> np.ndarray:
        """Squares that the outline reaches. A few extra beside it do no harm."""
        marked = np.zeros((len(self.ys) - 1, len(self.xs) - 1), dtype=bool)
        lines = shapely.get_parts(shapely.segmentize(shapely.boundary(self.region), pitch))
        points, line = shapely.get_coordinates(lines, return_index=True)
        joined = line[1:] == line[:-1]
        low = np.minimum(points[:-1], points[1:])[joined] - 2 * self.precision
        high = np.maximum(points[:-1], points[1:])[joined] + 2 * self.precision
        (first_col, last_col), (first_row, last_row) = (
            [np.clip(np.searchsorted(edges, side[:, axis], side="right") - 1, 0, len(edges) - 2) for side in (low, high)]
            for axis, edges in enumerate((self.xs, self.ys)))
        for down in range(int((last_row - first_row).max(initial=0)) + 1):
            for across in range(int((last_col - first_col).max(initial=0)) + 1):
                marked[np.minimum(first_row + down, last_row), np.minimum(first_col + across, last_col)] = True
        return marked

    def _inner_squares(self, crossed: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        """Uncut squares inside the region. One test decides a run without outline."""
        starts = ~crossed
        starts[:, 1:] &= crossed[:, :-1]
        rows, cols = np.nonzero(starts)
        shapely.prepare(self.region)
        inside = shapely.contains_xy(self.region, (self.xs[cols] + self.xs[cols + 1]) / 2,
                                     (self.ys[rows] + self.ys[rows + 1]) / 2)
        run = np.cumsum(starts).reshape(starts.shape) - 1
        return np.nonzero(~crossed & np.append(inside, False)[run])

    def areas(self, colors: np.ndarray, *, clip: bool) -> dict[Any, list]:
        """Polygons that cover each color's share of the region.

        Without ``clip``, squares on the outline stay whole and reach beyond it.
        """
        shape = len(self.ys) - 1, len(self.xs) - 1
        square = self.rows * shape[1] + self.cols
        found, codes = np.unique(colors, return_inverse=True)
        lowest, highest = np.full(shape[0] * shape[1], len(found)), np.full(shape[0] * shape[1], -1)
        np.minimum.at(lowest, square, codes)
        np.maximum.at(highest, square, codes)
        mixed = lowest[square] != highest[square]  # Islands of one square with different colors.
        single = np.where(lowest == highest, lowest, -1).reshape(shape)
        result = {}
        for code, color in enumerate(found):
            squares = self._joined(single == code)
            if clip:
                squares = polygons(shapely.intersection(shapely.multipolygons(squares), self.region))
            result[color] = [*squares, *self.pieces[(mixed & (codes == code))[self.whole:]]]
        return result

    def _joined(self, marked: np.ndarray) -> np.ndarray:
        """Marked squares as polygons. Tracing their border is far faster than merging boxes."""
        borders = [np.empty(0, dtype=object)]
        padded = np.pad(marked, 1)
        for sides, along, across in ((padded, self.xs, self.ys), (padded.T, self.ys, self.xs)):
            line, step = np.nonzero((sides[1:] != sides[:-1])[:, 1:-1])
            if not len(line):
                return borders[0]
            filled = sides[line + 1, step + 1]
            # A straight run ends at every corner, also where two squares touch only there.
            first = np.flatnonzero(np.concatenate(([True], (np.diff(line) != 0) | (np.diff(step) != 1) | (np.diff(filled) != 0))))
            last = np.append(first[1:], len(line)) - 1
            ends = np.stack((along[step[first]], across[line[first]], along[step[last] + 1], across[line[first]]), axis=1)
            borders.append(shapely.linestrings((ends if along is self.xs else ends[:, [1, 0, 3, 2]]).reshape(-1, 2, 2)))
        areas = shapely.get_parts(shapely.polygonize(np.concatenate(borders)))
        x, y = shapely.get_coordinates(shapely.point_on_surface(areas)).T
        return areas[marked[np.searchsorted(self.ys, y, side="right") - 1, np.searchsorted(self.xs, x, side="right") - 1]]


def _assign_interfaces(regions: Mapping[str, Any], outline: Any, offset: float,
                       precision: float) -> dict[str, Any]:
    """Widen earlier materials by ``offset`` and divide the layer without overlap.

    A categorical grid can have diagonal point contacts. A fixed, very small
    interface priority resolves these: earlier materials gain up to ``offset``,
    later materials give up that strip. Applying the same priority to every
    layer also resolves contacts where adjacent slabs would otherwise meet only
    along an edge. The outside silhouette is preserved, and no intentional
    clearance/air gap is added. A speck thinner than the offset cannot be
    printed; it joins its neighbors.
    """
    ordered = _material_order(regions)
    # Widening also joins polygons of one material that touch each other.
    widened = [shapely.buffer(regions[token], offset, join_style="mitre") for token in ordered[:-1]]
    walls = shapely.intersection(shapely.boundary(widened), outline)
    faces = divided_faces([shapely.boundary(outline), *walls], precision)
    faces = faces[faces_within(faces, outline, precision)]  # The rest are holes in the layer.
    owners = np.full(len(faces), len(widened))
    for index in reversed(range(len(widened))):
        owners[faces_within(faces, widened[index], precision)] = index
    result = {}
    for index, token in enumerate(ordered):
        if np.any(owners == index):
            result[token] = shapely.coverage_union_all(faces[owners == index])
    return result


def _partition_layer(surface: trimesh.Trimesh, face_recipes: np.ndarray,
                     domain: Any, *, z: float, layer_index: int, pitch: float,
                     origin: np.ndarray, precision: float, interface_offset: float,
                     source_colors: bool = False, control: ExportControl | None = None,
                     nearest_query: Callable | None = None, source_parts: SourceParts | None = None):
    """Clip a complete grid to the footprint, then color every surviving cell.

    Sampling each clipped cell at an interior point retains narrow/disconnected
    pieces even when no regular grid center lies inside them. ``source_parts``
    splits cells along the walls between parts and keeps each part's own paint.
    """
    shares, outline = ([(None, domain)], domain) if source_parts is None else source_parts.shares(domain, z)
    if control is not None:
        control.live_layer_bytes = 0
    grids = [_PaintGrid(region, pitch=pitch, origin=origin, precision=precision, control=control)
             for _, region in shares]
    counts = [len(grid.samples) for grid in grids]
    if not sum(counts):
        raise ValueError("Non-empty layer lost all cells at the selected precision")
    owners = np.repeat([-1 if owner is None else owner for owner, _ in shares], counts)
    points = np.column_stack((np.concatenate([grid.samples for grid in grids]), np.full(sum(counts), z)))
    face_indices = []
    indexed = source_parts is not None or nearest_query is not None
    batch_size = 4096 if control is None or indexed else control.nearest_batch_size(len(surface.faces))
    for start in range(0, len(points), batch_size):
        if control is not None:
            control.checkpoint()
        batch = points[start:start + batch_size]
        if source_parts is not None:
            face_indices.append(source_parts.nearest(batch, owners[start:start + batch_size]))
        else:
            face_indices.append(nearest_query(batch) if nearest_query is not None else
                                _nearest_faces(surface, batch, control=control))
    selected = face_recipes[np.concatenate(face_indices)]
    materials = (selected if source_colors else
                 np.asarray([recipe[layer_index % len(recipe)] for recipe in selected], dtype=object))
    tokens = sorted(set(materials))
    if len(tokens) == 1:  # A layer of one material is simply the outline.
        regions = {tokens[0]: outline}
    else:
        shapes = defaultdict(list)
        for grid, selection in zip(grids, np.split(materials, np.cumsum(counts)[:-1])):
            # Squares on a wall must not reach into the neighboring part.
            for token, areas in grid.areas(selection, clip=len(grids) > 1).items():
                shapes[token].extend(areas)
        if control is not None:
            control.checkpoint()
        regions = _assign_interfaces({token: shapely.multipolygons(shapes[token]) for token in tokens},
                                     outline, interface_offset, precision)
    # Measure the exact region coordinates that will be extruded. Another
    # grid-snapped union can change their outline and invent (or hide) overlap.
    # Dropping the precision model leaves every coordinate unchanged.
    united = shapely.union_all([shapely.set_precision(region, 0) for region in regions.values()])
    # Grid intersections round the outline by at most the declared precision.
    # Measure that movement without snapping it away, and separately reject any
    # gap away from the outside boundary (including hole boundaries).
    actual = shapely.set_precision(united, 0)
    original = shapely.set_precision(domain, 0)
    delta = shapely.symmetric_difference(actual, original)
    coverage = float(delta.area)
    interior_gap = float(shapely.difference(delta, original.boundary.buffer(precision * 2)).area)
    overlap = max(0.0, sum(float(region.area) for region in regions.values()) - float(united.area))
    tolerance = max(1e-8, float(domain.area) * 1e-8)
    if interior_gap > tolerance or overlap > tolerance:
        raise ValueError(f"Layer {layer_index} has gaps/overlap after paint partitioning")
    return regions, sum(counts), coverage, overlap, interior_gap, float(united.area)


def _solid_component_count(solid: mf.Manifold) -> int:
    """Count indexed connected shells without materializing individual solids."""
    faces = np.asarray(solid.to_mesh().tri_verts, dtype=np.int64)
    if not len(faces):
        return 0
    edges = np.concatenate((faces[:, [0, 1]], faces[:, [1, 2]]))
    labels = trimesh.graph.connected_component_labels(edges)
    return int(labels.max()) + 1


def _interior_sample(mesh: trimesh.Trimesh, *, control: ExportControl | None = None) -> np.ndarray:
    """Find a strictly interior sample without rounding a microscopic shell.

    Work in normalized coordinates and verify the oriented solid angle. This
    avoids a Boolean constructor deleting tiny, nearly coplanar components.
    """
    center = np.asarray(mesh.bounds).mean(axis=0)
    scale = float(np.max(mesh.extents))
    triangles = (np.asarray(mesh.triangles) - center) / scale
    cross = np.cross(triangles[:, 1] - triangles[:, 0], triangles[:, 2] - triangles[:, 0])
    normals = cross / np.maximum(np.linalg.norm(cross, axis=1)[:, None], 1e-300)
    candidates = [triangles.mean(axis=(0, 1))]
    for epsilon in (1e-5, 1e-7, 1e-9, 1e-11, 1e-13):
        candidates.extend(triangles.mean(axis=1) - normals * epsilon)
    for point in candidates:
        if control is not None:
            control.checkpoint()
        if abs(float(turns_around(triangles, point).sum()) - 1) < 1e-5:
            return point * scale + center
    raise ValueError("Could not find a verified interior sample for a sub-layer component")


def _sub_layer_parts(face_recipes, details, midpoints, z0, zmax, layer_height, mode, *,
                     source_parts: SourceParts, control: ExportControl | None = None):
    """Retain missed positive components as physical mesh geometry.

    Each clipped piece is smaller than the declared layer spacing. Its material
    is sampled once, as for a clipped XY paint cell; the exact exterior remains.
    """
    retained = []
    for detail in details:
        if control is not None:
            control.checkpoint()
        mesh = detail["mesh"]
        lower, upper = np.asarray(mesh.bounds)[:, 2]
        # Like the layer sections: the bottom plane counts, the top does not.
        if np.any((midpoints >= lower) & (midpoints < upper)):
            continue
        first = max(0, int(math.floor((lower - z0) / layer_height)))
        last = min(len(midpoints) - 1, int(math.ceil((upper - z0) / layer_height)) - 1)
        for layer in range(first, last + 1):
            if control is not None:
                control.checkpoint()
            low, high = z0 + layer * layer_height, min(zmax, z0 + (layer + 1) * layer_height)
            part = mesh
            # Rounding noise at a layer boundary is not worth a cut: it would
            # leave a sliver without a measurable inside.
            if lower < low - 1e-9 or upper > high + 1e-9:
                # Clipping is only needed if a missed object crosses a layer
                # boundary. Normalize first so the engine's scale tolerance
                # cannot erase an otherwise printable small positive object.
                center = np.asarray(mesh.bounds).mean(axis=0)
                scale = float(np.max(mesh.extents))
                solid = mf.Manifold(mf.Mesh64(np.ascontiguousarray((mesh.vertices-center)/scale),
                                              np.ascontiguousarray(mesh.faces, dtype=np.uint64)))
                solid = solid.trim_by_plane((0, 0, 1), (low-center[2])/scale)
                solid = solid.trim_by_plane((0, 0, -1), -(high-center[2])/scale)
                data = solid.to_mesh64()
                if solid.status() != mf.Error.NoError or solid.num_tri() == 0:
                    raise ValueError("Could not retain a sub-layer component across a layer boundary")
                part = trimesh.Trimesh(np.asarray(data.vert_properties)[:, :3]*scale+center,
                                       np.asarray(data.tri_verts), process=False)
            sample = _interior_sample(part, control=control)
            face = int(source_parts.nearest(sample[None, :], [detail["part"]])[0])
            recipe = str(face_recipes[face])
            token = recipe if mode == "source" else recipe[layer % len(recipe)]
            retained.append({"mesh": part, "part": detail["part"], "token": token, "audit": {
                "source_key": detail["key"], "source_component": detail["component"],
                "source_recipes": detail["recipes"], "sample_xyz_mm": sample.tolist(),
                "sampled_global_source_face": face, "sampled_recipe": recipe,
                "layer_index": layer, "filament": token,
                "original_triangles": len(part.faces), "original_bounds_mm": part.bounds.tolist(),
                "policy": "Exact sub-layer exterior; one verified interior nearest-surface paint sample at global layer phase"}})
    return retained


def _uncovered_pieces(retained, footprints, layer_spans, precision: float, *,
                      control: ExportControl | None = None):
    """Cut sub-layer pieces back to the space that nothing else fills.

    A thin piece can reach into its layer's printed footprint or, where parts
    overlap, into another piece. The footprint or the part later in the list
    keeps the shared space. Returns the pieces and the parts that lost one.
    """
    pieces, by_layer, lost = {}, defaultdict(list), set()
    for index in reversed(range(len(retained))):
        if control is not None:
            control.checkpoint()
        piece = retained[index]
        mesh, layer = piece["mesh"], piece["audit"]["layer_index"]
        low, high = np.asarray(mesh.bounds)
        blockers = [other["mesh"] for other in by_layer[layer] if other["part"] != piece["part"]
                    and np.all(other["mesh"].bounds[0] < high) and np.all(other["mesh"].bounds[1] > low)]
        if layer in footprints:
            window = shapely.box(*(low[:2] - precision), *(high[:2] + precision))
            nearby = shapely.intersection(footprints[layer], window)
            if shapely.area(nearby) > 0:
                blockers.append(_region_solid(nearby, *layer_spans[layer]))
        remains = _remaining_meshes(mesh, blockers, precision) if blockers else [mesh]
        if not remains:
            lost.add(piece["part"])
        pieces[index] = [piece if rest is mesh else {**piece, "mesh": rest, "audit": {
            **piece["audit"], "cut_triangles": len(rest.faces), "cut_bounds_mm": rest.bounds.tolist()}}
            for rest in remains]
        by_layer[layer].extend(pieces[index])
    return [piece for index in sorted(pieces) for piece in pieces[index]], lost


def _remaining_meshes(mesh: trimesh.Trimesh, blockers, precision: float) -> list[trimesh.Trimesh]:
    """``mesh`` minus ``blockers``, one mesh per connected remainder."""
    # A normalized scale keeps the engine's tolerance from erasing tiny pieces.
    center, scale = np.asarray(mesh.bounds).mean(axis=0), float(np.max(mesh.extents))

    def normalized(shape):
        if isinstance(shape, mf.Manifold):
            return shape.translate(tuple(-center)).scale((1 / scale,) * 3)
        return mf.Manifold(mf.Mesh64(np.ascontiguousarray((shape.vertices - center) / scale),
                                     np.ascontiguousarray(shape.faces, dtype=np.uint64)))

    whole = normalized(mesh)
    rest = whole - mf.Manifold.batch_boolean([normalized(shape) for shape in blockers], mf.OpType.Add)
    if rest.volume() > whole.volume() * (1 - 1e-6):
        return [mesh]
    result = []
    for shape in rest.decompose():
        # Rounded outlines leave shavings a few grid steps thick. Skip those.
        if 2 * shape.volume() * scale > 3 * precision * shape.surface_area():
            data = shape.to_mesh64()
            result.append(trimesh.Trimesh(np.asarray(data.vert_properties)[:, :3] * scale + center,
                                          np.asarray(data.tri_verts), process=False))
    return result


def _correct_filament_vertices(mesh: trimesh.Trimesh, maximum: float, *, control: ExportControl | None = None):
    """Correct only measured float32 collisions, preserving indexed topology."""
    from layerloom.paint_repair import _precision_regularize
    from layerloom.paint_sub_layer import _encoded_checks
    baseline = np.asarray(mesh.vertices).copy()
    faces = np.asarray(mesh.faces).copy()
    result = mesh.copy()
    repairs = []
    for attempt in range(6):
        if control is not None:
            control.checkpoint()
        center, encoded, placed, defects, placed_defects, volume, placed_volume = _encoded_checks(result)
        if not any(defects.values()) and not any(placed_defects.values()):
            break
        fixed, detail = _precision_regularize(encoded.vertices, faces,
            [np.zeros(3), center + (128, 128, 0)], maximum)
        result.vertices = fixed + center
        repairs.append(detail)
        if np.linalg.norm(result.vertices-baseline, axis=1).max(initial=0) > maximum:
            raise ValueError("Local filament correction exceeds its displacement limit")
    else:
        raise ValueError("Local filament correction did not survive decimal XML serialization")
    displacement = float(np.linalg.norm(result.vertices-baseline, axis=1).max(initial=0))
    placed_displacement = float(np.linalg.norm(placed-baseline-(128, 128, 0), axis=1).max(initial=0))
    if max(displacement, placed_displacement) > maximum:
        raise ValueError("Encoded filament correction exceeds its displacement limit")
    if not np.array_equal(result.faces, faces):
        raise AssertionError("Local filament correction changed face topology")
    return result, {"policy": "Correct only vertices implicated in float32 collisions or zero-area faces; no global expansion",
        "topology_and_face_count_preserved": True,
        "coordinate_encoding": "Nine-decimal XML vertices and transform, then local and placed float32",
        "maximum_vertex_displacement_mm": displacement,
        "maximum_placed_float32_displacement_mm": placed_displacement,
        "displacement_limit_mm": maximum,
        "source_volume_mm3": float(mesh.volume), "output_volume_mm3": float(result.volume),
        "encoded_defects": defects, "placed_defects": placed_defects, "repairs": repairs}


def _finalize_filament(solid: mf.Manifold, token: str, precision: float, *, control: ExportControl | None = None):
    """Validate one physical filament, retaining every disconnected region.

    Boolean triangulation can leave a nearly collinear triangle that collapses
    in a slicer's float32 coordinates. The mildest remedy that works is used:

    1. Simplify by at most four float32 steps at the slicer's plate position.
    2. Move only the implicated vertices. This also separates point contacts,
       where simplifying further may delete a disconnected region.
    3. Simplify by up to half the declared precision. This can shift a whole
       surface, so it comes last.

    Simplification that removes a positive component is never accepted. All
    geometry and inter-material checks are repeated on the result.
    """
    from layerloom.paint_sub_layer import _encoded_checks
    if solid.status() != mf.Error.NoError or solid.num_tri() == 0:
        raise ValueError(f"Could not union printable {token} regions")
    if control is not None:
        control.check_memory(int(solid.num_tri()) * 2048, stage="material geometry validation")
    components = _solid_component_count(solid)
    placed_extrema = np.asarray(solid.bounding_box(), dtype=float).reshape(2, 3) + (128, 128, 0)
    placed_ulp = float(np.max(np.abs(np.spacing(placed_extrema.astype(np.float32)))))
    cleanup_limit = max(precision / 2, placed_ulp * 4)

    def simplified(tolerance):
        """The solid simplified by ``tolerance``, with its mesh and remaining defects."""
        if control is not None:
            control.checkpoint()
        result = solid.simplify(tolerance) if tolerance else solid
        if tolerance and _solid_component_count(result) != components:
            return None
        data = result.to_mesh()
        mesh = trimesh.Trimesh(np.asarray(data.vert_properties)[:, :3], np.asarray(data.tri_verts), process=False)
        return result, mesh, *_encoded_checks(mesh)[3:5]

    def usable(candidate):
        return candidate is not None and not any(candidate[2].values()) and not any(candidate[3].values())

    def corrected():
        data = solid.to_mesh64()
        original = trimesh.Trimesh(np.asarray(data.vert_properties)[:, :3], np.asarray(data.tri_verts), process=False)
        mesh, detail = _correct_filament_vertices(original, max(cleanup_limit, placed_ulp * 16), control=control)
        if int(mesh.body_count) != components:
            raise ValueError("local correction changed the number of components")
        result = mf.Manifold(mf.Mesh64(np.ascontiguousarray(mesh.vertices),
                                       np.ascontiguousarray(mesh.faces, dtype=np.uint64)))
        return (result, mesh, detail["encoded_defects"], detail["placed_defects"]), detail

    steps = sorted({precision / 10, precision / 2, placed_ulp, placed_ulp * 2, placed_ulp * 4})
    fine = [step for step in steps if step <= placed_ulp * 4]
    tolerance, correction = 0.0, None
    best = simplified(0.0)
    if not usable(best) and (best[2]["zero_area_triangles"] or best[3]["zero_area_triangles"]):
        for step in fine:
            candidate = simplified(step)
            if usable(candidate):
                tolerance, best = step, candidate
                break
    if not usable(best):
        try:
            best, correction = corrected()
        except ValueError as error:
            for step in steps[len(fine):]:
                candidate = simplified(step)
                if usable(candidate):
                    tolerance, best = step, candidate
                    break
            else:
                raise ValueError(f"Filament {token} could not pass bounded float32 correction: {error}") from error
    solid, mesh, defects, placed_defects = best
    audit = {"triangles": int(len(mesh.faces)), "volume_mm3": float(mesh.volume),
             "components": int(mesh.body_count), "defects": defects,
             "numerical_simplification_tolerance_mm": tolerance,
             "numerical_simplification_limit_mm": cleanup_limit,
             "placed_float32_ulp_mm": placed_ulp,
             "components_before_numerical_cleanup": components,
             "components_after_numerical_cleanup": int(mesh.body_count),
             "placed_float32_defects": placed_defects,
             "local_vertex_correction": correction}
    return mesh, solid, audit


def export_painted_3mf(document: Any, path: str | Path, *, layer_height: float = 0.2,
                       pitch: float = 0.5, palette_name: str = "Normal", mode: str = "woven",
                       recipe_overrides: Mapping[str, str] | None = None,
                       progress: Callable[[int, int], None] | None = None,
                       max_cells: int = 2_000_000, precision: float = 0.001,
                       interface_offset: float = 0.001,
                       cancel_requested: Callable[[], bool] | None = None,
                       memory_budget_bytes: int = DEFAULT_MEMORY_BUDGET_BYTES,
                       stage: Callable[[str], None] | None = None,
                       first_layer_color: str = "off") -> dict[str, Any]:
    """Export a painted solid as one aligned multipart 3MF; return its audit.

    ``pitch`` controls XY material detail, ``layer_height`` controls the stepped
    exterior. Surface paint extends through the entire volume by nearest-face
    distance, with stable lowest-face-ID tie breaking at equal distances. Every
    source part is filled from its own surface only, so colors stop at the wall
    between touching parts. Where parts overlap, the later one is kept.
    Parts share one centering/grounding translation. No source mesh is mutated.
    ``progress`` receives completed and total layer counts. A JSON audit is
    written alongside the 3MF. This function does not slice or physically print.
    If another program has the old 3MF locked, the finished export is saved
    beside it; ``report["output_3mf"]`` always names the real file.
    Cancellation is cooperative between native geometry calls and raises
    ``ExportCancelled`` before atomic output publication. The memory budget
    limits estimated additional export working memory, not process RSS.
    """
    if first_layer_color not in {'off', 'auto', *ALL_TOKENS}:
        raise ValueError('Unknown first-layer filament')
    if mode == 'source' and first_layer_color != 'off':
        raise ValueError('First-layer filament overrides require woven or direct mode')
    # Check both ends of the supported range: simplify arrived in 3.2, and 4.0
    # removed the fill rule used to extrude every layer.
    if not callable(getattr(mf.Manifold, "simplify", None)) or not hasattr(mf, "FillRule"):
        raise RuntimeError("Paint export requires manifold3d 3.2 or newer, but older than 4. "
                           "Update LayerLoom's dependencies before exporting.")
    for name, value in (("layer_height", layer_height), ("pitch", pitch), ("precision", precision)):
        if not math.isfinite(value) or value <= 0:
            raise ValueError(f"{name} must be finite and positive")
    if precision >= min(pitch, layer_height) / 10:
        raise ValueError("precision must be smaller than one tenth of pitch and layer height")
    if not math.isfinite(interface_offset) or not 0 <= interface_offset < min(pitch, layer_height) / 10:
        raise ValueError("interface_offset must be nonnegative and below one tenth of pitch and layer height")
    if cancel_requested is not None and cancel_requested():
        raise ExportCancelled("Export cancelled; existing output files are unchanged.")
    estimate = estimate_export_resources(document, layer_height=layer_height,
                                         pitch=pitch, max_cells=max_cells)
    control = ExportControl(estimate, memory_budget_bytes, cancel_requested, stage)
    control.stage("Preparing model")
    output = Path(path).expanduser().resolve()
    assignments = assign_palette(document, palette_name, mode=mode, recipe_overrides=recipe_overrides)
    control.checkpoint()
    component_details, part_solids = [], []
    surface, source, face_recipes, source_rows = _source_geometry(
        document, assignments, component_details=component_details,
        part_solids=part_solids, control=control)
    # A slight overlap is normal in models assembled from several parts.
    source_overlap = sum(row["volume_mm3"] for row in source_rows) - float(source.volume())
    if source_overlap <= max(1e-5, float(source.volume()) * 1e-6):
        source_overlap = 0.0
    control.stage("Building paint search index")
    source_parts = SourceParts(surface, part_solids, precision=precision, control=control)
    part_solids.clear()
    bounds = np.asarray(surface.bounds)
    z0, zmax = bounds[:, 2]
    # Preflight includes unreferenced imported vertices. Source preparation may
    # remove those outliers, so sample only the actual solid's Z range.
    layers = int(math.ceil((zmax - z0) / layer_height))
    control.checkpoint()
    midpoints = (z0 + np.arange(layers) * layer_height +
                 np.minimum(zmax, z0 + (np.arange(layers) + 1) * layer_height)) / 2
    # A part can start exactly at a layer's middle, where the layer is read.
    # Rounding noise must not decide whether that layer shows it.
    for detail in component_details:
        lower = float(detail["mesh"].bounds[0, 2])
        midpoints[(midpoints < lower) & (midpoints > lower - 1e-6)] = lower
    retained = _sub_layer_parts(face_recipes, component_details, midpoints,
                                z0, zmax, layer_height, mode,
                                source_parts=source_parts, control=control)
    component_details.clear()
    control.retained_triangles = sum(len(part["mesh"].faces) for part in retained)
    control.check_memory(stage="sub-layer geometry")
    translation = np.array((-(bounds[0, 0] + bounds[1, 0]) / 2,
                            -(bounds[0, 1] + bounds[1, 1]) / 2, -z0))
    by_filament = defaultdict(list)
    sampled_volume = midpoint_source_volume = 0.0
    max_coverage = max_overlap = 0.0
    max_interior_gap = 0.0
    sampled_cells = nonempty_layers = 0
    bodies = cache(source.decompose)  # Only needed if a section contains a tiny speck.
    omitted_tips = []

    def shown_elsewhere(island) -> bool:
        shown = _printed_in_other_layers(island, layer, bodies(), midpoints, precision)
        omitted_tips.extend([layer] * shown)
        return shown

    control.stage("Sampling layers")
    resolved_first_layer = None
    layer_spans = {part["audit"]["layer_index"]: None for part in retained}
    footprints = {}
    for layer in range(layers):
        control.checkpoint()
        low, high = z0 + layer * layer_height, min(zmax, z0 + (layer + 1) * layer_height)
        z = midpoints[layer]
        domain = _layer_domain(source.slice(z), precision=precision, layer_index=layer,
                               shown_elsewhere=shown_elsewhere)
        if not domain.is_empty:
            nonempty_layers += 1
            regions, cells, coverage, overlap, interior_gap, partition_area = _partition_layer(
                surface, face_recipes, domain, z=z, layer_index=layer, pitch=pitch,
                origin=bounds[0, :2], precision=precision, interface_offset=interface_offset,
                source_colors=mode == "source", control=control, source_parts=source_parts)
            if layer == 0 and first_layer_color != 'off':
                resolved_first_layer = (max(sorted(regions), key=lambda key: regions[key].area)
                                        if first_layer_color == 'auto' else first_layer_color)
                regions = {resolved_first_layer: domain}
                coverage = overlap = interior_gap = 0.0
                partition_area = float(domain.area)
            if layer in layer_spans:
                layer_spans[layer] = (low, high)
                footprints[layer] = shapely.union_all(list(regions.values()))
            sampled_cells += cells
            if sampled_cells > max_cells:
                raise ValueError("Export exceeded max_cells after splitting disconnected grid pieces")
            midpoint_source_volume += float(domain.area) * (high - low)
            sampled_volume += partition_area * (high - low)
            max_coverage, max_overlap = max(max_coverage, coverage), max(max_overlap, overlap)
            max_interior_gap = max(max_interior_gap, interior_gap)
            for token, region in regions.items():
                control.check_memory(int(shapely.get_num_coordinates(region)) * 4096,
                                     stage="layer extrusion")
                part = _region_solid(region, low, high)
                if part.status() != mf.Error.NoError or part.num_tri() == 0:
                    raise ValueError(f"Layer {layer}: could not extrude filament {token}")
                by_filament[token].append(part)
                control.retained_triangles += int(part.num_tri())
                control.check_memory(stage="retained layer geometry")
        control.live_layer_bytes = 0
        if progress is not None:
            progress(layer + 1, layers)
        control.checkpoint()
    before = sum(len(part["mesh"].faces) for part in retained)
    retained, lost = _uncovered_pieces(retained, footprints, layer_spans, precision, control=control)
    control.retained_triangles += sum(len(part["mesh"].faces) for part in retained) - before
    if first_layer_color != 'off':
        first_parts = [part for part in retained if part['audit']['layer_index'] == 0]
        if resolved_first_layer is None and first_parts:
            if first_layer_color == 'auto':
                volumes = defaultdict(float)
                for part in first_parts:
                    volumes[part['token']] += abs(float(part['mesh'].volume))
                resolved_first_layer = max(sorted(volumes), key=volumes.get)
            else:
                resolved_first_layer = first_layer_color
        for part in first_parts:
            part['token'] = resolved_first_layer
            part['audit']['filament'] = resolved_first_layer
    if not by_filament and not retained:
        raise ValueError("No printable layers were generated")
    kept = {part["part"] for part in retained} | set(np.flatnonzero(source_parts.printed))
    too_thin = [source_rows[index]["name"] for index in sorted(lost - kept)]
    hidden = [row["name"] for index, row in enumerate(source_rows) if index not in kept | lost]
    if hidden:
        raise ValueError(f"{', '.join(hidden)}: this would disappear, because parts later in the list cover it "
                         "completely. Separate the parts, or put the one you want to see last in the source "
                         "file. No output was written.")

    source_volume = float(source.volume())
    # Source topology and the search index are no longer needed. Releasing
    # them before the largest final unions keeps these phases from overlapping.
    del surface, source, face_recipes, source_parts
    bodies = None  # It keeps the source alive, and shown_elsewhere keeps it.
    control.release_source_working_memory()

    items, material_rows, final_solids = [], [], []
    used_tokens = _material_order(set(by_filament) | {part["token"] for part in retained})
    extruders = {token: i + 1 for i, token in enumerate(used_tokens)}
    control.stage("Finalizing material geometry")
    for token in used_tokens:
        control.checkpoint()
        if not by_filament[token]:
            material_rows.append({"token": token, "extruder": extruders[token], "hex": _material_hex(token),
                "triangles": 0, "volume_mm3": 0.0, "components": 0, "defects": {},
                "numerical_simplification_tolerance_mm": 0.0, "placed_float32_defects": {}})
            continue
        layer_triangles = sum(int(part.num_tri()) for part in by_filament[token])
        control.check_memory(layer_triangles * 2048, stage="material union")
        solid = mf.Manifold.batch_boolean(by_filament[token], mf.OpType.Add).translate(translation)
        # Drop each material's slab objects as soon as its union is available.
        # Keeping all slabs through XML publication unnecessarily multiplies
        # the retained native geometry without contributing to validation.
        by_filament[token].clear()
        control.retained_triangles -= layer_triangles
        control.retained_triangles += int(solid.num_tri())
        mesh, solid, material_audit = _finalize_filament(solid, token, precision, control=control)
        mesh._cache.clear()
        control.retained_triangles += len(mesh.faces)
        control.check_memory(stage="final material geometry")
        metadata = {"source_hex": _material_hex(token), "stack_token": token,
                    "filament": token, "paint_policy": "nearest_surface_full_depth"}
        items.append(LeafMeshSpec(_material_label(token), mesh, metadata))
        final_solids.append(solid)
        material_rows.append({"token": token, "extruder": extruders[token],
                              "hex": _material_hex(token), **material_audit})
    layer_sampled_volume = sampled_volume
    retained_volume = 0.0
    retained_rows = []
    if retained:
        from layerloom.paint_sub_layer import prepare_sub_layer_mesh
        rows_by_token = {row["token"]: row for row in material_rows}
        for index, extra in enumerate(retained):
            control.check_memory(len(extra["mesh"].faces) * 2048, stage="sub-layer validation")
            mesh, audit = prepare_sub_layer_mesh(extra["mesh"], translation)
            control.retained_triangles += len(mesh.faces) * 2
            token = extra["token"]
            # Separate parts preserve microscopic positive shells which a
            # Boolean union at the whole-model scale can silently remove.
            items.append(LeafMeshSpec(f"{_material_label(token)}_sub_layer_{index + 1}", mesh,
                {"source_hex": _material_hex(token), "stack_token": token,
                 "filament": token, "paint_policy": "sub_layer_interior_sample"}))
            row = rows_by_token[token]
            volume = float(audit["encoded_centered_signed_volume_mm3"])
            row["triangles"] += len(mesh.faces)
            row["volume_mm3"] += volume
            row["components"] += 1
            row["retained_sub_layer_parts"] = row.get("retained_sub_layer_parts", 0) + 1
            retained_volume += volume
            retained_rows.append({**extra["audit"], **audit, "extruder": extruders[token]})
            # This is only the overlap calculation; emitted geometry above is
            # never taken back from a Boolean that might erase a tiny shell.
            final_solids.append(mf.Manifold(mf.Mesh64(np.ascontiguousarray(mesh.vertices),
                                    np.ascontiguousarray(mesh.faces, dtype=np.uint64))))
    sampled_volume += retained_volume
    control.check_memory(sum(int(solid.num_tri()) for solid in final_solids) * 1024,
                         stage="final overlap validation")
    final_union = mf.Manifold.batch_boolean(final_solids, mf.OpType.Add)
    control.checkpoint()
    output_volume = sum(row["volume_mm3"] for row in material_rows)
    union_volume = float(final_union.volume())
    tolerance = max(1e-5, sampled_volume * 1e-5)
    if abs(output_volume - sampled_volume) > tolerance or abs(output_volume - union_volume) > tolerance:
        raise ValueError("Final printable solids changed layer coverage or overlap; export was cancelled "
                         f"(sampled={sampled_volume:.9g}, parts={output_volume:.9g}, "
                         f"union={union_volume:.9g} mm³, tolerance={tolerance:.9g})")
    output_bounds = np.stack([item.mesh.bounds for item in items])
    output_bounds = np.stack((output_bounds[:, 0].min(axis=0), output_bounds[:, 1].max(axis=0)))
    report = {
        "format": "layerloom-paint-export-v1", "output_3mf": str(output),
        "mode": mode, "palette_name": palette_name, "paint_policy": "nearest_surface_full_depth",
        "layer_height_mm": float(layer_height), "paint_pitch_mm": float(pitch),
        "geometry_precision_mm": float(precision), "layers": layers,
        "first_layer_color": first_layer_color, "resolved_first_layer_color": resolved_first_layer,
        "material_interface_offset_mm": float(interface_offset),
        "material_interface_priority": _material_order(str(entry["token"]) for entry in assignments.values()) if mode == "source" else list(ALL_TOKENS),
        "nonempty_layers": nonempty_layers, "sampled_cells": sampled_cells,
        "source_meshes": source_rows, "source_bounds_mm": bounds.tolist(),
        "output_bounds_mm": output_bounds.tolist(),
        "shared_translation_mm": translation.tolist(), "slicer_plate_translation_mm": [128, 128, 0],
        "source_volume_mm3": source_volume, "sampled_volume_mm3": sampled_volume,
        "source_overlap_mm3": source_overlap, "source_overlap_policy": "the part later in the list wins",
        "midpoint_source_volume_mm3": midpoint_source_volume,
        "layer_sampled_volume_mm3": layer_sampled_volume,
        "retained_sub_layer_volume_mm3": retained_volume,
        "retained_sub_layer_parts": retained_rows,
        "parts_too_thin_to_print": too_thin, "omitted_tips": len(omitted_tips),
        "boundary_snap_volume_change_mm3": layer_sampled_volume - midpoint_source_volume,
        "output_volume_mm3": output_volume,
        "relative_volume_change": (output_volume - source_volume) / source_volume,
        "maximum_layer_coverage_error_mm2": max_coverage, "maximum_layer_overlap_mm2": max_overlap,
        "maximum_internal_layer_gap_mm2": max_interior_gap,
        "output_overlap_mm3": max(0.0, output_volume - union_volume),
        "nearest_surface_search": "exact triangle BVH; minimum-distance pass followed by lowest-face-ID tie pass",
        "resources": {**estimate.to_dict(), "memory_budget_bytes": control.budget,
                      "budget_policy": "Estimated additional export working memory; not a process RSS cap"},
        "assignments": assignments, "filaments": material_rows,
        "validation": "closed solids, float32 triangles, per-layer coverage, final material overlap",
        "limitations": [
            "Exterior sampled at layer midpoints; this is layer-stepped geometry.",
            "Full-depth nearest-surface paint; no shell/core thickness control.",
            "Paint boundaries are limited by source triangles and XY pitch.",
            "Material interfaces use the reported tiny priority offset to avoid point/edge contacts; "
            "color specks thinner than that offset join their neighbors.",
            "Positive objects missed by midpoint sampling are retained separately, with one interior paint sample per layer piece.",
            "Thin features within a larger connected object still follow midpoint sampling; "
            "the end of a pointed tip is left out where it is narrower than the geometry precision.",
            "Use this layer height for first and subsequent slicer layers; disable adaptive layers.",
            "Geometry validation only; slicer preview and physical color proof remain necessary.",
        ],
    }
    report_path = output.with_suffix(".paint-report.json")
    report["report_path"] = str(report_path)
    report["report_written"] = True
    warnings = []
    if source_overlap:
        warnings.append(f"Some parts overlap ({source_overlap:.2g} mm³ in total). Where they do, the part "
                        "later in the list was kept, as slicers do.")
    if too_thin:
        warnings.append(f"Left out: {', '.join(too_thin)}. Too thin for {layer_height:g} mm layers and inside "
                        "other parts. A smaller layer height would show it.")
    if warnings:
        report["warnings"] = warnings
    # The streaming writer only needs plain arrays. Release validation-only
    # solids and cached mesh properties before serializing millions of faces.
    final_solids.clear()
    del final_union
    solid = None
    for item in items:
        item.mesh._cache.clear()
    control.retained_triangles = sum(len(item.mesh.faces) for item in items)
    control.stage("Writing 3MF")
    control.check_memory(8 * 1024**2,
                         stage="3MF geometry serialization")
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="layerloom_paint_", dir=output.parent,
                                     ignore_cleanup_errors=True) as temporary:
        staged = Path(temporary) / output.name
        staged_report = Path(temporary) / report_path.name
        write_orca_multipart_3mf(items, str(staged), title=output.stem,
                                 extruder_by_token={token.lower(): slot for token, slot in extruders.items()},
                                 checkpoint=control.checkpoint)
        control.checkpoint()
        _brand_geometry_archive(staged, used_tokens, control=control)
        # Serialize both files before publishing either. The report is optional
        # after geometry publication: a Windows file lock or permissions race
        # must not make a completed printable export look like a failed export.
        report["resources"]["peak_estimated_bytes"] = control.peak_estimated_bytes
        staged_report.write_text(json.dumps(report, indent=2, allow_nan=False), encoding="utf-8")
        # Publication is the commit point. A cancellation delivered during or
        # after this atomic replacement is a completed export, not a failure.
        control.checkpoint()
        published = publish_file(staged, output, allow_new_name=True)
        note = new_name_note(output, published)
        if note:
            warnings.insert(0, note)
        try:
            if note:
                report_path = published.with_suffix(".paint-report.json")
                report.update(output_3mf=str(published), report_path=str(report_path),
                              requested_output_3mf=str(output), warnings=warnings)
                staged_report.write_text(json.dumps(report, indent=2, allow_nan=False), encoding="utf-8")
            publish_file(staged_report, report_path)
        except OSError as exc:
            report["report_written"] = False
            warnings.append(f"The 3MF was exported, but its audit report could not be saved: {exc}. "
                            "Any existing report is unchanged.")
        if warnings:
            report["warnings"] = warnings
    return report
