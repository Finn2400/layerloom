"""Keep each source part's paint inside that part.

Touching parts share coincident walls. Searching the whole model for the
nearest paint ties between the two sides of such a wall, so one part's color
used to run deep into its neighbor, and a grid cell that straddled the wall got
a single color. Here every layer is first divided along the real part walls and
each share is then searched only against the surface of the part that owns it.

Where parts overlap, the part listed later owns the shared space. Slicers
resolve overlapping parts of one object in the same order.
"""
from __future__ import annotations

import numpy as np
import shapely
import trimesh

from .surface_field_weave import planar_region


def solid_section(solid, z: float, precision: float):
    """A solid's section at ``z``, without the points that only divide a straight edge.

    Every source triangle leaves a point on the section, even on flat walls.
    Rounded to the grid, those points are no longer in line. They would stay as
    tiny bends that slow down every later step and fill the file. Removing them
    moves the outline by at most a quarter of the declared precision.
    """
    return shapely.simplify(planar_region(solid.slice(z), precision=0), precision / 4)


def divided_faces(outlines, precision: float) -> np.ndarray:
    """All areas bounded by ``outlines``, cut in one operation.

    Cutting regions one after another rounds each new corner on a slanted wall
    for one side only, which leaves gaps or overlaps thinner than the grid.
    Cutting all linework together gives both sides of every wall the same
    corners. Merge the faces with ``coverage_union_all``: rounding a second time
    may move an edge again, and then neighbors no longer match.
    """
    lines = shapely.get_parts(np.asarray(outlines, dtype=object))
    lines = lines[shapely.get_dimensions(lines) == 1]
    noded = shapely.union_all(lines, grid_size=precision)
    return shapely.get_parts(shapely.polygonize(shapely.get_parts(noded)))


def faces_within(faces: np.ndarray, region, precision: float) -> np.ndarray:
    """Which of these faces, cut along ``region``'s edge, belong to it.

    Cutting moves lines by up to a grid step and closes thinner cracks, so a
    single test point close to that edge proves nothing. Compare areas there.
    """
    points = shapely.point_on_surface(faces)
    edge = shapely.boundary(region)
    shapely.prepare(region)
    shapely.prepare(edge)
    inside = shapely.covers(region, points)
    unsure = shapely.dwithin(edge, points, 2 * precision)
    inside[unsure] = shapely.area(shapely.intersection(faces[unsure], region)) > shapely.area(faces[unsure]) / 2
    return inside


class SourceParts:
    """Ownership and nearest paint for the closed solids of one document.

    ``parts`` holds ``(solid, first_face, last_face + 1)`` in document order.
    Face numbers refer to the combined ``surface``.
    """

    def __init__(self, surface: trimesh.Trimesh, parts, *, precision: float, control=None):
        from .paint_nearest import NearestTriangles
        self.precision = precision
        # Cutting a layer moves its lines by less than one grid step. Two walls
        # this close together are one wall, not a real gap or overlap.
        self.margin = 3 * precision
        self.solids = [solid for solid, _, _ in parts]
        self.first_faces = [start for _, start, _ in parts]
        self.boxes = np.asarray([solid.bounding_box() for solid in self.solids])
        self.searches = [
            NearestTriangles(surface if len(parts) == 1 else
                             trimesh.Trimesh(surface.vertices, surface.faces[start:stop], process=False),
                             control=control)
            for _, start, stop in parts]
        self.printed = np.zeros(len(parts), dtype=bool)

    def nearest(self, points: np.ndarray, owners: np.ndarray) -> np.ndarray:
        """Nearest face on each point's own part, as a combined face number."""
        points, owners = np.asarray(points), np.asarray(owners)
        result = np.empty(len(points), dtype=np.int64)
        for owner in np.unique(owners):
            chosen = owners == owner
            result[chosen] = self.searches[owner].query(points[chosen]) + self.first_faces[owner]
        return result

    def shares(self, domain, z: float) -> tuple[list[tuple[int, object]], object]:
        """Divide one layer between its parts.

        Returns ``(part, region)`` pairs that tile the layer without gaps or
        overlaps, and the outline they fill together.
        """
        reached = (self.boxes[:, 2] <= z + self.margin) & (self.boxes[:, 5] >= z - self.margin)
        sections = {int(part): solid_section(self.solids[part], z, self.precision)
                    for part in np.flatnonzero(reached)} if reached.sum() > 1 else {}
        sections = {part: section for part, section in sections.items() if not section.is_empty}
        if len(sections) < 2:
            owner = next(iter(sections), int(np.flatnonzero(reached)[-1]) if reached.any() else 0)
            self.printed[owner] = True
            return [(owner, domain)], domain
        faces = divided_faces(shapely.boundary([domain, *sections.values()]), self.precision)
        faces = faces[faces_within(faces, domain, self.precision)]  # The rest are holes.
        tree, owners = shapely.STRtree(faces), np.full(len(faces), -1)
        for part, section in sections.items():  # In document order: the latest part is written last.
            owners[tree.query(shapely.buffer(section, self.margin, join_style="mitre"), predicate="covers")] = part
        stray = owners < 0
        if np.any(stray):
            closest = shapely.STRtree(list(sections.values())).nearest(faces[stray])
            owners[stray] = np.asarray(list(sections))[closest]
        self.printed[owners] = True
        return ([(part, shapely.coverage_union_all(faces[owners == part])) for part in np.unique(owners).tolist()],
                shapely.coverage_union_all(faces))
