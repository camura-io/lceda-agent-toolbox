"""100% read-only PCB enhanced DRC engine (PCB-01..PCB-08 + Native Fusion + Honest Boundaries).

Zero external dependencies (Python 3.10+ standard library + local ``geom2d``).
Strictly read-only: never invokes EDA CLI or mutates any PCB data; every finding
emits ``autofix_eligible = False`` and dual ``mm`` / ``mil`` coordinates.
"""

from __future__ import annotations

import fnmatch
import math
import re
from collections import defaultdict
from typing import Any

try:
    from .geom2d import (
        BBox,
        MIL_TO_MM,
        MM_TO_MIL,
        OBB,
        OutlineModel,
        PadGeom,
        RULE_EPS_MM,
        UniformGrid,
        build_pad_geom,
        discretize_arc,
        discretize_source,
        mil_to_mm,
        mm_to_mil,
        pad_to_pad_edge_dist,
        pad_to_seg_dist,
        pad_vs_aabb_overlap_mil,
        point_in_polygon,
        pt_to_seg_dist,
        reconstruct_board_outline,
        seg_intersects_aabb,
        seg_to_seg_dist,
    )
except ImportError:
    from geom2d import (  # type: ignore[no-redef]
        BBox,
        MIL_TO_MM,
        MM_TO_MIL,
        OBB,
        OutlineModel,
        PadGeom,
        RULE_EPS_MM,
        UniformGrid,
        build_pad_geom,
        discretize_arc,
        discretize_source,
        mil_to_mm,
        mm_to_mil,
        pad_to_pad_edge_dist,
        pad_to_seg_dist,
        pad_vs_aabb_overlap_mil,
        point_in_polygon,
        pt_to_seg_dist,
        reconstruct_board_outline,
        seg_intersects_aabb,
        seg_to_seg_dist,
    )

try:
    from .impedance_calc import DISCLAIMER_ZH as IMPEDANCE_DISCLAIMER_ZH, estimate_board_impedances
except ImportError:
    from impedance_calc import DISCLAIMER_ZH as IMPEDANCE_DISCLAIMER_ZH, estimate_board_impedances  # type: ignore[no-redef]

# ==============================================================================
# Regexes & Built-in Process / Physics Constants (Never User overrides.*)
# ==============================================================================

GND_NET_RE = re.compile(r"^(?:[ADPF]?GND|VSS[AD]?|COM|PGND|AGND|DGND)(?:_.*)?$", re.IGNORECASE)
NON_POWER_SUFFIX_RE = re.compile(
    r"_(?:EN|DIS|DET|PG|PGOOD|GOOD|OK|KEY|BTN|SW|FAULT|FLG|FLT|STAT|SENSE|FB|ADJ|COMP|CTRL|PWM|INT|RST|ALERT|MON)$",
    re.IGNORECASE,
)
POWER_NET_RE = re.compile(
    r"^(?:VBUS|VCC|VDD[A-Z0-9_]*|VBAT|VIN|VOUT|VSYS|VREG|VREF|AVDD|DVDD|PVDD|HV|"
    r"VMOTOR|VMOT|MOTOR_?V|PWR|POWER|\+?\d+(?:V\d*|\.\d+V)|-\d+V\d*)$",
    re.IGNORECASE,
)
AUTO_NET_RE = re.compile(r"^(?:\$?NET\$?\d+|N\$\d+|Net[A-Za-z0-9_]+_Pad\d+|U\d+_\d+)$", re.IGNORECASE)
EDGE_CONN_DES_RE = re.compile(
    r"^(?:J|USB|CON|CN|P|SW|KEY|BTN|ANT|SMA|DC|JACK|SD|TF|SIM|HDMI|ETH|RJ|MIC|SPK)\d*$", re.IGNORECASE
)
EDGE_CONN_FP_RE = re.compile(
    r"(?:USB|TYPE-?C|MICRO-?USB|HEADER|HDR|PIN[-_]?HDR|CONN|SWITCH|TACT|KEY|BUTTON|ANT|SMA|JACK|"
    r"DC-?005|SD|TF|RJ45|HDMI|TERMINAL|KF301|JST|XH|PH|SH|GH|BOARD[-_]?EDGE|CASTELL)",
    re.IGNORECASE,
)
PKG_0201_RE = re.compile(r"(?:^|[^0-9])(0201|01005)(?:[^0-9]|$)", re.IGNORECASE)
PKG_BGA_RE = re.compile(r"\b(?:BGA|FBGA|TFBGA|UFBGA|WLCSP|CSP)\b", re.IGNORECASE)
IC_DES_RE = re.compile(r"^(?:U|IC|MCU|CPU|FPGA|DSP|PMIC)\d*$", re.IGNORECASE)
LOW_RISK_IC_RE = re.compile(r"(?:TVS|ESD|USBLC|SRV05|PRTR|PESD|OPTO|PC817|RES[-_]?ARRAY|RN\d)", re.IGNORECASE)
XTAL_DES_RE = re.compile(r"^(?:Y|X|XTAL|OSC)\d+$", re.IGNORECASE)
XTAL_FP_RE = re.compile(
    r"(?:CRYSTAL|XTAL|HC-?49|SMD-?(?:3225|2016|2520|5032|3215|1612)|MC-?146|OSC(?:ILLATOR)?)",
    re.IGNORECASE,
)
MECH_DES_RE = re.compile(r"^(?:FID|MARK|MH|H|HOLE|MOUNT|TP_MECH)\d*$", re.IGNORECASE)
POWER_SRC_DES_RE = re.compile(r"^(?:J|F|L|FB|USB|DC|CON)\d*", re.IGNORECASE)
HIGHSPEED_NET_RE = re.compile(
    r"(?:USB_?D[PM]|USB[0-9]?_[PN]|^D[+-]$|^DP$|^DM$|ETH_|RMII|RGMII|MIPI|LVDS|HDMI|"
    r"CAN_?[HL]|RS485|SDIO|DDR|PCIE|QSPI|RF_|ANT|50OHM|90OHM|100OHM)",
    re.IGNORECASE,
)
TALL_PART_RE = re.compile(
    r"(?:ECAP|CAP-?TH|CP_|ELEC|HEATSINK|RELAY|CD75|1265|DC-?005|RJ45|HDMI|USB|HDR-?TH|TERMINAL|BUZZER|BATTERY)",
    re.IGNORECASE,
)
LDO_THERMAL_RE = re.compile(
    r"(?:AMS1117|LM1117|LD1117|TLV1117|ME6211|XC6206|HT7333|7805|78M05|7812|LM317|RT9013|AP2112)",
    re.IGNORECASE,
)
POWER_PKG_RE = re.compile(r"(?:TO-?220|TO-?252|TO-?263|SOT-?223|DPAK|2512)", re.IGNORECASE)
CAP_SI_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(p|n|u|µ|μ|m)?\s*f\b", re.IGNORECASE)
CAP_3DIGIT_RE = re.compile(r"^\s*([1-9]\d)([0-6])\s*$")
VOLT_NET_RE = re.compile(r"(?:^|[^0-9])(\d+)[vV](\d+)?(?:$|[^0-9a-zA-Z])")

# Built-in physical / process constants (03 §6.3.2)
ECONOMY_MIN_IC_PITCH_MM: float = 0.35
ECONOMY_MIN_BGA_PITCH_MM: float = 0.40
ECONOMY_FORBID_0201: bool = True
DECOUPLING_MIN_CAP_NF: float = 10.0
DECOUPLING_MAX_CAP_UF: float = 10.0
DEFAULT_SOLDER_MASK_EXP_MIL: float = 2.0
OZ_TO_MIL: float = 1.378

TIER_BEHAVIOR_DEFAULTS: dict[str, dict[str, Any]] = {
    "standard": {
        "ipc_safety_factor": 1.0,
        "power_stub_max_length_mm": 3.0,
        "decoupling_via_offset_warn_mm": 2.5,
        "crystal_check_adjacent_layer": False,
        "crystal_cap_max_dist_mm": 8.0,
        "crystal_require_keepout_region_strict": False,
        "silk_deep_overlap_mil": 8.0,
    },
    "precision": {
        "ipc_safety_factor": 1.0,
        "power_stub_max_length_mm": 3.0,
        "decoupling_via_offset_warn_mm": 1.5,
        "crystal_check_adjacent_layer": True,
        "crystal_cap_max_dist_mm": 5.0,
        "crystal_require_keepout_region_strict": False,
        "silk_deep_overlap_mil": 4.0,
    },
    "strict": {
        "ipc_safety_factor": 1.25,
        "power_stub_max_length_mm": 2.0,
        "decoupling_via_offset_warn_mm": 1.0,
        "crystal_check_adjacent_layer": True,
        "crystal_cap_max_dist_mm": 3.5,
        "crystal_require_keepout_region_strict": True,
        "silk_deep_overlap_mil": 2.0,
    },
}


# ==============================================================================
# Rules View & Generic Helpers
# ==============================================================================


class _RulesView:
    """Defensive adapter over effective_rules from drc_rules_engine or standalone dicts."""

    def __init__(self, effective_rules: dict[str, Any] | None, active_copper_count: int):
        raw = effective_rules or {}
        if isinstance(raw.get("effective_rules"), dict) and "overrides" not in raw:
            raw = raw["effective_rules"]
        self.profile: dict[str, Any] = dict(raw.get("profile") or {})
        self.overrides: dict[str, Any] = dict(raw.get("overrides") or {})
        self.exemptions: dict[str, Any] = dict(raw.get("exemptions") or {})
        self.n_layers: int = max(1, int(active_copper_count or 2))

        tier_cand = (
            raw.get("effective_tier")
            or raw.get("resolved_tier")
            or raw.get("tier")
            or self.profile.get("tier")
            or "standard"
        )
        t = str(tier_cand).lower()
        self.tier: str = t if t in ("standard", "precision", "strict") else ("precision" if self.n_layers >= 4 else "standard")

        self.target_process: str = str(self.profile.get("target_process") or "jlc_free").lower()
        self.smt_line: str = str(self.profile.get("smt_line") or "economy").lower()
        self.board_edge_cut: str = str(
            self.profile.get("board_edge_cut") or self.profile.get("edge_cut_mode") or "cnc"
        ).lower()

        ct = self.profile.get("copper_thickness")
        if isinstance(ct, dict):
            self.copper_source: str = str(ct.get("source") or "auto").lower()
            self.copper_outer_oz: float = float(ct.get("outer_oz") or 1.0)
            self.copper_inner_oz: float = float(ct.get("inner_oz") or 0.5)
        else:
            self.copper_source = "auto"
            self.copper_outer_oz = float(self.profile.get("copper_weight_outer_oz") or 1.0)
            self.copper_inner_oz = float(self.profile.get("copper_weight_inner_oz") or 0.5)

        tb = dict(TIER_BEHAVIOR_DEFAULTS[self.tier])
        if isinstance(raw.get("tier_behavior"), dict):
            tb.update(raw["tier_behavior"])
        self.tb: dict[str, Any] = tb

        # Normalize power_nets keys to uppercase for case-insensitive matching
        self.power_nets: dict[str, dict[str, Any]] = {}
        for k, v in (raw.get("power_nets") or {}).items():
            if isinstance(v, dict):
                self.power_nets[str(k).strip().upper()] = dict(v)

        # Normalize edge connector whitelist (supports [{designator, reason}] or ["J1"])
        ec_raw = self.exemptions.get("edge_connector_whitelist")
        if ec_raw is None:
            ec_raw = self.exemptions.get("edge_connectors") or []
        self.edge_whitelist: list[tuple[str, str]] = []
        for item in ec_raw:
            if isinstance(item, dict) and item.get("designator"):
                self.edge_whitelist.append((str(item["designator"]).strip(), str(item.get("reason") or "drc_rules.yaml 白名单")))
            elif isinstance(item, str) and item.strip():
                self.edge_whitelist.append((item.strip(), "drc_rules.yaml exemptions.edge_connector_whitelist"))

        self.allow_no_silkscreen: list[str] = [str(x).strip() for x in (self.exemptions.get("allow_no_silkscreen") or [])]
        mech_raw = self.exemptions.get("non_bom_mechanical_designators")
        if mech_raw is None:
            mech_raw = self.exemptions.get("mechanical_components") or []
        self.mech_designators: list[str] = [str(x).strip() for x in mech_raw]

    def ov(self, key: str, default: float, *aliases: str) -> float:
        for k in (key, *aliases):
            if k in self.overrides and self.overrides[k] is not None:
                return float(self.overrides[k])
        return float(default)

    def match_edge_whitelist(self, designator: str) -> str | None:
        du = designator.upper()
        for pat, reason in self.edge_whitelist:
            if fnmatch.fnmatchcase(du, pat.upper()):
                return reason
        return None

    def match_any_pattern(self, designator: str, patterns: list[str]) -> bool:
        du = designator.upper()
        return any(fnmatch.fnmatchcase(du, p.upper()) for p in patterns)


class _FindingBuilder:
    def __init__(self) -> None:
        self.findings: list[dict[str, Any]] = []
        self._seq: int = 0

    def add(
        self,
        *,
        rule_id: str,
        status: str,
        severity: str,
        title: str,
        message: str,
        suggestion: str,
        domain: str = "PCB",
        source: str = "pcb_enhanced",
        designators: list[str] | None = None,
        nets: list[str] | None = None,
        location: dict[str, Any] | None = None,
        measured: dict[str, Any] | None = None,
        threshold: dict[str, Any] | None = None,
        formula_evidence: str | None = None,
        doubt_reason: str | None = None,
        exempted: bool = False,
        exemption_reason: str | None = None,
    ) -> dict[str, Any]:
        self._seq += 1
        st = status.upper()
        sev = severity.upper()
        if st == "FAIL" and sev not in ("ERROR", "FATAL"):
            sev = "ERROR"
        if st == "DOUBT" and not doubt_reason:
            doubt_reason = message
        if exempted and not exemption_reason:
            exemption_reason = "规则白名单豁免"
        item = {
            "finding_id": f"F-PCB-{self._seq:03d}",
            "domain": domain,
            "source": source,
            "rule_id": rule_id,
            "status": st,
            "severity": sev,
            "title": title,
            "message": message,
            "designators": list(designators or []),
            "nets": list(nets or []),
            "location": location,
            "measured": dict(measured or {}),
            "threshold": dict(threshold or {}),
            "formula_evidence": formula_evidence,
            "doubt_reason": doubt_reason if st == "DOUBT" else None,
            "candidate_exemption": None,
            "autofix_eligible": False,
            "autofix_action_id": None,
            "autofix_refusal_code": None,
            "suggestion": suggestion,
            "exempted": bool(exempted),
            "exemption_reason": exemption_reason if exempted else None,
        }
        self.findings.append(item)
        return item


def _loc(
    x_mil: float | None = None,
    y_mil: float | None = None,
    *,
    layer: int | str | None = None,
    primitive_ids: list[str] | None = None,
) -> dict[str, Any] | None:
    if x_mil is None and y_mil is None and layer is None and not primitive_ids:
        return None
    out: dict[str, Any] = {}
    if layer is not None:
        out["layer"] = layer
    if x_mil is not None and y_mil is not None:
        out["x_mm"] = round(mil_to_mm(x_mil), 4)
        out["y_mm"] = round(mil_to_mm(y_mil), 4)
        out["x_mil"] = round(float(x_mil), 2)
        out["y_mil"] = round(float(y_mil), 2)
    if primitive_ids:
        out["primitive_ids"] = [str(p) for p in primitive_ids if p]
    return out


def _fmt_pt(x_mil: float, y_mil: float) -> str:
    return f"({mil_to_mm(x_mil):.2f}mm, {mil_to_mm(y_mil):.2f}mm / {x_mil:.1f}mil, {y_mil:.1f}mil)"


def _is_gnd_net(net: str | None) -> bool:
    return bool(net and GND_NET_RE.match(net.strip()))


def _is_power_net(net: str | None, declared_upper: dict[str, dict[str, Any]]) -> bool:
    if not net:
        return False
    s = net.strip()
    if s.upper() in declared_upper:
        return True
    if _is_gnd_net(s) or NON_POWER_SUFFIX_RE.search(s):
        return False
    return bool(POWER_NET_RE.match(s))


def _is_zero_hole(hole: Any) -> bool:
    if hole is None:
        return True
    if isinstance(hole, dict):
        return float(hole.get("width") or 0.0) <= 0.0 and float(hole.get("height") or 0.0) <= 0.0
    if isinstance(hole, list):
        if len(hole) < 2:
            return True
        return all(isinstance(v, (int, float)) and float(v) <= 0.0 for v in hole[1:])
    return False


def _hole_diameter_mil(hole: Any) -> float:
    if _is_zero_hole(hole):
        return 0.0
    if isinstance(hole, dict):
        return max(float(hole.get("width") or 0.0), float(hole.get("height") or 0.0))
    if isinstance(hole, list) and len(hole) >= 2:
        nums = [float(v) for v in hole[1:] if isinstance(v, (int, float))]
        return max(nums) if nums else 0.0
    return 0.0


def _is_smd_pad(pad: dict[str, Any]) -> bool:
    layer = int(pad.get("layer") or 0)
    if layer not in (1, 2):
        return False
    if not _is_zero_hole(pad.get("hole")):
        return False
    if "is_smd" in pad and pad["is_smd"] is not None:
        return bool(pad["is_smd"])
    return True


def _comp_smd_counts(comp: dict[str, Any]) -> tuple[int, int]:
    pads = comp.get("pads") or []
    if pads:
        top = sum(1 for p in pads if _is_smd_pad(p) and int(p.get("layer") or 0) == 1)
        bot = sum(1 for p in pads if _is_smd_pad(p) and int(p.get("layer") or 0) == 2)
        return (top, bot)
    return (int(comp.get("smd_pad_count_top") or 0), int(comp.get("smd_pad_count_bottom") or 0))


def _comp_pads_bbox(comp: dict[str, Any]) -> BBox | None:
    """Physical pad rotated-envelope union (immune to silkscreen text inflating getPrimitivesBBox)."""
    pads = comp.get("pads") or []
    if not pads:
        return None
    aabbs = [build_pad_geom(p).aabb for p in pads]
    return BBox(
        min(b.min_x for b in aabbs),
        min(b.min_y for b in aabbs),
        max(b.max_x for b in aabbs),
        max(b.max_y for b in aabbs),
    )


def _comp_bbox(comp: dict[str, Any]) -> BBox | None:
    box = BBox.from_dict(comp.get("bbox_mil"))
    if box is not None and (box.width > 0.0 or box.height > 0.0):
        return box
    return _comp_pads_bbox(comp)


def _closest_pt_on_seg(px: float, py: float, sx: float, sy: float, ex: float, ey: float) -> tuple[float, float]:
    """Return the closest point on segment (sx,sy)-(ex,ey) to query point (px,py)."""
    dx, dy = ex - sx, ey - sy
    len2 = dx * dx + dy * dy
    if len2 <= 1e-12:
        return (sx, sy)
    t = max(0.0, min(1.0, ((px - sx) * dx + (py - sy) * dy) / len2))
    return (sx + t * dx, sy + t * dy)


def parse_cap_nf(val_str: Any) -> float | None:
    """Parse SI capacitance string (100nF, 0.1uF, 20pF, 104) into nanofarads."""
    if val_str is None:
        return None
    s = str(val_str).strip()
    if not s:
        return None
    m = CAP_SI_RE.search(s)
    if m:
        num = float(m.group(1))
        unit = (m.group(2) or "").lower()
        mult = {"p": 1e-3, "n": 1.0, "u": 1e3, "µ": 1e3, "μ": 1e3, "m": 1e6, "": 1e9}.get(unit, 1.0)
        return num * mult
    m3 = CAP_3DIGIT_RE.match(s)
    if m3:
        pf = int(m3.group(1)) * (10 ** int(m3.group(2)))
        return pf * 1e-3
    return None


def _infer_voltage_from_net(net: str) -> float | None:
    s = net.strip().upper()
    if s in ("VBUS", "USB_5V", "VBUS_5V"):
        return 5.0
    m = VOLT_NET_RE.search(s)
    if m:
        whole = int(m.group(1))
        frac = m.group(2)
        val = float(f"{whole}.{frac}") if frac else float(whole)
        if 0.5 <= val <= 400.0:
            return val
    return None


def ipc2221_required_width_mil(
    current_a: float, temp_rise_c: float, copper_oz: float, is_internal: bool, safety_factor: float = 1.0
) -> float:
    """IPC-2221 trace width formula (mil): W = ((I*SF / (k * dT^0.44))^(1/0.725)) / (oz * 1.378)."""
    k = 0.024 if is_internal else 0.048
    t_mil = max(copper_oz, 0.1) * OZ_TO_MIL
    area_mil2 = ((current_a * safety_factor) / (k * (max(temp_rise_c, 0.1) ** 0.44))) ** (1.0 / 0.725)
    return area_mil2 / t_mil


def ipc2221_max_current_a(
    width_mil: float, temp_rise_c: float, copper_oz: float, is_internal: bool, safety_factor: float = 1.0
) -> float:
    k = 0.024 if is_internal else 0.048
    t_mil = max(copper_oz, 0.1) * OZ_TO_MIL
    area_mil2 = max(width_mil, 0.0) * t_mil
    return (k * (max(temp_rise_c, 0.1) ** 0.44) * (area_mil2 ** 0.725)) / max(safety_factor, 0.1)


def parse_protel2_netlist(text: str) -> dict[str, Any]:
    """Lightweight pure-Python Protel2 netlist parser (components + nets)."""
    components: dict[str, dict[str, str]] = {}
    nets: dict[str, list[dict[str, str]]] = {}
    lines = [ln.strip() for ln in (text or "").splitlines()]
    i, n = 0, len(lines)
    while i < n:
        ln = lines[i]
        if ln == "[":
            i += 1
            kv: dict[str, str] = {}
            while i < n and lines[i] != "]":
                key = lines[i]
                val = lines[i + 1] if i + 1 < n and lines[i + 1] != "]" else ""
                kv[key.upper()] = val
                i += 2
            des = kv.get("DESIGNATOR", "").strip()
            if des:
                components[des] = {
                    "footprint": kv.get("FOOTPRINT", "").strip(),
                    "value": (kv.get("VALUE") or kv.get("PARTTYPE") or kv.get("NAME") or "").strip(),
                }
        elif ln == "(":
            i += 1
            if i < n and lines[i] != ")":
                net_name = lines[i].strip()
                i += 1
                pins: list[dict[str, str]] = []
                while i < n and lines[i] != ")":
                    tok = lines[i].split()[0] if lines[i] else ""
                    if "-" in tok:
                        des, pin = tok.rsplit("-", 1)
                        pins.append({"designator": des.strip(), "pin_number": pin.strip()})
                    i += 1
                if net_name:
                    nets[net_name] = pins
        i += 1
    return {"components": components, "nets": nets}


# ==============================================================================
# Shared Pre-computed Copper Segments & Pad/Track Indices
# ==============================================================================


def _collect_copper_segments(
    pcb: dict[str, Any], active_copper_ids: set[int]
) -> list[dict[str, Any]]:
    """Flatten copper_lines, discretized copper_arcs, and copper_polylines into uniform segments."""
    segs: list[dict[str, Any]] = []
    for ln in pcb.get("copper_lines") or []:
        ly = int(ln.get("layer") or 0)
        if active_copper_ids and ly not in active_copper_ids:
            continue
        sx, sy = float(ln.get("start_x_mil", 0.0)), float(ln.get("start_y_mil", 0.0))
        ex, ey = float(ln.get("end_x_mil", 0.0)), float(ln.get("end_y_mil", 0.0))
        w = float(ln.get("line_width_mil") or 0.0)
        segs.append(
            {
                "id": str(ln.get("primitive_id") or ""),
                "net": str(ln.get("net") or "").strip(),
                "layer": ly,
                "sx": sx,
                "sy": sy,
                "ex": ex,
                "ey": ey,
                "w_mil": w,
                "length_mil": math.hypot(ex - sx, ey - sy),
            }
        )
    for arc in pcb.get("copper_arcs") or []:
        ly = int(arc.get("layer") or 0)
        if active_copper_ids and ly not in active_copper_ids:
            continue
        sx, sy = float(arc.get("start_x_mil", 0.0)), float(arc.get("start_y_mil", 0.0))
        ex, ey = float(arc.get("end_x_mil", 0.0)), float(arc.get("end_y_mil", 0.0))
        ang = float(arc.get("arc_angle_deg") or 0.0)
        w = float(arc.get("line_width_mil") or 0.0)
        pts = [(sx, sy)] + discretize_arc(sx, sy, ang, ex, ey)
        for k in range(len(pts) - 1):
            p1, p2 = pts[k], pts[k + 1]
            segs.append(
                {
                    "id": str(arc.get("primitive_id") or ""),
                    "net": str(arc.get("net") or "").strip(),
                    "layer": ly,
                    "sx": p1[0],
                    "sy": p1[1],
                    "ex": p2[0],
                    "ey": p2[1],
                    "w_mil": w,
                    "length_mil": math.hypot(p2[0] - p1[0], p2[1] - p1[1]),
                }
            )
    for poly in pcb.get("copper_polylines") or []:
        ly = int(poly.get("layer") or 0)
        if active_copper_ids and ly not in active_copper_ids:
            continue
        w = float(poly.get("line_width_mil") or 0.0)
        for ch in discretize_source(poly.get("raw_source")):
            for k in range(len(ch) - 1):
                p1, p2 = ch[k], ch[k + 1]
                segs.append(
                    {
                        "id": str(poly.get("primitive_id") or ""),
                        "net": str(poly.get("net") or "").strip(),
                        "layer": ly,
                        "sx": p1[0],
                        "sy": p1[1],
                        "ex": p2[0],
                        "ey": p2[1],
                        "w_mil": w,
                        "length_mil": math.hypot(p2[0] - p1[0], p2[1] - p1[1]),
                    }
                )
    return segs


# ==============================================================================
# Rule 1 (PCB-01): Single/Double-sided Economy SMT & Fine-Pitch Screening
# ==============================================================================


def _comp_min_smd_pitch_mm(smd_pads: list[dict[str, Any]]) -> float | None:
    if len(smd_pads) < 2:
        return None
    # Exclude center EPAD (area > 4x median & near centroid) when >= 5 SMD pads
    pads_use = smd_pads
    if len(smd_pads) >= 5:
        areas = [
            max(float(p.get("local_width_mil") or 1.0), 1.0) * max(float(p.get("local_height_mil") or 1.0), 1.0)
            for p in smd_pads
        ]
        med = sorted(areas)[len(areas) // 2]
        xs = [float(p.get("x_mil", 0.0)) for p in smd_pads]
        ys = [float(p.get("y_mil", 0.0)) for p in smd_pads]
        cx, cy = sum(xs) / len(xs), sum(ys) / len(ys)
        span = max(max(xs) - min(xs), max(ys) - min(ys), 1.0)
        filtered = [
            p
            for p, a in zip(smd_pads, areas)
            if not (a > 4.0 * med and math.hypot(float(p.get("x_mil", 0.0)) - cx, float(p.get("y_mil", 0.0)) - cy) < 0.35 * span)
        ]
        if len(filtered) >= 2:
            pads_use = filtered
    best = math.inf
    n = len(pads_use)
    for i in range(n):
        x1, y1 = float(pads_use[i].get("x_mil", 0.0)), float(pads_use[i].get("y_mil", 0.0))
        for j in range(i + 1, n):
            d_mm = math.hypot(x1 - float(pads_use[j].get("x_mil", 0.0)), y1 - float(pads_use[j].get("y_mil", 0.0))) * MIL_TO_MM
            if d_mm >= 0.05 and d_mm < best:
                best = d_mm
    return best if math.isfinite(best) else None


def _is_bga_grid(smd_pads: list[dict[str, Any]]) -> bool:
    round_pads = [
        p
        for p in smd_pads
        if str(p.get("shape_type") or "").upper() in ("ELLIPSE", "ROUND", "CIRCLE")
        and abs(float(p.get("local_width_mil") or 0.0) - float(p.get("local_height_mil") or 0.0)) < 1.0
    ]
    if len(round_pads) < 9:
        return False
    xs = {round(float(p.get("x_mil", 0.0)) / 5.0) for p in round_pads}
    ys = {round(float(p.get("y_mil", 0.0)) / 5.0) for p in round_pads}
    return len(xs) >= 3 and len(ys) >= 3


def _check_pcb_01_smt_line(pcb: dict[str, Any], rules: _RulesView, fb: _FindingBuilder) -> None:
    comps = pcb.get("components") or []
    top_smd: list[dict[str, Any]] = []
    bot_smd: list[dict[str, Any]] = []
    for c in comps:
        tc, bc = _comp_smd_counts(c)
        if tc > 0:
            top_smd.append(c)
        if bc > 0:
            bot_smd.append(c)

    if top_smd and bot_smd:
        minority = bot_smd if len(bot_smd) <= len(top_smd) else top_smd
        des_list = [str(c.get("designator") or "?") for c in minority]
        c0 = minority[0]
        if rules.smt_line == "economy":
            fb.add(
                rule_id="PCB-01.1",
                status="FAIL",
                severity="ERROR",
                title="经济型单面 SMT 产线检测到双面贴片元件",
                message=f"当前配置 smt_line=economy（仅支持单面贴片），实测顶面 {len(top_smd)} 颗、底面 {len(bot_smd)} 颗真 SMD 贴片件（已自动排除 0 焊盘标识件）；少数面含 {', '.join(des_list[:10])}。",
                designators=des_list,
                location=_loc(c0.get("x_mil"), c0.get("y_mil"), layer=c0.get("layer"), primitive_ids=[c0.get("primitive_id")]),
                measured={"top_smd_comp_count": len(top_smd), "bottom_smd_comp_count": len(bot_smd)},
                threshold={"max_smd_sides": 1},
                suggestion=f"将 {', '.join(des_list[:10])} 移至主贴片面，或在 drc_rules.yaml 中切换 profile.smt_line: standard（标准型付费双面工艺）。",
            )
    elif not top_smd and bot_smd and rules.smt_line == "economy":
        c0 = bot_smd[0]
        fb.add(
            rule_id="PCB-01.1",
            status="DOUBT",
            severity="WARN",
            title="全板 SMD 贴片件均位于底面，请确认贴片面选择",
            message=f"顶面真 SMD 贴片件为 0，底面共 {len(bot_smd)} 颗，虽满足单面贴片条件，下单时须明确指定底面贴片。",
            designators=[str(c.get("designator") or "?") for c in bot_smd[:10]],
            location=_loc(c0.get("x_mil"), c0.get("y_mil"), layer=2, primitive_ids=[c0.get("primitive_id")]),
            measured={"top_smd_comp_count": 0, "bottom_smd_comp_count": len(bot_smd)},
            threshold={"max_smd_sides": 1},
            doubt_reason="单面 SMT 仅分布于 Bottom 层，需人工核对嘉立创 SMT 下单面设置。",
            suggestion="确认是否刻意全底面贴片，否则建议整体镜像至顶层。",
        )

    for c in comps:
        pads = c.get("pads") or []
        smd_pads = [p for p in pads if _is_smd_pad(p)]
        tc, bc = _comp_smd_counts(c)
        if tc + bc == 0:
            continue
        des = str(c.get("designator") or "?")
        fp = str(c.get("footprint_name") or c.get("name") or "").strip()
        loc = _loc(c.get("x_mil"), c.get("y_mil"), layer=c.get("layer"), primitive_ids=[c.get("primitive_id")])

        if not fp and all(float(p.get("local_width_mil") or 0.0) <= 0.0 for p in smd_pads):
            fb.add(
                rule_id="PCB-01.5",
                status="DOUBT",
                severity="WARN",
                title=f"器件 {des} 缺少封装名与焊盘尺寸信息",
                message=f"贴片器件 {des} 无法提取封装名或有效焊盘尺寸，无法校核经济型 SMT 封装能力。",
                designators=[des],
                location=loc,
                doubt_reason="缺少封装与焊盘尺寸元数据，需人工复核是否为 0201/细间距封装。",
                suggestion="补全封装名称后重跑检查。",
            )
            continue

        min_pitch = _comp_min_smd_pitch_mm(smd_pads)
        forbid_0201 = bool(rules.tb.get("economy_forbid_0201", ECONOMY_FORBID_0201))
        min_ic_pitch_mm = float(rules.tb.get("economy_min_ic_pitch_mm", ECONOMY_MIN_IC_PITCH_MM))
        min_bga_pitch_mm = float(rules.tb.get("economy_min_bga_pitch_mm", ECONOMY_MIN_BGA_PITCH_MM))
        is_0201 = bool(PKG_0201_RE.search(fp)) or (len(smd_pads) == 2 and min_pitch is not None and min_pitch < 0.65)
        is_bga = bool(PKG_BGA_RE.search(fp)) or _is_bga_grid(smd_pads)

        if is_0201 and forbid_0201:
            if rules.smt_line == "economy":
                fb.add(
                    rule_id="PCB-01.2",
                    status="FAIL",
                    severity="ERROR",
                    title=f"经济型 SMT 不支持微型封装 {des} ({fp or '0201'})",
                    message=f"器件 {des}（封装 {fp or '未知'}，最小焊盘距 {f'{min_pitch:.3f}mm' if min_pitch else 'N/A'}）命中 0201/01005 禁区，超出嘉立创经济型 SMT 能力。",
                    designators=[des],
                    location=loc,
                    measured={"min_pitch_mm": round(min_pitch, 4) if min_pitch is not None else None},
                    threshold={"min_two_pad_pitch_mm": 0.65},
                    suggestion="改用 0402 及以上封装，或切换 profile.smt_line: standard。",
                )
            elif rules.smt_line == "hand_solder" or ("01005" in fp.upper()):
                fb.add(
                    rule_id="PCB-01.2",
                    status="DOUBT",
                    severity="WARN",
                    title=f"微型封装 {des} ({fp}) 装配/手焊难度极高",
                    message=f"器件 {des} 命中 0201/01005，请核实产线或手工焊接可行性。",
                    designators=[des],
                    location=loc,
                    doubt_reason="微型 0201/01005 封装在当前产线模式下存在高工艺风险。",
                    suggestion="确认钢网开窗与焊接能力，优先改用 0402。",
                )
        elif is_bga:
            if rules.smt_line == "economy":
                fb.add(
                    rule_id="PCB-01.3",
                    status="FAIL",
                    severity="ERROR",
                    title=f"经济型 SMT 不支持 BGA/WLCSP 封装 {des}",
                    message=f"器件 {des}（封装 {fp}，最小球距 {f'{min_pitch:.3f}mm' if min_pitch else 'N/A'}）属于 BGA/CSP，经济型 SMT 不支持。",
                    designators=[des],
                    location=loc,
                    measured={"min_pitch_mm": round(min_pitch, 4) if min_pitch is not None else None},
                    threshold={"economy_min_bga_pitch_mm": min_bga_pitch_mm},
                    suggestion="切换 profile.smt_line: standard（需配工艺边与 X-Ray 检验）或更换 QFP/QFN 封装。",
                )
            elif rules.smt_line == "hand_solder" or (min_pitch is not None and min_pitch <= 0.35 + RULE_EPS_MM):
                fb.add(
                    rule_id="PCB-01.3",
                    status="DOUBT",
                    severity="WARN",
                    title=f"细间距 BGA {des} 需核查高阶工艺与盘中孔能力",
                    message=f"BGA 器件 {des}（球距 {f'{min_pitch:.3f}mm' if min_pitch else 'N/A'}）需核查沉金与盘中孔工艺。",
                    designators=[des],
                    location=loc,
                    doubt_reason="BGA/超细间距封装存在较高制板与贴片良率风险。",
                    suggestion="在嘉立创下单页核对盘中孔与 X-Ray 贴片选项。",
                )
        elif len(smd_pads) >= 6 and min_pitch is not None and min_pitch <= min_ic_pitch_mm + RULE_EPS_MM:
            st = "FAIL" if rules.smt_line == "economy" else "DOUBT"
            fb.add(
                rule_id="PCB-01.4",
                status=st,
                severity="ERROR" if st == "FAIL" else "WARN",
                title=f"细间距 IC {des} 引脚距 {min_pitch:.3f}mm ≤ {min_ic_pitch_mm}mm",
                message=f"器件 {des}（封装 {fp}，{len(smd_pads)} 贴片脚）实测最小引脚中心距 {min_pitch:.3f}mm，低于经济型 SMT {min_ic_pitch_mm:.2f}mm 门限。",
                designators=[des],
                location=loc,
                measured={"min_pitch_mm": round(min_pitch, 4)},
                threshold={"economy_min_ic_pitch_mm": min_ic_pitch_mm},
                doubt_reason="手工/标准产线存在连锡高风险，请核实焊接能力。" if st == "DOUBT" else None,
                suggestion="切换 profile.smt_line: standard 或改选 ≥0.40mm 引脚距封装。",
            )


# ==============================================================================
# Rule 2 (PCB-02): Power Net IPC-2221 Current Bottleneck & Copper Weight Guard
# ==============================================================================


def _resolve_copper_weights(pcb: dict[str, Any], rules: _RulesView, fb: _FindingBuilder) -> tuple[float, float]:
    stackup = pcb.get("stackup") or {}
    stack_layers = stackup.get("layers") or []

    outer_oz = rules.copper_outer_oz
    if rules.copper_source != "explicit":
        outer_vals = [
            float(ly["thickness_mil"]) / OZ_TO_MIL
            for ly in stack_layers
            if ly.get("kind") == "copper" and int(ly.get("layer_id") or 0) in (1, 2) and float(ly.get("thickness_mil") or 0) > 0.4
        ]
        if outer_vals:
            outer_oz = min(4.0, max(0.5, sum(outer_vals) / len(outer_vals)))
        else:
            outer_oz = 1.0

    inner_oz = rules.copper_inner_oz
    if rules.n_layers >= 4 and rules.copper_source != "explicit":
        inner_copper_mils = [
            float(ly.get("thickness_mil") or 0.0)
            for ly in stack_layers
            if ly.get("kind") == "copper" and int(ly.get("layer_id") or 0) not in (1, 2)
        ]
        suspect_1oz = bool(stackup.get("inner_copper_default_1oz_suspect")) or any(
            1.30 <= t <= 1.45 for t in inner_copper_mils
        )
        missing_inner = not inner_copper_mils or all(t <= 0.1 for t in inner_copper_mils)
        if suspect_1oz or missing_inner:
            inner_oz = 0.5
            fb.add(
                rule_id="PCB-02.3",
                status="DOUBT",
                severity="WARN",
                title="4层+内层铜厚默认1oz不可盲信，已按0.5oz保守核算",
                message="检测到本板为 4 层及以上，EDA 物理叠层默认内层铜厚为 1oz（约 1.378mil）或缺失；因嘉立创常规/免费 4 层板内层实为 0.5oz（0.689mil），本引擎已按 0.5oz 保守计算 IPC-2221 载流线宽。",
                measured={
                    "active_copper_layers": rules.n_layers,
                    "assumed_inner_copper_oz": 0.5,
                    "stackup_inner_thickness_mil": round(inner_copper_mils[0], 4) if inner_copper_mils else None,
                },
                threshold={"jlc_standard_inner_copper_oz": 0.5},
                doubt_reason="EDA 默认叠层内层 1oz 常与嘉立创实际下单 0.5oz 不符（所需线宽相差 2 倍），需工程师确认真实下单内铜厚。",
                suggestion="若实际下单选配 1oz 内铜，请在 drc_rules.yaml 设置 profile.copper_thickness: {source: explicit, inner_oz: 1.0} 以消除本存疑。",
            )
        else:
            inner_oz = min(4.0, max(0.25, min(inner_copper_mils) / OZ_TO_MIL))
    return (outer_oz, inner_oz)


def _check_pcb_02_ipc2221_power(
    pcb: dict[str, Any], segs: list[dict[str, Any]], rules: _RulesView, fb: _FindingBuilder
) -> tuple[float, float]:
    outer_oz, inner_oz = _resolve_copper_weights(pcb, rules, fb)

    # All-board minimum process trace width check (PCB-02.4)
    if outer_oz >= 1.9:
        trace_floor_mil = 8.0
    elif rules.n_layers <= 2:
        trace_floor_mil = 4.0
    else:
        trace_floor_mil = 3.5
    tier_trace_def = (
        6.0 if (rules.tier == "standard" and rules.n_layers <= 2)
        else (5.0 if (rules.tier == "standard" or rules.n_layers <= 2)
              else (4.5 if rules.tier == "precision" else 4.0))
    )
    eff_min_trace_mil = max(trace_floor_mil, rules.ov("min_trace_width_mil", tier_trace_def))

    narrow_floor = [s for s in segs if 0.0 < s["w_mil"] < trace_floor_mil - 0.08]
    if narrow_floor:
        worst = min(narrow_floor, key=lambda s: s["w_mil"])
        mx, my = (worst["sx"] + worst["ex"]) * 0.5, (worst["sy"] + worst["ey"]) * 0.5
        fb.add(
            rule_id="PCB-02.4",
            status="FAIL",
            severity="ERROR",
            title=f"铜走线宽度 {worst['w_mil']:.2f}mil 跌破制程硬底线",
            message=f"全板检出 {len(narrow_floor)} 段铜走线窄于制程硬底线 {trace_floor_mil:.2f}mil ({mil_to_mm(trace_floor_mil):.3f}mm)，最窄处位于 {_fmt_pt(mx, my)}（网络 {worst['net'] or '无网'}，{worst['w_mil']:.2f}mil）。",
            nets=[worst["net"]] if worst["net"] else [],
            location=_loc(mx, my, layer=worst["layer"], primitive_ids=[worst["id"]]),
            measured={"min_trace_width_mil": round(worst["w_mil"], 2), "min_trace_width_mm": round(mil_to_mm(worst["w_mil"]), 4), "violation_segments": len(narrow_floor)},
            threshold={"min_trace_width_mil": round(trace_floor_mil, 2), "min_trace_width_mm": round(mil_to_mm(trace_floor_mil), 4)},
            suggestion=f"将过细走线加宽至 >= {eff_min_trace_mil:.1f} mil ({mil_to_mm(eff_min_trace_mil):.3f} mm)。",
        )

    # Gather pours and power-source pad coordinates (for pour-vs-stub classification)
    pours_by_net: dict[str, list[tuple[int, BBox]]] = defaultdict(list)
    for src_key in ("poured_regions", "pours", "fills"):
        for pr in pcb.get(src_key) or []:
            net = str(pr.get("net") or "").strip()
            if not net:
                continue
            ly = int(pr.get("layer") or 0)
            if ly not in (1, 2) and not (15 <= ly <= 44):
                continue
            box = BBox.from_dict(pr.get("bbox_mil"))
            if box is None:
                chains = discretize_source(pr.get("raw_source"))
                if chains:
                    box = BBox.from_points([pt for ch in chains for pt in ch])
            if box is None:
                continue
            if src_key == "fills" and box.area < 1000.0:
                continue
            pours_by_net[net.upper()].append((ly, box))

    pwr_src_pts: list[tuple[float, float]] = []
    for c in pcb.get("components") or []:
        if POWER_SRC_DES_RE.match(str(c.get("designator") or "")):
            for p in c.get("pads") or []:
                pwr_src_pts.append((float(p.get("x_mil", 0.0)), float(p.get("y_mil", 0.0))))

    segs_by_net: dict[str, list[dict[str, Any]]] = defaultdict(list)
    orig_name: dict[str, str] = {}
    for s in segs:
        if s["net"]:
            ku = s["net"].upper()
            segs_by_net[ku].append(s)
            orig_name.setdefault(ku, s["net"])
    for ku in list(pours_by_net.keys()) + list(rules.power_nets.keys()):
        orig_name.setdefault(ku, ku)

    dt_default = 20.0 if rules.tier == "standard" else 10.0
    temp_rise_c = rules.ov("ipc_max_temp_rise_c", dt_default, "ipc2221_temp_rise_c")
    sf = float(rules.tb.get("ipc_safety_factor", 1.0))
    stub_max_mil = mm_to_mil(float(rules.tb.get("power_stub_max_length_mm", 3.0)))

    for ku, net_display in sorted(orig_name.items()):
        if not _is_power_net(net_display, rules.power_nets):
            continue
        net_segs = [s for s in segs_by_net.get(ku, []) if s["w_mil"] > 0.0]
        net_pours = pours_by_net.get(ku, [])
        if not net_segs and not net_pours:
            continue

        decl = rules.power_nets.get(ku)
        pour_area_mm2 = sum(box.area * (MIL_TO_MM ** 2) for _, box in net_pours)
        has_major_pour = (pour_area_mm2 >= 25.0) or bool(decl and decl.get("is_plane_or_pour_ok"))

        # Filter out same-layer pour-covered tracks and short fanout stubs when major pour carries main current
        trunk_segs: list[dict[str, Any]] = []
        for s in net_segs:
            if has_major_pour:
                covered_same_layer = any(
                    ply == s["layer"]
                    and pbox.min_x <= min(s["sx"], s["ex"])
                    and pbox.max_x >= max(s["sx"], s["ex"])
                    and pbox.min_y <= min(s["sy"], s["ey"])
                    and pbox.max_y >= max(s["sy"], s["ey"])
                    for ply, pbox in net_pours
                )
                if covered_same_layer:
                    continue
                near_src = any(
                    math.hypot(s["sx"] - px, s["sy"] - py) < 25.0 or math.hypot(s["ex"] - px, s["ey"] - py) < 25.0
                    for px, py in pwr_src_pts
                )
                if s["length_mil"] <= stub_max_mil and not near_src:
                    continue
            trunk_segs.append(s)

        if decl and decl.get("max_current_a") is not None:
            curr_a = float(decl["max_current_a"])
            if not trunk_segs:
                continue  # Carried by major pour / plane
            worst_seg = None
            worst_ratio = math.inf
            worst_req_mil = 0.0
            worst_oz = outer_oz
            worst_internal = False
            for s in trunk_segs:
                is_int = s["layer"] not in (1, 2)
                oz = inner_oz if is_int else outer_oz
                req_mil = ipc2221_required_width_mil(curr_a, temp_rise_c, oz, is_int, sf)
                ratio = s["w_mil"] / max(req_mil, 1e-6)
                if ratio < worst_ratio:
                    worst_ratio = ratio
                    worst_seg = s
                    worst_req_mil = req_mil
                    worst_oz = oz
                    worst_internal = is_int
            if worst_seg is not None and worst_seg["w_mil"] + 0.08 < worst_req_mil:
                mx, my = (worst_seg["sx"] + worst_seg["ex"]) * 0.5, (worst_seg["sy"] + worst_seg["ey"]) * 0.5
                safe_i = ipc2221_max_current_a(worst_seg["w_mil"], temp_rise_c, worst_oz, worst_internal, sf)
                layer_desc = f"内层(L{worst_seg['layer']}, {worst_oz:.1f}oz)" if worst_internal else f"外层(L{worst_seg['layer']}, {worst_oz:.1f}oz)"
                fb.add(
                    rule_id="PCB-02.1",
                    status="FAIL",
                    severity="ERROR",
                    title=f"电源网 {net_display} 线宽瓶颈 {worst_seg['w_mil']:.1f}mil 低于 IPC-2221 要求",
                    message=(
                        f"电源网 {net_display} 声明最大电流 {curr_a:.2f}A（{layer_desc}, ΔT={temp_rise_c:.1f}°C, 安全系数 {sf:.2f}×），"
                        f"IPC-2221 要求最小线宽 {worst_req_mil:.2f}mil ({mil_to_mm(worst_req_mil):.3f}mm)；"
                        f"实测最细瓶颈走线仅 {worst_seg['w_mil']:.2f}mil ({mil_to_mm(worst_seg['w_mil']):.3f}mm，安全载流约 {safe_i:.2f}A)，位于 {_fmt_pt(mx, my)}。"
                    ),
                    nets=[net_display],
                    location=_loc(mx, my, layer=worst_seg["layer"], primitive_ids=[worst_seg["id"]]),
                    measured={
                        "min_trace_width_mil": round(worst_seg["w_mil"], 2),
                        "min_trace_width_mm": round(mil_to_mm(worst_seg["w_mil"]), 4),
                        "copper_oz": round(worst_oz, 2),
                        "safe_current_a": round(safe_i, 3),
                    },
                    threshold={
                        "required_width_mil": round(worst_req_mil, 2),
                        "required_width_mm": round(mil_to_mm(worst_req_mil), 4),
                        "declared_current_a": round(curr_a, 3),
                        "temp_rise_c": round(temp_rise_c, 1),
                        "safety_factor": round(sf, 2),
                    },
                    formula_evidence=(
                        f"W_req = ((({curr_a}*{sf})/({0.024 if worst_internal else 0.048}*{temp_rise_c}^0.44))^(1/0.725))"
                        f"/({worst_oz}*1.378) = {worst_req_mil:.2f} mil"
                    ),
                    suggestion=f"在 {_fmt_pt(mx, my)} 附近将 {net_display} 走线加宽至 >= {mil_to_mm(worst_req_mil):.2f}mm ({worst_req_mil:.1f}mil) 或改为大面积铺铜供电。",
                )
        else:
            # Undeclared power net: if pure-trace fed (not major pour), MUST emit DOUBT!
            if not has_major_pour and trunk_segs:
                worst = min(trunk_segs, key=lambda s: s["w_mil"])
                is_int = worst["layer"] not in (1, 2)
                oz = inner_oz if is_int else outer_oz
                mx, my = (worst["sx"] + worst["ex"]) * 0.5, (worst["sy"] + worst["ey"]) * 0.5
                safe_i = ipc2221_max_current_a(worst["w_mil"], temp_rise_c, oz, is_int, sf)
                w_1a = ipc2221_required_width_mil(1.0, temp_rise_c, oz, is_int, sf)
                w_2a = ipc2221_required_width_mil(2.0, temp_rise_c, oz, is_int, sf)
                fb.add(
                    rule_id="PCB-02.2",
                    status="DOUBT",
                    severity="WARN",
                    title=f"电源网 {net_display} 未声明额定电流，待确认载流裕量",
                    message=(
                        f"识别到非全铺铜电源网 {net_display}（最细主干线宽 {worst['w_mil']:.2f}mil / {mil_to_mm(worst['w_mil']):.3f}mm，"
                        f"ΔT={temp_rise_c:.0f}°C 下安全载流约 {safe_i:.2f}A；1A 需 {w_1a:.1f}mil，2A 需 {w_2a:.1f}mil），"
                        f"但 drc_rules.yaml 未声明其 max_current_a。"
                    ),
                    nets=[net_display],
                    location=_loc(mx, my, layer=worst["layer"], primitive_ids=[worst["id"]]),
                    measured={
                        "min_trace_width_mil": round(worst["w_mil"], 2),
                        "min_trace_width_mm": round(mil_to_mm(worst["w_mil"]), 4),
                        "safe_current_a": round(safe_i, 3),
                        "copper_oz": round(oz, 2),
                    },
                    threshold={
                        "ref_1a_width_mil": round(w_1a, 2),
                        "ref_1a_width_mm": round(mil_to_mm(w_1a), 4),
                        "ref_2a_width_mil": round(w_2a, 2),
                        "ref_2a_width_mm": round(mil_to_mm(w_2a), 4),
                        "temp_rise_c": round(temp_rise_c, 1),
                    },
                    doubt_reason=f"drc_rules.yaml 的 power_nets 未声明 {net_display} 最大工作电流，无法确定是否过载。",
                    suggestion=f"在 drc_rules.yaml.power_nets 中补充 {net_display}.max_current_a 后重跑；若工作电流超 {safe_i:.2f}A 请加宽走线或铺铜。",
                )
    return (outer_oz, inner_oz)


# ==============================================================================
# Rule 3 (PCB-03): Via Drill, Diameter, Annular Ring & Hole-to-Hole Wall Gap
# ==============================================================================


def _check_pcb_03_vias(pcb: dict[str, Any], rules: _RulesView, fb: _FindingBuilder) -> None:
    vias = pcb.get("vias") or []
    n_ly = rules.n_layers

    if n_ly <= 2:
        floor_hole, floor_dia, floor_ring, floor_diff_h2h, floor_same_h2h = 0.30, 0.45, 0.075, 0.45, 0.30
        tier_hole = 0.30
        tier_dia = {"standard": 0.50, "precision": 0.55, "strict": 0.60}[rules.tier]
        tier_ring = 0.13 if rules.tier == "strict" else 0.10
        tier_diff_h2h = 0.50 if rules.tier == "strict" else 0.45
    elif n_ly == 4:
        floor_hole = 0.15 if rules.target_process == "jlc_precision" else 0.20
        floor_dia, floor_ring, floor_diff_h2h, floor_same_h2h = 0.40, 0.075, 0.30, 0.25
        tier_hole = 0.20 if rules.tier == "strict" else 0.25
        tier_dia = 0.40 if rules.tier == "strict" else 0.45
        tier_ring = 0.10
        tier_diff_h2h = 0.45 if rules.tier == "strict" else 0.35
    else:
        floor_hole, floor_dia, floor_ring, floor_diff_h2h, floor_same_h2h = 0.15, 0.30, 0.075, 0.30, 0.25
        tier_hole, tier_dia, tier_ring = 0.20, 0.40, 0.10
        tier_diff_h2h = 0.45 if rules.tier == "strict" else 0.35

    eff_hole = max(floor_hole, rules.ov("min_via_hole_mm", tier_hole))
    eff_dia = max(floor_dia, rules.ov("min_via_diameter_mm", tier_dia))
    eff_ring = max(floor_ring, rules.ov("min_via_annular_ring_mm", tier_ring))
    eff_diff_h2h = max(floor_diff_h2h, rules.ov("min_via_hole_to_hole_mm", tier_diff_h2h))
    floor_same_h2h = max(floor_same_h2h, float(rules.tb.get("same_net_via_h2h_floor_mm", floor_same_h2h)))

    spec_counts: dict[tuple[str, str], int] = defaultdict(int)
    max_per_spec = 10

    for v in vias:
        vid = str(v.get("primitive_id") or "")
        net = str(v.get("net") or "").strip()
        xm, ym = float(v.get("x_mil", 0.0)), float(v.get("y_mil", 0.0))
        d_mm = float(v.get("hole_diameter_mm") if v.get("hole_diameter_mm") is not None else mil_to_mm(float(v.get("hole_diameter_mil") or 0.0)))
        D_mm = float(v.get("diameter_mm") if v.get("diameter_mm") is not None else mil_to_mm(float(v.get("diameter_mil") or 0.0)))
        ring_mm = float(v.get("annular_ring_mm") if v.get("annular_ring_mm") is not None else (D_mm - d_mm) * 0.5)
        loc = _loc(xm, ym, layer="MULTI", primitive_ids=[vid])

        # 3.1 Hole drill
        if d_mm < floor_hole - RULE_EPS_MM:
            sk = ("PCB-03.1", f"{d_mm:.3f}")
            spec_counts[sk] += 1
            if spec_counts[sk] <= max_per_spec:
                fb.add(
                    rule_id="PCB-03.1",
                    status="FAIL",
                    severity="ERROR",
                    title=f"过孔钻孔 {d_mm:.3f}mm 跌破 {n_ly} 层板硬底线 {floor_hole:.2f}mm",
                    message=f"过孔位于 {_fmt_pt(xm, ym)}（网络 {net or '无网'}），钻孔内径 {d_mm:.3f}mm ({mm_to_mil(d_mm):.1f}mil) 低于嘉立创 {n_ly} 层板工艺底线 {floor_hole:.2f}mm。",
                    nets=[net] if net else [],
                    location=loc,
                    measured={"via_hole_mm": round(d_mm, 4), "via_hole_mil": round(mm_to_mil(d_mm), 2)},
                    threshold={"min_via_hole_mm": round(floor_hole, 4), "min_via_hole_mil": round(mm_to_mil(floor_hole), 2)},
                    suggestion=f"将过孔钻孔增大至 >= {eff_hole:.2f}mm（外径 >= {eff_dia:.2f}mm）。",
                )
        elif d_mm < eff_hole - RULE_EPS_MM:
            sk = ("PCB-03.1-T", f"{d_mm:.3f}")
            spec_counts[sk] += 1
            if spec_counts[sk] <= max_per_spec:
                st = "FAIL" if rules.tier == "strict" else "DOUBT"
                fb.add(
                    rule_id="PCB-03.1",
                    status=st,
                    severity="ERROR" if st == "FAIL" else "WARN",
                    title=f"过孔钻孔 {d_mm:.3f}mm 低于档位推荐值 {eff_hole:.2f}mm",
                    message=f"过孔位于 {_fmt_pt(xm, ym)}，钻孔 {d_mm:.3f}mm 高于硬底线 {floor_hole:.2f}mm 但低于当前档位目标 {eff_hole:.2f}mm。",
                    nets=[net] if net else [],
                    location=loc,
                    measured={"via_hole_mm": round(d_mm, 4), "via_hole_mil": round(mm_to_mil(d_mm), 2)},
                    threshold={"min_via_hole_mm": round(eff_hole, 4), "min_via_hole_mil": round(mm_to_mil(eff_hole), 2)},
                    doubt_reason="过孔尺寸贴近制程极限，可能影响良率或产生额外微孔费用。" if st == "DOUBT" else None,
                    suggestion=f"建议增大过孔内径至 >= {eff_hole:.2f}mm。",
                )

        # 3.2 Outer diameter
        if D_mm < floor_dia - RULE_EPS_MM:
            sk = ("PCB-03.2", f"{D_mm:.3f}")
            spec_counts[sk] += 1
            if spec_counts[sk] <= max_per_spec:
                fb.add(
                    rule_id="PCB-03.2",
                    status="FAIL",
                    severity="ERROR",
                    title=f"过孔外径 {D_mm:.3f}mm 跌破 {n_ly} 层板硬底线 {floor_dia:.2f}mm",
                    message=f"过孔位于 {_fmt_pt(xm, ym)}（网络 {net or '无网'}），焊盘外径 {D_mm:.3f}mm 低于硬底线 {floor_dia:.2f}mm。",
                    nets=[net] if net else [],
                    location=loc,
                    measured={"via_diameter_mm": round(D_mm, 4), "via_diameter_mil": round(mm_to_mil(D_mm), 2)},
                    threshold={"min_via_diameter_mm": round(floor_dia, 4), "min_via_diameter_mil": round(mm_to_mil(floor_dia), 2)},
                    suggestion=f"将过孔外径增大至 >= {eff_dia:.2f}mm。",
                )
        elif D_mm < eff_dia - RULE_EPS_MM:
            sk = ("PCB-03.2-T", f"{D_mm:.3f}")
            spec_counts[sk] += 1
            if spec_counts[sk] <= max_per_spec:
                st = "FAIL" if rules.tier == "strict" else "DOUBT"
                fb.add(
                    rule_id="PCB-03.2",
                    status=st,
                    severity="ERROR" if st == "FAIL" else "WARN",
                    title=f"过孔外径 {D_mm:.3f}mm 低于推荐值 {eff_dia:.2f}mm",
                    message=f"过孔位于 {_fmt_pt(xm, ym)}，外径 {D_mm:.3f}mm 低于当前档位建议 {eff_dia:.2f}mm。",
                    nets=[net] if net else [],
                    location=loc,
                    measured={"via_diameter_mm": round(D_mm, 4), "via_diameter_mil": round(mm_to_mil(D_mm), 2)},
                    threshold={"min_via_diameter_mm": round(eff_dia, 4), "min_via_diameter_mil": round(mm_to_mil(eff_dia), 2)},
                    doubt_reason="过孔外径介于硬底线与推荐值之间，请核查钻孔偏位裕量。" if st == "DOUBT" else None,
                    suggestion=f"建议将过孔外径调整至 >= {eff_dia:.2f}mm。",
                )

        # 3.3 Annular ring (L1/L2: <0.075 FAIL, [0.075, eff_ring) DOUBT, >=eff_ring PASS; L3: <eff_ring FAIL)
        if ring_mm < floor_ring - RULE_EPS_MM:
            sk = ("PCB-03.3", f"{ring_mm:.3f}")
            spec_counts[sk] += 1
            if spec_counts[sk] <= max_per_spec:
                fb.add(
                    rule_id="PCB-03.3",
                    status="FAIL",
                    severity="ERROR",
                    title=f"过孔单边环宽 {ring_mm:.3f}mm 跌破硬底线 {floor_ring:.3f}mm",
                    message=f"过孔位于 {_fmt_pt(xm, ym)}，单边环宽 (D-d)/2 = {ring_mm:.3f}mm 低于 0.075mm 防破环底线。",
                    nets=[net] if net else [],
                    location=loc,
                    measured={"annular_ring_mm": round(ring_mm, 4), "annular_ring_mil": round(mm_to_mil(ring_mm), 2)},
                    threshold={"min_via_annular_ring_mm": round(floor_ring, 4), "min_via_annular_ring_mil": round(mm_to_mil(floor_ring), 2)},
                    suggestion=f"增大过孔外径或减小孔径使单边环宽 >= {eff_ring:.2f}mm。",
                )
        elif ring_mm < eff_ring - RULE_EPS_MM:
            sk = ("PCB-03.3-T", f"{ring_mm:.3f}")
            spec_counts[sk] += 1
            if spec_counts[sk] <= max_per_spec:
                st = "FAIL" if rules.tier == "strict" else "DOUBT"
                fb.add(
                    rule_id="PCB-03.3",
                    status=st,
                    severity="ERROR" if st == "FAIL" else "WARN",
                    title=f"过孔单边环宽 {ring_mm:.3f}mm 低于档位门槛 {eff_ring:.2f}mm",
                    message=f"过孔位于 {_fmt_pt(xm, ym)}，环宽 {ring_mm:.3f}mm 低于当前档位要求 {eff_ring:.2f}mm。",
                    nets=[net] if net else [],
                    location=loc,
                    measured={"annular_ring_mm": round(ring_mm, 4), "annular_ring_mil": round(mm_to_mil(ring_mm), 2)},
                    threshold={"min_via_annular_ring_mm": round(eff_ring, 4), "min_via_annular_ring_mil": round(mm_to_mil(eff_ring), 2)},
                    doubt_reason="过孔环宽介于硬底线与推荐值之间，请复核钻孔偏移破环风险。" if st == "DOUBT" else None,
                    suggestion=f"增大过孔焊盘使单边环宽 >= {eff_ring:.2f}mm。",
                )

        # 3.5 Blind / buried via check (case-insensitive)
        vt = v.get("via_type")
        vt_norm = str(vt).strip().upper() if vt is not None else ""
        is_blind = (vt_norm not in ("", "0", "THROUGH", "NONE")) or bool(v.get("blind_via_name"))
        if is_blind:
            st = "FAIL" if rules.target_process in ("jlc_free", "jlc_standard") else "DOUBT"
            fb.add(
                rule_id="PCB-03.5",
                status=st,
                severity="ERROR" if st == "FAIL" else "WARN",
                title="检测到盲/埋孔，常规或免费板工艺不支持",
                message=f"过孔位于 {_fmt_pt(xm, ym)}，类型 {vt} / {v.get('blind_via_name')} 属于盲埋孔，需走高阶 HDI 工艺。",
                nets=[net] if net else [],
                location=loc,
                doubt_reason="高阶 HDI 盲埋孔需在嘉立创特殊工艺下单页确认报价与叠层。" if st == "DOUBT" else None,
                suggestion="改为常规通孔过孔，或切换高阶 HDI 工艺。",
            )

    # 3.4 Grid-accelerated hole-to-hole wall gap (vias + drilled TH pads)
    drills: list[dict[str, Any]] = []
    for v in vias:
        d_mm = float(v.get("hole_diameter_mm") if v.get("hole_diameter_mm") is not None else mil_to_mm(float(v.get("hole_diameter_mil") or 0.0)))
        if d_mm > 0.0:
            drills.append(
                {
                    "id": str(v.get("primitive_id") or ""),
                    "net": str(v.get("net") or "").strip(),
                    "x_mil": float(v.get("x_mil", 0.0)),
                    "y_mil": float(v.get("y_mil", 0.0)),
                    "d_mm": d_mm,
                    "is_via": True,
                }
            )
    for c in pcb.get("components") or []:
        for p in c.get("pads") or []:
            hd_mil = _hole_diameter_mil(p.get("hole"))
            if hd_mil > 0.0:
                drills.append(
                    {
                        "id": str(p.get("primitive_id") or ""),
                        "net": str(p.get("net") or "").strip(),
                        "x_mil": float(p.get("x_mil", 0.0)),
                        "y_mil": float(p.get("y_mil", 0.0)),
                        "d_mm": mil_to_mm(hd_mil),
                        "is_via": False,
                    }
                )
    for p in pcb.get("standalone_pads") or []:
        hd_mil = _hole_diameter_mil(p.get("hole"))
        if hd_mil > 0.0:
            drills.append(
                {
                    "id": str(p.get("primitive_id") or ""),
                    "net": str(p.get("net") or "").strip(),
                    "x_mil": float(p.get("x_mil", 0.0)),
                    "y_mil": float(p.get("y_mil", 0.0)),
                    "d_mm": mil_to_mm(hd_mil),
                    "is_via": False,
                }
            )

    if len(drills) >= 2:
        max_d_mil = max(mm_to_mil(d["d_mm"]) for d in drills)
        search_r_mil = max_d_mil + mm_to_mil(max(eff_diff_h2h, floor_diff_h2h, floor_same_h2h)) + 2.0
        grid = UniformGrid(max(search_r_mil, 60.0))
        for idx, d in enumerate(drills):
            grid.insert_point(idx, d["x_mil"], d["y_mil"])

        h2h_emitted = 0
        for i, d1 in enumerate(drills):
            cands = grid.query_aabb(
                d1["x_mil"] - search_r_mil, d1["y_mil"] - search_r_mil, d1["x_mil"] + search_r_mil, d1["y_mil"] + search_r_mil
            )
            for j in cands:
                if j <= i:
                    continue
                d2 = drills[j]
                if not d1["is_via"] and not d2["is_via"]:
                    continue  # Pure TH-to-TH pad spacing belongs to native DRC
                wall_gap_mm = math.hypot(d1["x_mil"] - d2["x_mil"], d1["y_mil"] - d2["y_mil"]) * MIL_TO_MM - (d1["d_mm"] + d2["d_mm"]) * 0.5
                same_net = bool(d1["net"] and d1["net"] == d2["net"])
                mx, my = (d1["x_mil"] + d2["x_mil"]) * 0.5, (d1["y_mil"] + d2["y_mil"]) * 0.5
                if wall_gap_mm < 0.0:
                    fb.add(
                        rule_id="PCB-03.4",
                        status="FAIL",
                        severity="FATAL",
                        title="检测到钻孔重叠（孔壁间距为负）",
                        message=f"两钻孔在 {_fmt_pt(mx, my)} 发生物理重叠（孔壁间距 {wall_gap_mm:.3f}mm），会导致断钻咀或报废。",
                        nets=sorted({n for n in (d1["net"], d2["net"]) if n}),
                        location=_loc(mx, my, layer="MULTI", primitive_ids=[d1["id"], d2["id"]]),
                        measured={"hole_wall_gap_mm": round(wall_gap_mm, 4), "hole_wall_gap_mil": round(mm_to_mil(wall_gap_mm), 2)},
                        threshold={"min_via_hole_to_hole_mm": round(eff_diff_h2h, 4)},
                        suggestion=f"立即拉大两孔间距至 >= {eff_diff_h2h:.2f}mm。",
                    )
                    h2h_emitted += 1
                elif not same_net and wall_gap_mm < floor_diff_h2h - RULE_EPS_MM and h2h_emitted < 15:
                    fb.add(
                        rule_id="PCB-03.4",
                        status="FAIL",
                        severity="ERROR",
                        title=f"异网过孔孔壁间距 {wall_gap_mm:.3f}mm 跌破 {n_ly} 层板硬底线 {floor_diff_h2h:.2f}mm",
                        message=f"异网钻孔在 {_fmt_pt(mx, my)}（{d1['net'] or '无网'} ↔ {d2['net'] or '无网'}）孔壁间距仅 {wall_gap_mm:.3f}mm，低于 {n_ly} 层板硬底线 {floor_diff_h2h:.2f}mm，存在破孔/CAF 漏电风险。",
                        nets=sorted({n for n in (d1["net"], d2["net"]) if n}),
                        location=_loc(mx, my, layer="MULTI", primitive_ids=[d1["id"], d2["id"]]),
                        measured={"hole_wall_gap_mm": round(wall_gap_mm, 4), "hole_wall_gap_mil": round(mm_to_mil(wall_gap_mm), 2)},
                        threshold={"min_via_hole_to_hole_mm": round(floor_diff_h2h, 4)},
                        suggestion=f"拉大异网过孔间距，使孔壁距 >= {eff_diff_h2h:.2f}mm。",
                    )
                    h2h_emitted += 1
                elif not same_net and wall_gap_mm < eff_diff_h2h - RULE_EPS_MM and h2h_emitted < 15:
                    st = "FAIL" if rules.tier == "strict" else "DOUBT"
                    fb.add(
                        rule_id="PCB-03.4",
                        status=st,
                        severity="ERROR" if st == "FAIL" else "WARN",
                        title=f"异网过孔孔壁间距 {wall_gap_mm:.3f}mm 低于档位门槛 {eff_diff_h2h:.2f}mm",
                        message=f"异网钻孔在 {_fmt_pt(mx, my)}（{d1['net'] or '无网'} ↔ {d2['net'] or '无网'}）孔壁间距 {wall_gap_mm:.3f}mm 高于硬底线 {floor_diff_h2h:.2f}mm，但低于当前档位要求 {eff_diff_h2h:.2f}mm。",
                        nets=sorted({n for n in (d1["net"], d2["net"]) if n}),
                        location=_loc(mx, my, layer="MULTI", primitive_ids=[d1["id"], d2["id"]]),
                        measured={"hole_wall_gap_mm": round(wall_gap_mm, 4), "hole_wall_gap_mil": round(mm_to_mil(wall_gap_mm), 2)},
                        threshold={"min_via_hole_to_hole_mm": round(eff_diff_h2h, 4)},
                        doubt_reason="异网过孔孔壁距介于硬底线与推荐值之间，请复核钻孔偏移与高压 CAF 漏电裕量。" if st == "DOUBT" else None,
                        suggestion=f"建议拉大异网过孔间距，使孔壁距 >= {eff_diff_h2h:.2f}mm。",
                    )
                    h2h_emitted += 1
                elif same_net and wall_gap_mm < floor_same_h2h - RULE_EPS_MM and h2h_emitted < 15:
                    fb.add(
                        rule_id="PCB-03.4",
                        status="FAIL",
                        severity="ERROR",
                        title=f"同网过孔孔壁间距 {wall_gap_mm:.3f}mm 低于防断钻底线 {floor_same_h2h:.2f}mm",
                        message=f"同网（{d1['net']}）过孔在 {_fmt_pt(mx, my)} 孔壁间距仅 {wall_gap_mm:.3f}mm，低于机械钻孔安全下限。",
                        nets=[d1["net"]],
                        location=_loc(mx, my, layer="MULTI", primitive_ids=[d1["id"], d2["id"]]),
                        measured={"hole_wall_gap_mm": round(wall_gap_mm, 4), "hole_wall_gap_mil": round(mm_to_mil(wall_gap_mm), 2)},
                        threshold={"same_net_via_h2h_floor_mm": round(floor_same_h2h, 4)},
                        suggestion=f"调整同网过孔间距使孔壁距 >= {floor_same_h2h:.2f}mm（推荐 >= 0.35mm）。",
                    )
                    h2h_emitted += 1


# ==============================================================================
# Rule 4 (PCB-04): Free 100x100mm Outline & Board Edge Clearances
# ==============================================================================


def _min_dist_to_outline_mil(
    box: BBox, outline: OutlineModel, search_margin_mil: float, dist_fn: Any
) -> float:
    """Query outline edge segments near ``box`` and return exact minimum distance (mil)."""
    exp = box.expanded(search_margin_mil)
    hit_ids = outline.edge_grid.query_aabb(exp.min_x, exp.min_y, exp.max_x, exp.max_y)
    if not hit_ids:
        return math.inf
    best = math.inf
    for sid in hit_ids:
        x1, y1, x2, y2 = outline.edge_segments[sid]
        d = dist_fn(x1, y1, x2, y2)
        if d < best:
            best = d
    return best


def _is_auto_edge_connector(comp: dict[str, Any]) -> bool:
    des = str(comp.get("designator") or "").strip()
    fp = str(comp.get("footprint_name") or "") + " " + str(comp.get("name") or "")
    return bool(EDGE_CONN_DES_RE.match(des) or EDGE_CONN_FP_RE.search(fp))


def _check_pcb_04_outline_edge(
    pcb: dict[str, Any], segs: list[dict[str, Any]], outline: OutlineModel, rules: _RulesView, fb: _FindingBuilder
) -> None:
    # C1 source-vs-bbox mismatch DOUBT (PCB-04.4)
    for mm_info in outline.source_bbox_mismatches:
        fb.add(
            rule_id="PCB-04.4",
            status="DOUBT",
            severity="WARN",
            title="板框多边形 raw_source 与外接框偏差，已按精确净外接框兜底",
            message=(
                f"板框图元 {mm_info.get('primitive_id')} 的 getSource() 顶点与 API 净外接框偏差达 "
                f"{mm_info['max_err_mm']:.2f}mm（已知 V4.1.126 圆角矩形多边形接口错位缺陷），"
                f"已自动降级采用精确净外接矩形 {mm_info['fallback_width_mm']:.2f}×{mm_info['fallback_height_mm']:.2f}mm 核算。"
            ),
            location=_loc(outline.outer_bbox.center[0], outline.outer_bbox.center[1], layer=11, primitive_ids=[str(mm_info.get("primitive_id") or "")]),
            measured={"source_bbox_err_mm": mm_info["max_err_mm"], "source_bbox_err_mil": mm_info["max_err_mil"]},
            threshold={"bbox_mismatch_tol_mil": 5.0},
            doubt_reason="因 V4.1.126 多边形源顶点错位已降级为矩形近似外框，若四角存在大圆角或斜切角请目视复核角部安全距。",
            suggestion="目视复核板子四角圆弧/斜边附近的器件与走线边距。",
        )

    # Unclosed outline DOUBT (PCB-04.3)
    if outline.open_gaps:
        gx, gy = outline.open_gaps[0]
        fb.add(
            rule_id="PCB-04.3",
            status="DOUBT",
            severity="WARN",
            title="Layer 11 板框轮廓存在未闭合缺口或缺失",
            message=f"在 {_fmt_pt(gx, gy)} 附近检测到 {len(outline.open_gaps)} 处板框悬空端点/缺口（拼接容差 > 2.0mil），已降级采用外接框近似评估。",
            location=_loc(gx, gy, layer=11),
            measured={"open_gap_count": len(outline.open_gaps)},
            threshold={"snap_tol_mil": 2.0},
            doubt_reason="开放或缺失板框会导致制板厂无法识别准确外形，且板边距离计算为近似值。",
            suggestion="在嘉立创 EDA 中将 Layer 11 板框首尾严格闭合。",
        )

    if not outline.outer_ring:
        return

    # 4.1 Board dimensions & 100x100mm free prototype gate
    w_mm, h_mm = mil_to_mm(outline.width_mil), mil_to_mm(outline.height_mil)
    max_w = rules.ov("max_free_board_width_mm", 100.0)
    max_h = rules.ov("max_free_board_height_mm", 100.0)
    if rules.target_process == "jlc_free":
        if w_mm > max_w + 0.05 or h_mm > max_h + 0.05:
            cx, cy = outline.outer_bbox.center
            fb.add(
                rule_id="PCB-04.1",
                status="FAIL",
                severity="ERROR",
                title=f"板框尺寸 {w_mm:.2f}×{h_mm:.2f}mm 超出 100×100mm 免费门槛",
                message=f"当前 target_process=jlc_free，实测板框净尺寸 {w_mm:.2f}×{h_mm:.2f}mm ({outline.width_mil:.1f}×{outline.height_mil:.1f}mil) 超过 {max_w:.0f}×{max_h:.0f}mm 免费打样上限。",
                location=_loc(cx, cy, layer=11),
                measured={"board_width_mm": round(w_mm, 3), "board_height_mm": round(h_mm, 3), "board_area_cm2": round(outline.area_cm2, 3)},
                threshold={"max_free_board_width_mm": max_w, "max_free_board_height_mm": max_h},
                suggestion="缩小板框至 100×100mm 以内，或切换 profile.target_process: jlc_standard（标准付费打样）。",
            )
        if outline.extra_outer_rings:
            cx, cy = outline.outer_bbox.center
            fb.add(
                rule_id="PCB-04.1",
                status="DOUBT",
                severity="WARN",
                title="检测到多个独立板框外环（疑似拼板/异形工艺边）",
                message=f"Layer 11 检测到除主板框外的 {len(outline.extra_outer_rings)} 个独立闭合外环，免费打样不支持异形拼板。",
                location=_loc(cx, cy, layer=11),
                measured={"extra_outer_ring_count": len(outline.extra_outer_rings)},
                threshold={"max_outer_rings_free": 1},
                doubt_reason="多闭合板框可能被板厂判定为拼板导致无法使用免费打样券。",
                suggestion="确认多余轮廓是否为辅助标记或拼板，免费打样仅保留单一闭合板框。",
            )

    # 4.2 & 4.5 Clearances to board edge (CNC >=0.20mm / V-CUT >=0.40mm)
    edge_floor_mm = 0.40 if rules.board_edge_cut == "vcut" else 0.20
    if rules.board_edge_cut == "vcut":
        tier_edge_def = 0.60 if rules.tier == "strict" else 0.50
    else:
        tier_edge_def = 0.30 if rules.tier == "standard" else 0.40
    eff_edge_mm = max(edge_floor_mm, rules.ov("min_board_edge_mm", tier_edge_def))
    eff_edge_mil = mm_to_mil(eff_edge_mm)
    search_margin = eff_edge_mil + 20.0
    safe_inner = outline.outer_bbox.expanded(-search_margin) if outline.is_axis_aligned_rect else None

    def _in_safe_core(box: BBox) -> bool:
        return (
            safe_inner is not None
            and safe_inner.width > 0.0
            and safe_inner.height > 0.0
            and box.min_x > safe_inner.min_x
            and box.max_x < safe_inner.max_x
            and box.min_y > safe_inner.min_y
            and box.max_y < safe_inner.max_y
        )

    # Tracks to board edge
    track_edge_hits = 0
    for s in segs:
        hw = s["w_mil"] * 0.5
        sbox = BBox(min(s["sx"], s["ex"]) - hw, min(s["sy"], s["ey"]) - hw, max(s["sx"], s["ex"]) + hw, max(s["sy"], s["ey"]) + hw)
        if _in_safe_core(sbox):
            continue
        outside = not point_in_polygon(s["sx"], s["sy"], outline.outer_ring) or not point_in_polygon(s["ex"], s["ey"], outline.outer_ring)
        if outside:
            gap_mm = -0.01
        else:
            d_mil = _min_dist_to_outline_mil(
                sbox, outline, search_margin, lambda x1, y1, x2, y2: seg_to_seg_dist(s["sx"], s["sy"], s["ex"], s["ey"], x1, y1, x2, y2)
            )
            gap_mm = mil_to_mm(d_mil - hw)
        if gap_mm < eff_edge_mm - RULE_EPS_MM and track_edge_hits < 15:
            mx, my = (s["sx"] + s["ex"]) * 0.5, (s["sy"] + s["ey"]) * 0.5
            is_hard = gap_mm < edge_floor_mm - RULE_EPS_MM
            st = "FAIL" if (is_hard or rules.tier == "strict") else "DOUBT"
            fb.add(
                rule_id="PCB-04.2",
                status=st,
                severity="ERROR" if st == "FAIL" else "WARN",
                title=f"铜走线距板边 {gap_mm:.3f}mm 低于安全要求",
                message=f"走线（网络 {s['net'] or '无网'}，L{s['layer']}）位于 {_fmt_pt(mx, my)}，距板边 {gap_mm:.3f}mm，低于 {rules.board_edge_cut.upper()} 工艺要求（底线 {edge_floor_mm:.2f}mm / 档位 {eff_edge_mm:.2f}mm）。",
                nets=[s["net"]] if s["net"] else [],
                location=_loc(mx, my, layer=s["layer"], primitive_ids=[s["id"]]),
                measured={"board_edge_gap_mm": round(gap_mm, 4), "board_edge_gap_mil": round(mm_to_mil(gap_mm), 2)},
                threshold={"min_board_edge_mm": round(eff_edge_mm, 4), "edge_floor_mm": edge_floor_mm},
                doubt_reason="走线介于板边硬底线与推荐值之间，请复核分板露铜风险。" if st == "DOUBT" else None,
                suggestion=f"将走线向板内退让至距板边 >= {eff_edge_mm:.2f}mm。",
            )
            track_edge_hits += 1

    # Vias to board edge
    for v in pcb.get("vias") or []:
        xm, ym = float(v.get("x_mil", 0.0)), float(v.get("y_mil", 0.0))
        r_mil = float(v.get("diameter_mil") or mm_to_mil(float(v.get("diameter_mm") or 0.0))) * 0.5
        vbox = BBox(xm - r_mil, ym - r_mil, xm + r_mil, ym + r_mil)
        if _in_safe_core(vbox):
            continue
        outside = not point_in_polygon(xm, ym, outline.outer_ring)
        gap_mm = -0.01 if outside else mil_to_mm(
            _min_dist_to_outline_mil(vbox, outline, search_margin, lambda x1, y1, x2, y2: pt_to_seg_dist(xm, ym, x1, y1, x2, y2)) - r_mil
        )
        if gap_mm < edge_floor_mm - RULE_EPS_MM:
            fb.add(
                rule_id="PCB-04.2",
                status="FAIL",
                severity="ERROR",
                title=f"过孔距板边 {gap_mm:.3f}mm 跌破底线 {edge_floor_mm:.2f}mm",
                message=f"过孔位于 {_fmt_pt(xm, ym)}，焊盘边到板边仅 {gap_mm:.3f}mm，存在铣边露铜风险。",
                nets=[str(v.get("net"))] if v.get("net") else [],
                location=_loc(xm, ym, layer="MULTI", primitive_ids=[str(v.get("primitive_id") or "")]),
                measured={"board_edge_gap_mm": round(gap_mm, 4), "board_edge_gap_mil": round(mm_to_mil(gap_mm), 2)},
                threshold={"min_board_edge_mm": edge_floor_mm},
                suggestion=f"将过孔向板内移动至距板边 >= {eff_edge_mm:.2f}mm。",
            )

    # Component pads & body overhang (with explicit whitelist + auto edge-connector DOUBT shield)
    for c in pcb.get("components") or []:
        des = str(c.get("designator") or "?")
        pads = c.get("pads") or []
        cbox = _comp_bbox(c)
        if cbox is not None and _in_safe_core(cbox):
            continue

        wl_reason = rules.match_edge_whitelist(des)
        auto_conn = _is_auto_edge_connector(c)
        worst_pad_gap = math.inf
        worst_pad: dict[str, Any] | None = None
        for p in pads:
            pg = build_pad_geom(p)
            if _in_safe_core(pg.aabb):
                continue
            outside = not point_in_polygon(pg.cx, pg.cy, outline.outer_ring)
            d_mil = -1.0 if outside else _min_dist_to_outline_mil(
                pg.aabb, outline, search_margin, lambda x1, y1, x2, y2, _pg=pg: pad_to_seg_dist(_pg, x1, y1, x2, y2)
            )
            g_mm = mil_to_mm(d_mil)
            if g_mm < worst_pad_gap:
                worst_pad_gap = g_mm
                worst_pad = p

        body_overhang_mm = 0.0
        if cbox is not None and int(c.get("pad_count") or len(pads)) > 0:
            over_x = max(outline.outer_bbox.min_x - cbox.min_x, cbox.max_x - outline.outer_bbox.max_x, 0.0)
            over_y = max(outline.outer_bbox.min_y - cbox.min_y, cbox.max_y - outline.outer_bbox.max_y, 0.0)
            body_overhang_mm = mil_to_mm(max(over_x, over_y))

        triggered_pad = worst_pad is not None and worst_pad_gap < eff_edge_mm - RULE_EPS_MM
        triggered_body = body_overhang_mm > 0.05

        if not triggered_pad and not triggered_body:
            continue

        px = float(worst_pad["x_mil"]) if worst_pad else float(c.get("x_mil", 0.0))
        py = float(worst_pad["y_mil"]) if worst_pad else float(c.get("y_mil", 0.0))
        loc = _loc(px, py, layer=c.get("layer"), primitive_ids=[str(c.get("primitive_id") or "")])

        if wl_reason is not None:
            fb.add(
                rule_id="PCB-04.5",
                status="PASS",
                severity="INFO",
                title=f"边缘接插件 {des} 已按白名单豁免板边距离检查",
                message=f"器件 {des} 位于板边（本体探出 {body_overhang_mm:.2f}mm，最近焊盘距板边 {worst_pad_gap:.2f}mm），命中用户豁免白名单。",
                designators=[des],
                location=loc,
                measured={"body_overhang_mm": round(body_overhang_mm, 3)},
                exempted=True,
                exemption_reason=wl_reason,
                suggestion="已留痕豁免，无需修改。",
            )
        elif auto_conn:
            fb.add(
                rule_id="PCB-04.5",
                status="DOUBT",
                severity="WARN",
                title=f"边缘接插件 {des} 贴近/探出板边，请确认刻意设计",
                message=(
                    f"自动识别到接插件/边缘件 {des}（{c.get('footprint_name') or ''}）在 {_fmt_pt(px, py)} "
                    f"本体探出板边 {body_overhang_mm:.2f}mm"
                    + (f"、最近焊盘距板边 {worst_pad_gap:.3f}mm" if triggered_pad else "")
                    + "，已自动降级为 DOUBT 防误杀。"
                ),
                designators=[des],
                location=loc,
                measured={
                    "body_overhang_mm": round(body_overhang_mm, 3),
                    "min_pad_edge_gap_mm": round(worst_pad_gap, 4) if math.isfinite(worst_pad_gap) else None,
                },
                threshold={"min_board_edge_mm": round(eff_edge_mm, 4)},
                doubt_reason="器件特征匹配边缘接口/开关，需人工确认是否为刻意探边且电气焊盘不会被锣边铣断。",
                suggestion=f"若确为刻意板边接口，可将 {des} 加入 drc_rules.yaml 的 exemptions.edge_connector_whitelist。",
            )
        elif triggered_pad:
            is_hard = worst_pad_gap < edge_floor_mm - RULE_EPS_MM
            st = "FAIL" if (is_hard or rules.tier == "strict") else "DOUBT"
            fb.add(
                rule_id="PCB-04.2",
                status=st,
                severity="ERROR" if st == "FAIL" else "WARN",
                title=f"器件 {des} 焊盘距板边 {worst_pad_gap:.3f}mm 不足",
                message=f"普通器件 {des} 焊盘 {worst_pad.get('pad_number')} 在 {_fmt_pt(px, py)} 距板边仅 {worst_pad_gap:.3f}mm，低于 {rules.board_edge_cut.upper()} 安全要求（底线 {edge_floor_mm:.2f}mm / 档位 {eff_edge_mm:.2f}mm）。",
                designators=[des],
                nets=[str(worst_pad.get("net"))] if worst_pad.get("net") else [],
                location=loc,
                measured={"board_edge_gap_mm": round(worst_pad_gap, 4), "board_edge_gap_mil": round(mm_to_mil(worst_pad_gap), 2)},
                threshold={"min_board_edge_mm": round(eff_edge_mm, 4), "edge_floor_mm": edge_floor_mm},
                doubt_reason="焊盘介于硬底线与档位推荐值之间，请复核分板应力与露铜风险。" if st == "DOUBT" else None,
                suggestion=f"将 {des} 向板内移动，确保焊盘边缘距板边 >= {eff_edge_mm:.2f}mm。",
            )
        elif triggered_body:
            fb.add(
                rule_id="PCB-04.2",
                status="DOUBT",
                severity="WARN",
                title=f"器件 {des} 外形框探出板边 {body_overhang_mm:.2f}mm",
                message=f"器件 {des} 的 2D 包围盒探出板边 {body_overhang_mm:.2f}mm，可能影响结构装配或分板。",
                designators=[des],
                location=loc,
                measured={"body_overhang_mm": round(body_overhang_mm, 3)},
                doubt_reason="器件本体外接框探出板边（焊盘未越界），请结合装配要求复核。",
                suggestion="将器件向板内移入安全区。",
            )


# ==============================================================================
# Rule 5 (PCB-05): Decoupling Capacitor Distance to IC Power Pins
# ==============================================================================


def _check_pcb_05_decoupling(
    pcb: dict[str, Any], sch: dict[str, Any] | None, rules: _RulesView, fb: _FindingBuilder
) -> None:
    comps = pcb.get("components") or []
    vias = pcb.get("vias") or []
    sch_val_map: dict[str, str] = {}
    if isinstance(sch, dict):
        for sc in sch.get("components") or []:
            des = str(sc.get("designator") or "").strip().upper()
            val = sc.get("value_raw") or (sc.get("other_property") or {}).get("Value")
            if des and val:
                sch_val_map[des] = str(val)
    nl_comps = (pcb.get("netlist") or {}).get("components") or {}

    tier_dist_def = {"standard": 5.0, "precision": 3.0, "strict": 2.0}[rules.tier]
    max_dist_mm = rules.ov("max_decouple_dist_mm", tier_dist_def, "decoupling_max_dist_mm")
    via_warn_mm = float(rules.tb.get("decoupling_via_offset_warn_mm", 1.5))

    min_cap_nf = float(rules.tb.get("decoupling_min_cap_nf", DECOUPLING_MIN_CAP_NF))
    max_cap_nf = float(rules.tb.get("decoupling_max_cap_uf", DECOUPLING_MAX_CAP_UF)) * 1000.0

    # Index candidate 2-pad decoupling capacitors per power net
    caps_by_net: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for c in comps:
        des = str(c.get("designator") or "").strip()
        if not re.match(r"^C\d+$", des, re.IGNORECASE):
            continue
        pads = c.get("pads") or []
        if len(pads) != 2:
            continue
        n0, n1 = str(pads[0].get("net") or "").strip(), str(pads[1].get("net") or "").strip()
        pwr_pad = None
        if _is_power_net(n0, rules.power_nets) and _is_gnd_net(n1):
            pwr_pad = pads[0]
        elif _is_power_net(n1, rules.power_nets) and _is_gnd_net(n0):
            pwr_pad = pads[1]
        if pwr_pad is None:
            continue
        raw_val = (
            (c.get("other_property") or {}).get("Value")
            or sch_val_map.get(des.upper())
            or (nl_comps.get(des) or {}).get("value")
            or c.get("name")
        )
        cap_nf = parse_cap_nf(raw_val)
        fp = str(c.get("footprint_name") or "").upper()
        if cap_nf is not None:
            if min_cap_nf <= cap_nf <= max_cap_nf:
                kind = "HF_DECAP"
            elif cap_nf > max_cap_nf:
                kind = "BULK_CAP"
            else:
                continue  # < 10 nF (e.g., 20pF crystal load cap)
        elif any(k in fp for k in ("0201", "0402", "0603", "0805")) or _is_smd_pad(pwr_pad):
            kind = "UNKNOWN_VAL_SMD_CAP"
        else:
            continue
        caps_by_net[str(pwr_pad["net"]).strip().upper()].append(
            {
                "des": des,
                "kind": kind,
                "cap_nf": cap_nf,
                "x_mil": float(pwr_pad.get("x_mil", 0.0)),
                "y_mil": float(pwr_pad.get("y_mil", 0.0)),
                "layer": int(pwr_pad.get("layer") or c.get("layer") or 1),
            }
        )

    vias_by_net: dict[str, list[tuple[float, float]]] = defaultdict(list)
    for v in vias:
        vn = str(v.get("net") or "").strip().upper()
        if vn:
            vias_by_net[vn].append((float(v.get("x_mil", 0.0)), float(v.get("y_mil", 0.0))))

    for c in comps:
        des = str(c.get("designator") or "").strip()
        pads = c.get("pads") or []
        pad_cnt = int(c.get("pad_count") or len(pads))
        if pad_cnt < 6 or not IC_DES_RE.match(des):
            continue
        fp_name = f"{c.get('footprint_name') or ''} {c.get('name') or ''}"
        low_risk = bool(LOW_RISK_IC_RE.search(fp_name))

        pwr_pads = [
            p
            for p in pads
            if _is_power_net(p.get("net"), rules.power_nets)
            and "VCAP" not in str(p.get("net") or "").upper()
        ]
        if not pwr_pads:
            has_anon = any(AUTO_NET_RE.match(str(p.get("net") or "")) for p in pads)
            if has_anon:
                fb.add(
                    rule_id="PCB-05.4",
                    status="DOUBT",
                    severity="WARN",
                    title=f"IC {des} 未能从网络名识别供电引脚",
                    message=f"多引脚 IC {des}（{pad_cnt} 脚）存在匿名网络名且未命中标准电源网正则，无法自动核查去耦距离。",
                    designators=[des],
                    location=_loc(c.get("x_mil"), c.get("y_mil"), layer=c.get("layer"), primitive_ids=[str(c.get("primitive_id") or "")]),
                    doubt_reason="IC 电源网络采用匿名网名，无法自动匹配去耦电容。",
                    suggestion="在 drc_rules.yaml 的 power_nets 中显式声明该 IC 的电源网络名。",
                )
            continue

        # Deduplicate tightly adjacent same-net pins (< 1.5 mm) to avoid spamming grouped power pins
        checked_clusters: list[tuple[str, float, float]] = []
        for p in pwr_pads:
            pnet = str(p.get("net") or "").strip()
            pnet_u = pnet.upper()
            px, py = float(p.get("x_mil", 0.0)), float(p.get("y_mil", 0.0))
            if any(cn == pnet_u and math.hypot(px - cx, py - cy) * MIL_TO_MM < 1.5 for cn, cx, cy in checked_clusters):
                continue
            checked_clusters.append((pnet_u, px, py))
            p_layer = int(p.get("layer") or c.get("layer") or 1)
            loc = _loc(px, py, layer=p_layer, primitive_ids=[str(p.get("primitive_id") or "")])

            cands = caps_by_net.get(pnet_u, [])
            hf_cands = [x for x in cands if x["kind"] in ("HF_DECAP", "UNKNOWN_VAL_SMD_CAP")]
            bulk_cands = [x for x in cands if x["kind"] == "BULK_CAP"]

            nearest_hf = min(hf_cands, key=lambda x: math.hypot(px - x["x_mil"], py - x["y_mil"])) if hf_cands else None
            nearest_bulk = min(bulk_cands, key=lambda x: math.hypot(px - x["x_mil"], py - x["y_mil"])) if bulk_cands else None
            d_hf = math.hypot(px - nearest_hf["x_mil"], py - nearest_hf["y_mil"]) * MIL_TO_MM if nearest_hf else math.inf
            d_bulk = math.hypot(px - nearest_bulk["x_mil"], py - nearest_bulk["y_mil"]) * MIL_TO_MM if nearest_bulk else math.inf

            if d_hf > max_dist_mm + RULE_EPS_MM:
                if nearest_bulk is not None and d_bulk <= max_dist_mm + RULE_EPS_MM:
                    fb.add(
                        rule_id="PCB-05.2",
                        status="DOUBT",
                        severity="WARN",
                        title=f"{des} 电源脚附近仅有大容值电容 {nearest_bulk['des']}",
                        message=f"IC {des}.{p.get('pad_number')} ({pnet}) 距最近大电容 {nearest_bulk['des']} 为 {d_bulk:.2f}mm，但在 {max_dist_mm:.1f}mm 内缺少 10nF~10µF 高频去耦电容。",
                        designators=[des, nearest_bulk["des"]],
                        nets=[pnet],
                        location=loc,
                        measured={"nearest_bulk_dist_mm": round(d_bulk, 3), "nearest_hf_dist_mm": round(d_hf, 3) if math.isfinite(d_hf) else None},
                        threshold={"max_decouple_dist_mm": max_dist_mm},
                        doubt_reason="大容值储能电容高频 ESR/ESL 较高，需人工确认是否需要近端补 100nF 陶瓷电容。",
                        suggestion=f"建议在 {des} 引脚 {p.get('pad_number')} 的 {max_dist_mm:.1f}mm 内补放 100nF 贴片陶瓷去耦电容。",
                    )
                else:
                    st = "DOUBT" if low_risk else "FAIL"
                    fb.add(
                        rule_id="PCB-05.1",
                        status=st,
                        severity="ERROR" if st == "FAIL" else "WARN",
                        title=f"{des} 电源脚({pnet})缺少近端去耦电容",
                        message=(
                            f"IC {des} 电源脚 {p.get('pad_number')} ({pnet}) 位于 {_fmt_pt(px, py)}，"
                            + (f"最近同轨去耦电容 {nearest_hf['des']} 距离 {d_hf:.2f}mm" if nearest_hf else "同轨未找到去耦电容")
                            + f"，超过 {rules.tier} 档阈值 {max_dist_mm:.1f}mm。"
                        ),
                        designators=[des] + ([nearest_hf["des"]] if nearest_hf else []),
                        nets=[pnet],
                        location=loc,
                        measured={"nearest_decap_dist_mm": round(d_hf, 3) if math.isfinite(d_hf) else None},
                        threshold={"max_decouple_dist_mm": max_dist_mm},
                        doubt_reason="疑似保护/无源阵列器件，请确认是否需近端去耦电容。" if st == "DOUBT" else None,
                        suggestion=f"将 100nF 去耦电容移至 {des}.{p.get('pad_number')} 附近 <= {max_dist_mm:.1f}mm 处并就近打地孔。",
                    )
                continue

            assert nearest_hf is not None
            if nearest_hf["kind"] == "UNKNOWN_VAL_SMD_CAP":
                fb.add(
                    rule_id="PCB-05.2",
                    status="DOUBT",
                    severity="WARN",
                    title=f"去耦电容 {nearest_hf['des']} 缺少容值属性，待核对",
                    message=f"IC {des}.{p.get('pad_number')} ({pnet}) 最近电容 {nearest_hf['des']} 距离 {d_hf:.2f}mm 合规，但未提取到容值，无法确认是否属于 10nF~10µF 高频去耦电容。",
                    designators=[des, nearest_hf["des"]],
                    nets=[pnet],
                    location=loc,
                    measured={"nearest_decap_dist_mm": round(d_hf, 3)},
                    threshold={"max_decouple_dist_mm": max_dist_mm},
                    doubt_reason="电容缺少容值文本，无法区分高频去耦与皮法/大容量电容。",
                    suggestion=f"确认 {nearest_hf['des']} 为 100nF~1µF 陶瓷电容并补全属性。",
                )

            same_side = (p_layer == nearest_hf["layer"]) or (p_layer == 12) or (nearest_hf["layer"] == 12)
            if not same_side and rules.tier in ("precision", "strict"):
                net_vias = vias_by_net.get(pnet_u, [])
                d_via = min((math.hypot(nearest_hf["x_mil"] - vx, nearest_hf["y_mil"] - vy) * MIL_TO_MM for vx, vy in net_vias), default=math.inf)
                if d_via > via_warn_mm:
                    st = "FAIL" if rules.tier == "strict" and d_via > 2.0 else "DOUBT"
                    fb.add(
                        rule_id="PCB-05.3",
                        status=st,
                        severity="ERROR" if st == "FAIL" else "WARN",
                        title=f"{des} 与去耦电容 {nearest_hf['des']} 异面摆放且过孔偏远",
                        message=f"{des}.{p.get('pad_number')} 与 {nearest_hf['des']} 位于异面，且电容距最近 {pnet} 换层过孔达 {d_via:.2f}mm（> {via_warn_mm:.1f}mm），高频回路电感偏大。",
                        designators=[des, nearest_hf["des"]],
                        nets=[pnet],
                        location=loc,
                        measured={"nearest_decap_dist_mm": round(d_hf, 3), "nearest_power_via_dist_mm": round(d_via, 3) if math.isfinite(d_via) else None},
                        threshold={"decoupling_via_offset_warn_mm": via_warn_mm},
                        doubt_reason="去耦电容在背面摆放且电源换层过孔未紧邻焊盘，高频滤波效能下降。" if st == "DOUBT" else None,
                        suggestion=f"在 {nearest_hf['des']} 焊盘旁就近打 {pnet}/GND 过孔，或将电容移回与 {des} 同层。",
                    )


# ==============================================================================
# Rule 6 (PCB-06): Crystal Sensitive Zone Intrusion, Keepout & Cap Symmetry
# ==============================================================================


def _adjacent_copper_layers(pcb: dict[str, Any], layer_id: int, active_ids: list[int]) -> set[int]:
    stack_layers = (pcb.get("stackup") or {}).get("layers") or []
    ordered = [
        int(ly["layer_id"])
        for ly in sorted(stack_layers, key=lambda x: float(x.get("z_index", 0)))
        if ly.get("kind") == "copper" and ly.get("layer_id") is not None
    ]
    if not ordered:
        inners = sorted(i for i in active_ids if i not in (1, 2))
        ordered = ([1] if 1 in active_ids else []) + inners + ([2] if 2 in active_ids else [])
    if layer_id not in ordered:
        return set()
    idx = ordered.index(layer_id)
    adj: set[int] = set()
    if idx > 0:
        adj.add(ordered[idx - 1])
    if idx + 1 < len(ordered):
        adj.add(ordered[idx + 1])
    return adj


def _check_pcb_06_crystal(
    pcb: dict[str, Any],
    segs: list[dict[str, Any]],
    active_ids: list[int],
    rules: _RulesView,
    fb: _FindingBuilder,
) -> None:
    comps = pcb.get("components") or []
    regions = pcb.get("regions") or []

    # Build per-layer track spatial index
    track_grids: dict[int, UniformGrid] = {}
    for idx, s in enumerate(segs):
        ly = s["layer"]
        g = track_grids.setdefault(ly, UniformGrid(100.0))
        hw = s["w_mil"] * 0.5
        g.insert_aabb(idx, min(s["sx"], s["ex"]) - hw, min(s["sy"], s["ey"]) - hw, max(s["sx"], s["ex"]) + hw, max(s["sy"], s["ey"]) + hw)

    margin_mm = rules.ov("crystal_keepout_margin_mm", 2.0 if rules.tier == "strict" else 1.5)
    margin_mil = mm_to_mil(margin_mm)
    check_adj = bool(rules.tb.get("crystal_check_adjacent_layer", rules.tier != "standard"))
    cap_max_dist = float(rules.tb.get("crystal_cap_max_dist_mm", 5.0))
    asym_def = {"standard": 2.5, "precision": 1.5, "strict": 1.0}[rules.tier]
    max_asym_mm = rules.ov("max_crystal_cap_asymmetry_mm", asym_def)
    keepout_strict = bool(rules.tb.get("crystal_require_keepout_region_strict", rules.tier == "strict"))

    for c in comps:
        des = str(c.get("designator") or "").strip()
        fp = f"{c.get('footprint_name') or ''} {c.get('name') or ''}"
        is_xtal = (bool(XTAL_DES_RE.match(des)) and not EDGE_CONN_FP_RE.search(fp)) or bool(XTAL_FP_RE.search(fp))
        if not is_xtal:
            continue
        # Prefer physical pad rotated-envelope union so floating silkscreen designators
        # included by V4.1.126 getPrimitivesBBox([compId]) never inflate the crystal sensitive zone.
        x_box = _comp_pads_bbox(c) or _comp_bbox(c)
        if x_box is None:
            continue
        xcx, xcy = x_box.center
        x_layer = int(c.get("layer") or 1)
        pads = c.get("pads") or []
        xtal_nets = {
            str(p.get("net") or "").strip()
            for p in pads
            if p.get("net") and not _is_gnd_net(p.get("net")) and not _is_power_net(p.get("net"), rules.power_nets)
        }
        xtal_nets_u = {n.upper() for n in xtal_nets}
        has_pwr = any(_is_power_net(p.get("net"), rules.power_nets) for p in pads)
        is_passive_xtal = (len(xtal_nets) == 2 and not has_pwr)

        zone = x_box.expanded(margin_mil)
        adj_layers = _adjacent_copper_layers(pcb, x_layer, active_ids) if check_adj else set()
        check_layers = {x_layer} | adj_layers

        # 6a: Interfering tracks inside sensitive zone (track closest intrusion point to crystal center)
        intrusion_by_key: dict[tuple[str, int], tuple[float, float, float, dict[str, Any]]] = {}
        for ly in sorted(check_layers):
            grid = track_grids.get(ly)
            if grid is None:
                continue
            for tid in grid.query_aabb(zone.min_x, zone.min_y, zone.max_x, zone.max_y):
                s = segs[tid]
                snet = s["net"]
                if _is_gnd_net(snet) or (snet and snet.upper() in xtal_nets_u):
                    continue
                z_exp = zone.expanded(s["w_mil"] * 0.5)
                if seg_intersects_aabb(s["sx"], s["sy"], s["ex"], s["ey"], z_exp.min_x, z_exp.min_y, z_exp.max_x, z_exp.max_y):
                    ix, iy = _closest_pt_on_seg(xcx, xcy, s["sx"], s["sy"], s["ex"], s["ey"])
                    d_center = math.hypot(ix - xcx, iy - xcy)
                    key = (snet or "<UNNAMED>", ly)
                    prev = intrusion_by_key.get(key)
                    if prev is None or d_center < prev[0]:
                        intrusion_by_key[key] = (d_center, ix, iy, s)

        has_intrusion = bool(intrusion_by_key)
        for (inet, ly), (_d_center, ix, iy, s) in intrusion_by_key.items():
            rel = "同层" if ly == x_layer else f"相邻层(L{ly})"
            fb.add(
                rule_id="PCB-06.1",
                status="FAIL",
                severity="ERROR",
                title=f"晶振 {des} 敏区({rel})有干扰线 {inet} 穿行",
                message=f"晶振 {des} 外扩 {margin_mm:.1f}mm 敏感区内（{rel}），检测到非地/非晶振网络 {inet} 走线穿行于 {_fmt_pt(ix, iy)}，易导致起振不良或时钟抖动。",
                designators=[des],
                nets=[inet] if inet != "<UNNAMED>" else [],
                location=_loc(ix, iy, layer=ly, primitive_ids=[s["id"]]),
                measured={"intrusion_layer": ly, "keepout_margin_mm": margin_mm},
                threshold={"crystal_keepout_margin_mm": margin_mm},
                suggestion=f"将干扰线 {inet} 绕离晶振 {des} 外扩 {margin_mm:.1f}mm 敏区，并在晶振下方补充 Keepout 禁布区与完整包地。",
            )

        # 6b: Load capacitor distance & symmetry (passive crystals only)
        if is_passive_xtal:
            net_list = sorted(xtal_nets)
            cap_dists: list[tuple[str, str, float]] = []
            for xn in net_list:
                x_pads = [p for p in pads if str(p.get("net") or "").strip().upper() == xn.upper()]
                best_cap: tuple[str, float] | None = None
                for oc in comps:
                    odes = str(oc.get("designator") or "").strip()
                    if not re.match(r"^C\d+$", odes, re.IGNORECASE):
                        continue
                    opads = oc.get("pads") or []
                    if len(opads) != 2:
                        continue
                    onets = {str(p.get("net") or "").strip().upper() for p in opads}
                    if xn.upper() in onets and any(_is_gnd_net(p.get("net")) for p in opads):
                        cp = next(p for p in opads if str(p.get("net") or "").strip().upper() == xn.upper())
                        d_mm = min(
                            math.hypot(float(cp.get("x_mil", 0.0)) - float(xp.get("x_mil", 0.0)), float(cp.get("y_mil", 0.0)) - float(xp.get("y_mil", 0.0))) * MIL_TO_MM
                            for xp in x_pads
                        )
                        if best_cap is None or d_mm < best_cap[1]:
                            best_cap = (odes, d_mm)
                if best_cap is not None:
                    cap_dists.append((xn, best_cap[0], best_cap[1]))

            xcx, xcy = x_box.center
            if len(cap_dists) < 2:
                fb.add(
                    rule_id="PCB-06.2",
                    status="DOUBT",
                    severity="WARN",
                    title=f"无源晶振 {des} 未匹配全 2 颗负载电容",
                    message=f"晶振 {des}（时钟网 {', '.join(net_list)}）仅找到 {len(cap_dists)} 颗对地负载电容，请核实是否为内置电容谐振器或遗漏。",
                    designators=[des] + [x[1] for x in cap_dists],
                    nets=net_list,
                    location=_loc(xcx, xcy, layer=x_layer, primitive_ids=[str(c.get("primitive_id") or "")]),
                    doubt_reason="无源晶振通常需要 2 颗对称接地负载电容；若为内置负载陶瓷谐振器可忽略。",
                    suggestion="核查晶振手册确认是否需要外部匹配电容。",
                )
            else:
                (_, ca, da), (_, cb, db) = cap_dists[0], cap_dists[1]
                asym = abs(da - db)
                if max(da, db) > cap_max_dist + RULE_EPS_MM:
                    st = "FAIL" if rules.tier in ("precision", "strict") else "DOUBT"
                    fb.add(
                        rule_id="PCB-06.2",
                        status=st,
                        severity="ERROR" if st == "FAIL" else "WARN",
                        title=f"晶振 {des} 负载电容距离偏远 ({max(da, db):.2f}mm)",
                        message=f"晶振 {des} 负载电容 {ca}({da:.2f}mm)、{cb}({db:.2f}mm) 超过阈值 {cap_max_dist:.1f}mm。",
                        designators=[des, ca, cb],
                        nets=net_list,
                        location=_loc(xcx, xcy, layer=x_layer),
                        measured={"cap_a_dist_mm": round(da, 3), "cap_b_dist_mm": round(db, 3)},
                        threshold={"crystal_cap_max_dist_mm": cap_max_dist},
                        doubt_reason="负载电容偏远可能引入额外寄生电容与频偏。" if st == "DOUBT" else None,
                        suggestion=f"将 {ca}、{cb} 紧贴晶振 {des} 引脚对称摆放（<= {cap_max_dist:.1f}mm）。",
                    )
                if rules.tier in ("precision", "strict") and asym > max_asym_mm + RULE_EPS_MM:
                    st = "FAIL" if (rules.tier == "strict" and asym > 2.0 * max_asym_mm) else "DOUBT"
                    fb.add(
                        rule_id="PCB-06.2",
                        status=st,
                        severity="ERROR" if st == "FAIL" else "WARN",
                        title=f"晶振 {des} 负载电容布局不对称 (差 {asym:.2f}mm)",
                        message=f"晶振 {des} 负载电容 {ca}({da:.2f}mm) 与 {cb}({db:.2f}mm) 距离差 {asym:.2f}mm，大于阈值 {max_asym_mm:.1f}mm。",
                        designators=[des, ca, cb],
                        nets=net_list,
                        location=_loc(xcx, xcy, layer=x_layer),
                        measured={"asymmetry_mm": round(asym, 3)},
                        threshold={"max_crystal_cap_asymmetry_mm": max_asym_mm},
                        doubt_reason="两路负载电容寄生参数不对称可能影响起振相位裕度。" if st == "DOUBT" else None,
                        suggestion="调整两颗负载电容至对称位置。",
                    )

        # 6c: Keepout Region check (NO_WIRES=5, NO_FILLS=6, NO_POURS=7, NO_INNER_PLANE=8)
        has_keepout = False
        xcx, xcy = x_box.center
        for reg in regions:
            if int(reg.get("layer") or 0) not in check_layers:
                continue
            rtypes = {int(t) for t in (reg.get("rule_types") or []) if isinstance(t, (int, float, str)) and str(t).isdigit()}
            if not (rtypes & {5, 6, 7, 8}):
                continue
            rbox = BBox.from_dict(reg.get("bbox_mil"))
            chains = discretize_source(reg.get("raw_source"))
            if chains and len(chains[0]) >= 3:
                if point_in_polygon(xcx, xcy, chains[0]):
                    has_keepout = True
                    break
                rbox = BBox.from_points(chains[0])
            if rbox is not None and x_box.area > 0.0 and (rbox.overlap_area(x_box) / x_box.area >= 0.30 or (rbox.min_x <= xcx <= rbox.max_x and rbox.min_y <= xcy <= rbox.max_y)):
                has_keepout = True
                break

        if not has_keepout and not has_intrusion:
            st = "FAIL" if keepout_strict else "DOUBT"
            fb.add(
                rule_id="PCB-06.3",
                status=st,
                severity="ERROR" if st == "FAIL" else "WARN",
                title=f"晶振 {des} 周围未检测到 Keepout 禁布/禁铺铜区",
                message=f"晶振 {des} 位于 {_fmt_pt(xcx, xcy)}，当前虽无干扰线穿行，但未发现对应的 pcb_PrimitiveRegion (NO_WIRES/NO_POURS) 禁布区。",
                designators=[des],
                location=_loc(xcx, xcy, layer=x_layer, primitive_ids=[str(c.get("primitive_id") or "")]),
                doubt_reason="缺少禁布区保护，后续重铺铜或微调布线时易误入晶振敏感区。" if st == "DOUBT" else None,
                suggestion=f"建议在晶振 {des} 同层及相邻层添加 NO_WIRES/NO_POURS 禁布区（外扩 {margin_mm:.1f}mm）。",
            )


# ==============================================================================
# Rule 7 (PCB-07): Silkscreen Overlap, Line Width/Font Height, Hidden Des & SMB
# ==============================================================================


def _check_pcb_07_silkscreen(pcb: dict[str, Any], rules: _RulesView, fb: _FindingBuilder) -> None:
    silk = pcb.get("silkscreen") or {}
    comps = pcb.get("components") or []
    standalone = pcb.get("standalone_pads") or []

    # Build copper & solder-mask PadGeom indices for Top (1,12) and Bottom (2,12)
    pad_entries: list[dict[str, Any]] = []
    top_grid, bot_grid = UniformGrid(100.0), UniformGrid(100.0)

    default_sm_exp_mil = float(rules.tb.get("silk_solder_mask_exp_mil", DEFAULT_SOLDER_MASK_EXP_MIL))

    def _register_pad(p: dict[str, Any], comp_des: str) -> None:
        if p.get("metallization") is False:
            return
        ly = int(p.get("layer") or 0)
        if ly not in (1, 2, 12):
            return
        exp = float(p.get("solder_mask_expansion_mil")) if p.get("solder_mask_expansion_mil") is not None else default_sm_exp_mil
        exp = max(0.0, exp)
        g_cu = build_pad_geom(p, 0.0)
        g_sm = build_pad_geom(p, exp)
        idx = len(pad_entries)
        pad_entries.append(
            {
                "pad": p,
                "des": comp_des,
                "layer": ly,
                "net": str(p.get("net") or "").strip(),
                "is_smd": _is_smd_pad(p),
                "g_cu": g_cu,
                "g_sm": g_sm,
            }
        )
        if ly in (1, 12):
            top_grid.insert_aabb(idx, g_sm.aabb.min_x, g_sm.aabb.min_y, g_sm.aabb.max_x, g_sm.aabb.max_y)
        if ly in (2, 12):
            bot_grid.insert_aabb(idx, g_sm.aabb.min_x, g_sm.aabb.min_y, g_sm.aabb.max_x, g_sm.aabb.max_y)

    for c in comps:
        des = str(c.get("designator") or "?")
        for p in c.get("pads") or []:
            _register_pad(p, des)
    for p in standalone:
        _register_pad(p, "PAD")

    deep_mil = float(rules.tb.get("silk_deep_overlap_mil", 4.0))
    min_lw_mil = max(5.0, rules.ov("min_silk_line_width_mil", 6.0))
    min_fh_mil = max(25.0, rules.ov("min_silk_font_height_mil", 35.0 if rules.tier == "strict" else 32.0))

    # 7a & 7b: Visible silkscreen Attributes + Strings (NEVER getPrimitiveBoardLine!)
    silk_items: list[dict[str, Any]] = []
    for a in silk.get("attributes_visible") or []:
        silk_items.append(a)
    for s in silk.get("strings") or []:
        silk_items.append(s)

    overlap_emitted = 0
    for item in silk_items:
        ly = int(item.get("layer") or 0)
        if ly not in (3, 4):
            continue
        text = str(item.get("text") or "").strip()
        if not text:
            continue
        sbox = BBox.from_dict(item.get("bbox_mil"))
        sx, sy = sbox.center if sbox else (0.0, 0.0)
        loc = _loc(sx, sy, layer=ly, primitive_ids=[str(item.get("primitive_id") or "")])

        # 7b: Line width & font height
        lw = item.get("line_width_mil")
        if lw is not None and float(lw) > 0.0:
            lw_f = float(lw)
            if lw_f < 5.0 - 0.05:
                fb.add(
                    rule_id="PCB-07.3",
                    status="FAIL",
                    severity="ERROR",
                    title=f"丝印 '{text}' 线宽 {lw_f:.1f}mil 低于 5mil 硬底线",
                    message=f"丝印 '{text}'（L{ly}）线宽仅 {lw_f:.2f}mil ({mil_to_mm(lw_f):.3f}mm)，低于嘉立创 5mil 可印底线，易断墨糊字。",
                    location=loc,
                    measured={"silk_line_width_mil": round(lw_f, 2), "silk_line_width_mm": round(mil_to_mm(lw_f), 4)},
                    threshold={"min_silk_line_width_mil": 5.0},
                    suggestion=f"将丝印线宽加粗至 >= {min_lw_mil:.1f}mil ({mil_to_mm(min_lw_mil):.2f}mm)。",
                )
            elif lw_f < min_lw_mil - 0.05:
                st = "FAIL" if rules.tier == "strict" else "DOUBT"
                fb.add(
                    rule_id="PCB-07.3",
                    status=st,
                    severity="ERROR" if st == "FAIL" else "WARN",
                    title=f"丝印 '{text}' 线宽 {lw_f:.1f}mil 低于推荐 {min_lw_mil:.1f}mil",
                    message=f"丝印 '{text}' 线宽 {lw_f:.2f}mil 偏细，清晰度欠佳。",
                    location=loc,
                    measured={"silk_line_width_mil": round(lw_f, 2)},
                    threshold={"min_silk_line_width_mil": min_lw_mil},
                    doubt_reason="丝印线宽介于 5mil 底线与推荐值之间，可能印刷偏淡。" if st == "DOUBT" else None,
                    suggestion=f"建议将丝印线宽调整至 >= {min_lw_mil:.1f}mil。",
                )

        fh = item.get("font_size_mil")
        if fh is not None and float(fh) > 0.0:
            fh_f = float(fh)
            if fh_f < 25.0 - 0.05:
                fb.add(
                    rule_id="PCB-07.3",
                    status="FAIL",
                    severity="ERROR",
                    title=f"丝印 '{text}' 字高 {fh_f:.1f}mil 低于 25mil 极限",
                    message=f"丝印 '{text}'（L{ly}）字高仅 {fh_f:.2f}mil ({mil_to_mm(fh_f):.3f}mm)，肉眼难以辨认。",
                    location=loc,
                    measured={"silk_font_height_mil": round(fh_f, 2), "silk_font_height_mm": round(mil_to_mm(fh_f), 4)},
                    threshold={"min_silk_font_height_mil": 25.0},
                    suggestion=f"将丝印字高增大至 >= {min_fh_mil:.1f}mil。",
                )
            elif fh_f < min_fh_mil - 0.05:
                fb.add(
                    rule_id="PCB-07.3",
                    status="DOUBT",
                    severity="WARN",
                    title=f"丝印 '{text}' 字高 {fh_f:.1f}mil 低于推荐 {min_fh_mil:.1f}mil",
                    message=f"丝印 '{text}' 字高 {fh_f:.2f}mil ({mil_to_mm(fh_f):.3f}mm) 偏小。",
                    location=loc,
                    measured={"silk_font_height_mil": round(fh_f, 2)},
                    threshold={"min_silk_font_height_mil": min_fh_mil},
                    doubt_reason="字高介于 25mil 底线与推荐字高之间，可读性一般。",
                    suggestion=f"建议增大字高至 >= {min_fh_mil:.1f}mil。",
                )

        # 7a: Silkscreen overlapping pad via exact SAT penetration depth
        if sbox is None or overlap_emitted >= 20:
            continue
        pgrid = top_grid if ly == 3 else bot_grid
        best_cu, best_sm, best_pe = 0.0, 0.0, None
        for pidx in pgrid.query_aabb(sbox.min_x, sbox.min_y, sbox.max_x, sbox.max_y):
            pe = pad_entries[pidx]
            d_sm = pad_vs_aabb_overlap_mil(pe["g_sm"], sbox)
            if d_sm <= 0.0:
                continue
            d_cu = pad_vs_aabb_overlap_mil(pe["g_cu"], sbox)
            if (d_cu, d_sm) > (best_cu, best_sm):
                best_cu, best_sm, best_pe = d_cu, d_sm, pe

        if best_pe is not None:
            pad_short = max(min(best_pe["g_cu"].aabb.width, best_pe["g_cu"].aabb.height), 1.0)
            silk_short = max(min(sbox.width, sbox.height), 1.0)
            ratio = best_cu / min(pad_short, silk_short)
            if best_cu >= deep_mil and ratio >= 0.15:
                st = "FAIL" if (rules.tier in ("precision", "strict") or best_cu >= 8.0) else "DOUBT"
                fb.add(
                    rule_id="PCB-07.1",
                    status=st,
                    severity="ERROR" if st == "FAIL" else "WARN",
                    title=f"丝印 '{text}' 深度覆盖焊盘 {best_pe['des']}.{best_pe['pad'].get('pad_number')}",
                    message=f"丝印 '{text}' 在 {_fmt_pt(sx, sy)} 侵入焊盘 {best_pe['des']}.{best_pe['pad'].get('pad_number')} 铜面深度 {best_cu:.2f}mil ({mil_to_mm(best_cu):.3f}mm)，制板时会被削字或污染焊盘。",
                    designators=[best_pe["des"]],
                    location=loc,
                    measured={"copper_overlap_mil": round(best_cu, 2), "copper_overlap_mm": round(mil_to_mm(best_cu), 4)},
                    threshold={"silk_deep_overlap_mil": deep_mil},
                    doubt_reason="常规档下丝印覆盖焊盘，请移动丝印以免字符被切除。" if st == "DOUBT" else None,
                    suggestion=f"将丝印 '{text}' 移离焊盘开窗区。",
                )
                overlap_emitted += 1
            else:
                fb.add(
                    rule_id="PCB-07.2",
                    status="DOUBT",
                    severity="WARN",
                    title=f"丝印 '{text}' 包围盒擦边焊盘 {best_pe['des']}.{best_pe['pad'].get('pad_number')}",
                    message=f"丝印 '{text}' 矩形 BBox 在 {_fmt_pt(sx, sy)} 紧贴/擦边焊盘开窗（开窗重叠 {best_sm:.2f}mil，铜面重叠 {best_cu:.2f}mil），请目视复核。",
                    designators=[best_pe["des"]],
                    location=loc,
                    measured={"mask_overlap_mil": round(best_sm, 2), "copper_overlap_mil": round(best_cu, 2)},
                    threshold={"silk_deep_overlap_mil": deep_mil},
                    doubt_reason="因字符采用轴对齐矩形 BBox 近似，文字空白角可能并无实质覆盖，需目视复核。",
                    suggestion=f"目视核对丝印 '{text}' 与焊盘间距，必要时微调位置。",
                )
                overlap_emitted += 1

    # 7c: Hidden designators on BOM components (with dense array prefix folding for TC-01a 256 LEDs!)
    vis_map = silk.get("designator_visibility_map")
    if isinstance(vis_map, dict) and vis_map:
        hidden_by_prefix: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for c in comps:
            if not c.get("add_into_bom"):
                continue
            if int(c.get("pad_count") or len(c.get("pads") or [])) <= 0:
                continue
            des = str(c.get("designator") or "").strip()
            if not des or rules.match_any_pattern(des, rules.allow_no_silkscreen):
                continue
            pid = str(c.get("primitive_id") or "")
            if not vis_map.get(pid, False):
                m = re.match(r"^([A-Za-z]+)", des)
                prefix = m.group(1).upper() if m else "MISC"
                hidden_by_prefix[prefix].append(c)

        for prefix, hlist in sorted(hidden_by_prefix.items()):
            if len(hlist) >= 10:
                des_all = [str(c.get("designator") or "?") for c in hlist]
                c0 = hlist[0]
                fb.add(
                    rule_id="PCB-07.4",
                    status="DOUBT",
                    severity="WARN",
                    title=f"{len(hlist)} 颗 {prefix}* BOM 器件隐藏了位号丝印（阵列折叠）",
                    message=f"检测到 {len(hlist)} 颗 {prefix}* 入 BOM 器件（如 {des_all[0]}..{des_all[-1]}）位号丝印不可见；若为高密阵列刻意隐藏可忽略，否则建议补显以便手工调试。",
                    designators=des_all[:10],
                    location=_loc(c0.get("x_mil"), c0.get("y_mil"), layer=c0.get("layer")),
                    measured={"hidden_designator_count": len(hlist), "prefix": prefix},
                    doubt_reason="批量隐藏位号不影响 SMT 贴片机（依赖坐标文件），但影响人工焊接与维修定位。",
                    suggestion="若为高密 LED/阻容阵列有意隐藏可保持现状，或将前缀加入 allow_no_silkscreen。",
                )
            else:
                for c in hlist:
                    des = str(c.get("designator") or "?")
                    fb.add(
                        rule_id="PCB-07.4",
                        status="DOUBT",
                        severity="WARN",
                        title=f"BOM 器件 {des} 位号丝印隐藏或缺失",
                        message=f"入 BOM 器件 {des} 在 {_fmt_pt(float(c.get('x_mil', 0.0)), float(c.get('y_mil', 0.0)))} 未显示位号丝印。",
                        designators=[des],
                        location=_loc(c.get("x_mil"), c.get("y_mil"), layer=c.get("layer"), primitive_ids=[str(c.get("primitive_id") or "")]),
                        doubt_reason="隐藏位号丝印会增加手工焊接、返修与调试定位难度。",
                        suggestion=f"在丝印层开启 {des} 位号显示，或若无需丝印将其加入 allow_no_silkscreen。",
                    )

    # 7d: L2/L3 Solder Mask Bridge pad-to-pad edge gap warning (PCB-07.5)
    if rules.tier in ("precision", "strict"):
        smb_floor = 0.20 if rules.n_layers <= 2 else 0.15
        smb_thresh_mm = max(smb_floor, rules.ov("min_solder_mask_bridge_mm", smb_floor))
        smb_thresh_mil = mm_to_mil(smb_thresh_mm)
        smb_hits = 0
        for ly, grid in ((1, top_grid), (2, bot_grid)):
            for i, pe1 in enumerate(pad_entries):
                if not pe1["is_smd"] or pe1["layer"] != ly or smb_hits >= 15:
                    continue
                qbox = pe1["g_cu"].aabb.expanded(smb_thresh_mil + 2.0)
                for j in grid.query_aabb(qbox.min_x, qbox.min_y, qbox.max_x, qbox.max_y):
                    if j <= i:
                        continue
                    pe2 = pad_entries[j]
                    if not pe2["is_smd"] or pe2["layer"] != ly:
                        continue
                    if pe1["net"] and pe1["net"] == pe2["net"]:
                        continue
                    gap_mm = mil_to_mm(pad_to_pad_edge_dist(pe1["g_cu"], pe2["g_cu"]))
                    if 0.001 < gap_mm < smb_thresh_mm - RULE_EPS_MM:
                        mx = (pe1["g_cu"].cx + pe2["g_cu"].cx) * 0.5
                        my = (pe1["g_cu"].cy + pe2["g_cu"].cy) * 0.5
                        st = "FAIL" if rules.tier == "strict" else "DOUBT"
                        fb.add(
                            rule_id="PCB-07.5",
                            status=st,
                            severity="ERROR" if st == "FAIL" else "WARN",
                            title=f"焊盘阻焊桥间距 {gap_mm:.3f}mm 小于 {smb_thresh_mm:.2f}mm",
                            message=f"{pe1['des']}.{pe1['pad'].get('pad_number')} 与 {pe2['des']}.{pe2['pad'].get('pad_number')} 铜边缘距仅 {gap_mm:.3f}mm，低于 {rules.n_layers} 层板阻焊桥下限 {smb_thresh_mm:.2f}mm，易开通窗连锡。",
                            designators=sorted({pe1["des"], pe2["des"]}),
                            location=_loc(mx, my, layer=ly),
                            measured={"pad_edge_gap_mm": round(gap_mm, 4), "pad_edge_gap_mil": round(mm_to_mil(gap_mm), 2)},
                            threshold={"min_solder_mask_bridge_mm": smb_thresh_mm},
                            doubt_reason="焊盘间阻焊桥偏窄可能被板厂开通窗，请核查回流焊防连锡钢网设计。" if st == "DOUBT" else None,
                            suggestion="检查封装焊盘宽度或选择支持 LDI 阻焊桥工艺的板厂选项。",
                        )
                        smb_hits += 1
                        break


# ==============================================================================
# Rule 8 (PCB-08): Schematic-PCB Netlist Consistency & Unrouted Ratlines
# ==============================================================================


def _get_parsed_netlist(snap: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(snap, dict):
        return None
    nl = snap.get("netlist")
    if isinstance(nl, dict) and ("components" in nl or "nets" in nl):
        if nl.get("components") or nl.get("nets"):
            return {"components": nl.get("components") or {}, "nets": nl.get("nets") or {}}
        if isinstance(nl.get("raw_text"), str) and nl["raw_text"].strip():
            return parse_protel2_netlist(nl["raw_text"])
    if isinstance(snap.get("protel2_netlist"), str) and snap["protel2_netlist"].strip():
        return parse_protel2_netlist(snap["protel2_netlist"])
    return None


def _check_pcb_08_netlist_ratlines(
    pcb: dict[str, Any], sch: dict[str, Any] | None, rules: _RulesView, fb: _FindingBuilder
) -> dict[str, Any]:
    """Returns linkage metadata for Native DRC deduplication."""
    link_info: dict[str, Any] = {
        "ratline_findings": [],
        "netlist_checked": False,
        "netlist_fail_findings": [],
        "netlist_non_elec_doubt_findings": [],
    }

    pcb_comps_by_des = {str(c.get("designator") or "").strip(): c for c in (pcb.get("components") or []) if c.get("designator")}
    pcb_nl = _get_parsed_netlist(pcb)
    sch_nl = _get_parsed_netlist(sch)

    # 8a: Dual-end Protel2 Netlist Consistency
    if sch_nl is None:
        if sch is not None:
            fb.add(
                rule_id="PCB-08.1",
                status="DOUBT",
                severity="WARN",
                title="原理图网表缺失，跳过双端网表一致性核查",
                message="传入的 sch_snapshot 不含有效 Protel2 网表，仅执行 PCB 飞线检查。",
                domain="CROSS",
                doubt_reason="缺少原理图网表，无法确认原理图与 PCB 同步一致性。",
                suggestion="使用 --mode audit 采集双端网表进行完整一致性核对。",
            )
    elif pcb_nl is not None:
        link_info["netlist_checked"] = True
        sch_no_pcb = {
            str(c.get("designator") or "").strip()
            for c in ((sch or {}).get("components") or [])
            if c.get("add_into_pcb") is False
        }
        sch_comps = {k: v for k, v in (sch_nl.get("components") or {}).items() if k not in sch_no_pcb}
        pcb_comps_nl = pcb_nl.get("components") or {}

        # Missing in PCB
        for des in sorted(set(sch_comps) - set(pcb_comps_nl)):
            f = fb.add(
                rule_id="PCB-08.1",
                status="FAIL",
                severity="ERROR",
                title=f"原理图器件 {des} 未同步至 PCB",
                message=f"原理图网表存在器件 {des}（封装 {sch_comps[des].get('footprint') or '未知'}），但 PCB 网表中缺失。",
                domain="CROSS",
                designators=[des],
                suggestion="在嘉立创 EDA 中执行 Design -> Update/Convert Schematic to PCB 同步缺失器件。",
            )
            link_info["netlist_fail_findings"].append(f)

        # Extra in PCB (exempt mechanical parts; downgrade 0-pad QR codes like U6 to DOUBT!)
        for des in sorted(set(pcb_comps_nl) - set(sch_comps)):
            pc = pcb_comps_by_des.get(des) or {}
            pad_cnt = int(pc.get("pad_count") if pc.get("pad_count") is not None else len(pc.get("pads") or []))
            add_bom = pc.get("add_into_bom", True)
            is_mech = (
                add_bom is False
                or rules.match_any_pattern(des, rules.mech_designators)
                or (bool(MECH_DES_RE.match(des)) and pad_cnt <= 1)
            )
            loc = _loc(pc.get("x_mil"), pc.get("y_mil"), layer=pc.get("layer"), primitive_ids=[str(pc.get("primitive_id") or "")]) if pc else None
            if is_mech:
                fb.add(
                    rule_id="PCB-08.4",
                    status="PASS",
                    severity="INFO",
                    title=f"PCB 独有机械/标识件 {des} 已自动豁免",
                    message=f"PCB 独有器件 {des} 属于非 BOM 机械孔/定位点或白名单标识件，豁免双端网表差异。",
                    domain="CROSS",
                    designators=[des],
                    location=loc,
                    exempted=True,
                    exemption_reason="非 BOM 机械/标识件或命中 exemptions.non_bom_mechanical_designators",
                    suggestion="无需修改。",
                )
            elif pad_cnt == 0:
                f = fb.add(
                    rule_id="PCB-08.4",
                    status="DOUBT",
                    severity="WARN",
                    title=f"PCB 独有无焊盘器件 {des} ({pc.get('footprint_name') or '标识件'})",
                    message=f"PCB 独有器件 {des}（封装 {pc.get('footprint_name') or pcb_comps_nl[des].get('footprint')}）焊盘数为 0，不影响电气连接，但会触发原生 Import Changes 提示。",
                    domain="CROSS",
                    designators=[des],
                    location=loc,
                    measured={"pad_count": 0},
                    doubt_reason="无焊盘标识件（如嘉立创二维码/Logo）仅位于 PCB 且开启了 addIntoBom，不会导致电路断路但造成网表差异。",
                    suggestion=f"若 {des} 仅为丝印/二维码标识，可将其设为不入 BOM 或加入 non_bom_mechanical_designators。",
                )
                link_info["netlist_non_elec_doubt_findings"].append(f)
            else:
                f = fb.add(
                    rule_id="PCB-08.1",
                    status="FAIL",
                    severity="ERROR",
                    title=f"PCB 多出未在原理图定义的电气器件 {des}",
                    message=f"PCB 网表包含带 {pad_cnt} 颗焊盘的器件 {des}，但原理图网表中不存在。",
                    domain="CROSS",
                    designators=[des],
                    location=loc,
                    measured={"pad_count": pad_cnt},
                    suggestion="核对原理图是否误删器件，或清理 PCB 多余器件并重新同步。",
                )
                link_info["netlist_fail_findings"].append(f)

        # Footprint consistency
        for des in sorted(set(sch_comps) & set(pcb_comps_nl)):
            sfp = str(sch_comps[des].get("footprint") or "").strip()
            pfp = str(pcb_comps_nl[des].get("footprint") or "").strip()
            if sfp and pfp and sfp.lower() != pfp.lower():
                pc = pcb_comps_by_des.get(des) or {}
                f = fb.add(
                    rule_id="PCB-08.2",
                    status="FAIL",
                    severity="ERROR",
                    title=f"器件 {des} 双端封装不一致 ({sfp} ≠ {pfp})",
                    message=f"器件 {des} 在原理图封装为 {sfp}，而在 PCB 中为 {pfp}，存在改封装忘同步风险。",
                    domain="CROSS",
                    designators=[des],
                    location=_loc(pc.get("x_mil"), pc.get("y_mil"), layer=pc.get("layer")) if pc else None,
                    measured={"sch_footprint": sfp, "pcb_footprint": pfp},
                    suggestion="在嘉立创 EDA 中重新同步原理图封装变更至 PCB。",
                )
                link_info["netlist_fail_findings"].append(f)

        # Pin-net topology check: explicit nets exact compare + anonymous auto-nets equivalence-class compare
        common_des = set(sch_comps) & set(pcb_comps_nl)

        def _extract_nets(nl: dict[str, Any]) -> tuple[dict[str, set[tuple[str, str]]], list[frozenset[tuple[str, str]]]]:
            explicit: dict[str, set[tuple[str, str]]] = {}
            anon_groups: list[frozenset[tuple[str, str]]] = []
            for nname, plist in (nl.get("nets") or {}).items():
                pins = {
                    (str(x["designator"]).strip(), str(x["pin_number"]).strip())
                    for x in plist
                    if str(x.get("designator", "")).strip() in common_des
                }
                if len(pins) <= 1:
                    continue
                if AUTO_NET_RE.match(nname.strip()):
                    anon_groups.append(frozenset(pins))
                else:
                    explicit[nname.strip()] = pins
            return (explicit, anon_groups)

        sch_exp, sch_anon = _extract_nets(sch_nl)
        pcb_exp, pcb_anon = _extract_nets(pcb_nl)

        for nname in sorted(set(sch_exp) | set(pcb_exp)):
            sp, pp = sch_exp.get(nname, set()), pcb_exp.get(nname, set())
            if sp != pp:
                only_sch = sorted(f"{d}.{p}" for d, p in sp - pp)
                only_pcb = sorted(f"{d}.{p}" for d, p in pp - sp)
                f = fb.add(
                    rule_id="PCB-08.3",
                    status="FAIL",
                    severity="ERROR",
                    title=f"网络 {nname} 原理图与 PCB 引脚连接不一致",
                    message=f"显式网络 {nname} 双端引脚集合不同：仅原理图含 {only_sch[:6]}，仅 PCB 含 {only_pcb[:6]}。",
                    domain="CROSS",
                    nets=[nname],
                    measured={"only_in_sch": only_sch[:10], "only_in_pcb": only_pcb[:10]},
                    suggestion="执行 Update PCB 同步最新原理图网络变更并重跑 DRC。",
                )
                link_info["netlist_fail_findings"].append(f)

        sch_anon_set, pcb_anon_set = set(sch_anon), set(pcb_anon)
        if sch_anon_set != pcb_anon_set:
            # Verify whether an anonymous net merely got renamed to an explicit net vs true topological split/merge
            sch_exp_sets = set(frozenset(v) for v in sch_exp.values())
            pcb_exp_sets = set(frozenset(v) for v in pcb_exp.values())
            diff_sch = [g for g in sch_anon_set - pcb_anon_set if g not in pcb_exp_sets]
            diff_pcb = [g for g in pcb_anon_set - sch_anon_set if g not in sch_exp_sets]
            for grp in (diff_sch[:5] + diff_pcb[:5]):
                pins_str = sorted(f"{d}.{p}" for d, p in grp)
                f = fb.add(
                    rule_id="PCB-08.3",
                    status="FAIL",
                    severity="ERROR",
                    title="匿名网络连通拓扑在原理图与 PCB 间不一致",
                    message=f"匿名网络引脚连通集 {pins_str[:6]} 在双端网表中未能找到拓扑等价映射（已免疫自动网名重编号）。",
                    domain="CROSS",
                    designators=sorted({d for d, _ in grp})[:10],
                    measured={"pin_group": pins_str[:10]},
                    suggestion="检查原理图与 PCB 是否漏同步改线，执行 Update PCB。",
                )
                link_info["netlist_fail_findings"].append(f)

    # 8b: Unrouted Ratlines (PCB-08.5)
    ratlines = pcb.get("ratlines") or {}
    if ratlines.get("truncated"):
        fb.add(
            rule_id="PCB-08.5",
            status="DOUBT",
            severity="WARN",
            title="未布通飞线列表被分页截断，实际数量可能更多",
            message=f"飞线采集结果标记 truncated=true（已拉取 {len(ratlines.get('items') or [])} / 总计 {ratlines.get('total')} 条）。",
            doubt_reason="飞线分页未完全拉取，需扩大拉取上限复核全部未布通连接。",
            suggestion="先修复已报飞线并重跑完整采集。",
        )

    id_label: dict[str, str] = {}
    for c in pcb.get("components") or []:
        des = str(c.get("designator") or "?")
        for p in c.get("pads") or []:
            id_label[str(p.get("primitive_id") or "")] = f"{des}.{p.get('pad_number')}"
    for v in pcb.get("vias") or []:
        id_label[str(v.get("primitive_id") or "")] = f"Via({v.get('net') or ''})"

    for r in ratlines.get("items") or []:
        net = str(r.get("net") or "").strip()
        sid, eid = str(r.get("start_id") or ""), str(r.get("end_id") or "")
        sx, sy = float(r.get("start_x_mil", 0.0)), float(r.get("start_y_mil", 0.0))
        ex, ey = float(r.get("end_x_mil", 0.0)), float(r.get("end_y_mil", 0.0))
        l_mil = float(r.get("length_mil") if r.get("length_mil") is not None else math.hypot(ex - sx, ey - sy))
        s_lbl = id_label.get(sid, sid or "Start")
        e_lbl = id_label.get(eid, eid or "End")
        f = fb.add(
            rule_id="PCB-08.5",
            status="FAIL",
            severity="ERROR",
            title=f"网络 {net or '未知'} 存在未布通飞线 ({s_lbl} ↔ {e_lbl})",
            message=(
                f"未布通飞线（网络 {net or '未知'}，长 {mil_to_mm(l_mil):.3f}mm / {l_mil:.1f}mil）："
                f"起点 {s_lbl} {_fmt_pt(sx, sy)} ↔ 终点 {e_lbl} {_fmt_pt(ex, ey)}。"
            ),
            nets=[net] if net else [],
            location=_loc(sx, sy, primitive_ids=[str(r.get("primitive_id") or ""), sid, eid]),
            measured={
                "ratline_length_mm": round(mil_to_mm(l_mil), 4),
                "ratline_length_mil": round(l_mil, 2),
                "end_x_mm": round(mil_to_mm(ex), 4),
                "end_y_mm": round(mil_to_mm(ey), 4),
                "end_x_mil": round(ex, 2),
                "end_y_mil": round(ey, 2),
            },
            suggestion=f"在 PCB 中完成 {net or '该网络'} 从 {s_lbl} 到 {e_lbl} 的铜走线或过孔连通。",
        )
        link_info["ratline_findings"].append((r, f))

    return link_info


# ==============================================================================
# Native pcb_Drc.checkDetailed() Fusion & 4 Honest Boundary DOUBT Triggers
# ==============================================================================


def _fuse_native_drc(
    pcb: dict[str, Any], link_info: dict[str, Any], fb: _FindingBuilder
) -> tuple[dict[str, Any], bool]:
    nd = pcb.get("native_drc") or {}
    state = str(nd.get("state") or "notChecked")
    failed_items = int(nd.get("failed_items") or 0)
    violations = nd.get("violations") or []
    total_count = int(nd.get("total_count") if nd.get("total_count") is not None else len(violations))

    incomplete = bool(nd) and bool(
        nd.get("incomplete_result")
        or failed_items > 0
        or state.lower() in ("incomplete", "error", "notchecked")
    )
    if incomplete:
        fb.add(
            rule_id="NATIVE-PCB-INCOMPLETE",
            status="DOUBT",
            severity="ERROR",
            title=f"原生 PCB DRC 未完整完成 (failedItems={failed_items}, state={state})",
            message=f"原生 pcb_Drc.checkDetailed() 状态为 {state}，failedItems={failed_items}（触发 INCOMPLETE_RESULT）；严禁将整板判定为 PASS。",
            source="native_pcb_drc",
            measured={"failed_items": failed_items, "total_count": total_count},
            threshold={"max_failed_items": 0},
            doubt_reason="原生几何 DRC 引擎存在未完成检查项，微米级短路或间距违规可能漏报，须人工在编辑器内核验。",
            suggestion="在嘉立创 EDA 中重新运行完整 DRC 并排查引起检查中断的异常图元。",
        )

    if nd.get("source_api") == "pcb_Drc.check":
        fb.add(
            rule_id="NATIVE-PCB-FALLBACK",
            status="DOUBT",
            severity="WARN",
            title="原生 PCB DRC 降级为旧版 check() 接口，部分违例无精确坐标",
            message="checkDetailed() 不可用，已降级解析 pcb_Drc.check(true,false,true) 分组树。",
            source="native_pcb_drc",
            doubt_reason="旧版 DRC 接口不返回精确坐标，请结合编辑器 DRC 面板定位。",
            suggestion="确认客户端版本 >= V4.1.118 并复查原生 DRC 列表。",
        )

    for v in violations:
        err_type = str(v.get("error_type") or "UNKNOWN").strip()
        rule_name = str(v.get("rule_name") or "").strip()
        gidx = str(v.get("global_index") or "")
        vx = v.get("x_mil")
        vy = v.get("y_mil")
        obj1 = str(v.get("obj1") or "")

        # Deduplicate No Connection against PCB-08.5 ratlines
        if err_type.lower() == "no connection" and link_info["ratline_findings"]:
            matched_f = None
            for r, rf in link_info["ratline_findings"]:
                if obj1 and obj1 in (str(r.get("start_id") or ""), str(r.get("end_id") or "")):
                    matched_f = rf
                    break
                if vx is not None and vy is not None:
                    d1 = math.hypot(float(vx) - float(r.get("start_x_mil", 0.0)), float(vy) - float(r.get("start_y_mil", 0.0)))
                    d2 = math.hypot(float(vx) - float(r.get("end_x_mil", 0.0)), float(vy) - float(r.get("end_y_mil", 0.0)))
                    if min(d1, d2) <= 2.0:
                        matched_f = rf
                        break
            if matched_f is not None:
                linked = matched_f["measured"].setdefault("linked_native_drc_indices", [])
                if gidx and gidx not in linked:
                    linked.append(gidx)
                continue

        # Deduplicate Import Changes / Netlist Error against PCB-08 precise analysis
        if err_type.lower() == "netlist error" or rule_name.lower() == "import changes":
            if link_info["netlist_fail_findings"]:
                target = link_info["netlist_fail_findings"][0]
                linked = target["measured"].setdefault("linked_native_drc_indices", [])
                if gidx:
                    linked.append(gidx)
                continue
            if link_info["netlist_checked"] and link_info["netlist_non_elec_doubt_findings"]:
                # Pure non-electrical PCB-only item (e.g., U6 QR code): link to PCB-08.4 DOUBT instead of false FAIL!
                target = link_info["netlist_non_elec_doubt_findings"][0]
                linked = target["measured"].setdefault("linked_native_drc_indices", [])
                if gidx:
                    linked.append(gidx)
                continue

        norm_err = re.sub(r"[^A-Z0-9]+", "_", err_type.upper()).strip("_") or "VIOLATION"
        layers = v.get("layer_ids") or []
        loc = _loc(
            float(vx) if vx is not None else None,
            float(vy) if vy is not None else None,
            layer=layers[0] if layers else None,
            primitive_ids=[p for p in (obj1, str(v.get("obj2") or "")) if p],
        )
        meas: dict[str, Any] = {}
        if v.get("min_distance_mil") is not None:
            meas["min_distance_mil"] = round(float(v["min_distance_mil"]), 2)
            meas["min_distance_mm"] = round(mil_to_mm(float(v["min_distance_mil"])), 4)
        thresh: dict[str, Any] = {}
        if v.get("clearance_mil") is not None:
            thresh["clearance_mil"] = round(float(v["clearance_mil"]), 2)
            thresh["clearance_mm"] = round(mil_to_mm(float(v["clearance_mil"])), 4)
        if gidx:
            meas["native_global_index"] = gidx

        fb.add(
            rule_id=f"NATIVE-PCB-{norm_err}",
            status="FAIL",
            severity="ERROR",
            title=f"原生 PCB DRC 违例: {err_type} ({rule_name or 'Common'})",
            message=f"原生 DRC [{gidx or '-'}] {err_type}: {v.get('explanation') or rule_name}（对象 {v.get('obj1_type') or obj1}）。",
            source="native_pcb_drc",
            location=loc,
            measured=meas,
            threshold=thresh,
            suggestion="依据精确坐标在嘉立创 EDA 中调整对应铜皮/间距或修复连接。",
        )

    counts = {"total_count": total_count, "failed_items": failed_items, "state": state}
    return (counts, incomplete)


def _build_template_recheck_summary(tr: dict[str, Any]) -> dict[str, Any]:
    """Build compact display-ready summary of pcb_snapshot['template_recheck'] per #39 contract."""
    rd = tr.get("recheck_drc") if isinstance(tr.get("recheck_drc"), dict) else None
    rd_compact = (
        {
            "state": str(rd.get("state") or "unknown"),
            "total_count": int(rd.get("total_count") if rd.get("total_count") is not None else len(rd.get("violations") or [])),
            "failed_items": int(rd.get("failed_items") or 0),
            "incomplete_result": bool(rd.get("incomplete_result", False)),
            "groups": list(rd.get("groups") or []),
        }
        if rd is not None
        else None
    )
    new_viols = list(tr.get("new_violations") or [])
    res_viols = list(tr.get("resolved_violations") or [])
    return {
        "triggered": bool(tr.get("triggered", False)),
        "original_template_name": str(tr.get("original_template_name") or ""),
        "matched_template_name": tr.get("matched_template_name"),
        "available_templates": list(tr.get("available_templates") or []),
        "recheck_executed": bool(tr.get("recheck_executed", False)),
        "recheck_error": tr.get("recheck_error"),
        "sandbox_epcb2_unchanged": bool(tr.get("sandbox_epcb2_unchanged", True)),
        "original_drc_total": int(tr.get("original_drc_total") or 0),
        "recheck_drc": rd_compact,
        "delta_new_count": int(tr.get("delta_new_count") if tr.get("delta_new_count") is not None else len(new_viols)),
        "delta_resolved_count": int(tr.get("delta_resolved_count") if tr.get("delta_resolved_count") is not None else len(res_viols)),
        "new_violations": new_viols,
        "resolved_violations": res_viols,
    }


def _check_honest_boundaries(
    pcb: dict[str, Any],
    segs: list[dict[str, Any]],
    rules: _RulesView,
    fb: _FindingBuilder,
    *,
    outer_oz: float = 1.0,
    inner_oz: float = 0.5,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]], bool]:
    recheck_incomplete = False
    template_recheck_summary: dict[str, Any] | None = None

    # 1. EDA Rule Template Layer-Count Mismatch & Sandbox Auto-Recheck Consumption (#39 / #41)
    rcfg = pcb.get("eda_rule_config") or {}
    tr_raw = pcb.get("template_recheck")
    if isinstance(tr_raw, dict) and (tr_raw.get("triggered") or tr_raw.get("recheck_executed")):
        template_recheck_summary = _build_template_recheck_summary(tr_raw)

    if template_recheck_summary is not None and template_recheck_summary["recheck_executed"]:
        orig_tpl = template_recheck_summary["original_template_name"] or str(rcfg.get("config_name") or "未知模板")
        matched_tpl = str(template_recheck_summary["matched_template_name"] or "匹配模板")
        rd = template_recheck_summary.get("recheck_drc") or {}
        rd_state = str(rd.get("state") or "unknown")
        rd_failed_items = int(rd.get("failed_items") or 0)
        rd_incomplete = bool(rd.get("incomplete_result")) or rd_failed_items > 0 or rd_state.lower() in ("incomplete", "error")
        orig_total = template_recheck_summary["original_drc_total"]
        recheck_total = int(rd.get("total_count") or 0)
        delta_new = template_recheck_summary["delta_new_count"]
        delta_res = template_recheck_summary["delta_resolved_count"]
        sbx_unchanged = template_recheck_summary["sandbox_epcb2_unchanged"]
        new_viols = template_recheck_summary["new_violations"]

        if rd_incomplete:
            recheck_incomplete = True
            fb.add(
                rule_id="PCB-BOUNDARY-RULE-TEMPLATE",
                status="DOUBT",
                severity="ERROR",
                title=f"沙盒切换 {rules.n_layers} 层模板 ({matched_tpl}) 复跑原生 DRC 未完整完成",
                message=(
                    f"已在沙盒内存中切换为 '{matched_tpl}' 复跑原生 DRC，但返回 state={rd_state}, "
                    f"failedItems={rd_failed_items}，无法保证新增违例无遗漏。"
                ),
                measured={
                    "active_copper_layers": rules.n_layers,
                    "original_template_name": orig_tpl,
                    "matched_template_name": matched_tpl,
                    "failed_items": rd_failed_items,
                    "sandbox_epcb2_unchanged": sbx_unchanged,
                },
                doubt_reason="沙盒模板复跑原生 DRC 存在未完成检查项，须在嘉立创 EDA 中切换正确层数模板后人工复跑。",
                suggestion=f"在嘉立创 EDA 中手动切换规则模板至 '{matched_tpl}' 并重跑完整 DRC。",
            )
        elif delta_new == 0:
            fb.add(
                rule_id="PCB-BOUNDARY-RULE-TEMPLATE",
                status="PASS",
                severity="INFO",
                title=f"沙盒自动切换 {rules.n_layers} 层模板 ({matched_tpl}) 复跑原生 DRC 0 新增违例",
                message=(
                    f"原工程挂载规则模板 '{orig_tpl}' 与 {rules.n_layers} 层有效铜层不匹配；"
                    f"工具已在一次性临时沙盒内存中自动切换为 '{matched_tpl}' 复跑原生 checkDetailed()"
                    f"（原生违例 {orig_total} → {recheck_total}，新增 0 项，消除 {delta_res} 项），"
                    f"沙盒 .epcb2 与原工程 SHA-256 均 100% 未改动。"
                ),
                measured={
                    "active_copper_layers": rules.n_layers,
                    "original_template_name": orig_tpl,
                    "matched_template_name": matched_tpl,
                    "original_drc_total": orig_total,
                    "recheck_drc_total": recheck_total,
                    "delta_new_count": 0,
                    "delta_resolved_count": delta_res,
                    "sandbox_epcb2_unchanged": sbx_unchanged,
                },
                suggestion=f"建议在嘉立创 EDA 工程中同步将默认规则模板更新为 '{matched_tpl}' 以便日常设计对齐。",
            )
        else:
            emitted_recheck = 0
            for v in new_viols[:50]:
                err_type = str(v.get("error_type") or "VIOLATION").strip()
                rule_name = str(v.get("rule_name") or matched_tpl).strip()
                gidx = str(v.get("global_index") or "")
                vx, vy = v.get("x_mil"), v.get("y_mil")
                layers = v.get("layer_ids") or []
                obj1 = str(v.get("obj1") or "")
                loc = _loc(
                    float(vx) if vx is not None else None,
                    float(vy) if vy is not None else None,
                    layer=layers[0] if layers else None,
                    primitive_ids=[p for p in (obj1, str(v.get("obj2") or "")) if p],
                )
                meas: dict[str, Any] = {
                    "original_template_name": orig_tpl,
                    "matched_template_name": matched_tpl,
                    "delta_new_count": delta_new,
                    "sandbox_epcb2_unchanged": sbx_unchanged,
                }
                if v.get("min_distance_mil") is not None:
                    meas["min_distance_mil"] = round(float(v["min_distance_mil"]), 2)
                    meas["min_distance_mm"] = round(mil_to_mm(float(v["min_distance_mil"])), 4)
                thresh: dict[str, Any] = {}
                if v.get("clearance_mil") is not None:
                    thresh["clearance_mil"] = round(float(v["clearance_mil"]), 2)
                    thresh["clearance_mm"] = round(mil_to_mm(float(v["clearance_mil"])), 4)
                if gidx:
                    meas["native_global_index"] = gidx
                fb.add(
                    rule_id="PCB-BOUNDARY-RULE-TEMPLATE",
                    status="FAIL",
                    severity="ERROR",
                    title=f"切换 {rules.n_layers} 层模板 ({matched_tpl}) 新增原生 DRC 违例: {err_type} ({rule_name})",
                    message=(
                        f"在临时沙盒切换为 {rules.n_layers} 层工艺模板 '{matched_tpl}' 复跑原生 DRC，"
                        f"相对原模板 '{orig_tpl}' 新增违例 [{gidx or '-'}] {err_type}: "
                        f"{v.get('explanation') or rule_name}（对象 {v.get('obj1_type') or obj1}）。"
                    ),
                    source="native_pcb_drc",
                    location=loc,
                    measured=meas,
                    threshold=thresh,
                    suggestion=f"在嘉立创 EDA 中将规则模板切换为 '{matched_tpl}' 并按精确坐标修复该处工艺违例。",
                )
                emitted_recheck += 1
            if emitted_recheck == 0:
                fb.add(
                    rule_id="PCB-BOUNDARY-RULE-TEMPLATE",
                    status="FAIL",
                    severity="ERROR",
                    title=f"切换 {rules.n_layers} 层模板 ({matched_tpl}) 复跑原生 DRC 新增 {delta_new} 项违例",
                    message=(
                        f"在临时沙盒切换为 '{matched_tpl}' 复跑原生 DRC 后违例数由 {orig_total} 增至 {recheck_total}"
                        f"（新增 {delta_new} 项），原模板 '{orig_tpl}' 掩盖了真实层数工艺违规。"
                    ),
                    source="native_pcb_drc",
                    measured={
                        "original_template_name": orig_tpl,
                        "matched_template_name": matched_tpl,
                        "original_drc_total": orig_total,
                        "recheck_drc_total": recheck_total,
                        "delta_new_count": delta_new,
                        "sandbox_epcb2_unchanged": sbx_unchanged,
                    },
                    suggestion=f"在嘉立创 EDA 中切换至 '{matched_tpl}' 并逐项排查复跑新增的原生 DRC 违例。",
                )
    elif rcfg.get("layer_count_mismatch_warning"):
        recheck_err = template_recheck_summary.get("recheck_error") if template_recheck_summary else None
        extra_note = f"（自动沙盒模板复跑未执行：{recheck_err}）" if recheck_err else ""
        fb.add(
            rule_id="PCB-BOUNDARY-RULE-TEMPLATE",
            status="DOUBT",
            severity="WARN",
            title=f"EDA 规则模板 ({rcfg.get('config_name')}) 与有效铜层数 ({rules.n_layers}L) 不匹配",
            message=f"本板有效铜层数为 {rules.n_layers} 层，但工程挂载的 EDA 规则模板名为 '{rcfg.get('config_name')}'，可能导致原生 DRC 采用错配的线宽/过孔基准。{extra_note}",
            measured={
                "active_copper_layers": rules.n_layers,
                "eda_rule_template": rcfg.get("config_name"),
                "recheck_executed": False,
            },
            doubt_reason="EDA 规则模板层数与实际铜层数不符且未完成沙盒自动切换复跑，需确认原生 DRC 规则配置。",
            suggestion="在嘉立创 EDA 规则管理器中切换至对应层数的嘉立创工艺模板后复跑原生 DRC。",
        )

    # 2. Controlled Impedance Automated Measurement & JLCPCB Stackup Estimation (Honest DOUBT)
    impedance_estimates = estimate_board_impedances(pcb, segs, outer_oz=outer_oz, inner_oz=inner_oz)
    if impedance_estimates:
        all_imp_nets: list[str] = []
        summary_lines: list[str] = []
        formula_parts: list[str] = []
        suggestions: list[str] = []
        in_tol_count = 0
        for est in impedance_estimates:
            for nn in est.get("nets") or []:
                if nn not in all_imp_nets:
                    all_imp_nets.append(nn)
            summary_lines.append(str(est.get("summary_zh") or ""))
            rec_id = est.get("recommended_stackup")
            best_sr = next((sr for sr in (est.get("stackup_results") or []) if sr.get("stackup_id") == rec_id), None)
            if best_sr:
                if best_sr.get("within_tolerance"):
                    in_tol_count += 1
                w_m = est.get("measured_width_mil")
                s_m = est.get("measured_spacing_mil")
                z_e = best_sr.get("estimated_ohm")
                d_p = best_sr.get("delta_pct")
                rw = best_sr.get("recommended_width_mil")
                formula_parts.append(
                    f"{est['pair_or_net']}: W={w_m}mil"
                    + (f", S={s_m}mil" if s_m is not None else "")
                    + f" -> {rec_id} Z_est={z_e}Ω({d_p:+.1f}% vs {est['target_ohm']:.0f}Ω), W_rec={rw}mil"
                    if (z_e is not None and d_p is not None)
                    else f"{est['pair_or_net']}: {rec_id} W_rec={rw}mil"
                )
                suggestions.append(
                    f"{est['pair_or_net']} 推荐选配 {rec_id}（目标 {est['target_ohm']:.0f}Ω 推荐线宽 {rw}mil/{best_sr.get('recommended_width_mm')}mm）"
                )

        first = impedance_estimates[0]
        first_rec = next(
            (sr for sr in (first.get("stackup_results") or []) if sr.get("stackup_id") == first.get("recommended_stackup")),
            {},
        )
        fb.add(
            rule_id="PCB-BOUNDARY-IMPEDANCE",
            status="DOUBT",
            severity="WARN",
            title=f"高速/差分阻抗自动测量估算完成（共 {len(impedance_estimates)} 组，待下单叠层复核）",
            message="；".join(s for s in summary_lines[:4] if s),
            nets=all_imp_nets[:12],
            measured={
                "estimated_target_count": len(impedance_estimates),
                "within_tolerance_count": in_tol_count,
                "primary_target": first.get("pair_or_net"),
                "measured_width_mil": first.get("measured_width_mil"),
                "measured_width_mm": first.get("measured_width_mm"),
                "measured_spacing_mil": first.get("measured_spacing_mil"),
                "measured_spacing_mm": first.get("measured_spacing_mm"),
                "length_skew_mm": first.get("length_skew_mm"),
                "ref_plane_status": first.get("ref_plane_status"),
                "recommended_stackup": first.get("recommended_stackup"),
                "estimated_ohm": first_rec.get("estimated_ohm"),
                "delta_pct": first_rec.get("delta_pct"),
            },
            threshold={
                "target_ohm": first.get("target_ohm"),
                "tolerance_pct": first.get("tolerance_pct"),
                "recommended_width_mil": first_rec.get("recommended_width_mil"),
                "recommended_width_mm": first_rec.get("recommended_width_mm"),
            },
            formula_evidence=" | ".join(formula_parts[:4]),
            doubt_reason=IMPEDANCE_DISCLAIMER_ZH,
            suggestion="；".join(suggestions[:3]) + "；并在嘉立创下单页勾选受控阻抗及对应叠层由厂内 2D 场解算最终确认。",
        )
    else:
        hs = pcb.get("high_speed_features") or {}
        diff_pairs = hs.get("differential_pairs") or []
        hs_nets: set[str] = set()
        for dp in diff_pairs:
            if isinstance(dp, dict):
                for k in ("name", "positiveNet", "negativeNet"):
                    if dp.get(k):
                        hs_nets.add(str(dp[k]))
        for n in pcb.get("nets") or []:
            nn = str(n.get("net") or "").strip() if isinstance(n, dict) else str(n).strip()
            if nn and HIGHSPEED_NET_RE.search(nn):
                hs_nets.add(nn)
        for s in segs:
            if s["net"] and HIGHSPEED_NET_RE.search(s["net"]):
                hs_nets.add(s["net"])

        if diff_pairs or hs_nets:
            sample_widths = sorted({round(s["w_mil"], 2) for s in segs if s["net"] in hs_nets and s["w_mil"] > 0.0})[:6]
            fb.add(
                rule_id="PCB-BOUNDARY-IMPEDANCE",
                status="DOUBT",
                severity="WARN",
                title="检测到高速/差分网络，受控阻抗需人工叠层复核",
                message=(
                    f"检出差分对 {len(diff_pairs)} 组、高速/差分特征网络 {sorted(hs_nets)[:8]}"
                    + (f"（实测线宽 {sample_widths} mil）" if sample_widths else "")
                    + "；纯静态只读快照不执行参考平面跨分割与压合 PP 介质场解算。"
                ),
                nets=sorted(hs_nets)[:12],
                measured={"diff_pair_count": len(diff_pairs), "high_speed_net_count": len(hs_nets)},
                doubt_reason=IMPEDANCE_DISCLAIMER_ZH,
                suggestion="请按嘉立创对应层数标准阻抗叠层（如 4 层 JLC04161H-7628）在嘉立创阻抗计算器核验线宽线距与参考平面完整性。",
            )

    # 3. 3D Mechanical Interference Honest DOUBT Trigger (2D overlap + tall parts)
    comps = pcb.get("components") or []
    comp_boxes: list[tuple[dict[str, Any], BBox]] = []
    for c in comps:
        if int(c.get("pad_count") or len(c.get("pads") or [])) <= 0:
            continue
        box = _comp_bbox(c)
        if box is not None and box.area > 0.0:
            comp_boxes.append((c, box))

    # Grid search same-side 2D BBox overlaps > 15% and tall parts within < 1.5mm
    overlap_pairs: list[str] = []
    tall_pairs: list[str] = []
    tall_margin_mil = mm_to_mil(1.5)
    cgrid: dict[int, UniformGrid] = {1: UniformGrid(200.0), 2: UniformGrid(200.0)}
    for idx, (c, box) in enumerate(comp_boxes):
        ly = int(c.get("layer") or 1)
        if ly in cgrid:
            cgrid[ly].insert_aabb(idx, box.min_x, box.min_y, box.max_x, box.max_y)

    for i, (c1, b1) in enumerate(comp_boxes):
        ly = int(c1.get("layer") or 1)
        if ly not in cgrid:
            continue
        des1 = str(c1.get("designator") or "?")
        fp1 = f"{c1.get('footprint_name') or ''} {c1.get('name') or ''}"
        is_tall1 = bool(TALL_PART_RE.search(fp1))
        q = b1.expanded(tall_margin_mil if is_tall1 else 0.0)
        for j in cgrid[ly].query_aabb(q.min_x, q.min_y, q.max_x, q.max_y):
            if j <= i:
                continue
            c2, b2 = comp_boxes[j]
            des2 = str(c2.get("designator") or "?")
            ov_area = b1.overlap_area(b2)
            if ov_area > 0.0 and ov_area / min(b1.area, b2.area) > 0.15:
                overlap_pairs.append(f"{des1}↔{des2}")
            elif is_tall1 or bool(TALL_PART_RE.search(f"{c2.get('footprint_name') or ''} {c2.get('name') or ''}")):
                dx = max(b1.min_x - b2.max_x, 0.0, b2.min_x - b1.max_x)
                dy = max(b1.min_y - b2.max_y, 0.0, b2.min_y - b1.max_y)
                if math.hypot(dx, dy) < tall_margin_mil and len(tall_pairs) < 8:
                    tall_pairs.append(f"{des1}↔{des2}")

    if overlap_pairs or tall_pairs:
        fb.add(
            rule_id="PCB-BOUNDARY-3D",
            status="DOUBT",
            severity="WARN",
            title="检测到器件2D重叠或高件紧邻，3D干涉需人工复核",
            message=(
                (f"同面 2D 包围盒重叠(>15%): {', '.join(overlap_pairs[:6])}；" if overlap_pairs else "")
                + (f"高件近邻(<1.5mm): {', '.join(tall_pairs[:6])}；" if tall_pairs else "")
                + "因 V4.1.126 API 不返回 courtyardBBox/model3DBBox，无法判定真实 3D 实体碰撞。"
            ),
            measured={"overlap_pair_count": len(overlap_pairs), "tall_neighbor_count": len(tall_pairs)},
            doubt_reason="官方 API 当前不返回 3D 高度包围盒，本工具仅做 2D 初筛，绝不宣称无 3D 干涉。",
            suggestion="在嘉立创 EDA 3D 视图或导出 STEP 模型人工核查装配与结构干涉。",
        )

    # 4. Thermal Dissipation Honest DOUBT Trigger
    for c in comps:
        des = str(c.get("designator") or "?")
        fp = str(c.get("footprint_name") or "")
        name = str(c.get("name") or "")
        info = f"{fp} {name} {(c.get('other_property') or {}).get('Manufacturer Part') or ''}"
        is_ldo = bool(LDO_THERMAL_RE.search(info))
        is_pwr_pkg = bool(POWER_PKG_RE.search(fp))
        if not (is_ldo or is_pwr_pkg):
            continue

        # Estimate LDO dissipation P = (Vin - Vout) * I_out if rail voltages & current available
        pad_nets = {str(p.get("net") or "").strip().upper() for p in (c.get("pads") or []) if p.get("net") and not _is_gnd_net(p.get("net"))}
        rail_volts: list[tuple[str, float, float | None]] = []
        for nu in pad_nets:
            decl = rules.power_nets.get(nu)
            v_val = float(decl["voltage_v"]) if (decl and decl.get("voltage_v") is not None) else _infer_voltage_from_net(nu)
            i_val = float(decl["max_current_a"]) if (decl and decl.get("max_current_a") is not None) else None
            if v_val is not None:
                rail_volts.append((nu, v_val, i_val))

        est_p_w: float | None = None
        if len(rail_volts) >= 2:
            rail_volts.sort(key=lambda x: x[1])
            v_out_net, v_out, i_out = rail_volts[0]
            _, v_in, _ = rail_volts[-1]
            if v_in > v_out and i_out is not None:
                est_p_w = (v_in - v_out) * i_out

        loc = _loc(c.get("x_mil"), c.get("y_mil"), layer=c.get("layer"), primitive_ids=[str(c.get("primitive_id") or "")])
        if est_p_w is not None and est_p_w > 0.5:
            fb.add(
                rule_id="PCB-BOUNDARY-THERMAL",
                status="DOUBT",
                severity="WARN",
                title=f"功率/稳压器件 {des} 估算热耗散 {est_p_w:.2f}W > 0.5W",
                message=f"器件 {des}（{fp or name}）按压差×电流粗算静态功耗约 {est_p_w:.2f}W，超过 0.5W 散热关注线；本工具不做热仿真与结温计算。",
                designators=[des],
                location=loc,
                measured={"estimated_power_w": round(est_p_w, 3)},
                threshold={"thermal_review_power_w": 0.5},
                formula_evidence=f"P = (V_in - V_out) * I = {est_p_w:.3f} W",
                doubt_reason="线性稳压器/功率件耗散功率超 0.5W，需人工核算散热铜皮面积与导热过孔阵。",
                suggestion=f"核查 {des} 封装热阻与散热铜皮面积，必要时增加导热过孔或改用 DC-DC 降压。",
            )
        elif is_ldo and is_pwr_pkg and est_p_w is None:
            fb.add(
                rule_id="PCB-BOUNDARY-THERMAL",
                status="DOUBT",
                severity="WARN",
                title=f"功率封装 LDO {des} ({fp}) 负载电流未声明，需核查散热",
                message=f"检测到功率封装线性稳压器 {des}（{name} / {fp}），因缺少输出电流声明无法估算热耗散。",
                designators=[des],
                location=loc,
                doubt_reason="未声明负载电流且本工具不做热仿真，需人工确认温升安全。",
                suggestion="在 power_nets 声明输出轨电流并核查散热铜皮设计。",
            )

    return (template_recheck_summary, impedance_estimates, recheck_incomplete)


# ==============================================================================
# Public Entry Point (Locked Contract #21 + #39 Upgrade)
# ==============================================================================


def run_pcb_enhanced_drc(
    pcb_snapshot: dict[str, Any],
    effective_rules: dict[str, Any],
    *,
    sch_snapshot: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run all 8 deterministic read-only PCB rules, native DRC fusion, and honest boundaries.

    Returns:
        ``{"findings": list[dict], "native_pcb_drc_counts": dict, "incomplete_result": bool,
        "template_recheck_summary": dict | None, "impedance_estimates": list[dict]}``
    """
    meta = pcb_snapshot.get("metadata") if isinstance(pcb_snapshot, dict) else None
    if isinstance(meta, dict) and meta.get("has_pcb") is False:
        return {
            "findings": [],
            "native_pcb_drc_counts": {"total_count": 0, "failed_items": 0, "state": "no_pcb"},
            "incomplete_result": False,
            "template_recheck_summary": None,
            "impedance_estimates": [],
        }

    layers_info = pcb_snapshot.get("layers") or {}
    active_ids = [int(i) for i in (layers_info.get("active_copper_ids") or [])]
    if not active_ids and layers_info.get("active_copper_layers"):
        active_ids = [int(ly["id"]) for ly in layers_info["active_copper_layers"] if ly.get("id") is not None]
    n_layers = int(layers_info.get("active_copper_count") or len(active_ids) or 2)

    rules = _RulesView(effective_rules, n_layers)
    fb = _FindingBuilder()

    segs = _collect_copper_segments(pcb_snapshot, set(active_ids))
    outline = reconstruct_board_outline(pcb_snapshot.get("board_outline"), pcb_snapshot.get("fills"))

    _check_pcb_01_smt_line(pcb_snapshot, rules, fb)
    outer_oz, inner_oz = _check_pcb_02_ipc2221_power(pcb_snapshot, segs, rules, fb)
    _check_pcb_03_vias(pcb_snapshot, rules, fb)
    _check_pcb_04_outline_edge(pcb_snapshot, segs, outline, rules, fb)
    _check_pcb_05_decoupling(pcb_snapshot, sch_snapshot, rules, fb)
    _check_pcb_06_crystal(pcb_snapshot, segs, active_ids, rules, fb)
    _check_pcb_07_silkscreen(pcb_snapshot, rules, fb)
    link_info = _check_pcb_08_netlist_ratlines(pcb_snapshot, sch_snapshot, rules, fb)

    native_counts, incomplete_result = _fuse_native_drc(pcb_snapshot, link_info, fb)
    tpl_summary, imp_estimates, recheck_inc = _check_honest_boundaries(
        pcb_snapshot, segs, rules, fb, outer_oz=outer_oz, inner_oz=inner_oz
    )

    return {
        "findings": fb.findings,
        "native_pcb_drc_counts": native_counts,
        "incomplete_result": bool(incomplete_result or recheck_inc),
        "template_recheck_summary": tpl_summary,
        "impedance_estimates": imp_estimates,
    }
