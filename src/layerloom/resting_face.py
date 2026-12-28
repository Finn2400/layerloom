"""The flat faces a model can rest on, found on its convex hull."""
from __future__ import annotations

import numpy as np
from scipy.spatial import ConvexHull

CONTACT_MM = 0.01  # Points this close to the plate touch it.
SAME_FACE = np.cos(np.deg2rad(2.5))
SIMILAR = np.cos(np.deg2rad(28.0))


class RestingFaces:
    """A model lies still only on a face of its whole hull, however many parts it has."""

    def __init__(self, points):
        points = np.asarray(points, dtype=np.float64)
        hull = ConvexHull(points)
        self.triangles = points[hull.simplices]
        self.normals, self.offsets = hull.equations[:, :3], -hull.equations[:, 3]
        sides = self.triangles[:, 1:] - self.triangles[:, :1]
        self.areas = 0.5 * np.linalg.norm(np.cross(sides[:, 0], sides[:, 1]), axis=1)
        self.enough_mm2 = min(5.0, 0.02 * float(self.areas.sum()))

    def _touching(self, face):
        """The triangles that lie on the plate when the model rests on this one."""
        near = np.flatnonzero(self.normals @ self.normals[face] >= SAME_FACE)
        gaps = self.offsets[face] - self.triangles[near] @ self.normals[face]
        return near[(gaps <= CONTACT_MM).all(axis=1)]

    def under_ray(self, start, direction):
        """Outward normal and triangles of the flat face this ray meets first, or None.

        Pointing at a tiny facet of a rounded edge finds the largest flat face beside it.
        """
        approach = self.normals @ np.asarray(direction, dtype=np.float64)
        gaps = self.offsets - self.normals @ np.asarray(start, dtype=np.float64)
        ahead, behind = approach < 0, approach > 0
        enter = np.full(len(gaps), -np.inf)
        enter[ahead] = gaps[ahead] / approach[ahead]
        leave = (gaps[behind] / approach[behind]).min(initial=np.inf)
        face = int(enter.argmax())
        if not 0 <= enter[face] <= leave or (gaps[~ahead & ~behind] < 0).any():
            return None
        touching = self._touching(face)
        if self.areas[touching].sum() < self.enough_mm2:
            similar = np.flatnonzero(self.normals @ self.normals[face] >= SIMILAR)
            largest = similar[np.argsort(-self.areas[similar])[:32]]
            touching = max(map(self._touching, largest), key=lambda found: self.areas[found].sum())
        normal = self.areas[touching] @ self.normals[touching]
        return normal / np.linalg.norm(normal), self.triangles[touching]
