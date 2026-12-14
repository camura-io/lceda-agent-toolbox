"""Pure-Python 2D geometry kernel for JLCEDA Pro PCB read-only enhanced DRC.

Zero external C-extension dependencies (standard library only).
All internal geometry calculations operate in lossless ``mil`` (float64) in
JLCEDA Pro's right-handed Y-up coordinate system (CCW positive, CW negative).
"""

from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any

MIL_TO_MM: float = 0.0254
MM_TO_MIL: float = 1.0 / MIL_TO_MM
GEOM_EPS_MIL: float = 1e-4
RULE_EPS_MM: float = 0.002


def mil_to_mm(val_mil: float) -> float:
    return float(val_mil) * MIL_TO_MM


def mm_to_mil(val_mm: float) -> float:
    return float(val_mm) * MM_TO_MIL


def norm_deg(angle: float) -> float:
    """Normalize arbitrary degree angle (including negative like -90) to [0, 360)."""
    v = float(angle) % 360.0
    return 0.0 if abs(v) < 1e-9 or abs(v - 360.0) < 1e-9 else v


# ==============================================================================
# Core Primitives: BBox, OBB, Circle, Capsule, PolyShape, PadGeom
# ==============================================================================


@dataclass(slots=True)
class BBox:
    min_x: float
    min_y: float
    max_x: float
    max_y: float

    @property
    def width(self) -> float:
        return max(0.0, self.max_x - self.min_x)

    @property
    def height(self) -> float:
        return max(0.0, self.max_y - self.min_y)

    @property
    def area(self) -> float:
        return self.width * self.height

    @property
    def center(self) -> tuple[float, float]:
        return ((self.min_x + self.max_x) * 0.5, (self.min_y + self.max_y) * 0.5)

    def expanded(self, margin: float) -> BBox:
        return BBox(self.min_x - margin, self.min_y - margin, self.max_x + margin, self.max_y + margin)

    def intersects(self, other: BBox) -> bool:
        return not (
            self.max_x < other.min_x
            or other.max_x < self.min_x
            or self.max_y < other.min_y
            or other.max_y < self.min_y
        )

    def overlap_area(self, other: BBox) -> float:
        ox = min(self.max_x, other.max_x) - max(self.min_x, other.min_x)
        oy = min(self.max_y, other.max_y) - max(self.min_y, other.min_y)
        return ox * oy if (ox > 0.0 and oy > 0.0) else 0.0

    @classmethod
    def from_points(cls, pts: list[tuple[float, float]]) -> BBox:
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        return cls(min(xs), min(ys), max(xs), max(ys))

    @classmethod
    def from_dict(cls, d: dict[str, Any] | None) -> BBox | None:
        if not isinstance(d, dict):
            return None
        if "min_x_mil" in d:
            return cls(float(d["min_x_mil"]), float(d["min_y_mil"]), float(d["max_x_mil"]), float(d["max_y_mil"]))
        if "minX" in d:
            return cls(float(d["minX"]), float(d["minY"]), float(d["maxX"]), float(d["maxY"]))
        if "min_x" in d:
            return cls(float(d["min_x"]), float(d["min_y"]), float(d["max_x"]), float(d["max_y"]))
        return None


@dataclass(slots=True)
class OBB:
    cx: float
    cy: float
    hx: float
    hy: float
    ux: float
    uy: float
    vx: float
    vy: float
    corner_r: float = 0.0

    @classmethod
    def from_center_size(
        cls, cx: float, cy: float, w: float, h: float, rot_deg: float = 0.0, corner_r: float = 0.0
    ) -> OBB:
        rad = math.radians(norm_deg(rot_deg))
        c, s = math.cos(rad), math.sin(rad)
        hx, hy = max(0.0, w * 0.5), max(0.0, h * 0.5)
        cr = min(max(0.0, corner_r), hx, hy)
        return cls(cx, cy, hx, hy, c, s, -s, c, cr)

    @classmethod
    def from_aabb(cls, box: BBox) -> OBB:
        cx, cy = box.center
        return cls(cx, cy, box.width * 0.5, box.height * 0.5, 1.0, 0.0, 0.0, 1.0, 0.0)

    def aabb(self) -> BBox:
        ex = self.hx * abs(self.ux) + self.hy * abs(self.vx)
        ey = self.hx * abs(self.uy) + self.hy * abs(self.vy)
        return BBox(self.cx - ex, self.cy - ey, self.cx + ex, self.cy + ey)

    def corners(self) -> list[tuple[float, float]]:
        return [
            (self.cx + sx * self.hx * self.ux + sy * self.hy * self.vx,
             self.cy + sx * self.hx * self.uy + sy * self.hy * self.vy)
            for sx, sy in ((-1.0, -1.0), (1.0, -1.0), (1.0, 1.0), (-1.0, 1.0))
        ]


@dataclass(slots=True)
class Circle:
    cx: float
    cy: float
    r: float

    def aabb(self) -> BBox:
        return BBox(self.cx - self.r, self.cy - self.r, self.cx + self.r, self.cy + self.r)


@dataclass(slots=True)
class Capsule:
    ax: float
    ay: float
    bx: float
    by: float
    r: float

    def aabb(self) -> BBox:
        return BBox(
            min(self.ax, self.bx) - self.r,
            min(self.ay, self.by) - self.r,
            max(self.ax, self.bx) + self.r,
            max(self.ay, self.by) + self.r,
        )


@dataclass(slots=True)
class PolyShape:
    ring: list[tuple[float, float]]
    expand_mil: float = 0.0

    def aabb(self) -> BBox:
        if not self.ring:
            return BBox(0.0, 0.0, 0.0, 0.0)
        return BBox.from_points(self.ring).expanded(self.expand_mil)


@dataclass(slots=True)
class PadGeom:
    kind: str  # "OBB" | "CIRCLE" | "CAPSULE" | "POLY"
    shape: OBB | Circle | Capsule | PolyShape
    aabb: BBox
    cx: float
    cy: float
    is_ellipse: bool = False


def build_pad_geom(pad: dict[str, Any], expand_mil: float = 0.0) -> PadGeom:
    """Build exact global-coordinate pad geometry from a pcb_snapshot pad dict.

    Per V4.1.126 B4 empirical facts:
    - ``x_mil`` / ``y_mil`` are already global PCB coordinates.
    - ``local_width_mil`` / ``local_height_mil`` are in unrotated local pad frame.
    - ``rotation_deg`` (or negative ``raw_rotation_deg``) rotates the local frame.
    """
    cx = float(pad.get("x_mil", 0.0))
    cy = float(pad.get("y_mil", 0.0))
    rot = norm_deg(float(pad.get("rotation_deg", pad.get("raw_rotation_deg", 0.0)) or 0.0))
    raw = pad.get("pad_raw")
    shape_type = str(pad.get("shape_type") or (raw[0] if isinstance(raw, list) and raw else "RECT")).upper()

    w = float(pad.get("local_width_mil") or 0.0)
    h = float(pad.get("local_height_mil") or 0.0)
    corner_r = 0.0
    if isinstance(raw, list) and len(raw) >= 3 and shape_type in ("RECT", "ELLIPSE", "OVAL", "ROUND"):
        if w <= 0.0 and isinstance(raw[1], (int, float)):
            w = float(raw[1])
        if h <= 0.0 and isinstance(raw[2], (int, float)):
            h = float(raw[2])
        if shape_type == "RECT" and len(raw) >= 4 and isinstance(raw[3], (int, float)):
            corner_r = max(0.0, float(raw[3]))
    if w <= 0.0 and h > 0.0:
        w = h
    if h <= 0.0 and w > 0.0:
        h = w
    if w <= 0.0 and h <= 0.0:
        w = h = 1.0

    exp = max(0.0, float(expand_mil))
    if shape_type in ("ELLIPSE", "ROUND", "CIRCLE"):
        if abs(w - h) < 1e-3:
            c = Circle(cx, cy, w * 0.5 + exp)
            return PadGeom("CIRCLE", c, c.aabb(), cx, cy)
        obb = OBB.from_center_size(cx, cy, w + 2.0 * exp, h + 2.0 * exp, rot, 0.0)
        return PadGeom("OBB", obb, obb.aabb(), cx, cy, is_ellipse=True)

    if shape_type == "OVAL":
        rad = math.radians(rot)
        ux, uy = math.cos(rad), math.sin(rad)
        vx, vy = -uy, ux
        r = min(w, h) * 0.5 + exp
        half_len = abs(w - h) * 0.5
        dx, dy = (ux * half_len, uy * half_len) if w >= h else (vx * half_len, vy * half_len)
        cap = Capsule(cx - dx, cy - dy, cx + dx, cy + dy, r)
        return PadGeom("CAPSULE", cap, cap.aabb(), cx, cy)

    if shape_type == "POLYGON" and isinstance(raw, list) and len(raw) >= 2:
        src = raw[1] if len(raw) == 2 and isinstance(raw[1], list) else raw[1:]
        chains = discretize_source(src)
        if chains and len(chains[0]) >= 3:
            rad = math.radians(rot)
            ux, uy = math.cos(rad), math.sin(rad)
            vx, vy = -uy, ux
            pts = [(cx + lx * ux + ly * vx, cy + lx * uy + ly * vy) for lx, ly in chains[0]]
            poly = PolyShape(pts, exp)
            return PadGeom("POLY", poly, poly.aabb(), cx, cy)

    # Default: RECT (or rounded RECT)
    obb = OBB.from_center_size(
        cx, cy, w + 2.0 * exp, h + 2.0 * exp, rot, (corner_r + exp) if corner_r > 0.0 else 0.0
    )
    return PadGeom("OBB", obb, obb.aabb(), cx, cy)


# ==============================================================================
# Distances, SAT Overlap, and Liang-Barsky Clipping
# ==============================================================================


def sat_obb_overlap(obb1: OBB, obb2: OBB) -> tuple[bool, float]:
    """4-axis SAT test between two OBBs. Returns (intersects, min_penetration_mil)."""
    tx, ty = obb2.cx - obb1.cx, obb2.cy - obb1.cy
    min_pen = math.inf
    for ax, ay in ((obb1.ux, obb1.uy), (obb1.vx, obb1.vy), (obb2.ux, obb2.uy), (obb2.vx, obb2.vy)):
        dist = abs(tx * ax + ty * ay)
        r1 = obb1.hx * abs(obb1.ux * ax + obb1.uy * ay) + obb1.hy * abs(obb1.vx * ax + obb1.vy * ay)
        r2 = obb2.hx * abs(obb2.ux * ax + obb2.uy * ay) + obb2.hy * abs(obb2.vx * ax + obb2.vy * ay)
        pen = (r1 + r2) - dist
        if pen <= 0.0:
            return (False, 0.0)
        if pen < min_pen:
            min_pen = pen
    return (True, min_pen if math.isfinite(min_pen) else 0.0)


def pt_to_aabb_dist(px: float, py: float, box: BBox) -> float:
    dx = max(box.min_x - px, 0.0, px - box.max_x)
    dy = max(box.min_y - py, 0.0, py - box.max_y)
    return math.hypot(dx, dy)


def pt_to_obb_signed_dist(px: float, py: float, obb: OBB) -> float:
    """Exact signed distance from point to OBB (negative inside, positive outside)."""
    dx, dy = px - obb.cx, py - obb.cy
    lx = dx * obb.ux + dy * obb.uy
    ly = dx * obb.vx + dy * obb.vy
    if obb.corner_r > 0.0:
        hx = max(0.0, obb.hx - obb.corner_r)
        hy = max(0.0, obb.hy - obb.corner_r)
        qx, qy = abs(lx) - hx, abs(ly) - hy
        base = math.hypot(max(qx, 0.0), max(qy, 0.0)) + min(max(qx, qy), 0.0)
        return base - obb.corner_r
    qx, qy = abs(lx) - obb.hx, abs(ly) - obb.hy
    if qx > 0.0 or qy > 0.0:
        return math.hypot(max(qx, 0.0), max(qy, 0.0))
    return max(qx, qy)


def pt_to_seg_dist(px: float, py: float, ax: float, ay: float, bx: float, by: float) -> float:
    vx, vy = bx - ax, by - ay
    l2 = vx * vx + vy * vy
    if l2 <= 1e-12:
        return math.hypot(px - ax, py - ay)
    t = max(0.0, min(1.0, ((px - ax) * vx + (py - ay) * vy) / l2))
    return math.hypot(px - (ax + t * vx), py - (ay + t * vy))


def _orient(ax: float, ay: float, bx: float, by: float, cx: float, cy: float) -> float:
    return (bx - ax) * (cy - ay) - (by - ay) * (cx - ax)


def _on_seg(ax: float, ay: float, bx: float, by: float, px: float, py: float) -> bool:
    return (
        min(ax, bx) - 1e-9 <= px <= max(ax, bx) + 1e-9
        and min(ay, by) - 1e-9 <= py <= max(ay, by) + 1e-9
    )


def seg_to_seg_dist(
    a1x: float, a1y: float, b1x: float, b1y: float, a2x: float, a2y: float, b2x: float, b2y: float
) -> float:
    """Exact minimum Euclidean distance between two 2D line segments."""
    o1 = _orient(a1x, a1y, b1x, b1y, a2x, a2y)
    o2 = _orient(a1x, a1y, b1x, b1y, b2x, b2y)
    o3 = _orient(a2x, a2y, b2x, b2y, a1x, a1y)
    o4 = _orient(a2x, a2y, b2x, b2y, b1x, b1y)
    if (o1 * o2 < 0.0 and o3 * o4 < 0.0):
        return 0.0
    if abs(o1) <= 1e-9 and _on_seg(a1x, a1y, b1x, b1y, a2x, a2y):
        return 0.0
    if abs(o2) <= 1e-9 and _on_seg(a1x, a1y, b1x, b1y, b2x, b2y):
        return 0.0
    if abs(o3) <= 1e-9 and _on_seg(a2x, a2y, b2x, b2y, a1x, a1y):
        return 0.0
    if abs(o4) <= 1e-9 and _on_seg(a2x, a2y, b2x, b2y, b1x, b1y):
        return 0.0
    return min(
        pt_to_seg_dist(a1x, a1y, a2x, a2y, b2x, b2y),
        pt_to_seg_dist(b1x, b1y, a2x, a2y, b2x, b2y),
        pt_to_seg_dist(a2x, a2y, a1x, a1y, b1x, b1y),
        pt_to_seg_dist(b2x, b2y, a1x, a1y, b1x, b1y),
    )


def seg_intersects_aabb(
    ax: float, ay: float, bx: float, by: float, minx: float, miny: float, maxx: float, maxy: float
) -> bool:
    """Exact Liang-Barsky segment vs axis-aligned rectangle intersection test."""
    dx, dy = bx - ax, by - ay
    t0, t1 = 0.0, 1.0
    for p, q in (
        (-dx, ax - minx),
        (dx, maxx - ax),
        (-dy, ay - miny),
        (dy, maxy - ay),
    ):
        if abs(p) < 1e-12:
            if q < 0.0:
                return False
        else:
            r = q / p
            if p < 0.0:
                if r > t1:
                    return False
                if r > t0:
                    t0 = r
            else:
                if r < t0:
                    return False
                if r < t1:
                    t1 = r
    return t0 <= t1


def seg_to_obb_dist(ax: float, ay: float, bx: float, by: float, obb: OBB) -> float:
    """Exact minimum Euclidean distance from segment AB to rotated OBB."""
    dax, day = ax - obb.cx, ay - obb.cy
    dbx, dby = bx - obb.cx, by - obb.cy
    lax, lay = dax * obb.ux + day * obb.uy, dax * obb.vx + day * obb.vy
    lbx, lby = dbx * obb.ux + dby * obb.uy, dbx * obb.vx + dby * obb.vy
    hx = max(0.0, obb.hx - obb.corner_r)
    hy = max(0.0, obb.hy - obb.corner_r)

    if seg_intersects_aabb(lax, lay, lbx, lby, -hx, -hy, hx, hy):
        return 0.0

    local_box = BBox(-hx, -hy, hx, hy)
    d = min(
        pt_to_aabb_dist(lax, lay, local_box),
        pt_to_aabb_dist(lbx, lby, local_box),
        pt_to_seg_dist(-hx, -hy, lax, lay, lbx, lby),
        pt_to_seg_dist(hx, -hy, lax, lay, lbx, lby),
        pt_to_seg_dist(hx, hy, lax, lay, lbx, lby),
        pt_to_seg_dist(-hx, hy, lax, lay, lbx, lby),
    )
    return max(0.0, d - obb.corner_r)


def _ellipse_aabb_overlap(obb: OBB, box: BBox) -> float:
    """Refine elongated ellipse OBB vs AABB overlap to avoid diagonal corner false alarms."""
    hit, pen = sat_obb_overlap(obb, OBB.from_aabb(box))
    if not hit or obb.hx <= 1e-9 or obb.hy <= 1e-9:
        return 0.0
    # Sample 4 AABB corners + AABB center + closest point to center on AABB in ellipse frame
    cx_clamped = max(box.min_x, min(obb.cx, box.max_x))
    cy_clamped = max(box.min_y, min(obb.cy, box.max_y))
    cand_pts = [
        (cx_clamped, cy_clamped),
        box.center,
        (box.min_x, box.min_y),
        (box.max_x, box.min_y),
        (box.max_x, box.max_y),
        (box.min_x, box.max_y),
    ]
    for px, py in cand_pts:
        dx, dy = px - obb.cx, py - obb.cy
        lx = dx * obb.ux + dy * obb.uy
        ly = dx * obb.vx + dy * obb.vy
        if (lx / obb.hx) ** 2 + (ly / obb.hy) ** 2 <= 1.0:
            return pen
    # Check ellipse boundary points (16 samples) against AABB
    for k in range(16):
        ang = 2.0 * math.pi * k / 16.0
        lx, ly = obb.hx * math.cos(ang), obb.hy * math.sin(ang)
        gx = obb.cx + lx * obb.ux + ly * obb.vx
        gy = obb.cy + lx * obb.uy + ly * obb.vy
        if box.min_x <= gx <= box.max_x and box.min_y <= gy <= box.max_y:
            return pen
    return 0.0


def pad_vs_aabb_overlap_mil(pad_geom: PadGeom, box: BBox) -> float:
    """Return exact penetration depth (mil) between PadGeom and AABB (0.0 if separated)."""
    if not pad_geom.aabb.intersects(box):
        return 0.0
    if pad_geom.kind == "CIRCLE":
        c: Circle = pad_geom.shape  # type: ignore[assignment]
        return max(0.0, c.r - pt_to_aabb_dist(c.cx, c.cy, box))
    if pad_geom.kind == "CAPSULE":
        cap: Capsule = pad_geom.shape  # type: ignore[assignment]
        d = seg_to_obb_dist(cap.ax, cap.ay, cap.bx, cap.by, OBB.from_aabb(box))
        return max(0.0, cap.r - d)
    if pad_geom.kind == "OBB":
        obb: OBB = pad_geom.shape  # type: ignore[assignment]
        if pad_geom.is_ellipse:
            return _ellipse_aabb_overlap(obb, box)
        hit, pen = sat_obb_overlap(obb, OBB.from_aabb(box))
        return pen if hit else 0.0
    # POLY fallback
    poly: PolyShape = pad_geom.shape  # type: ignore[assignment]
    exp_box = box.expanded(poly.expand_mil)
    ring = poly.ring
    if not ring:
        return 0.0
    if point_in_polygon(box.center[0], box.center[1], ring):
        return min(box.width, box.height) * 0.5
    for i in range(len(ring)):
        x1, y1 = ring[i]
        x2, y2 = ring[(i + 1) % len(ring)]
        if seg_intersects_aabb(x1, y1, x2, y2, exp_box.min_x, exp_box.min_y, exp_box.max_x, exp_box.max_y):
            ox = min(pad_geom.aabb.max_x, box.max_x) - max(pad_geom.aabb.min_x, box.min_x)
            oy = min(pad_geom.aabb.max_y, box.max_y) - max(pad_geom.aabb.min_y, box.min_y)
            return max(0.0, min(ox, oy))
    return 0.0


def pad_to_seg_dist(pad_geom: PadGeom, ax: float, ay: float, bx: float, by: float) -> float:
    """Exact minimum Euclidean distance (mil) from PadGeom edge to segment AB."""
    if pad_geom.kind == "CIRCLE":
        c: Circle = pad_geom.shape  # type: ignore[assignment]
        return max(0.0, pt_to_seg_dist(c.cx, c.cy, ax, ay, bx, by) - c.r)
    if pad_geom.kind == "CAPSULE":
        cap: Capsule = pad_geom.shape  # type: ignore[assignment]
        return max(0.0, seg_to_seg_dist(cap.ax, cap.ay, cap.bx, cap.by, ax, ay, bx, by) - cap.r)
    if pad_geom.kind == "OBB":
        obb: OBB = pad_geom.shape  # type: ignore[assignment]
        return seg_to_obb_dist(ax, ay, bx, by, obb)
    poly: PolyShape = pad_geom.shape  # type: ignore[assignment]
    if not poly.ring:
        return math.inf
    if point_in_polygon(ax, ay, poly.ring) or point_in_polygon(bx, by, poly.ring):
        return 0.0
    best = math.inf
    n = len(poly.ring)
    for i in range(n):
        x1, y1 = poly.ring[i]
        x2, y2 = poly.ring[(i + 1) % n]
        d = seg_to_seg_dist(x1, y1, x2, y2, ax, ay, bx, by)
        if d < best:
            best = d
    return max(0.0, best - poly.expand_mil)


def pad_to_pad_edge_dist(g1: PadGeom, g2: PadGeom) -> float:
    """Exact minimum copper-edge distance (mil) between two PadGeom instances."""
    if g1.kind == "CIRCLE" and g2.kind == "CIRCLE":
        c1, c2 = g1.shape, g2.shape  # type: ignore[misc]
        return max(0.0, math.hypot(c1.cx - c2.cx, c1.cy - c2.cy) - c1.r - c2.r)  # type: ignore[union-attr]
    if g1.kind == "CIRCLE":
        c1 = g1.shape  # type: ignore[assignment]
        if g2.kind == "OBB":
            return max(0.0, pt_to_obb_signed_dist(c1.cx, c1.cy, g2.shape) - c1.r)  # type: ignore[arg-type]
        if g2.kind == "CAPSULE":
            cap2: Capsule = g2.shape  # type: ignore[assignment]
            return max(0.0, pt_to_seg_dist(c1.cx, c1.cy, cap2.ax, cap2.ay, cap2.bx, cap2.by) - c1.r - cap2.r)
    if g2.kind == "CIRCLE":
        return pad_to_pad_edge_dist(g2, g1)
    if g1.kind == "CAPSULE" and g2.kind == "CAPSULE":
        a, b = g1.shape, g2.shape  # type: ignore[misc]
        return max(0.0, seg_to_seg_dist(a.ax, a.ay, a.bx, a.by, b.ax, b.ay, b.bx, b.by) - a.r - b.r)  # type: ignore[union-attr]
    if g1.kind == "CAPSULE" and g2.kind == "OBB":
        cap1: Capsule = g1.shape  # type: ignore[assignment]
        return max(0.0, seg_to_obb_dist(cap1.ax, cap1.ay, cap1.bx, cap1.by, g2.shape) - cap1.r)  # type: ignore[arg-type]
    if g2.kind == "CAPSULE" and g1.kind == "OBB":
        return pad_to_pad_edge_dist(g2, g1)
    if g1.kind == "OBB" and g2.kind == "OBB":
        o1, o2 = g1.shape, g2.shape  # type: ignore[misc]
        hit, _ = sat_obb_overlap(o1, o2)  # type: ignore[arg-type]
        if hit:
            return 0.0
        c1s, c2s = o1.corners(), o2.corners()  # type: ignore[union-attr]
        best = math.inf
        for i in range(4):
            a1, b1 = c1s[i], c1s[(i + 1) % 4]
            d = seg_to_obb_dist(a1[0], a1[1], b1[0], b1[1], o2)  # type: ignore[arg-type]
            if d < best:
                best = d
            a2, b2 = c2s[i], c2s[(i + 1) % 4]
            d = seg_to_obb_dist(a2[0], a2[1], b2[0], b2[1], o1)  # type: ignore[arg-type]
            if d < best:
                best = d
        return best
    # Fallback using AABB gap
    dx = max(g1.aabb.min_x - g2.aabb.max_x, 0.0, g2.aabb.min_x - g1.aabb.max_x)
    dy = max(g1.aabb.min_y - g2.aabb.max_y, 0.0, g2.aabb.min_y - g1.aabb.max_y)
    return math.hypot(dx, dy)


# ==============================================================================
# Polygon Discretization & Closed Board Outline Reconstruction (Cracks B4 + C1)
# ==============================================================================


def point_in_polygon(px: float, py: float, ring: list[tuple[float, float]]) -> bool:
    """Ray-casting point-in-polygon test (half-open y-interval avoids vertex double-count)."""
    n = len(ring)
    if n < 3:
        return False
    inside = False
    j = n - 1
    for i in range(n):
        xi, yi = ring[i]
        xj, yj = ring[j]
        if (yi > py) != (yj > py):
            x_int = xi + (py - yi) * (xj - xi) / (yj - yi)
            if px < x_int:
                inside = not inside
        j = i
    return inside


def polygon_signed_area(ring: list[tuple[float, float]]) -> float:
    """Shoelace signed area (positive for CCW, negative for CW)."""
    n = len(ring)
    if n < 3:
        return 0.0
    acc = 0.0
    for i in range(n):
        x1, y1 = ring[i]
        x2, y2 = ring[(i + 1) % n]
        acc += x1 * y2 - x2 * y1
    return 0.5 * acc


def _arc_steps(radius: float, abs_theta_rad: float, sagitta_tol_mil: float) -> int:
    if radius <= sagitta_tol_mil or abs_theta_rad <= 1e-6:
        return 4
    cos_arg = max(-1.0, min(1.0, 1.0 - sagitta_tol_mil / radius))
    max_step = min(math.radians(10.0), 2.0 * math.acos(cos_arg))
    if max_step <= 1e-6:
        return 72
    return max(4, min(72, int(math.ceil(abs_theta_rad / max_step))))


def discretize_arc(
    x1: float, y1: float, sweep_deg: float, x2: float, y2: float, sagitta_tol_mil: float = 0.5
) -> list[tuple[float, float]]:
    """Discretize JLCEDA Pro ARC [start -> sweep_deg -> end] in Y-up coordinates.

    Empirically verified on PCB1.epcb2: positive sweep_deg = CCW, negative = CW.
    Returns sampled points after (x1, y1) up to and including (x2, y2).
    """
    dx, dy = x2 - x1, y2 - y1
    chord = math.hypot(dx, dy)
    theta = math.radians(sweep_deg)
    if chord < GEOM_EPS_MIL or abs(theta) < 1e-6:
        return [(x2, y2)]
    half = theta * 0.5
    sin_h = math.sin(half)
    if abs(sin_h) < 1e-7:
        return [(x2, y2)]
    cot_h = math.cos(half) / sin_h
    mx, my = (x1 + x2) * 0.5, (y1 + y2) * 0.5
    nx, ny = -dy / chord, dx / chord
    h = (chord * 0.5) * cot_h
    cx, cy = mx + h * nx, my + h * ny
    r = math.hypot(x1 - cx, y1 - cy)
    a0 = math.atan2(y1 - cy, x1 - cx)
    steps = _arc_steps(r, abs(theta), sagitta_tol_mil)
    pts: list[tuple[float, float]] = []
    for k in range(1, steps):
        ang = a0 + theta * (k / steps)
        pts.append((cx + r * math.cos(ang), cy + r * math.sin(ang)))
    pts.append((x2, y2))
    return pts


def discretize_rect(
    x: float,
    y: float,
    w: float,
    h: float,
    rot_deg: float = 0.0,
    corner_r: float = 0.0,
    sagitta_tol_mil: float = 0.5,
) -> list[tuple[float, float]]:
    """Discretize JLCEDA Pro ['R', x, y, w, h, rot, corner_r] (Y-up top-left (x,y), +w, -h)."""
    r = min(max(0.0, corner_r), abs(w) * 0.5, abs(h) * 0.5)
    local: list[tuple[float, float]] = []
    if r <= GEOM_EPS_MIL:
        local = [(0.0, 0.0), (w, 0.0), (w, -h), (0.0, -h), (0.0, 0.0)]
    else:
        # Clockwise from top-left tangent: 4 straight sides + 4 quarter arcs
        corners = [
            (w - r, -r, math.pi * 0.5, -math.pi * 0.5),   # top-right
            (w - r, -h + r, 0.0, -math.pi * 0.5),         # bottom-right
            (r, -h + r, -math.pi * 0.5, -math.pi * 0.5),  # bottom-left
            (r, -r, math.pi, -math.pi * 0.5),             # top-left
        ]
        n_arc = max(4, min(16, _arc_steps(r, math.pi * 0.5, sagitta_tol_mil)))
        for ccx, ccy, a0, sw in corners:
            for k in range(n_arc + 1):
                ang = a0 + sw * (k / n_arc)
                local.append((ccx + r * math.cos(ang), ccy + r * math.sin(ang)))
        local.append(local[0])

    rad = math.radians(norm_deg(rot_deg))
    c, s = math.cos(rad), math.sin(rad)
    return [(x + lx * c - ly * s, y + lx * s + ly * c) for lx, ly in local]


def discretize_circle(cx: float, cy: float, r: float, sagitta_tol_mil: float = 0.5) -> list[tuple[float, float]]:
    n = max(24, min(96, _arc_steps(abs(r), 2.0 * math.pi, sagitta_tol_mil)))
    pts = [(cx + r * math.cos(2.0 * math.pi * k / n), cy + r * math.sin(2.0 * math.pi * k / n)) for k in range(n)]
    pts.append(pts[0])
    return pts


def _is_num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _discretize_flat(arr: list[Any], sagitta_tol_mil: float) -> list[tuple[float, float]]:
    if not arr:
        return []
    first = arr[0]
    if isinstance(first, str):
        cmd = first.upper()
        if cmd == "R" and len(arr) >= 5 and all(_is_num(v) for v in arr[1:5]):
            rot = float(arr[5]) if len(arr) >= 6 and _is_num(arr[5]) else 0.0
            cr = float(arr[6]) if len(arr) >= 7 and _is_num(arr[6]) else 0.0
            return discretize_rect(float(arr[1]), float(arr[2]), float(arr[3]), float(arr[4]), rot, cr, sagitta_tol_mil)
        if cmd in ("CIRCLE", "CIR") and len(arr) >= 4 and all(_is_num(v) for v in arr[1:4]):
            return discretize_circle(float(arr[1]), float(arr[2]), float(arr[3]), sagitta_tol_mil)
        if cmd == "CARC" and len(arr) >= 6 and all(_is_num(v) for v in arr[1:6]):
            cx, cy, r, a0_deg, sw_deg = (float(v) for v in arr[1:6])
            n = _arc_steps(abs(r), abs(math.radians(sw_deg)), sagitta_tol_mil)
            return [
                (cx + r * math.cos(math.radians(a0_deg + sw_deg * k / n)),
                 cy + r * math.sin(math.radians(a0_deg + sw_deg * k / n)))
                for k in range(n + 1)
            ]

    pts: list[tuple[float, float]] = []
    i = 0
    n = len(arr)
    mode = "L"
    while i < n:
        tok = arr[i]
        if isinstance(tok, str):
            mode = tok.upper()
            i += 1
            if mode == "R" and i + 3 < n and all(_is_num(v) for v in arr[i:i + 4]):
                rot = float(arr[i + 4]) if i + 4 < n and _is_num(arr[i + 4]) else 0.0
                cr = float(arr[i + 5]) if i + 5 < n and _is_num(arr[i + 5]) else 0.0
                pts.extend(discretize_rect(float(arr[i]), float(arr[i + 1]), float(arr[i + 2]), float(arr[i + 3]), rot, cr, sagitta_tol_mil))
                i += 6 if (i + 5 < n and _is_num(arr[i + 5])) else (5 if (i + 4 < n and _is_num(arr[i + 4])) else 4)
                continue
            if mode in ("CIRCLE", "CIR") and i + 2 < n and all(_is_num(v) for v in arr[i:i + 3]):
                pts.extend(discretize_circle(float(arr[i]), float(arr[i + 1]), float(arr[i + 2]), sagitta_tol_mil))
                i += 3
                continue
            continue

        if mode in ("ARC", "CARC"):
            # Count consecutive numeric arguments before next command token
            j = i
            while j < n and _is_num(arr[j]):
                j += 1
            cnt = j - i
            if mode == "CARC" and cnt == 5:
                cx, cy, r, a0_deg, sw_deg = (float(v) for v in arr[i:i + 5])
                steps = _arc_steps(abs(r), abs(math.radians(sw_deg)), sagitta_tol_mil)
                pts.extend(
                    (cx + r * math.cos(math.radians(a0_deg + sw_deg * k / steps)),
                     cy + r * math.sin(math.radians(a0_deg + sw_deg * k / steps)))
                    for k in range(steps + 1)
                )
                i += 5
                continue
            if cnt >= 3 and pts:
                sw_deg, ex, ey = float(arr[i]), float(arr[i + 1]), float(arr[i + 2])
                pts.extend(discretize_arc(pts[-1][0], pts[-1][1], sw_deg, ex, ey, sagitta_tol_mil))
                i += 3
                continue
            i = j
            continue

        # Default "L": consume coordinate pairs
        if i + 1 < n and _is_num(arr[i]) and _is_num(arr[i + 1]):
            pts.append((float(arr[i]), float(arr[i + 1])))
            i += 2
        else:
            i += 1
    return pts


def discretize_source(raw_source: Any, sagitta_tol_mil: float = 0.5) -> list[list[tuple[float, float]]]:
    """Discretize JLCEDA polygon getSource() (1D array or 2D ComplexPolygon) into point chains."""
    if not isinstance(raw_source, list) or not raw_source:
        return []
    if all(isinstance(item, list) for item in raw_source):
        out = []
        for sub in raw_source:
            chain = _discretize_flat(sub, sagitta_tol_mil)
            if len(chain) >= 2:
                out.append(chain)
        return out
    chain = _discretize_flat(raw_source, sagitta_tol_mil)
    return [chain] if len(chain) >= 2 else []


# ==============================================================================
# Spatial Grid Index (UniformGrid) & Board Outline Reconstruction
# ==============================================================================


class UniformGrid:
    """2D uniform grid spatial hash index for O(N + K) proximity queries."""

    def __init__(self, cell_mil: float):
        self.inv: float = 1.0 / max(float(cell_mil), 1.0)
        self.cells: dict[tuple[int, int], list[int]] = defaultdict(list)

    def insert_aabb(self, idx: int, minx: float, miny: float, maxx: float, maxy: float) -> None:
        ix0, ix1 = math.floor(minx * self.inv), math.floor(maxx * self.inv)
        iy0, iy1 = math.floor(miny * self.inv), math.floor(maxy * self.inv)
        for ix in range(ix0, ix1 + 1):
            for iy in range(iy0, iy1 + 1):
                self.cells[(ix, iy)].append(idx)

    def insert_point(self, idx: int, x: float, y: float) -> None:
        self.cells[(math.floor(x * self.inv), math.floor(y * self.inv))].append(idx)

    def query_aabb(self, minx: float, miny: float, maxx: float, maxy: float) -> set[int]:
        ix0, ix1 = math.floor(minx * self.inv), math.floor(maxx * self.inv)
        iy0, iy1 = math.floor(miny * self.inv), math.floor(maxy * self.inv)
        hits: set[int] = set()
        for ix in range(ix0, ix1 + 1):
            for iy in range(iy0, iy1 + 1):
                bucket = self.cells.get((ix, iy))
                if bucket:
                    hits.update(bucket)
        return hits


@dataclass
class OutlineModel:
    outer_ring: list[tuple[float, float]]
    cutout_rings: list[list[tuple[float, float]]] = field(default_factory=list)
    extra_outer_rings: list[list[tuple[float, float]]] = field(default_factory=list)
    outer_bbox: BBox = field(default_factory=lambda: BBox(0.0, 0.0, 0.0, 0.0))
    width_mil: float = 0.0
    height_mil: float = 0.0
    area_cm2: float = 0.0
    source_bbox_mismatches: list[dict[str, Any]] = field(default_factory=list)
    open_gaps: list[tuple[float, float]] = field(default_factory=list)
    is_axis_aligned_rect: bool = False
    edge_segments: list[tuple[float, float, float, float]] = field(default_factory=list)
    edge_grid: UniformGrid = field(default_factory=lambda: UniformGrid(150.0))


def _chain_segments_into_rings(
    segments: list[tuple[tuple[float, float], tuple[float, float]]], snap_tol_mil: float
) -> tuple[list[list[tuple[float, float]]], list[tuple[float, float]]]:
    """Snap endpoints within snap_tol_mil and trace closed rings + open dangling endpoints."""
    if not segments:
        return ([], [])

    nodes: list[tuple[float, float]] = []
    node_grid = UniformGrid(max(snap_tol_mil * 2.0, 1.0))

    def get_node(pt: tuple[float, float]) -> int:
        px, py = pt
        for cand in node_grid.query_aabb(px - snap_tol_mil, py - snap_tol_mil, px + snap_tol_mil, py + snap_tol_mil):
            nx, ny = nodes[cand]
            if math.hypot(px - nx, py - ny) <= snap_tol_mil:
                return cand
        nid = len(nodes)
        nodes.append((px, py))
        node_grid.insert_point(nid, px, py)
        return nid

    adj: dict[int, list[tuple[int, int]]] = defaultdict(list)  # node -> [(edge_id, neighbor)]
    edges: list[tuple[int, int]] = []
    for p1, p2 in segments:
        u, v = get_node(p1), get_node(p2)
        if u == v:
            continue
        eid = len(edges)
        edges.append((u, v))
        adj[u].append((eid, v))
        adj[v].append((eid, u))

    open_gaps = [nodes[nid] for nid, nbrs in adj.items() if len(nbrs) == 1]
    used: set[int] = set()
    rings: list[list[tuple[float, float]]] = []

    for start_eid, (su, sv) in enumerate(edges):
        if start_eid in used or len(adj[su]) < 2 or len(adj[sv]) < 2:
            continue
        # Trace loop greedily
        path_nodes = [su, sv]
        path_edges = [start_eid]
        used.add(start_eid)
        curr, prev = sv, su
        closed = False
        while True:
            if curr == su and len(path_nodes) >= 4:
                closed = True
                break
            cands = [(eid, nxt) for eid, nxt in adj[curr] if eid not in used]
            if not cands:
                break
            if len(cands) == 1:
                next_eid, next_node = cands[0]
            else:
                # Choose smallest left-turn angle for planar face consistency
                in_ang = math.atan2(nodes[curr][1] - nodes[prev][1], nodes[curr][0] - nodes[prev][0])
                best_choice = cands[0]
                best_turn = math.inf
                for eid, nxt in cands:
                    out_ang = math.atan2(nodes[nxt][1] - nodes[curr][1], nodes[nxt][0] - nodes[curr][0])
                    turn = (out_ang - in_ang) % (2.0 * math.pi)
                    if turn < best_turn:
                        best_turn = turn
                        best_choice = (eid, nxt)
                next_eid, next_node = best_choice
            used.add(next_eid)
            path_edges.append(next_eid)
            prev, curr = curr, next_node
            path_nodes.append(curr)
            if len(path_nodes) > len(edges) + 2:
                break
        if closed:
            ring_pts = [nodes[nid] for nid in path_nodes[:-1]]
            if len(ring_pts) >= 3:
                rings.append(ring_pts)
        else:
            # Mark terminal endpoints as open if not already recorded
            if len(adj[curr]) != 2:
                open_gaps.append(nodes[curr])
    return (rings, open_gaps)


def _rect_ring_from_bbox(box: BBox) -> list[tuple[float, float]]:
    return [
        (box.min_x, box.min_y),
        (box.max_x, box.min_y),
        (box.max_x, box.max_y),
        (box.min_x, box.max_y),
    ]


def _is_ring_axis_rect(ring: list[tuple[float, float]], box: BBox) -> bool:
    if len(ring) != 4:
        return False
    corners = {(box.min_x, box.min_y), (box.max_x, box.min_y), (box.max_x, box.max_y), (box.min_x, box.max_y)}
    for rx, ry in ring:
        if not any(math.hypot(rx - cx, ry - cy) <= 0.1 for cx, cy in corners):
            return False
    return True


def reconstruct_board_outline(
    board_outline: dict[str, Any] | None,
    fills: list[dict[str, Any]] | None = None,
    *,
    snap_tol_mil: float = 2.0,
    bbox_mismatch_tol_mil: float = 5.0,
) -> OutlineModel:
    """Reconstruct closed outer board ring + internal cutouts with C1 mismatch self-check."""
    bo = board_outline or {}
    closed_rings: list[list[tuple[float, float]]] = []
    open_segments: list[tuple[tuple[float, float], tuple[float, float]]] = []
    mismatches: list[dict[str, Any]] = []

    # Step 1: Parse Layer 11 Polylines with mandatory BBox sanity check (cracks V4.1.126 C1 bug)
    for poly in bo.get("polylines") or []:
        raw_src = poly.get("raw_source")
        lw = float(poly.get("line_width_mil") or 0.0)
        api_raw_bbox = BBox.from_dict(poly.get("bbox_raw_mil"))
        api_net_bbox = api_raw_bbox.expanded(-lw * 0.5) if api_raw_bbox else None
        verified_flag = poly.get("raw_source_bbox_verified")

        chains = discretize_source(raw_src)
        use_fallback = verified_flag is False
        max_err_mil = 0.0
        if chains and api_net_bbox is not None:
            all_pts = [pt for ch in chains for pt in ch]
            src_box = BBox.from_points(all_pts)
            max_err_mil = max(
                abs(src_box.min_x - api_net_bbox.min_x),
                abs(src_box.min_y - api_net_bbox.min_y),
                abs(src_box.max_x - api_net_bbox.max_x),
                abs(src_box.max_y - api_net_bbox.max_y),
            )
            if max_err_mil > bbox_mismatch_tol_mil:
                use_fallback = True
        elif not chains and api_net_bbox is not None:
            use_fallback = True

        if use_fallback and api_net_bbox is not None:
            mismatches.append(
                {
                    "primitive_id": poly.get("primitive_id"),
                    "max_err_mil": round(max_err_mil, 2),
                    "max_err_mm": round(mil_to_mm(max_err_mil), 4),
                    "fallback_width_mm": round(mil_to_mm(api_net_bbox.width), 3),
                    "fallback_height_mm": round(mil_to_mm(api_net_bbox.height), 3),
                }
            )
            closed_rings.append(_rect_ring_from_bbox(api_net_bbox))
            continue

        for ch in chains:
            if len(ch) >= 4 and math.hypot(ch[0][0] - ch[-1][0], ch[0][1] - ch[-1][1]) <= snap_tol_mil:
                closed_rings.append(ch[:-1])
            else:
                for k in range(len(ch) - 1):
                    open_segments.append((ch[k], ch[k + 1]))

    # Step 2: Collect Layer 11 standalone Lines and Arcs into open_segments
    for ln in bo.get("lines") or []:
        sx, sy = float(ln.get("start_x_mil", 0.0)), float(ln.get("start_y_mil", 0.0))
        ex, ey = float(ln.get("end_x_mil", 0.0)), float(ln.get("end_y_mil", 0.0))
        open_segments.append(((sx, sy), (ex, ey)))

    for arc in bo.get("arcs") or []:
        sx, sy = float(arc.get("start_x_mil", 0.0)), float(arc.get("start_y_mil", 0.0))
        ex, ey = float(arc.get("end_x_mil", 0.0)), float(arc.get("end_y_mil", 0.0))
        ang = float(arc.get("arc_angle_deg", 0.0))
        pts = [(sx, sy)] + discretize_arc(sx, sy, ang, ex, ey)
        for k in range(len(pts) - 1):
            open_segments.append((pts[k], pts[k + 1]))

    chained_rings, open_gaps = _chain_segments_into_rings(open_segments, snap_tol_mil)
    closed_rings.extend(chained_rings)

    # Step 3: Separate outer ring, internal cutouts, and extra outer rings (multi-board panel)
    outer_ring: list[tuple[float, float]] = []
    cutout_rings: list[list[tuple[float, float]]] = []
    extra_outer_rings: list[list[tuple[float, float]]] = []

    if closed_rings:
        closed_rings.sort(key=lambda r: abs(polygon_signed_area(r)), reverse=True)
        outer_ring = closed_rings[0]
        for r in closed_rings[1:]:
            area_mm2 = abs(polygon_signed_area(r)) * (MIL_TO_MM ** 2)
            if area_mm2 < 0.05:
                continue
            rbox = BBox.from_points(r)
            cx, cy = rbox.center
            if point_in_polygon(cx, cy, outer_ring) or point_in_polygon(r[0][0], r[0][1], outer_ring):
                cutout_rings.append(r)
            elif area_mm2 >= 10.0:
                extra_outer_rings.append(r)
    else:
        # Step 4: Fallback to bbox_net_mil if outline is completely open or missing
        net_box = BBox.from_dict(bo.get("bbox_net_mil"))
        if net_box is None and isinstance(bo.get("bbox_net_mm"), dict):
            bm = bo["bbox_net_mm"]
            net_box = BBox(
                mm_to_mil(bm["min_x_mm"]),
                mm_to_mil(bm["min_y_mm"]),
                mm_to_mil(bm["max_x_mm"]),
                mm_to_mil(bm["max_y_mm"]),
            )
        if net_box is not None and net_box.width > 0.0 and net_box.height > 0.0:
            outer_ring = _rect_ring_from_bbox(net_box)
            if not open_gaps:
                open_gaps.append(net_box.center)

    # Merge Layer 12 (MULTI) board cutout Fills
    for fl in fills or []:
        if not (fl.get("is_board_cutout") or fl.get("layer") == 12):
            continue
        chains = discretize_source(fl.get("raw_source"))
        if chains and len(chains[0]) >= 3:
            ch = chains[0]
            ring = ch[:-1] if len(ch) >= 4 and math.hypot(ch[0][0] - ch[-1][0], ch[0][1] - ch[-1][1]) <= snap_tol_mil else ch
            cutout_rings.append(ring)
        else:
            fb = BBox.from_dict(fl.get("bbox_mil"))
            if fb is not None and fb.width > 0.0 and fb.height > 0.0:
                cutout_rings.append(_rect_ring_from_bbox(fb))

    if not outer_ring:
        return OutlineModel(outer_ring=[], source_bbox_mismatches=mismatches, open_gaps=open_gaps)

    outer_bbox = BBox.from_points(outer_ring)
    area_cm2 = abs(polygon_signed_area(outer_ring)) * (MIL_TO_MM ** 2) / 100.0
    for c_ring in cutout_rings:
        area_cm2 = max(0.0, area_cm2 - abs(polygon_signed_area(c_ring)) * (MIL_TO_MM ** 2) / 100.0)

    edge_segments: list[tuple[float, float, float, float]] = []
    edge_grid = UniformGrid(150.0)
    for ring in [outer_ring, *cutout_rings]:
        n = len(ring)
        for i in range(n):
            x1, y1 = ring[i]
            x2, y2 = ring[(i + 1) % n]
            seg_idx = len(edge_segments)
            edge_segments.append((x1, y1, x2, y2))
            edge_grid.insert_aabb(seg_idx, min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2))

    return OutlineModel(
        outer_ring=outer_ring,
        cutout_rings=cutout_rings,
        extra_outer_rings=extra_outer_rings,
        outer_bbox=outer_bbox,
        width_mil=outer_bbox.width,
        height_mil=outer_bbox.height,
        area_cm2=area_cm2,
        source_bbox_mismatches=mismatches,
        open_gaps=open_gaps,
        is_axis_aligned_rect=(not cutout_rings and _is_ring_axis_rect(outer_ring, outer_bbox)),
        edge_segments=edge_segments,
        edge_grid=edge_grid,
    )
