"""原理图烧板坑确定性预检与白名单安全自修计划生成器（仅用 Python 标准库）。

严格对齐模块一终审契约（00_review_and_synthesis.md / 02_sch_drc_and_autofix.md）：
- 公共入口: run_sch_precheck(sch_snapshot, effective_rules, *, kb_path=None)
  返回 {"findings": list[dict], "fix_plan": dict, "native_sch_drc_counts": dict}
- 零外部重依赖、严禁调用 lceda-pro.exe、严禁向 update.properties 写入 9 个保留键。
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_KB_PATH = Path(__file__).resolve().parent.parent / "data" / "sch_rules_kb.json"
DEFAULT_SYS_LIB_UUID = "0819f05c4eef4c71ace90d822a990e87"

RESERVED_EDA_KEYS: frozenset[str] = frozenset(
    {
        "Symbol",
        "SymbolName",
        "Device",
        "DeviceName",
        "Devices",
        "Footprint",
        "FootprintName",
        "Footprints",
        "Unique ID",
    }
)
ALLOWED_FIX_OPS: frozenset[str] = frozenset(
    {
        "replace_component",
        "update_component_property",
        "rename_net",
        "swap_net_pair",
        "set_no_connect",
    }
)

# 3 档默认原理图阈值（与 04_rules_tiering_skill_and_tests.md §2.3 1:1 锁定）
TIER_SCH_DEFAULTS: dict[str, dict[str, float]] = {
    "standard": {
        "min_cap_voltage_derating_ratio": 1.5,
        "max_resistor_power_ratio": 0.70,
        "dcdc_vout_tol_pct": 3.0,
        "typec_cc_tol_pct": 5.0,
        "i2c_pullup_min_ohm": 1000.0,
        "i2c_pullup_max_ohm": 20000.0,
    },
    "precision": {
        "min_cap_voltage_derating_ratio": 1.8,
        "max_resistor_power_ratio": 0.60,
        "dcdc_vout_tol_pct": 2.0,
        "typec_cc_tol_pct": 5.0,
        "i2c_pullup_min_ohm": 1500.0,
        "i2c_pullup_max_ohm": 10000.0,
    },
    "strict": {
        "min_cap_voltage_derating_ratio": 2.0,
        "max_resistor_power_ratio": 0.50,
        "dcdc_vout_tol_pct": 2.0,
        "typec_cc_tol_pct": 2.0,
        "i2c_pullup_min_ohm": 1500.0,
        "i2c_pullup_max_ohm": 4700.0,
    },
}

_GROUND_RE = re.compile(
    r"^(?:[ADPCS]?GND\d*|GND_[A-Z0-9_]+|VSS[AD]?\d*|[AD]VSS|0V|COM|CHASSIS_GND)$",
    re.IGNORECASE,
)
_ANON_NET_RE = re.compile(r"^(?:NET\$\d+|\$N\d+|N\d{4,}|U\d+_\d+)$", re.IGNORECASE)
_GENERIC_PWR_RE = re.compile(
    r"^(?:VCC|VDD|VIN|VBAT|V_BAT|BAT\+?|PWR|PWR_IN|SYS_PWR|V_SYS|VSYS|VMAIN)$",
    re.IGNORECASE,
)
_MCU_FAMILY_RE = re.compile(
    r"(?:STM32|GD32|CH32|AT32|ESP32|RP2040|NRF52|ATMEGA|MSP430|MM32|HC32)",
    re.IGNORECASE,
)
_CH340_RE = re.compile(r"\b(CH340[GCNEBKT]|CH341[AT])\b", re.IGNORECASE)
_UART_TX_RE = re.compile(
    r"^(?:(?:U(?:S)?ART\d*|DBG|DEBUG|MCU|BT|WIFI|GPS|CH340|CP210\d|FT232)[_\-]?)?(?:TXD?\d*|SOUT)$",
    re.IGNORECASE,
)
_UART_RX_RE = re.compile(
    r"^(?:(?:U(?:S)?ART\d*|DBG|DEBUG|MCU|BT|WIFI|GPS|CH340|CP210\d|FT232)[_\-]?)?(?:RXD?\d*|SIN)$",
    re.IGNORECASE,
)
_UART_NET_HINT_RE = re.compile(r"(?:UART|USART|TXD?|RXD?|DBG_TX|DBG_RX|RS232|TTL)", re.IGNORECASE)
_I2C_NET_RE = re.compile(
    r"^(?:(.*?)[_\-])?(?:I2C(\d*)[_\-]|IIC(\d*)[_\-])?(SDA|SCL)(\d*)(?:[_\-].*)?$",
    re.IGNORECASE,
)
_FB_PIN_RE = re.compile(r"^(?:FB|VFB|ADJ|FEEDBACK|VSENSE)$", re.IGNORECASE)
_VOUT_PIN_RE = re.compile(r"^(?:V?OUT|VO|SW|LX|PH)$", re.IGNORECASE)
_PWR_PIN_RE = re.compile(r"^(?:VDD|VDDA|VDDD|VDDIO|VBAT|AVDD|DVDD|VCC)\d*$", re.IGNORECASE)
_GND_PIN_RE = re.compile(r"^(?:VSS|VSSA|VSSD|AVSS|DVSS|GND|AGND|DGND|PGND|EP|EPAD)\d*$", re.IGNORECASE)
_RESET_PIN_RE = re.compile(r"^(?:N?RST|RESET|EN|CHIP_PU|RUN)$", re.IGNORECASE)
_XTAL_PIN_RE = re.compile(r"^(?:OSC_?IN|OSC_?OUT|OSC32_?IN|OSC32_?OUT|XI|XO|XTAL\d*)$", re.IGNORECASE)


# ==============================================================================
# 一、知识库加载与 SI 工程数值归一化器
# ==============================================================================


def load_kb(kb_path: Path | None = None) -> dict[str, Any]:
    path = Path(kb_path) if kb_path else DEFAULT_KB_PATH
    return json.loads(path.read_text(encoding="utf-8"))


def _split_pin_tokens(pin_name: str) -> list[str]:
    return [t.strip() for t in re.split(r"[/|,\s]+", pin_name or "") if t.strip()]


def parse_resistance_ohm(text: str | None, *, allow_eia_code: bool = False) -> float | None:
    """解析工程阻值（Ω）：先区分小写 m 毫欧与大写 M 兆欧，再处理 RKM 与可选 EIA 码。"""
    if not text:
        return None
    s = str(text).strip().replace("\u2126", "Ω").replace("Ohm", "Ω").replace("ohm", "Ω").replace("OHM", "Ω")
    # 1. 标准带单位（先区分 m 与 M/MEG）
    m = re.search(
        r"(?<![A-Za-z0-9.])(\d+(?:\.\d+)?)\s*(mΩ|mR|MΩ|MEG|M|kΩ|KΩ|k|K|Ω|R)(?![A-Za-z0-9])",
        s,
    )
    if m:
        val, unit = float(m.group(1)), m.group(2)
        if unit in ("mΩ", "mR"):
            return val * 1e-3
        if unit in ("MΩ", "MEG", "M"):
            return val * 1e6
        if unit in ("kΩ", "KΩ", "k", "K"):
            return val * 1e3
        return val
    # 2. 欧洲 RKM 记法（5K1 / 4R7 / R05 / 1M2）
    m_rkm = re.search(r"(?<![A-Za-z0-9.])(\d*)([RrKkMm])(\d+)(?![A-Za-z0-9])", s)
    if m_rkm:
        lead, sym, tail = m_rkm.group(1) or "0", m_rkm.group(2), m_rkm.group(3)
        val = float(f"{lead}.{tail}")
        if sym in ("k", "K"):
            return val * 1e3
        if sym == "M":
            return val * 1e6
        if sym == "m":
            return val * 1e-3
        return val
    # 3. 无单位纯数字 EIA 3/4 位码（防把 500Ω 误当 50Ω）
    if allow_eia_code and re.fullmatch(r"\d{3,4}", s):
        sig, exp = int(s[:-1]), int(s[-1])
        return float(sig * (10**exp))
    return None


def parse_capacitance_f(text: str | None, *, allow_eia_code: bool = False) -> float | None:
    """解析工程容值（F），兼容 µ/μ、RKM（4n7/0u1）与 3 位 EIA 码（104->100nF）。"""
    if not text:
        return None
    s = str(text).strip().replace("\u00b5", "u").replace("\u03bc", "u")
    m = re.search(r"(?<![A-Za-z0-9.])(\d+(?:\.\d+)?)\s*(pF|nF|uF|mF|p|n|u)(?![A-Za-z0-9])", s, re.IGNORECASE)
    if m:
        val, u = float(m.group(1)), m.group(2).lower()
        scale = {"pf": 1e-12, "p": 1e-12, "nf": 1e-9, "n": 1e-9, "uf": 1e-6, "u": 1e-6, "mf": 1e-3}[u]
        return val * scale
    m_rkm = re.search(r"(?<![A-Za-z0-9.])(\d*)([pnuPNU])(\d+)(?![A-Za-z0-9])", s)
    if m_rkm:
        lead, sym, tail = m_rkm.group(1) or "0", m_rkm.group(2).lower(), m_rkm.group(3)
        scale = {"p": 1e-12, "n": 1e-9, "u": 1e-6}[sym]
        return float(f"{lead}.{tail}") * scale
    if allow_eia_code and re.fullmatch(r"\d{3}", s):
        return float(int(s[:2]) * (10 ** int(s[2]))) * 1e-12
    return None


def parse_voltage_v(text: str | None) -> float | None:
    if not text:
        return None
    m = re.search(r"(?<![A-Za-z0-9.])(\d+(?:\.\d+)?)\s*(?:WVDC|VDC|VAC|V)(?![A-Za-z0-9])", str(text), re.IGNORECASE)
    return float(m.group(1)) if m else None


def parse_power_w(text: str | None) -> float | None:
    if not text:
        return None
    s = str(text).strip()
    mf = re.search(r"(\d+)\s*/\s*(\d+)\s*W\b", s, re.IGNORECASE)
    if mf and int(mf.group(2)) > 0:
        return float(mf.group(1)) / float(mf.group(2))
    m = re.search(r"(\d+(?:\.\d+)?)\s*(mW|W)\b", s, re.IGNORECASE)
    if m:
        val = float(m.group(1))
        return val * 1e-3 if m.group(2).lower() == "mw" else val
    return None


def parse_tolerance_pct(text: str | None) -> float | None:
    if not text:
        return None
    m = re.search(r"[±+\-]?\s*(\d+(?:\.\d+)?)\s*%", str(text))
    return float(m.group(1)) if m else None


def normalize_package(fp_raw: str | None, kb: dict[str, Any]) -> str | None:
    """将常见嘉立创/EasyEDA 封装名归一为英制 SMD 代码，防公制 0603(0201) 混淆。"""
    if not fp_raw:
        return None
    s = str(fp_raw).strip().upper()
    for pkg, spec in kb.get("package_specs", {}).items():
        dim = str(spec.get("metric_dim", "")).upper()
        if dim and dim in s:
            return pkg
    m = re.search(r"(?:^|[^0-9])(?:R|C|L|F)?(0201|0402|0603|0805|1206|1210|2010|2512)(?:$|[^0-9])", s)
    return m.group(1) if m else None


def normalize_ic_package_family(fp_raw: str | None) -> str | None:
    if not fp_raw:
        return None
    s = str(fp_raw).strip().upper()
    for pat, fam in (
        (r"(?:SOIC|SOP|SO)[-_]?14(?![0-9A-Za-z])", "SOIC-14"),
        (r"TSSOP[-_]?14(?![0-9A-Za-z])", "TSSOP-14"),
        (r"DIP[-_]?14(?![0-9A-Za-z])", "DIP-14"),
        (r"LQFP[-_]?(\d+)", "LQFP-\\1"),
        (r"QFN[-_]?(\d+)", "QFN-\\1"),
        (r"SOT[-_]?23[-_]?(\d+)", "SOT-23-\\1"),
        (r"SOT[-_]?223", "SOT-223"),
    ):
        m = re.search(pat, s)
        if m:
            return re.sub(pat, fam, m.group(0))
    return s


# ==============================================================================
# 二、Protel2 网表解析、三源融合二分图与导线几何岛构建
# ==============================================================================


def parse_protel2_netlist(raw_text: str) -> dict[str, Any]:
    """轻量零依赖解析 PROTEL NETLIST 2.0 文本，支持去尾空格与含连字符位号防呆。"""
    lines = [ln.rstrip("\r\n") for ln in (raw_text or "").splitlines()]
    components: dict[str, dict[str, str]] = {}
    nets: dict[str, list[dict[str, str]]] = {}
    i, n = 0, len(lines)
    while i < n:
        tok = lines[i].strip()
        if tok == "[":
            block: dict[str, str] = {}
            i += 1
            while i < n and lines[i].strip() != "]":
                k = lines[i].strip()
                v = lines[i + 1].strip() if i + 1 < n and lines[i + 1].strip() != "]" else ""
                block[k] = v
                i += 2
            des = block.get("DESIGNATOR") or block.get("Designator") or ""
            if des:
                components[des] = {
                    "footprint": block.get("FOOTPRINT") or block.get("Footprint") or "",
                    "parttype": block.get("PARTTYPE") or "",
                    "description": block.get("DESCRIPTION") or "",
                    "value": block.get("Name") or block.get("Value") or "",
                    "supplier_part": block.get("Supplier Part") or "",
                    "manufacturer_part": block.get("Manufacturer Part") or block.get("PARTTYPE") or "",
                    "add_into_bom": block.get("Add into BOM", "yes"),
                }
        elif tok == "(":
            i += 1
            if i < n and lines[i].strip() != ")":
                net_name = lines[i].strip()
                i += 1
                endpoints: list[dict[str, str]] = []
                while i < n and lines[i].strip() != ")":
                    entry = lines[i].strip()
                    if entry:
                        first_tok = entry.split()[0]
                        if "-" in first_tok:
                            des, pnum = _split_protel_pin_ref(first_tok, components)
                            endpoints.append({"designator": des, "pin_number": pnum})
                    i += 1
                if net_name:
                    nets.setdefault(net_name, []).extend(endpoints)
        i += 1
    return {"components": components, "nets": nets}


def _split_protel_pin_ref(entry: str, known_comps: dict[str, Any]) -> tuple[str, str]:
    des, pnum = entry.rsplit("-", 1)
    if not known_comps or des in known_comps:
        return des, pnum
    best = ""
    for cand in known_comps:
        if entry.startswith(cand + "-") and len(cand) > len(best):
            best = cand
    if best:
        return best, entry[len(best) + 1 :]
    return des, pnum


def _parse_desc_kv(desc: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for seg in re.split(r"[;；]", desc or ""):
        if ":" in seg or "：" in seg:
            k, v = re.split(r"[:：]", seg, maxsplit=1)
            out[k.strip()] = v.strip()
    return out


@dataclass
class PinNode:
    primitive_id: str
    designator: str
    pin_number: str
    pin_name: str
    no_connected: bool
    page_uuid: str
    x_10mil: float | None = None
    y_10mil: float | None = None
    net: str | None = None


@dataclass
class CompNode:
    primitive_id: str
    unique_id: str
    designator: str
    schematic_name: str
    page_name: str
    page_uuid: str
    name: str
    mpn: str
    supplier_id: str
    footprint_raw: str
    footprint_norm: str | None
    value_raw: str
    add_into_bom: bool
    other_property: dict[str, Any]
    pins: dict[str, PinNode] = field(default_factory=dict)
    resistance_ohm: float | None = None
    capacitance_f: float | None = None
    rated_voltage_v: float | None = None
    rated_power_w: float | None = None
    power_source: str = "MISSING"
    max_working_voltage_v: float | None = None
    tolerance_pct: float | None = None
    description: str = ""

    @property
    def is_resistor(self) -> bool:
        return bool(re.match(r"^(?:R|RN)\d+", self.designator, re.IGNORECASE))

    @property
    def is_capacitor(self) -> bool:
        return bool(re.match(r"^C\d+", self.designator, re.IGNORECASE))

    @property
    def is_inductor(self) -> bool:
        return bool(re.match(r"^(?:L|FB)\d+", self.designator, re.IGNORECASE))

    @property
    def is_fuse(self) -> bool:
        return bool(re.match(r"^F\d+", self.designator, re.IGNORECASE))

    @property
    def is_diode_or_led(self) -> bool:
        return bool(re.match(r"^(?:LED|D)\d+", self.designator, re.IGNORECASE))

    @property
    def is_connector(self) -> bool:
        return bool(re.match(r"^(?:J|USB|CN|P|H|CON)\d*", self.designator, re.IGNORECASE))

    @property
    def is_ic(self) -> bool:
        return bool(re.match(r"^(?:U|IC)\d+", self.designator, re.IGNORECASE))

    @property
    def full_ident(self) -> str:
        return f"{self.mpn} {self.name} {self.other_property.get('LCSC Part Name', '')} {self.description}".strip()


@dataclass
class RailInfo:
    name: str
    voltage_v: float | None
    is_ground: bool
    source: str
    confidence: str  # HIGH | MEDIUM | DOUBT
    note: str = ""


@dataclass
class WireIsland:
    island_id: str
    page_uuid: str
    schematic_name: str
    page_name: str
    wire_ids: list[str] = field(default_factory=list)
    named_wire_ids: list[str] = field(default_factory=list)
    net_label_ids: list[str] = field(default_factory=list)
    nets: set[str] = field(default_factory=set)
    pins: set[tuple[str, str]] = field(default_factory=set)


@dataclass
class SchGraph:
    project_id: str
    sys_lib_uuid: str
    is_offline_mode: bool
    pages: dict[str, dict[str, Any]]
    components: dict[str, CompNode]
    nets: dict[str, list[PinNode]]
    pin_to_net: dict[tuple[str, str], str]
    wires: list[dict[str, Any]]
    net_labels: list[dict[str, Any]]
    wire_islands: dict[str, WireIsland]
    pin_to_island: dict[tuple[str, str], str]


def _parse_bom_fallback(snapshot: dict[str, Any]) -> dict[str, dict[str, str]]:
    bom_by_des: dict[str, dict[str, str]] = {}
    rows = snapshot.get("bom_rows") or []
    if not rows and snapshot.get("bom_tsv"):
        raw = str(snapshot["bom_tsv"]).lstrip("\ufeff")
        for r in csv.DictReader(io.StringIO(raw, newline=""), delimiter="\t"):
            des_list = [d.strip() for d in (r.get("Designator") or "").split(",") if d.strip()]
            rows.append(
                {
                    "designators": des_list,
                    "footprint": (r.get("Footprint") or "").strip(),
                    "value": (r.get("Value") or "").strip(),
                    "comment": (r.get("Comment") or "").strip(),
                    "manufacturer_part": (r.get("Manufacturer Part") or "").strip(),
                    "supplier_part": (r.get("Supplier Part") or "").strip(),
                }
            )
    for row in rows:
        for des in row.get("designators") or []:
            bom_by_des[des] = {
                "footprint": str(row.get("footprint") or ""),
                "value": str(row.get("value") or row.get("comment") or ""),
                "manufacturer_part": str(row.get("manufacturer_part") or ""),
                "supplier_part": str(row.get("supplier_part") or ""),
            }
    return bom_by_des


def _point_to_seg_dist(px: float, py: float, x1: float, y1: float, x2: float, y2: float) -> float:
    dx, dy = x2 - x1, y2 - y1
    if dx == 0.0 and dy == 0.0:
        return math.hypot(px - x1, py - y1)
    t = max(0.0, min(1.0, ((px - x1) * dx + (py - y1) * dy) / (dx * dx + dy * dy)))
    return math.hypot(px - (x1 + t * dx), py - (y1 + t * dy))


def _wire_segments(line: list[Any]) -> list[tuple[float, float, float, float]]:
    pts: list[tuple[float, float]] = []
    if not line:
        return []
    if isinstance(line[0], (list, tuple)):
        pts = [(float(p[0]), float(p[1])) for p in line if len(p) >= 2]
    else:
        for idx in range(0, len(line) - 1, 2):
            pts.append((float(line[idx]), float(line[idx + 1])))
    return [(pts[i][0], pts[i][1], pts[i + 1][0], pts[i + 1][1]) for i in range(len(pts) - 1)]


def _build_wire_islands(
    wires: list[dict[str, Any]],
    net_labels: list[dict[str, Any]],
    components: dict[str, CompNode],
) -> tuple[dict[str, WireIsland], dict[tuple[str, str], str]]:
    """按页用并查集构建几何导线连通岛，判定 UART 冲突属网标互连还是物理直连。"""
    parent: dict[int, int] = {i: i for i in range(len(wires))}

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    segs_by_idx = [_wire_segments(w.get("line_10mil") or w.get("line") or []) for w in wires]
    by_page: dict[str, list[int]] = {}
    for idx, w in enumerate(wires):
        by_page.setdefault(str(w.get("page_uuid") or ""), []).append(idx)

    tol = 1.5  # 1.5 * 10mil 端点吸附容差
    for idxs in by_page.values():
        for a_pos, i in enumerate(idxs):
            segs_i = segs_by_idx[i]
            pts_i = {(s[0], s[1]) for s in segs_i} | {(s[2], s[3]) for s in segs_i}
            for j in idxs[a_pos + 1 :]:
                segs_j = segs_by_idx[j]
                pts_j = {(s[0], s[1]) for s in segs_j} | {(s[2], s[3]) for s in segs_j}
                touch = any(_point_to_seg_dist(px, py, *sg) <= tol for px, py in pts_i for sg in segs_j) or any(
                    _point_to_seg_dist(px, py, *sg) <= tol for px, py in pts_j for sg in segs_i
                )
                if touch:
                    union(i, j)

    islands: dict[str, WireIsland] = {}
    root_to_id: dict[int, str] = {}
    for idx, w in enumerate(wires):
        r = find(idx)
        if r not in root_to_id:
            iid = f"ISL-{len(root_to_id) + 1:03d}"
            root_to_id[r] = iid
            islands[iid] = WireIsland(
                island_id=iid,
                page_uuid=str(w.get("page_uuid") or ""),
                schematic_name=str(w.get("schematic_name") or ""),
                page_name=str(w.get("page_name") or ""),
            )
        isl = islands[root_to_id[r]]
        pid = str(w.get("primitive_id") or "")
        isl.wire_ids.append(pid)
        wnet = str(w.get("net") or "").strip()
        if wnet:
            isl.named_wire_ids.append(pid)
            isl.nets.add(wnet)

    # 将独立 NetLabel 与器件引脚挂接到对应几何导线岛
    pin_to_island: dict[tuple[str, str], str] = {}
    for nl in net_labels:
        p_uuid = str(nl.get("page_uuid") or "")
        nx, ny = nl.get("x_10mil"), nl.get("y_10mil")
        nnet = str(nl.get("net") or "").strip()
        if nx is None or ny is None:
            continue
        best_iid, best_d = None, 2.5
        for idx in by_page.get(p_uuid, []):
            for sg in segs_by_idx[idx]:
                d = _point_to_seg_dist(float(nx), float(ny), *sg)
                if d <= best_d:
                    best_d, best_iid = d, root_to_id[find(idx)]
        if best_iid:
            islands[best_iid].net_label_ids.append(str(nl.get("primitive_id") or ""))
            if nnet:
                islands[best_iid].nets.add(nnet)

    for comp in components.values():
        for p in comp.pins.values():
            if p.x_10mil is None or p.y_10mil is None:
                continue
            best_iid, best_d = None, 2.5
            for idx in by_page.get(p.page_uuid, []):
                for sg in segs_by_idx[idx]:
                    d = _point_to_seg_dist(p.x_10mil, p.y_10mil, *sg)
                    if d <= best_d:
                        best_d, best_iid = d, root_to_id[find(idx)]
            if best_iid:
                islands[best_iid].pins.add((comp.designator, p.pin_number))
                pin_to_island[(comp.designator, p.pin_number)] = best_iid

    return islands, pin_to_island


def build_sch_graph(sch_snapshot: dict[str, Any], kb: dict[str, Any]) -> SchGraph:
    """三源融合（Protel2 + components/pins/wires/net_labels + BOM TSV 兜底）构建二分图。"""
    meta = sch_snapshot.get("metadata") or {}
    pages_list = sch_snapshot.get("pages") or []
    pages = {str(p.get("page_uuid") or ""): p for p in pages_list}
    default_page = pages_list[0] if pages_list else {}

    nl_obj = sch_snapshot.get("netlist") or {}
    nl_nets = nl_obj.get("nets") or {}
    nl_comps = nl_obj.get("components") or {}
    if not nl_nets and nl_obj.get("raw_text"):
        parsed_nl = parse_protel2_netlist(str(nl_obj["raw_text"]))
        nl_nets, nl_comps = parsed_nl["nets"], parsed_nl["components"]
    elif not nl_nets and nl_obj.get("raw_file") and Path(str(nl_obj["raw_file"])).is_file():
        parsed_nl = parse_protel2_netlist(Path(str(nl_obj["raw_file"])).read_text(encoding="utf-8", errors="replace"))
        nl_nets, nl_comps = parsed_nl["nets"], parsed_nl["components"]

    bom_map = _parse_bom_fallback(sch_snapshot)
    components: dict[str, CompNode] = {}

    for raw_c in sch_snapshot.get("components") or []:
        des = str(raw_c.get("designator") or "").strip()
        if not des or des.startswith("Drawing-Symbol"):
            continue
        other = dict(raw_c.get("other_property") or {})
        nl_c = nl_comps.get(des) or {}
        bom_c = bom_map.get(des) or {}
        desc = str(other.get("Description") or nl_c.get("description") or "")
        desc_kv = _parse_desc_kv(desc)
        name_raw = str(raw_c.get("name") or "")
        eval_name = "" if name_raw.startswith("={") else name_raw
        val_raw = str(
            other.get("Value")
            or other.get("Resistance")
            or other.get("Capacitance")
            or raw_c.get("value_raw")
            or eval_name
            or nl_c.get("value")
            or desc_kv.get("阻值")
            or desc_kv.get("容值")
            or other.get("LCSC Part Name")
            or bom_c.get("value")
            or ""
        ).strip()
        fp_raw = str(
            other.get("Supplier Footprint")
            or raw_c.get("footprint_name")
            or nl_c.get("footprint")
            or bom_c.get("footprint")
            or ""
        ).strip()
        fp_norm = normalize_package(fp_raw, kb) or normalize_package(str(raw_c.get("footprint_name") or ""), kb)
        mpn = str(
            raw_c.get("manufacturer_id")
            or other.get("Manufacturer Part")
            or nl_c.get("manufacturer_part")
            or bom_c.get("manufacturer_part")
            or eval_name
            or ""
        ).strip()
        page_uuid = str(raw_c.get("page_uuid") or default_page.get("page_uuid") or "")
        comp = CompNode(
            primitive_id=str(raw_c.get("primitive_id") or ""),
            unique_id=str(raw_c.get("unique_id") or ""),
            designator=des,
            schematic_name=str(raw_c.get("schematic_name") or default_page.get("schematic_name") or "Schematic1"),
            page_name=str(raw_c.get("page_name") or default_page.get("page_name") or "P1"),
            page_uuid=page_uuid,
            name=name_raw,
            mpn=mpn,
            supplier_id=str(raw_c.get("supplier_id") or other.get("Supplier Part") or bom_c.get("supplier_part") or ""),
            footprint_raw=fp_raw,
            footprint_norm=fp_norm,
            value_raw=val_raw,
            add_into_bom=bool(raw_c.get("add_into_bom", True)),
            other_property=other,
            description=desc,
        )
        # 解析无源元件电气参数
        if comp.is_resistor:
            comp.resistance_ohm = (
                parse_resistance_ohm(val_raw, allow_eia_code=True)
                or parse_resistance_ohm(desc_kv.get("阻值"))
                or parse_resistance_ohm(other.get("LCSC Part Name"))
            )
            p_explicit = parse_power_w(other.get("Power(Watts)")) or parse_power_w(desc_kv.get("功率")) or parse_power_w(val_raw)
            if p_explicit is not None:
                comp.rated_power_w, comp.power_source = p_explicit, "EXPLICIT"
            elif fp_norm and fp_norm in kb.get("package_specs", {}):
                comp.rated_power_w = float(kb["package_specs"][fp_norm]["rated_power_w"])
                comp.power_source = "FOOTPRINT_DEFAULT"
            comp.max_working_voltage_v = (
                parse_voltage_v(other.get("Voltage-Supply(Max)"))
                or parse_voltage_v(desc_kv.get("工作电压"))
                or (float(kb["package_specs"][fp_norm]["max_voltage_v"]) if fp_norm in kb.get("package_specs", {}) else None)
            )
            comp.tolerance_pct = parse_tolerance_pct(other.get("Tolerance") or desc_kv.get("精度") or val_raw)
        elif comp.is_capacitor:
            comp.capacitance_f = (
                parse_capacitance_f(val_raw, allow_eia_code=True)
                or parse_capacitance_f(desc_kv.get("容值"))
                or parse_capacitance_f(other.get("LCSC Part Name"))
            )
            comp.rated_voltage_v = (
                parse_voltage_v(other.get("Voltage Rating"))
                or parse_voltage_v(other.get("Voltage - Rated"))
                or parse_voltage_v(desc_kv.get("额定电压") or desc_kv.get("耐压"))
                or parse_voltage_v(val_raw)
                or parse_voltage_v(other.get("LCSC Part Name"))
            )
            comp.tolerance_pct = parse_tolerance_pct(other.get("Tolerance") or desc_kv.get("精度") or val_raw)

        for rp in raw_c.get("pins") or []:
            pnum = str(rp.get("pin_number") or rp.get("pin_num") or "").strip()
            if not pnum:
                continue
            comp.pins[pnum] = PinNode(
                primitive_id=str(rp.get("primitive_id") or rp.get("pin_id") or ""),
                designator=des,
                pin_number=pnum,
                pin_name=str(rp.get("pin_name") or pnum).strip(),
                no_connected=bool(rp.get("no_connected", False)),
                page_uuid=page_uuid,
                x_10mil=float(rp["x_10mil"]) if rp.get("x_10mil") is not None else None,
                y_10mil=float(rp["y_10mil"]) if rp.get("y_10mil") is not None else None,
            )
        if not comp.add_into_bom and len(comp.pins) == 0:
            continue  # 跳过无引脚纯机械/二维码/图框
        components[des] = comp

    nets: dict[str, list[PinNode]] = {}
    pin_to_net: dict[tuple[str, str], str] = {}
    for raw_net, eps in nl_nets.items():
        net_name = str(raw_net).strip()
        if not net_name:
            continue
        bucket = nets.setdefault(net_name, [])
        for ep in eps or []:
            des = str(ep.get("designator") or "").strip()
            pnum = str(ep.get("pin_number") or ep.get("pin_num") or "").strip()
            if des in components:
                pnode = components[des].pins.get(pnum)
                if pnode is None:
                    pnode = PinNode("", des, pnum, pnum, False, components[des].page_uuid)
                    components[des].pins[pnum] = pnode
                pnode.net = net_name
                bucket.append(pnode)
                pin_to_net[(des, pnum)] = net_name

    wires = list(sch_snapshot.get("wires") or [])
    net_labels = list(sch_snapshot.get("net_labels") or [])
    islands, pin_to_island = _build_wire_islands(wires, net_labels, components)

    return SchGraph(
        project_id=str(meta.get("project_id") or ""),
        sys_lib_uuid=str(meta.get("sys_lib_uuid") or DEFAULT_SYS_LIB_UUID),
        is_offline_mode=bool(meta.get("is_offline_mode", False)),
        pages=pages,
        components=components,
        nets=nets,
        pin_to_net=pin_to_net,
        wires=wires,
        net_labels=net_labels,
        wire_islands=islands,
        pin_to_island=pin_to_island,
    )


# ==============================================================================
# 三、电源轨电压自动推断引擎（P1-P5 分层推断 + 未知/匿名网强标 DOUBT）
# ==============================================================================


def _parse_rail_name_voltage(net_name: str) -> tuple[float | None, str]:
    s = net_name.strip()
    if _GROUND_RE.match(s):
        return 0.0, "GROUND_REGEX"
    if re.match(r"^(?:USB_)?VBUS(?:_.*)?$", s, re.IGNORECASE):
        return 5.0, "VBUS_DEFAULT"
    # 带小数浮点电压：+10.15V, VIN_10.15V, 3.3V, -5.0V
    m_dec = re.search(r"(?:^|[+_\-\sA-Za-z])([+-]?\d+\.\d+)V(?:$|[_\-\sA-Za-z0-9])", s, re.IGNORECASE)
    if m_dec:
        v = float(m_dec.group(1))
        if s.startswith("-") or re.search(r"(?:^|_)N\d", s):
            v = -abs(v)
        return v, "NET_NAME_REGEX"
    # 欧式 RKM 标法：3V3, 10V15, 1V8, 5V0, +3V3_DIG, V3V3
    m_rkm = re.search(
        r"(?:^|[+_\-\s]|(?<![A-Za-z])V|VCC|VDD|VIN|PWR|SYS|P|N)(\d{1,2})V(\d{1,2})(?:$|[_\-\sA-Za-z])",
        s,
        re.IGNORECASE,
    )
    if m_rkm:
        v = float(f"{m_rkm.group(1)}.{m_rkm.group(2)}")
        if s.startswith("-") or re.match(r"^N\d+V", s, re.IGNORECASE):
            v = -v
        return v, "NET_NAME_REGEX"
    # 整数电压轨：5V, +12V, VCC_5V, 24V, -12V
    m_int = re.search(r"(?:^|[+_\-\s]|VCC|VDD|VIN|PWR|SYS|USB|P|N)(\d{1,2})V(?:$|[_\-\sA-Za-z])", s, re.IGNORECASE)
    if m_int:
        v = float(m_int.group(1))
        if s.startswith("-") or re.match(r"^(?:VEE_)?-\d+V|^N\d+V", s, re.IGNORECASE):
            v = -v
        return v, "NET_NAME_REGEX"
    return None, "NONE"


def infer_rail_voltages(
    graph: SchGraph,
    power_nets_cfg: dict[str, Any],
    kb: dict[str, Any],
) -> dict[str, RailInfo]:
    """5 级分层推断网络电压；未知电源轨与匿名网（NET$42）强制 confidence='DOUBT'。"""
    rails: dict[str, RailInfo] = {}
    pwr_cfg_ci = {k.upper(): v for k, v in (power_nets_cfg or {}).items()}
    pd_pats = [re.compile(p, re.IGNORECASE) for p in kb.get("usb_pd_controllers", [])]
    has_pd_ic = any(any(p.search(c.full_ident) for p in pd_pats) for c in graph.components.values() if c.is_ic)

    # P1–P3: 显式声明、地网、网名正则
    for net in graph.nets:
        cfg = (power_nets_cfg or {}).get(net) or pwr_cfg_ci.get(net.upper())
        if isinstance(cfg, dict) and cfg.get("voltage_v") is not None:
            v = float(cfg["voltage_v"])
            rails[net] = RailInfo(net, v, v == 0.0, "RULE_EXPLICIT", "HIGH")
            continue
        v_name, src = _parse_rail_name_voltage(net)
        if v_name is not None:
            if src == "VBUS_DEFAULT" and has_pd_ic:
                rails[net] = RailInfo(net, 5.0, False, src, "DOUBT", "检测到 USB-PD 协议芯片，VBUS 可能协商 9V–20V")
            else:
                rails[net] = RailInfo(net, v_name, src == "GROUND_REGEX", src, "HIGH")
            continue
        if _ANON_NET_RE.match(net) or _GENERIC_PWR_RE.match(net):
            rails[net] = RailInfo(net, None, False, "UNKNOWN_DOUBT", "DOUBT", f"网络 {net} 为匿名网或未声明电压电源轨")

    # P4a: 固定输出 LDO 与单节锂电充电 IC 推断
    for comp in graph.components.values():
        if not comp.is_ic:
            continue
        ident = comp.full_ident
        desc_kv = _parse_desc_kv(comp.description)
        v_out = parse_voltage_v(comp.other_property.get("Output Voltage") or desc_kv.get("输出电压"))
        if v_out is None:
            m_ldo = re.search(r"(?:AMS1117|LM1117|RT9193|ME6211|XC6206|AP2112|L78\d{2})[-_A-Z]*(\d\.\d|\d{2})", ident, re.IGNORECASE)
            if m_ldo and not re.search(r"ADJ", ident, re.IGNORECASE):
                tok = m_ldo.group(1)
                v_out = float(tok) if "." in tok else (float(tok) / 10.0 if int(tok) in (18, 25, 28, 30, 33, 50) else float(tok))
        if v_out is not None:
            for p in comp.pins.values():
                if p.net and any(re.match(r"^(?:V?OUT|VO)$", t, re.IGNORECASE) for t in _split_pin_tokens(p.pin_name)):
                    if p.net not in rails or rails[p.net].voltage_v is None:
                        rails[p.net] = RailInfo(p.net, v_out, False, "REGULATOR_INFER", "MEDIUM", f"由固定稳压器 {comp.designator} 推断")
        if re.search(r"TP4056|IP5306|MCP73831", ident, re.IGNORECASE):
            for p in comp.pins.values():
                if p.net and any(re.match(r"^V?BAT$", t, re.IGNORECASE) for t in _split_pin_tokens(p.pin_name)):
                    if p.net not in rails or rails[p.net].voltage_v is None:
                        rails[p.net] = RailInfo(p.net, 4.2, False, "INFERRED_1S_LIPO", "MEDIUM", f"单节锂电充电 IC {comp.designator} 满电 4.2V")

    # P4b: 单跳串联保护件透传（保险丝/磁珠/0Ω/肖特基二极管）
    for comp in graph.components.values():
        if len(comp.pins) != 2:
            continue
        is_zero_r = comp.is_resistor and comp.resistance_ohm is not None and comp.resistance_ohm <= 0.5
        if not (comp.is_fuse or comp.is_inductor or is_zero_r or comp.is_diode_or_led):
            continue
        p_list = list(comp.pins.values())
        n1, n2 = p_list[0].net, p_list[1].net
        if not n1 or not n2 or n1 == n2:
            continue
        drop = 0.3 if comp.is_diode_or_led else 0.0
        r1, r2 = rails.get(n1), rails.get(n2)
        if r1 and r1.voltage_v is not None and not r1.is_ground and (not r2 or r2.voltage_v is None):
            if comp.is_diode_or_led and r1.voltage_v <= 0.5:
                continue
            rails[n2] = RailInfo(n2, round(max(0.0, r1.voltage_v - drop), 3), False, "PASSIVE_PROPAGATE", "MEDIUM", f"经 {comp.designator} 自 {n1} 透传")
        elif r2 and r2.voltage_v is not None and not r2.is_ground and (not r1 or r1.voltage_v is None):
            if comp.is_diode_or_led and r2.voltage_v <= 0.5:
                continue
            rails[n1] = RailInfo(n1, round(max(0.0, r2.voltage_v - drop), 3), False, "PASSIVE_PROPAGATE", "MEDIUM", f"经 {comp.designator} 自 {n2} 透传")

    return rails


# ==============================================================================
# 四、白名单计划构建与原生 SCH_Drc 归一化
# ==============================================================================


class _Ctx:
    """运行期结果收集器（统一生成 F-SCH-###、ACT-##、WO-## 并执行 9 保留键硬拦截）。"""

    def __init__(self, graph: SchGraph, rules: dict[str, Any], kb: dict[str, Any]) -> None:
        self.g = graph
        self.rules = rules
        self.kb = kb
        self.findings: list[dict[str, Any]] = []
        self.actions: list[dict[str, Any]] = []
        self.work_orders: list[dict[str, Any]] = []
        self.flagged_float_pins: set[tuple[str, str]] = set()

    def add_finding(
        self,
        *,
        rule_id: str,
        status: str,
        severity: str,
        title: str,
        message: str,
        designators: list[str],
        nets: list[str],
        page_uuid: str = "",
        primitive_ids: list[str] | None = None,
        measured: dict[str, Any] | None = None,
        threshold: dict[str, Any] | None = None,
        formula_evidence: str | None = None,
        doubt_reason: str | None = None,
        candidate_exemption: dict[str, str] | None = None,
        autofix_eligible: bool = False,
        autofix_action_id: str | None = None,
        autofix_refusal_code: str | None = None,
        suggestion: str = "",
        exempted: bool = False,
        exemption_reason: str | None = None,
        source: str = "sch_precheck",
    ) -> str:
        fid = f"F-SCH-{len(self.findings) + 1:03d}"
        page_info = self.g.pages.get(page_uuid) or {}
        sheet_label = (
            f"{page_info.get('schematic_name', 'Schematic1')}/{page_info.get('page_name', 'P1')}"
            if page_info
            else "Schematic1/P1"
        )
        if status == "DOUBT" and not doubt_reason:
            doubt_reason = message
        self.findings.append(
            {
                "finding_id": fid,
                "domain": "SCH",
                "source": source,
                "rule_id": rule_id,
                "status": status,
                "severity": severity,
                "title": title,
                "message": message,
                "designators": list(designators),
                "nets": list(nets),
                "location": {
                    "sheet": sheet_label,
                    "layer": None,
                    "x_mm": None,
                    "y_mm": None,
                    "x_mil": None,
                    "y_mil": None,
                    "primitive_ids": list(primitive_ids or []),
                },
                "measured": measured or {},
                "threshold": threshold or {},
                "formula_evidence": formula_evidence,
                "doubt_reason": doubt_reason if status == "DOUBT" else None,
                "candidate_exemption": candidate_exemption,
                "autofix_eligible": autofix_eligible,
                "autofix_action_id": autofix_action_id,
                "autofix_refusal_code": autofix_refusal_code,
                "suggestion": suggestion,
                "exempted": exempted,
                "exemption_reason": exemption_reason if exempted else None,
            }
        )
        return fid

    def add_work_order(
        self,
        finding_id: str,
        designators: list[str],
        refusal_code: str,
        reason: str,
        steps: list[str],
    ) -> str:
        wo_id = f"WO-{len(self.work_orders) + 1:02d}"
        self.work_orders.append(
            {
                "work_order_id": wo_id,
                "finding_id": finding_id,
                "designators": list(designators),
                "refusal_code": refusal_code,
                "reason": reason,
                "recommended_manual_steps": steps,
            }
        )
        for f in self.findings:
            if f["finding_id"] == finding_id:
                f["autofix_eligible"] = False
                f["autofix_action_id"] = wo_id
                f["autofix_refusal_code"] = refusal_code
                break
        return wo_id

    def add_replace_action(
        self,
        finding_id: str,
        comp: CompNode,
        *,
        target_lcsc_id: str | None,
        target_device_name: str | None,
        expected_footprint: str,
        require_pin_to_pin: bool = False,
        expected_pin_count: int | None = None,
        fallback_props: dict[str, str] | None = None,
    ) -> str | None:
        if not self.rules["autofix_enabled"]:
            return None
        safe_fallback: dict[str, str] | None = None
        if fallback_props and self.rules["allow_update_value_fallback"] and not require_pin_to_pin:
            bad = RESERVED_EDA_KEYS.intersection(fallback_props.keys())
            if bad:
                self.add_work_order(
                    finding_id,
                    [comp.designator],
                    "ERR_RESERVED_KEY_FORBIDDEN",
                    f"禁止向 update.properties 写入系统保留键: {sorted(bad)}",
                    ["请手动在嘉立创EDA中更换器件封装或型号。"],
                )
                return None
            safe_fallback = dict(fallback_props)

        act_id = f"ACT-{len(self.actions) + 1:02d}"
        if target_lcsc_id and target_device_name and self.rules["allow_replace_same_footprint"] and not self.g.is_offline_mode:
            self.actions.append(
                {
                    "action_id": act_id,
                    "finding_id": finding_id,
                    "op": "replace_component",
                    "target": {
                        "schematic_name": comp.schematic_name,
                        "page_name": comp.page_name,
                        "page_uuid": comp.page_uuid,
                        "primitive_id": comp.primitive_id,
                        "designator": comp.designator,
                    },
                    "params": {
                        "library_uuid": self.g.sys_lib_uuid,
                        "target_lcsc_id": target_lcsc_id,
                        "target_device_name": target_device_name,
                        "expected_footprint": expected_footprint,
                        "precheck": {
                            "require_same_footprint": True,
                            "require_pin_to_pin": require_pin_to_pin,
                            "expected_pin_count": expected_pin_count or len(comp.pins) or 2,
                        },
                        "fallback_update_properties": safe_fallback,
                        "fallback_expected_drc_warn_delta": ["ATTRMATCHCODE"] if safe_fallback else [],
                    },
                    "expected_net_changes": [],
                }
            )
        elif safe_fallback:
            self.actions.append(
                {
                    "action_id": act_id,
                    "finding_id": finding_id,
                    "op": "update_component_property",
                    "target": {
                        "schematic_name": comp.schematic_name,
                        "page_name": comp.page_name,
                        "page_uuid": comp.page_uuid,
                        "primitive_id": comp.primitive_id,
                        "designator": comp.designator,
                    },
                    "params": {
                        "properties": safe_fallback,
                        "expected_drc_warn_delta": ["ATTRMATCHCODE"],
                    },
                    "expected_net_changes": [],
                }
            )
        else:
            return None

        for f in self.findings:
            if f["finding_id"] == finding_id:
                f["autofix_eligible"] = True
                f["autofix_action_id"] = act_id
                break
        return act_id

    def add_rename_net_actions(self, finding_id: str, old_net: str, new_net: str) -> str | None:
        if not (self.rules["autofix_enabled"] and self.rules["allow_netlabel_and_wire_rename"]):
            return None
        grouped: dict[tuple[str, str, str, str], list[str]] = {}
        for nl in self.g.net_labels:
            if str(nl.get("net") or "").strip() == old_net:
                key = (
                    str(nl.get("schematic_name") or "Schematic1"),
                    str(nl.get("page_name") or "P1"),
                    str(nl.get("page_uuid") or ""),
                    "NETLABEL",
                )
                grouped.setdefault(key, []).append(str(nl.get("primitive_id") or ""))
        for w in self.g.wires:
            if str(w.get("net") or "").strip() == old_net:
                key = (
                    str(w.get("schematic_name") or "Schematic1"),
                    str(w.get("page_name") or "P1"),
                    str(w.get("page_uuid") or ""),
                    "WIRE_NET",
                )
                grouped.setdefault(key, []).append(str(w.get("primitive_id") or ""))
        if not grouped:
            return None
        first_id = None
        for (sname, pname, puuid, carrier), pids in grouped.items():
            act_id = f"ACT-{len(self.actions) + 1:02d}"
            first_id = first_id or act_id
            self.actions.append(
                {
                    "action_id": act_id,
                    "finding_id": finding_id,
                    "op": "rename_net",
                    "target": {
                        "schematic_name": sname,
                        "page_name": pname,
                        "page_uuid": puuid,
                        "net_carrier_type": carrier,
                        "primitive_ids": pids,
                    },
                    "params": {"old_net": old_net, "new_net": new_net},
                    "expected_net_changes": [old_net, new_net],
                }
            )
        for f in self.findings:
            if f["finding_id"] == finding_id:
                f["autofix_eligible"] = True
                f["autofix_action_id"] = first_id
                break
        return first_id


def _lookup_std_resistor(kb: dict[str, Any], pkg_norm: str | None, target_ohm: float, tol_pct: float = 2.0) -> dict[str, Any] | None:
    if not pkg_norm:
        return None
    cands = kb.get("standard_resistor_parts", {}).get(pkg_norm) or []
    best, best_err = None, tol_pct / 100.0
    for c in cands:
        err = abs(float(c["ohm"]) - target_ohm) / max(target_ohm, 1e-9)
        if err <= best_err:
            best_err, best = err, c
    return best


def _fmt_ohm(val: float) -> str:
    if val >= 1e6:
        return f"{val / 1e6:.3g}MΩ"
    if val >= 1e3:
        return f"{val / 1e3:.3g}kΩ"
    return f"{val:.3g}Ω"


def _two_pin_other_net(comp: CompNode, known_net: str) -> str | None:
    if len(comp.pins) != 2:
        return None
    nets = [p.net for p in comp.pins.values()]
    if nets[0] == known_net and nets[1] != known_net:
        return nets[1]
    if nets[1] == known_net and nets[0] != known_net:
        return nets[0]
    return None


def _is_ground_net(net: str | None, rails: dict[str, RailInfo]) -> bool:
    return bool(net and ((net in rails and rails[net].is_ground) or _GROUND_RE.match(net)))


def _ic_supply_voltage(comp: CompNode, rails: dict[str, RailInfo]) -> tuple[float | None, str | None]:
    for p in comp.pins.values():
        if p.net and any(_PWR_PIN_RE.match(t) for t in _split_pin_tokens(p.pin_name)):
            ri = rails.get(p.net)
            if ri and ri.voltage_v is not None and not ri.is_ground:
                return ri.voltage_v, p.net
            return None, p.net
    return None, None


# ==============================================================================
# 五、五大“ERC 0 错但必烧板/必不工作”确定性检查实现
# ==============================================================================


def _check_typec_cc(ctx: _Ctx, rails: dict[str, RailInfo]) -> None:
    pd_pats = [re.compile(p, re.IGNORECASE) for p in ctx.kb.get("usb_pd_controllers", [])]
    exempt_conns = {str(x).upper() for x in ctx.rules["typec_non_ufp_connectors"]}
    cc_tol = ctx.rules["typec_cc_tol_pct"]

    for comp in ctx.g.components.values():
        if comp.is_ic or comp.is_resistor or comp.is_capacitor:
            continue  # 严禁将 CH224K/FUSB302 等带 CC1/CC2 引脚的协议 IC 误判为 Type-C 母座
        cc1_pins = [p for p in comp.pins.values() if any(t.upper() == "CC1" for t in _split_pin_tokens(p.pin_name))]
        cc2_pins = [p for p in comp.pins.values() if any(t.upper() == "CC2" for t in _split_pin_tokens(p.pin_name))]
        is_typec = bool(cc1_pins and cc2_pins) or (
            comp.is_connector and bool(re.search(r"TYPE-?C|USB-?C|USBC", f"{comp.footprint_raw} {comp.full_ident}", re.IGNORECASE))
        )
        if not is_typec or not (cc1_pins or cc2_pins):
            continue
        if comp.designator.upper() in exempt_conns:
            ctx.add_finding(
                rule_id="SCH-TYPEC-ROLE-DOUBT",
                status="PASS",
                severity="INFO",
                title=f"Type-C {comp.designator} 已配置非 UFP 角色豁免",
                message=f"{comp.designator} 位于 exemptions.typec_non_ufp_connectors 白名单中，跳过 5.1kΩ 下拉强制要求。",
                designators=[comp.designator],
                nets=[],
                page_uuid=comp.page_uuid,
                primitive_ids=[comp.primitive_id],
                exempted=True,
                exemption_reason="drc_rules.yaml exemptions.typec_non_ufp_connectors",
            )
            continue

        n1 = next((p.net for p in cc1_pins if p.net), None)
        n2 = next((p.net for p in cc2_pins if p.net), None)
        if n1 and n2 and n1 == n2:
            fid = ctx.add_finding(
                rule_id="SCH-TYPEC-CC-SHARED",
                status="FAIL",
                severity="ERROR",
                title=f"Type-C {comp.designator} CC1/CC2 短接共用同一网络 {n1}",
                message=f"{comp.designator} 的 CC1 与 CC2 短接在同一网络 {n1} 上，插入带 e-Marker 的 C-to-C 线缆会触发协议误判断电。",
                designators=[comp.designator],
                nets=[n1],
                page_uuid=comp.page_uuid,
                primitive_ids=[comp.primitive_id],
                suggestion="断开 CC1 与 CC2 短接，各自独立串联 1 颗 5.1kΩ 1% 电阻下拉至 GND。",
            )
            ctx.add_work_order(
                fid,
                [comp.designator],
                "ERR_REQUIRES_TOPOLOGY_CHANGE",
                "CC1 与 CC2 共用单网络，需物理断线并补加独立下拉电阻，禁止自动改拓扑。",
                ["断开 CC1 与 CC2 互联，分别接独立 5.1kΩ 1% 下拉电阻到 GND。"],
            )
            continue

        # 检测 PD/DRP 主动芯片或 DFP 上拉电阻 Rp
        role_ics, pullup_rs = [], []
        for net_cc in (n1, n2):
            if not net_cc:
                continue
            for ep in ctx.g.nets.get(net_cc, []):
                peer = ctx.g.components.get(ep.designator)
                if not peer or peer.designator == comp.designator:
                    continue
                if peer.is_ic and (any(p.search(peer.full_ident) for p in pd_pats) or any("UCPD" in t.upper() for t in _split_pin_tokens(ep.pin_name))):
                    role_ics.append(peer.designator)
                if peer.is_resistor:
                    other = _two_pin_other_net(peer, net_cc)
                    ri = rails.get(other or "")
                    if ri and ri.voltage_v is not None and ri.voltage_v >= 2.8:
                        pullup_rs.append(peer.designator)
        if role_ics or pullup_rs:
            ctx.add_finding(
                rule_id="SCH-TYPEC-ROLE-DOUBT",
                status="DOUBT",
                severity="WARN",
                title=f"Type-C {comp.designator} 检测到主动协议/上拉配置，请确认角色",
                message=f"{comp.designator} CC 引脚连接协议芯片 {role_ics} 或上拉电阻 {pullup_rs}，可能为 DRP/PD/Host 角色。",
                designators=[comp.designator, *sorted(set(role_ics + pullup_rs))],
                nets=[n for n in (n1, n2) if n],
                page_uuid=comp.page_uuid,
                primitive_ids=[comp.primitive_id],
                doubt_reason="CC 引脚未呈现纯 UFP Sink 拓扑，需人工确认 Type-C 角色是否为 DRP/Host/PD。",
                suggestion="若为 DRP/PD/Host，可在 drc_rules.yaml 的 exemptions.typec_non_ufp_connectors 中留痕豁免。",
            )
            continue

        for cc_label, cc_pins, net_cc in (("CC1", cc1_pins, n1), ("CC2", cc2_pins, n2)):
            if not cc_pins:
                continue
            pd_res: list[CompNode] = []
            if net_cc:
                for ep in ctx.g.nets.get(net_cc, []):
                    peer = ctx.g.components.get(ep.designator)
                    if peer and peer.is_resistor and _is_ground_net(_two_pin_other_net(peer, net_cc), rails):
                        pd_res.append(peer)
            if not pd_res:
                ctx.flagged_float_pins.add((comp.designator, cc_pins[0].pin_number))
                fid = ctx.add_finding(
                    rule_id="SCH-TYPEC-CC-MISSING",
                    status="FAIL",
                    severity="ERROR",
                    title=f"Type-C {comp.designator} {cc_label} 缺失 5.1kΩ 下拉电阻",
                    message=f"{comp.designator} 的 {cc_label}（网络 {net_cc or '悬空'}）未检测到接 GND 的 5.1kΩ 下拉电阻，C-to-C 线缆将不出电。",
                    designators=[comp.designator],
                    nets=[net_cc] if net_cc else [],
                    page_uuid=comp.page_uuid,
                    primitive_ids=[comp.primitive_id],
                    suggestion=f"在 {comp.designator}.{cc_label} 与 GND 间补加独立 5.1kΩ ±1% 下拉电阻。",
                )
                ctx.add_work_order(
                    fid,
                    [comp.designator],
                    "ERR_REQUIRES_TOPOLOGY_CHANGE",
                    f"缺失 {cc_label} 下拉电阻需新增元件与连线，禁止自动补件。",
                    [f"手动在 {comp.designator}.{cc_label} 到 GND 之间放置 5.1kΩ 1% 电阻。"],
                )
                continue

            ohms = [r.resistance_ohm for r in pd_res if r.resistance_ohm and r.resistance_ohm > 0]
            if len(ohms) != len(pd_res):
                ctx.add_finding(
                    rule_id="SCH-TYPEC-CC-VALUE",
                    status="DOUBT",
                    severity="WARN",
                    title=f"Type-C {comp.designator} {cc_label} 下拉电阻阻值缺失",
                    message=f"{cc_label} 下拉电阻 {[r.designator for r in pd_res]} 无法解析阻值，无法确认 5.1kΩ 规范。",
                    designators=[comp.designator, *[r.designator for r in pd_res]],
                    nets=[net_cc] if net_cc else [],
                    page_uuid=comp.page_uuid,
                    doubt_reason="下拉电阻缺失可解析阻值属性，请核实是否为 5.1kΩ。",
                    suggestion="补充电阻 Value 属性为 5.1kΩ 并核对立创料号。",
                )
                continue

            r_eq = 1.0 / sum(1.0 / o for o in ohms)
            err_pct = abs(r_eq - 5100.0) / 5100.0 * 100.0
            if err_pct <= cc_tol:
                ctx.add_finding(
                    rule_id="SCH-TYPEC-CC-VALUE",
                    status="PASS",
                    severity="INFO",
                    title=f"Type-C {comp.designator} {cc_label} 下拉 {r_eq:.0f}Ω 合规",
                    message=f"{cc_label} 经 {[r.designator for r in pd_res]} 独立下拉至 GND，等效阻值 {r_eq:.0f}Ω（误差 {err_pct:.2f}% ≤ ±{cc_tol:.1f}%）。",
                    designators=[comp.designator, *[r.designator for r in pd_res]],
                    nets=[net_cc] if net_cc else [],
                    page_uuid=comp.page_uuid,
                    measured={"resistance_ohm": round(r_eq, 2), "error_pct": round(err_pct, 2)},
                    threshold={"target_ohm": 5100.0, "tol_pct": cc_tol},
                )
            elif err_pct <= 10.0:
                ctx.add_finding(
                    rule_id="SCH-TYPEC-CC-VALUE",
                    status="DOUBT",
                    severity="WARN",
                    title=f"Type-C {comp.designator} {cc_label} 下拉 {r_eq:.0f}Ω 接近公差边际",
                    message=f"{cc_label} 下拉等效阻值 {r_eq:.0f}Ω 偏离 5.1kΩ 达 {err_pct:.2f}%（超出当前档位 ±{cc_tol:.1f}%，位于 ±10% 边际）。",
                    designators=[comp.designator, *[r.designator for r in pd_res]],
                    nets=[net_cc] if net_cc else [],
                    page_uuid=comp.page_uuid,
                    measured={"resistance_ohm": round(r_eq, 2), "error_pct": round(err_pct, 2)},
                    threshold={"target_ohm": 5100.0, "tol_pct": cc_tol},
                    doubt_reason="阻值偏离当前档位推荐容差，建议更换为 5.1kΩ ±1% 精密电阻。",
                    suggestion="建议换用同封装 5.1kΩ 1% 基础库电阻。",
                )
            else:
                fid = ctx.add_finding(
                    rule_id="SCH-TYPEC-CC-VALUE",
                    status="FAIL",
                    severity="ERROR",
                    title=f"Type-C {comp.designator} {cc_label} 下拉阻值错误 ({_fmt_ohm(r_eq)} ≠ 5.1kΩ)",
                    message=f"{cc_label} 经 {[r.designator for r in pd_res]} 下拉至 GND，实测等效阻值 {r_eq:.0f}Ω 偏离 USB Type-C 规范 5.1kΩ 达 {err_pct:.1f}%（>10% 必导致 C-to-C 不出电）。",
                    designators=[comp.designator, *[r.designator for r in pd_res]],
                    nets=[net_cc] if net_cc else [],
                    page_uuid=comp.page_uuid,
                    primitive_ids=[r.primitive_id for r in pd_res],
                    measured={"resistance_ohm": round(r_eq, 2), "error_pct": round(err_pct, 2)},
                    threshold={"target_ohm": 5100.0, "max_fail_tol_pct": 10.0},
                    formula_evidence=f"|{r_eq:.1f} - 5100| / 5100 = {err_pct:.1f}% > 10.0%",
                    suggestion=f"将 {[r.designator for r in pd_res]} 替换为同封装 5.1kΩ ±1% 基础库电阻。",
                )
                if len(pd_res) == 1:
                    r0 = pd_res[0]
                    part = _lookup_std_resistor(ctx.kb, r0.footprint_norm, 5100.0, tol_pct=1.0)
                    ctx.add_replace_action(
                        fid,
                        r0,
                        target_lcsc_id=part["lcsc_id"] if part else None,
                        target_device_name=part["device_name"] if part else None,
                        expected_footprint=part["footprint"] if part else (r0.footprint_raw or f"R{r0.footprint_norm or '0402'}"),
                        fallback_props={"Value": "5.1kΩ"},
                    )


def _find_pin_carrier(ctx: _Ctx, comp: CompNode, pin: PinNode, net_name: str) -> tuple[str, list[str], str] | None:
    """定位指定引脚所在局部导线岛的网络名载体（优先 NETLABEL，其次 WIRE_NET）。"""
    iid = ctx.g.pin_to_island.get((comp.designator, pin.pin_number))
    if iid:
        isl = ctx.g.wire_islands[iid]
        nl_ids = [
            str(nl.get("primitive_id") or "")
            for nl in ctx.g.net_labels
            if str(nl.get("primitive_id") or "") in isl.net_label_ids and str(nl.get("net") or "").strip() == net_name
        ]
        if nl_ids:
            return "NETLABEL", nl_ids, iid
        w_ids = [
            str(w.get("primitive_id") or "")
            for w in ctx.g.wires
            if str(w.get("primitive_id") or "") in isl.named_wire_ids and str(w.get("net") or "").strip() == net_name
        ]
        if w_ids:
            return "WIRE_NET", w_ids, iid
    # 无完整几何导线时按同页坐标最近载体兜底
    if pin.x_10mil is not None and pin.y_10mil is not None:
        best_nl = min(
            (
                (math.hypot(float(nl["x_10mil"]) - pin.x_10mil, float(nl["y_10mil"]) - pin.y_10mil), str(nl.get("primitive_id") or ""))
                for nl in ctx.g.net_labels
                if str(nl.get("page_uuid") or "") == pin.page_uuid
                and str(nl.get("net") or "").strip() == net_name
                and nl.get("x_10mil") is not None
            ),
            default=(9999.0, ""),
        )
        if best_nl[1] and best_nl[0] <= 20.0:
            return "NETLABEL", [best_nl[1]], f"NEAR-{comp.designator}-{pin.pin_number}"
        best_w = min(
            (
                (
                    min((_point_to_seg_dist(pin.x_10mil, pin.y_10mil, *sg) for sg in _wire_segments(w.get("line_10mil") or w.get("line") or [])), default=9999.0),
                    str(w.get("primitive_id") or ""),
                )
                for w in ctx.g.wires
                if str(w.get("page_uuid") or "") == pin.page_uuid and str(w.get("net") or "").strip() == net_name
            ),
            default=(9999.0, ""),
        )
        if best_w[1] and best_w[0] <= 20.0:
            return "WIRE_NET", [best_w[1]], f"NEAR-{comp.designator}-{pin.pin_number}"
    return None


def _check_uart_and_ch340(ctx: _Ctx, rails: dict[str, RailInfo]) -> None:
    uart_ic_pats = [re.compile(p, re.IGNORECASE) for p in ctx.kb.get("dedicated_uart_ics", [])]

    def is_dedicated_uart_ic(c: CompNode) -> bool:
        return c.is_ic and any(p.search(c.full_ident) for p in uart_ic_pats)

    def pin_uart_role(p: PinNode) -> str | None:
        for tok in _split_pin_tokens(p.pin_name):
            if _UART_TX_RE.match(tok):
                return "TX"
            if _UART_RX_RE.match(tok):
                return "RX"
        return None

    # 1. 构建跨小阻值阻尼电阻（<=1kΩ）的等效 UART 连通簇
    net_visited: set[str] = set()
    clusters: list[set[str]] = []
    for net in ctx.g.nets:
        if net in net_visited or _is_ground_net(net, rails) or (net in rails and rails[net].voltage_v is not None):
            continue
        q, comp_nets = [net], {net}
        net_visited.add(net)
        while q:
            cur = q.pop()
            for ep in ctx.g.nets.get(cur, []):
                c = ctx.g.components.get(ep.designator)
                if c and c.is_resistor and c.resistance_ohm is not None and c.resistance_ohm <= 1000.0:
                    nxt = _two_pin_other_net(c, cur)
                    if nxt and nxt not in net_visited and not _is_ground_net(nxt, rails) and not (nxt in rails and rails[nxt].voltage_v is not None):
                        net_visited.add(nxt)
                        comp_nets.add(nxt)
                        q.append(nxt)
        clusters.append(comp_nets)

    tx_conflicts: list[tuple[set[str], list[tuple[CompNode, PinNode]]]] = []
    rx_conflicts: list[tuple[set[str], list[tuple[CompNode, PinNode]]]] = []

    for c_nets in clusters:
        eps = [ep for n in c_nets for ep in ctx.g.nets.get(n, [])]
        has_dedicated = any(is_dedicated_uart_ic(ctx.g.components[ep.designator]) for ep in eps if ep.designator in ctx.g.components)
        has_net_hint = any(_UART_NET_HINT_RE.search(n) for n in c_nets)
        active_tx: list[tuple[CompNode, PinNode]] = []
        active_rx: list[tuple[CompNode, PinNode]] = []
        hdr_roles: list[tuple[CompNode, PinNode, str]] = []
        for ep in eps:
            comp = ctx.g.components.get(ep.designator)
            if not comp:
                continue
            role = pin_uart_role(ep)
            if not role:
                continue
            if comp.is_connector:
                hdr_roles.append((comp, ep, role))
            elif comp.is_ic:
                is_single_func = len(_split_pin_tokens(ep.pin_name)) == 1
                if is_dedicated_uart_ic(comp) or is_single_func or has_dedicated or has_net_hint:
                    (active_tx if role == "TX" else active_rx).append((comp, ep))
        # 去重同器件
        tx_ics = {c.designator: (c, p) for c, p in active_tx}
        rx_ics = {c.designator: (c, p) for c, p in active_rx}
        if len(tx_ics) >= 2:
            tx_conflicts.append((c_nets, list(tx_ics.values())))
        if len(rx_ics) >= 2:
            rx_conflicts.append((c_nets, list(rx_ics.values())))
        if len(tx_ics) == 1 and not rx_ics and any(r == "TX" for _, _, r in hdr_roles):
            c0, _ = next(iter(tx_ics.values()))
            h0 = next(h for h, _, r in hdr_roles if r == "TX")
            ctx.add_finding(
                rule_id="SCH-UART-TXRX-SWAP",
                status="DOUBT",
                severity="WARN",
                title=f"UART {c0.designator}.TX 连接外部排针 {h0.designator}.TX，请确认丝印口径",
                message=f"有源 IC {c0.designator} 的 TX 引脚与外部接口 {h0.designator} 标为 TX 的引脚相连，行业存在本端/对端两种排针标注习惯。",
                designators=[c0.designator, h0.designator],
                nets=sorted(c_nets),
                page_uuid=c0.page_uuid,
                doubt_reason="外部排针 TX 标注可能表示“引出 MCU 的 TX”而非错接，请工程师确认外部线序。",
                suggestion="核实外部调试器/模块接线方向（本端 TX 需接外部 RX）。",
            )

    # 将配对的 TX-TX 与 RX-RX 冲突合并为 1 条高危 FAIL + 可选 swap_net_pair 动作
    paired_rx_used: set[int] = set()
    for tx_nets, tx_list in tx_conflicts:
        tx_des_set = {c.designator for c, _ in tx_list}
        matched_rx = None
        for r_idx, (rx_nets, rx_list) in enumerate(rx_conflicts):
            if r_idx not in paired_rx_used and {c.designator for c, _ in rx_list} == tx_des_set:
                matched_rx = (r_idx, rx_nets, rx_list)
                paired_rx_used.add(r_idx)
                break
        all_nets = sorted(tx_nets | (matched_rx[1] if matched_rx else set()))
        des_sorted = sorted(tx_des_set)
        title = f"UART TX-TX/RX-RX 未交叉直连 ({'/'.join(des_sorted)})"
        msg = f"有源芯片 {des_sorted} 在网络 {sorted(tx_nets)} 上发生 TX-TX 同名直连" + (
            f"，并在 {sorted(matched_rx[1])} 上发生 RX-RX 同名直连。" if matched_rx else "。"
        )
        fid = ctx.add_finding(
            rule_id="SCH-UART-TXRX-SWAP",
            status="FAIL",
            severity="ERROR",
            title=title,
            message=msg,
            designators=des_sorted,
            nets=all_nets,
            page_uuid=tx_list[0][0].page_uuid,
            primitive_ids=[c.primitive_id for c, _ in tx_list],
            suggestion="保留主控 MCU 侧网络名不变，互换外设/串口芯片侧 TX 与 RX 网络标号实现交叉。",
        )
        # 尝试规划 swap_net_pair（仅当冲突两端处于不同几何导线岛且存在配对 TX/RX 时）
        if matched_rx and len(tx_list) == 2 and ctx.rules["autofix_enabled"] and ctx.rules["allow_netlabel_and_wire_rename"]:
            # 选外设/串口芯片侧（非 MCU 优先）
            side_comp, side_tx_pin = next(
                ((c, p) for c, p in tx_list if is_dedicated_uart_ic(c) or not _MCU_FAMILY_RE.search(c.full_ident)),
                tx_list[1],
            )
            other_comp, other_tx_pin = next((c, p) for c, p in tx_list if c.designator != side_comp.designator)
            side_rx_pin = next((p for c, p in matched_rx[2] if c.designator == side_comp.designator), None)
            isl_side_tx = ctx.g.pin_to_island.get((side_comp.designator, side_tx_pin.pin_number))
            isl_other_tx = ctx.g.pin_to_island.get((other_comp.designator, other_tx_pin.pin_number))
            if isl_side_tx and isl_other_tx and isl_side_tx == isl_other_tx:
                ctx.add_work_order(
                    fid,
                    des_sorted,
                    "ERR_REQUIRES_TOPOLOGY_CHANGE",
                    f"{side_comp.designator}.TX 与 {other_comp.designator}.TX 位于同一连续物理导线岛 ({isl_side_tx})，无法仅靠修改网络标号实现交叉。",
                    ["手动断开直连导线并交叉重连 MCU_TX↔PERIPH_RX、MCU_RX↔PERIPH_TX。"],
                )
            elif side_tx_pin.net and side_rx_pin and side_rx_pin.net:
                car_a = _find_pin_carrier(ctx, side_comp, side_tx_pin, side_tx_pin.net)
                car_b = _find_pin_carrier(ctx, side_comp, side_rx_pin, side_rx_pin.net)
                if car_a and car_b:
                    act_id = f"ACT-{len(ctx.actions) + 1:02d}"
                    ctx.actions.append(
                        {
                            "action_id": act_id,
                            "finding_id": fid,
                            "op": "swap_net_pair",
                            "target": {
                                "schematic_name": side_comp.schematic_name,
                                "page_name": side_comp.page_name,
                                "page_uuid": side_comp.page_uuid,
                                "side_designator": side_comp.designator,
                            },
                            "params": {
                                "island_a": {"net": side_tx_pin.net, "net_carrier_type": car_a[0], "primitive_ids": car_a[1]},
                                "island_b": {"net": side_rx_pin.net, "net_carrier_type": car_b[0], "primitive_ids": car_b[1]},
                            },
                            "expected_net_changes": [side_tx_pin.net, side_rx_pin.net],
                        }
                    )
                    for f in ctx.findings:
                        if f["finding_id"] == fid:
                            f["autofix_eligible"] = True
                            f["autofix_action_id"] = act_id
                            break

    for r_idx, (rx_nets, rx_list) in enumerate(rx_conflicts):
        if r_idx in paired_rx_used:
            continue
        des_sorted = sorted({c.designator for c, _ in rx_list})
        ctx.add_finding(
            rule_id="SCH-UART-TXRX-SWAP",
            status="FAIL",
            severity="ERROR",
            title=f"UART RX-RX 同名直连 ({'/'.join(des_sorted)})",
            message=f"有源芯片 {des_sorted} 在网络 {sorted(rx_nets)} 上发生 RX-RX 直连，通信无法收发。",
            designators=des_sorted,
            nets=sorted(rx_nets),
            page_uuid=rx_list[0][0].page_uuid,
            suggestion="交叉连接两端 UART 的 TX 与 RX 信号。",
        )

    # 2. CH340 家族供电与 V3 引脚硬规则
    for comp in ctx.g.components.values():
        m_ch = _CH340_RE.search(comp.full_ident)
        if not (comp.is_ic and m_ch):
            continue
        model = m_ch.group(1).upper()
        vcc_v, vcc_net = _ic_supply_voltage(comp, rails)
        v3_pin = next((p for p in comp.pins.values() if any(t.upper() == "V3" for t in _split_pin_tokens(p.pin_name))), None)
        if not v3_pin:
            continue
        v3_net = v3_pin.net
        if vcc_v is None:
            ctx.add_finding(
                rule_id="SCH-CH340-V3-WIRING",
                status="DOUBT",
                severity="WARN",
                title=f"{comp.designator} ({model}) 供电电压未知，无法校核 V3 接法",
                message=f"{comp.designator} 的 VCC 网络 ({vcc_net or '未连接'}) 无法推断电压。",
                designators=[comp.designator],
                nets=[n for n in (vcc_net, v3_net) if n],
                page_uuid=comp.page_uuid,
                doubt_reason="无法确定 CH340 供电为 3.3V 还是 5V，请核实 V3 接法（3.3V 短接 VCC / 5V 经 100nF 电容接地）。",
                suggestion="在 drc_rules.yaml 的 power_nets 中声明 CH340 供电轨电压后复检。",
            )
        elif 2.9 <= vcc_v <= 3.6:
            # 3.3V 供电：V3 必须短接 VCC（同网或经 0Ω/磁珠直连）
            v3_linked_vcc = bool(v3_net and vcc_net and v3_net == vcc_net)
            if not v3_linked_vcc and v3_net:
                for ep in ctx.g.nets.get(v3_net, []):
                    peer = ctx.g.components.get(ep.designator)
                    if peer and (peer.is_inductor or (peer.is_resistor and (peer.resistance_ohm or 999) <= 1.0)):
                        if _two_pin_other_net(peer, v3_net) == vcc_net:
                            v3_linked_vcc = True
            if v3_linked_vcc:
                ctx.add_finding(
                    rule_id="SCH-CH340-V3-WIRING",
                    status="PASS",
                    severity="INFO",
                    title=f"{comp.designator} ({model}) 3.3V 供电 V3 已规范接 VCC",
                    message=f"{comp.designator} 在 {vcc_v}V 供电下 V3 与 VCC ({vcc_net}) 规范连通。",
                    designators=[comp.designator],
                    nets=[n for n in (vcc_net, v3_net) if n],
                    page_uuid=comp.page_uuid,
                )
            else:
                ctx.add_finding(
                    rule_id="SCH-CH340-V3-WIRING",
                    status="FAIL",
                    severity="ERROR",
                    title=f"{comp.designator} ({model}) 3.3V 供电时 V3 未短接 VCC",
                    message=f"依据 WCH 手册，{model} 在 3.3V 供电下必须将 V3 与 VCC 短接；当前 V3 位于 {v3_net or '悬空'}，将导致内部 LDO 欠压无法枚举 USB。",
                    designators=[comp.designator],
                    nets=[n for n in (vcc_net, v3_net) if n],
                    page_uuid=comp.page_uuid,
                    primitive_ids=[comp.primitive_id],
                    measured={"vcc_v": vcc_v, "v3_net": v3_net or "FLOAT"},
                    threshold={"required": "V3 == VCC when 3.3V"},
                    suggestion=f"将 {comp.designator}.V3 直接连接到 {vcc_net}（3.3V）。",
                )
        elif 4.5 <= vcc_v <= 5.5:
            # 5V 供电：严禁短接 5V，且必须挂 10nF~1uF 退耦电容到 GND
            v3_v = rails.get(v3_net or "").voltage_v if v3_net in rails else None
            if v3_net and ((vcc_net and v3_net == vcc_net) or (v3_v is not None and v3_v >= 4.5)):
                ctx.add_finding(
                    rule_id="SCH-CH340-V3-WIRING",
                    status="FAIL",
                    severity="FATAL",
                    title=f"{comp.designator} ({model}) 5V 供电下 V3 错接 5V 必烧芯片",
                    message=f"{model} 5V 供电时 V3 为内部 3.3V LDO 输出端，严禁接 5V（当前连至 {v3_net}），上电必损 USB PHY！",
                    designators=[comp.designator],
                    nets=[n for n in (vcc_net, v3_net) if n],
                    page_uuid=comp.page_uuid,
                    primitive_ids=[comp.primitive_id],
                    measured={"vcc_v": vcc_v, "v3_net": v3_net},
                    threshold={"required": "V3 -> 100nF cap -> GND (not 5V)"},
                    suggestion=f"断开 {comp.designator}.V3 与 5V 连接，改为经 100nF 退耦电容接地。",
                )
            else:
                gnd_caps = []
                if v3_net:
                    for ep in ctx.g.nets.get(v3_net, []):
                        peer = ctx.g.components.get(ep.designator)
                        if peer and peer.is_capacitor and _is_ground_net(_two_pin_other_net(peer, v3_net), rails):
                            gnd_caps.append(peer)
                if not gnd_caps:
                    ctx.add_finding(
                        rule_id="SCH-CH340-V3-WIRING",
                        status="FAIL",
                        severity="ERROR",
                        title=f"{comp.designator} ({model}) 5V 供电下 V3 缺退耦电容到 GND",
                        message=f"{model} 5V 供电时 V3 必须外接退耦电容（典型 100nF）到 GND，当前未检出接地电容。",
                        designators=[comp.designator],
                        nets=[n for n in (vcc_net, v3_net) if n],
                        page_uuid=comp.page_uuid,
                        primitive_ids=[comp.primitive_id],
                        suggestion=f"在 {comp.designator}.V3 与 GND 间补接 100nF (0.1µF) 退耦电容。",
                    )
                else:
                    ok_cap = any(c.capacitance_f is not None and 1e-8 <= c.capacitance_f <= 2.2e-6 for c in gnd_caps)
                    if ok_cap:
                        ctx.add_finding(
                            rule_id="SCH-CH340-V3-WIRING",
                            status="PASS",
                            severity="INFO",
                            title=f"{comp.designator} ({model}) 5V 供电 V3 退耦电容合规",
                            message=f"{comp.designator} V3 经 {[c.designator for c in gnd_caps]} 规范退耦至 GND。",
                            designators=[comp.designator, *[c.designator for c in gnd_caps]],
                            nets=[n for n in (vcc_net, v3_net) if n],
                            page_uuid=comp.page_uuid,
                        )
                    else:
                        ctx.add_finding(
                            rule_id="SCH-CH340-V3-WIRING",
                            status="DOUBT",
                            severity="WARN",
                            title=f"{comp.designator} ({model}) V3 退耦电容容值缺失或非常规",
                            message=f"V3 接地电容 {[c.designator for c in gnd_caps]} 未解析出 10nF~2.2µF 容值。",
                            designators=[comp.designator, *[c.designator for c in gnd_caps]],
                            nets=[n for n in (vcc_net, v3_net) if n],
                            page_uuid=comp.page_uuid,
                            doubt_reason="请核实 V3 退耦电容标称容值为 100nF (0.1µF)。",
                            suggestion="推荐采用 100nF X7R 退耦电容。",
                        )

        # CH340G 专属外接 12MHz 晶振检查
        if model == "CH340G":
            xi_xo = [p for p in comp.pins.values() if any(t.upper() in ("XI", "XO") for t in _split_pin_tokens(p.pin_name))]
            has_xtal = any(
                bool(p.net and any(re.match(r"^(?:Y|X)\d+", ep.designator, re.IGNORECASE) for ep in ctx.g.nets.get(p.net, [])))
                for p in xi_xo
            )
            if xi_xo and not has_xtal:
                ctx.add_finding(
                    rule_id="SCH-CH340-V3-WIRING",
                    status="FAIL",
                    severity="ERROR",
                    title=f"{comp.designator} (CH340G) 缺失外部 12MHz 晶振",
                    message="CH340G 无内置时钟（区别于 CH340C/N/E），XI/XO 引脚未连接外部晶振将无法工作。",
                    designators=[comp.designator],
                    nets=[p.net for p in xi_xo if p.net],
                    page_uuid=comp.page_uuid,
                    suggestion="补加 12MHz 晶振与 22pF 负载电容，或改用内置时钟的 CH340C/CH340N。",
                )


def _check_i2c(ctx: _Ctx, rails: dict[str, RailInfo]) -> None:
    i2c_buses: dict[str, dict[str, str]] = {}
    for net, eps in ctx.g.nets.items():
        m = _I2C_NET_RE.match(net)
        if m:
            prefix = (m.group(1) or "").strip("_-").upper()
            bus_idx = m.group(2) or m.group(3) or m.group(5) or ""
            sig = m.group(4).upper()
            bus_key = "_".join(part for part in (prefix, bus_idx) if part) or "DEFAULT"
            i2c_buses.setdefault(bus_key, {})[sig] = net
            continue
        pin_sigs = [
            tok.upper()
            for ep in eps
            for tok in _split_pin_tokens(ep.pin_name)
            if tok.upper() in ("SDA", "SCL") or re.match(r"^I2C\d*_(SDA|SCL)$", tok, re.IGNORECASE)
        ]
        if len(pin_sigs) >= 2:
            sig = "SDA" if any("SDA" in s for s in pin_sigs) else "SCL"
            i2c_buses.setdefault(f"AUTO_{net}", {})[sig] = net

    tier_min = ctx.rules["i2c_pullup_min_ohm"]
    tier_max = ctx.rules["i2c_pullup_max_ohm"]

    for bus_key, lines in i2c_buses.items():
        # 1. 上拉电阻核查
        for sig_name, net in lines.items():
            eps = ctx.g.nets.get(net, [])
            pullups: list[tuple[CompNode, str]] = []
            pulldowns: list[CompNode] = []
            attached_ics: list[CompNode] = []
            has_only_header = False
            for ep in eps:
                c = ctx.g.components.get(ep.designator)
                if not c:
                    continue
                if c.is_ic:
                    attached_ics.append(c)
                elif c.is_resistor:
                    other = _two_pin_other_net(c, net)
                    if _is_ground_net(other, rails):
                        pulldowns.append(c)
                    elif other:
                        ri = rails.get(other)
                        if (ri and (ri.voltage_v is None or ri.voltage_v > 0)) or re.search(r"VCC|VDD|3V3|5V|PWR", other, re.IGNORECASE):
                            pullups.append((c, other))
            if not attached_ics and not pullups and not pulldowns:
                continue
            has_only_header = len({c.designator for c in attached_ics}) <= 1 and any(
                ctx.g.components[ep.designator].is_connector for ep in eps if ep.designator in ctx.g.components
            )
            if pulldowns:
                ctx.add_finding(
                    rule_id="SCH-I2C-PULLUP",
                    status="FAIL",
                    severity="ERROR",
                    title=f"I2C 总线 {net} 误接下拉电阻到 GND",
                    message=f"I2C 为开漏总线，{net} 上检测到接 GND 的电阻 {[r.designator for r in pulldowns]}，会将总线拉死。",
                    designators=[r.designator for r in pulldowns],
                    nets=[net],
                    suggestion="改接上拉电阻（2.2kΩ–4.7kΩ）至总线对应供电轨。",
                )
                continue
            if not pullups:
                if has_only_header:
                    ctx.add_finding(
                        rule_id="SCH-I2C-PULLUP",
                        status="DOUBT",
                        severity="WARN",
                        title=f"I2C 外部接口 {net} 板内无上拉电阻",
                        message=f"{net} 仅连接单 IC 与外部接插件，板内未见上拉电阻，请确认外接模块是否自带上拉。",
                        designators=sorted({c.designator for c in attached_ics}),
                        nets=[net],
                        doubt_reason="无法确定外接 I2C 模块是否已内置上拉电阻，需人工核实。",
                        suggestion="若外部模块无上拉，请在板内补加 4.7kΩ 上拉至 VDD。",
                    )
                else:
                    fid = ctx.add_finding(
                        rule_id="SCH-I2C-PULLUP",
                        status="FAIL",
                        severity="ERROR",
                        title=f"I2C 总线 {net} 缺失上拉电阻",
                        message=f"I2C 总线 {net} 连接 {[c.designator for c in attached_ics]} 但未检测到上拉电阻，开漏总线无法产生高电平。",
                        designators=sorted({c.designator for c in attached_ics}),
                        nets=[net],
                        suggestion=f"在 {net} 与供电轨间补加 2.2kΩ–4.7kΩ 上拉电阻。",
                    )
                    ctx.add_work_order(
                        fid,
                        sorted({c.designator for c in attached_ics}),
                        "ERR_REQUIRES_TOPOLOGY_CHANGE",
                        f"I2C 总线 {net} 缺失上拉电阻，需新增电阻元件。",
                        [f"手动在 {net} 上添加 4.7kΩ 上拉电阻到对应逻辑供电轨。"],
                    )
                continue

            # 等效上拉阻值与上拉轨压检查
            ohms = [r.resistance_ohm for r, _ in pullups if r.resistance_ohm and r.resistance_ohm > 0]
            r_des = [r.designator for r, _ in pullups]
            pull_rails = sorted({rn for _, rn in pullups})
            if len(ohms) != len(pullups):
                ctx.add_finding(
                    rule_id="SCH-I2C-PULLUP",
                    status="DOUBT",
                    severity="WARN",
                    title=f"I2C {net} 上拉电阻 {r_des} 阻值缺失",
                    message=f"{net} 上拉电阻 {r_des} 阻值无法解析。",
                    designators=r_des,
                    nets=[net, *pull_rails],
                    doubt_reason="上拉电阻未标注有效阻值，请核实处于 1.5kΩ~10kΩ 区间。",
                    suggestion="核实并补全上拉电阻 Value（推荐 4.7kΩ）。",
                )
            else:
                r_eq = 1.0 / sum(1.0 / o for o in ohms)
                if r_eq < 1000.0 or r_eq > 20000.0:
                    fid = ctx.add_finding(
                        rule_id="SCH-I2C-PULLUP",
                        status="FAIL",
                        severity="ERROR",
                        title=f"I2C {net} 上拉阻值越界 ({_fmt_ohm(r_eq)})",
                        message=f"{net} 上拉等效阻值 {r_eq:.0f}Ω 超出硬合规区间 [1kΩ, 20kΩ]（过小导致灌电流超标，过大如 100kΩ 导致上升沿超时）。",
                        designators=r_des,
                        nets=[net, *pull_rails],
                        page_uuid=pullups[0][0].page_uuid,
                        primitive_ids=[r.primitive_id for r, _ in pullups],
                        measured={"pullup_ohm": round(r_eq, 1)},
                        threshold={"min_ohm": 1000.0, "max_ohm": 20000.0, "tier_min_ohm": tier_min, "tier_max_ohm": tier_max},
                        formula_evidence=f"R_eq = {r_eq:.1f} Ω not in [1000, 20000] Ω",
                        suggestion=f"将上拉电阻 {r_des} 更换为同封装 4.7kΩ 基础库电阻。",
                    )
                    if len(pullups) == 1:
                        r0 = pullups[0][0]
                        part = _lookup_std_resistor(ctx.kb, r0.footprint_norm, 4700.0, tol_pct=2.0)
                        ctx.add_replace_action(
                            fid,
                            r0,
                            target_lcsc_id=part["lcsc_id"] if part else None,
                            target_device_name=part["device_name"] if part else None,
                            expected_footprint=part["footprint"] if part else (r0.footprint_raw or "R0402"),
                            fallback_props={"Value": "4.7kΩ"},
                        )
                elif r_eq < tier_min or r_eq > tier_max:
                    ctx.add_finding(
                        rule_id="SCH-I2C-PULLUP",
                        status="DOUBT",
                        severity="WARN",
                        title=f"I2C {net} 上拉阻值 {_fmt_ohm(r_eq)} 超出当前档位推荐区间",
                        message=f"{net} 上拉等效阻值 {r_eq:.0f}Ω 虽在 [1kΩ, 20kΩ] 内，但超出当前档位 [{tier_min:.0f}Ω, {tier_max:.0f}Ω]。",
                        designators=r_des,
                        nets=[net, *pull_rails],
                        page_uuid=pullups[0][0].page_uuid,
                        measured={"pullup_ohm": round(r_eq, 1)},
                        threshold={"tier_min_ohm": tier_min, "tier_max_ohm": tier_max},
                        doubt_reason="请结合总线电容与通信速率（100kHz/400kHz）确认上升沿满足规范。",
                        suggestion="常规 3.3V/400kHz 推荐 2.2kΩ–4.7kΩ。",
                    )
                else:
                    ctx.add_finding(
                        rule_id="SCH-I2C-PULLUP",
                        status="PASS",
                        severity="INFO",
                        title=f"I2C {net} 上拉阻值 {_fmt_ohm(r_eq)} 合规",
                        message=f"{net} 经 {r_des} 上拉至 {pull_rails}，等效阻值 {r_eq:.0f}Ω 落入合规区间。",
                        designators=r_des,
                        nets=[net, *pull_rails],
                        page_uuid=pullups[0][0].page_uuid,
                        measured={"pullup_ohm": round(r_eq, 1)},
                        threshold={"tier_min_ohm": tier_min, "tier_max_ohm": tier_max},
                    )

            # 上拉轨压 vs 总线 IC 供电轨校验
            for pr in pull_rails:
                ri_p = rails.get(pr)
                if not ri_p or ri_p.voltage_v is None:
                    ctx.add_finding(
                        rule_id="SCH-I2C-PULLUP",
                        status="DOUBT",
                        severity="WARN",
                        title=f"I2C {net} 上拉目标轨 {pr} 电压未知",
                        message=f"{net} 上拉至 {pr}，但无法推断 {pr} 电压，无法校验是否超压。",
                        designators=r_des,
                        nets=[net, pr],
                        doubt_reason=f"无法推断上拉电源轨 {pr} 的电压。",
                        suggestion=f"在 drc_rules.yaml 的 power_nets 中声明 {pr} 电压。",
                    )
                    continue
                ic_vs = [(c, _ic_supply_voltage(c, rails)[0]) for c in {c.designator: c for c in attached_ics}.values()]
                low_non_ft = [
                    (c, v)
                    for c, v in ic_vs
                    if v is not None and ri_p.voltage_v > v + 0.3 and not _MCU_FAMILY_RE.search(c.full_ident)
                ]
                if low_non_ft:
                    c_bad, v_bad = low_non_ft[0]
                    ctx.add_finding(
                        rule_id="SCH-I2C-PULLUP",
                        status="FAIL",
                        severity="ERROR",
                        title=f"I2C {net} 上拉轨 ({ri_p.voltage_v}V) 高于从机 {c_bad.designator} 供电 ({v_bad}V)",
                        message=f"{net} 上拉至 {pr}({ri_p.voltage_v}V)，超过低压器件 {c_bad.designator}({c_bad.mpn}) 供电 {v_bad}V，存在倒灌烧毁风险。",
                        designators=[*r_des, c_bad.designator],
                        nets=[net, pr],
                        measured={"pullup_v": ri_p.voltage_v, "slave_vdd_v": v_bad},
                        threshold={"max_pullup_v": round(v_bad + 0.3, 2)},
                        suggestion=f"改上拉至 {v_bad}V 轨，或增加双电源 I2C 电平转换芯片（如 PCA9306 / BSS138）。",
                    )

        # 2. I2C 多从机 7-bit 地址冲突查重
        sda_net, scl_net = lines.get("SDA"), lines.get("SCL")
        bus_nets = [n for n in (sda_net, scl_net) if n]
        bus_ics: dict[str, CompNode] = {}
        for bn in bus_nets:
            for ep in ctx.g.nets.get(bn, []):
                c = ctx.g.components.get(ep.designator)
                if c and c.is_ic and not _MCU_FAMILY_RE.search(c.full_ident):
                    bus_ics[c.designator] = c
        if len(bus_ics) < 1:
            continue
        addr_map: dict[int, list[tuple[CompNode, str]]] = {}
        unknown_slaves: list[CompNode] = []
        for comp in bus_ics.values():
            matched_rule = next(
                (r for r in ctx.kb.get("i2c_addr_table", []) if re.search(r["pattern"], comp.full_ident, re.IGNORECASE)),
                None,
            )
            if not matched_rule:
                unknown_slaves.append(comp)
                continue
            addr, strap_desc, strap_err = _resolve_i2c_addr(ctx, comp, matched_rule, rails, sda_net, scl_net)
            if strap_err == "FLOAT":
                ctx.add_finding(
                    rule_id="SCH-I2C-ADDR-CONFLICT",
                    status="FAIL",
                    severity="ERROR",
                    title=f"I2C 从机 {comp.designator} 地址配置脚悬空 ({strap_desc})",
                    message=f"{comp.designator} ({comp.mpn}) 的地址脚 {strap_desc} 悬空，上电后 7-bit I2C 地址不确定。",
                    designators=[comp.designator],
                    nets=bus_nets,
                    page_uuid=comp.page_uuid,
                    suggestion=f"将 {comp.designator} 地址脚明确接 GND 或 VDD。",
                )
            elif strap_err == "DYNAMIC":
                unknown_slaves.append(comp)
            elif addr is not None:
                addr_map.setdefault(addr, []).append((comp, strap_desc))

        for addr, devs in addr_map.items():
            if len(devs) >= 2:
                des_list = [c.designator for c, _ in devs]
                desc_str = "；".join(f"{c.designator}({c.mpn}, {sd})" for c, sd in devs)
                ctx.add_finding(
                    rule_id="SCH-I2C-ADDR-CONFLICT",
                    status="FAIL",
                    severity="ERROR",
                    title=f"I2C 总线 {bus_key or 'I2C'} 地址 0x{addr:02X} 冲突 ({'/'.join(des_list)})",
                    message=f"同一 I2C 总线上多颗从机解析出相同 7-bit 地址 0x{addr:02X}：{desc_str}。",
                    designators=des_list,
                    nets=bus_nets,
                    page_uuid=devs[0][0].page_uuid,
                    measured={"conflict_addr_hex": f"0x{addr:02X}", "count": len(devs)},
                    threshold={"max_devices_per_addr": 1},
                    suggestion="修改其中一颗从机的地址配置脚（如将 A0/AD0/SA0 改拉高至 VDD），或拆分至独立 I2C 总线/I2C 多路复用器。",
                )
        if len(bus_ics) >= 2 and unknown_slaves:
            ctx.add_finding(
                rule_id="SCH-I2C-ADDR-CONFLICT",
                status="DOUBT",
                severity="WARN",
                title=f"I2C 总线含未收录/动态地址从机 ({[c.designator for c in unknown_slaves]})",
                message=f"总线上存在 {len(bus_ics)} 颗从机，其中 {[f'{c.designator}({c.mpn})' for c in unknown_slaves]} 不在内置地址表或由 GPIO 动态控制。",
                designators=[c.designator for c in unknown_slaves],
                nets=bus_nets,
                doubt_reason="未收录芯片 I2C 7-bit 地址或存在动态地址控制，无法保证零冲突，请人工核对数据手册。",
                suggestion="对照各从机手册确认 7-bit 地址两两唯一。",
            )


def _resolve_i2c_addr(
    ctx: _Ctx,
    comp: CompNode,
    rule: dict[str, Any],
    rails: dict[str, RailInfo],
    sda_net: str | None,
    scl_net: str | None,
) -> tuple[int | None, str, str | None]:
    mode = rule["mode"]
    if mode == "fixed":
        return int(rule["base_addr"]), "固定地址", None
    bits: list[int] = []
    descs: list[str] = []
    for aliases in rule.get("strap_pins", []):
        pin = next(
            (p for p in comp.pins.values() if any(t.upper() in {a.upper() for a in aliases} for t in _split_pin_tokens(p.pin_name))),
            None,
        )
        if pin is None:
            bits.append(0)
            descs.append(f"{aliases[0]}=默认0")
            continue
        state = _pin_logic_strap_state(ctx, pin, rails, sda_net, scl_net)
        if state in ("FLOAT", "DYNAMIC"):
            return None, pin.pin_name, state
        descs.append(f"{pin.pin_name}={state}")
        bits.append({"GND": 0, "VCC": 1, "SDA": 2, "SCL": 3}[state])
    if mode == "bitmask":
        addr = int(rule["base_addr"])
        for idx, b in enumerate(bits):
            if b not in (0, 1):
                return None, ",".join(descs), "DYNAMIC"
            addr |= b << idx
        return addr, ", ".join(descs), None
    if mode == "four_state":
        return int(rule["base_addr"]) + bits[0], ", ".join(descs), None
    if mode == "two_state_map":
        return int(rule["map"][str(bits[0])]), ", ".join(descs), None
    return None, "", "DYNAMIC"


def _pin_logic_strap_state(
    ctx: _Ctx,
    pin: PinNode,
    rails: dict[str, RailInfo],
    sda_net: str | None,
    scl_net: str | None,
) -> str:
    if pin.no_connected or not pin.net:
        return "FLOAT"
    if _is_ground_net(pin.net, rails):
        return "GND"
    if sda_net and pin.net == sda_net:
        return "SDA"
    if scl_net and pin.net == scl_net:
        return "SCL"
    ri = rails.get(pin.net)
    if ri and ri.voltage_v is not None and ri.voltage_v > 0:
        return "VCC"
    eps = ctx.g.nets.get(pin.net, [])
    if len(eps) <= 1:
        return "FLOAT"
    # 允许经单颗下拉/上拉电阻接地或接正轨
    for ep in eps:
        peer = ctx.g.components.get(ep.designator)
        if peer and peer.is_resistor:
            other = _two_pin_other_net(peer, pin.net)
            if _is_ground_net(other, rails):
                return "GND"
            ri_o = rails.get(other or "")
            if ri_o and ri_o.voltage_v is not None and ri_o.voltage_v > 0:
                return "VCC"
    return "DYNAMIC"


def _check_dcdc_feedback(ctx: _Ctx, rails: dict[str, RailInfo]) -> set[str]:
    """检查 DC-DC / 可调 LDO 反馈分压，返回所有参与反馈分压的电阻位号（供功率检查使用串联电流）。"""
    fb_resistors: set[str] = set()
    vref_kb = {k.upper(): float(v) for k, v in ctx.kb.get("dcdc_vref_v", {}).items()}
    vref_user = {k.upper(): float(v) for k, v in ctx.rules["dcdc_vref_overrides"].items()}
    tol_pct = ctx.rules["dcdc_vout_tol_pct"]

    for comp in ctx.g.components.values():
        if not comp.is_ic:
            continue
        fb_pin = next((p for p in comp.pins.values() if any(_FB_PIN_RE.match(t) for t in _split_pin_tokens(p.pin_name))), None)
        if not fb_pin or not fb_pin.net or _is_ground_net(fb_pin.net, rails):
            continue
        n_fb = fb_pin.net
        r_bots: list[CompNode] = []
        r_tops: list[tuple[CompNode, str]] = []
        for ep in ctx.g.nets.get(n_fb, []):
            peer = ctx.g.components.get(ep.designator)
            if not peer or not peer.is_resistor:
                continue
            other = _two_pin_other_net(peer, n_fb)
            if not other:
                continue
            if _is_ground_net(other, rails):
                r_bots.append(peer)
            else:
                r_tops.append((peer, other))

        if not r_bots and not r_tops:
            continue
        for r in r_bots:
            fb_resistors.add(r.designator)
        for r, _ in r_tops:
            fb_resistors.add(r.designator)

        if not r_bots or not r_tops:
            ctx.add_finding(
                rule_id="SCH-DCDC-VOUT",
                status="FAIL",
                severity="FATAL",
                title=f"稳压器 {comp.designator} 反馈分压开环（缺 {'R_bot' if not r_bots else 'R_top'}）",
                message=f"{comp.designator} ({comp.mpn}) 的 FB 网络 {n_fb} 缺少上下完整分压电阻，上电后输出电压将失控直冲输入电压！",
                designators=[comp.designator],
                nets=[n_fb],
                page_uuid=comp.page_uuid,
                primitive_ids=[comp.primitive_id],
                suggestion="补全反馈网络上分压电阻 R_top（接输出轨）与下分压电阻 R_bot（接 GND）。",
            )
            continue

        # 查 Vref（用户 overrides > 内置表）
        ident_up = comp.full_ident.upper()
        vref = next((v for k, v in vref_user.items() if k in ident_up), None)
        if vref is None:
            vref = next((v for k, v in vref_kb.items() if k in ident_up), None)
        if vref is None:
            ctx.add_finding(
                rule_id="SCH-DCDC-VOUT",
                status="DOUBT",
                severity="WARN",
                title=f"稳压器 {comp.designator} ({comp.mpn}) 未收录反馈基准电压 Vref",
                message=f"检测到 {comp.designator} ({comp.mpn}) 的 FB 分压电阻，但内置表及 overrides.dcdc_vref_overrides 未收录其 Vref。",
                designators=[comp.designator, *[r.designator for r in r_bots], *[r.designator for r, _ in r_tops]],
                nets=[n_fb, r_tops[0][1]],
                page_uuid=comp.page_uuid,
                doubt_reason=f"未收录芯片 {comp.mpn} 的反馈基准电压 Vref，需查 PDF 数据手册确认后再核算输出电压。",
                candidate_exemption={"tag": "UNKNOWN_DCDC_VREF", "query_hint": f"{comp.mpn} VFB Vref feedback voltage"},
                suggestion="调用模块④查手册确认 Vref，并补充到 drc_rules.yaml 的 overrides.dcdc_vref_overrides。",
            )
            continue

        top_ohms = [r.resistance_ohm for r, _ in r_tops if r.resistance_ohm and r.resistance_ohm > 0]
        bot_ohms = [r.resistance_ohm for r in r_bots if r.resistance_ohm and r.resistance_ohm > 0]
        if len(top_ohms) != len(r_tops) or len(bot_ohms) != len(r_bots):
            ctx.add_finding(
                rule_id="SCH-DCDC-VOUT",
                status="DOUBT",
                severity="WARN",
                title=f"稳压器 {comp.designator} 分压电阻阻值缺失",
                message=f"{comp.designator} FB 分压电阻缺少可解析阻值，无法核算输出电压。",
                designators=[comp.designator, *[r.designator for r in r_bots], *[r.designator for r, _ in r_tops]],
                nets=[n_fb],
                page_uuid=comp.page_uuid,
                doubt_reason="分压电阻缺少阻值属性。",
                suggestion="补全 R_top / R_bot 阻值后复检。",
            )
            continue

        r_top_eq = 1.0 / sum(1.0 / o for o in top_ohms)
        r_bot_eq = 1.0 / sum(1.0 / o for o in bot_ohms)
        v_calc = vref * (1.0 + r_top_eq / r_bot_eq)
        n_out = r_tops[0][1]
        ri_out = rails.get(n_out)
        v_target = ri_out.voltage_v if (ri_out and ri_out.source in ("RULE_EXPLICIT", "NET_NAME_REGEX", "VBUS_DEFAULT")) else None
        all_des = [comp.designator, *[r.designator for r, _ in r_tops], *[r.designator for r in r_bots]]
        formula = f"V_out = {vref} * (1 + {r_top_eq:.1f} / {r_bot_eq:.1f}) = {v_calc:.3f} V"

        if v_target is None:
            rails[n_out] = RailInfo(n_out, round(v_calc, 3), False, "DCDC_INFERRED", "DOUBT", f"由 {comp.designator} FB 分压算出")
            ctx.add_finding(
                rule_id="SCH-DCDC-VOUT",
                status="DOUBT",
                severity="WARN",
                title=f"{comp.designator} 算得输出 {v_calc:.2f}V，但网络 {n_out} 未声明目标电压",
                message=f"{comp.designator} 反馈分压算出输出电压 {v_calc:.2f}V，输出网络 {n_out} 命名未包含目标电压。",
                designators=all_des,
                nets=[n_out, n_fb],
                page_uuid=comp.page_uuid,
                measured={"v_out_calc_v": round(v_calc, 3), "v_ref_v": vref, "r_top_ohm": round(r_top_eq, 1), "r_bot_ohm": round(r_bot_eq, 1)},
                formula_evidence=formula,
                doubt_reason=f"输出网络 {n_out} 未声明目标电压，请确认 {v_calc:.2f}V 是否符合设计预期。",
                suggestion="在网名或 drc_rules.yaml power_nets 中明确目标电压。",
            )
            continue

        err_pct = abs(v_calc - v_target) / max(v_target, 1e-9) * 100.0
        if err_pct <= tol_pct:
            ctx.add_finding(
                rule_id="SCH-DCDC-VOUT",
                status="PASS",
                severity="INFO",
                title=f"{comp.designator} 输出 {v_calc:.2f}V 符合目标 {v_target:.2f}V",
                message=f"{formula}，相对目标轨 {n_out} ({v_target:.2f}V) 偏差 {err_pct:.2f}% ≤ {tol_pct:.1f}%。",
                designators=all_des,
                nets=[n_out, n_fb],
                page_uuid=comp.page_uuid,
                measured={"v_out_calc_v": round(v_calc, 3), "error_pct": round(err_pct, 2)},
                threshold={"target_v": v_target, "tol_pct": tol_pct},
                formula_evidence=formula,
            )
        elif err_pct <= 5.0:
            ctx.add_finding(
                rule_id="SCH-DCDC-VOUT",
                status="DOUBT",
                severity="WARN",
                title=f"{comp.designator} 输出 {v_calc:.2f}V 偏离目标 {v_target:.2f}V ({err_pct:.1f}%)",
                message=f"{formula}，超出当前档位 {tol_pct:.1f}% 容差但未超 5% 烧板门限。",
                designators=all_des,
                nets=[n_out, n_fb],
                page_uuid=comp.page_uuid,
                measured={"v_out_calc_v": round(v_calc, 3), "error_pct": round(err_pct, 2)},
                threshold={"target_v": v_target, "tol_pct": tol_pct},
                formula_evidence=formula,
                doubt_reason="输出电压偏差介于档位容差与 5% 之间，请确认后级芯片容差裕量。",
                suggestion="建议选用 1% E96 阻值进一步收紧输出偏差。",
            )
        else:
            r_top_ideal = r_bot_eq * (v_target / vref - 1.0)
            r_top_comp = r_tops[0][0]
            part = _lookup_std_resistor(ctx.kb, r_top_comp.footprint_norm, r_top_ideal, tol_pct=2.0)
            if part:
                v_new = vref * (1.0 + float(part["ohm"]) / r_bot_eq)
                sug = f"将上分压电阻 {r_top_comp.designator} 替换为同封装 {part['value']} ({part['lcsc_id']})，输出修正为 {v_new:.2f}V（误差 {(v_new - v_target) / v_target * 100:+.2f}%）。"
            else:
                sug = f"将上分压电阻 {r_top_comp.designator} 调整为约 {_fmt_ohm(r_top_ideal)} 使输出收敛至 {v_target:.2f}V ± 2%。"
            fid = ctx.add_finding(
                rule_id="SCH-DCDC-VOUT",
                status="FAIL",
                severity="FATAL" if v_calc > v_target * 1.15 else "ERROR",
                title=f"{comp.designator} 分压输出 {v_calc:.2f}V 严重偏离目标 {n_out} ({v_target:.2f}V)",
                message=f"{formula}，偏离目标轨 {n_out} ({v_target:.2f}V) 达 {(v_calc - v_target) / v_target * 100:+.1f}%，存在烧毁后级芯片风险！",
                designators=all_des,
                nets=[n_out, n_fb],
                page_uuid=comp.page_uuid,
                primitive_ids=[comp.primitive_id, r_top_comp.primitive_id],
                measured={"v_out_calc_v": round(v_calc, 3), "error_pct": round(err_pct, 2), "v_ref_v": vref},
                threshold={"target_v": v_target, "fail_tol_pct": 5.0},
                formula_evidence=formula,
                suggestion=sug,
            )
            if len(r_tops) == 1 and r_top_ideal > 0:
                ctx.add_replace_action(
                    fid,
                    r_top_comp,
                    target_lcsc_id=part["lcsc_id"] if part else None,
                    target_device_name=part["device_name"] if part else None,
                    expected_footprint=part["footprint"] if part else (r_top_comp.footprint_raw or "R0402"),
                    fallback_props={"Value": part["value"] if part else _fmt_ohm(r_top_ideal)},
                )
    return fb_resistors


def _check_resistor_power(ctx: _Ctx, rails: dict[str, RailInfo], fb_resistors: set[str]) -> None:
    derate_max = ctx.rules["max_resistor_power_ratio"]
    tier = ctx.rules["effective_tier"]

    for comp in ctx.g.components.values():
        if not comp.is_resistor or len(comp.pins) != 2 or comp.designator in fb_resistors:
            continue
        r_val = comp.resistance_ohm
        if r_val is None or r_val <= 0:
            continue
        p_list = list(comp.pins.values())
        n1, n2 = p_list[0].net, p_list[1].net
        if not n1 or not n2 or n1 == n2:
            continue
        ri1, ri2 = rails.get(n1), rails.get(n2)
        v1 = ri1.voltage_v if ri1 else None
        v2 = ri2.voltage_v if ri2 else None

        # 匿名网/未知电压轨上的低阻值电阻强制标 DOUBT
        if (v1 is None or v2 is None) and r_val <= 200.0:
            anon_or_unk = (ri1 and ri1.confidence == "DOUBT") or (ri2 and ri2.confidence == "DOUBT") or _ANON_NET_RE.match(n1) or _ANON_NET_RE.match(n2)
            if anon_or_unk:
                ctx.add_finding(
                    rule_id="SCH-RES-POWER",
                    status="DOUBT",
                    severity="WARN",
                    title=f"低阻值电阻 {comp.designator} ({_fmt_ohm(r_val)}) 位于未知电压网 ({n1}/{n2})",
                    message=f"{comp.designator} 阻值仅 {_fmt_ohm(r_val)}，但两端网络 {n1}/{n2} 存在未知电压或匿名网，无法核算功率降额。",
                    designators=[comp.designator],
                    nets=[n1, n2],
                    page_uuid=comp.page_uuid,
                    measured={"resistance_ohm": r_val},
                    doubt_reason="无法推断电阻两端压差（含匿名网或未声明电源轨），存在潜在过载风险，请人工确认。",
                    suggestion="在 drc_rules.yaml 的 power_nets 中声明对应网络电压并核对电阻封装功率。",
                )
                continue

        v_diff: float | None = None
        is_led_path = False
        if v1 is not None and v2 is not None:
            v_diff = abs(v1 - v2)
        elif v1 is not None or v2 is not None:
            known_v = v1 if v1 is not None else v2
            sig_net = n2 if v1 is not None else n1
            if known_v == 0.0:
                continue  # 仅一端接地、另一端信号网：需靠上侧轨评估
            # 若信号端接 LED/二极管，按保守 Vf=1.8V 估算最坏功耗
            sig_comps = [ctx.g.components[ep.designator] for ep in ctx.g.nets.get(sig_net, []) if ep.designator in ctx.g.components and ep.designator != comp.designator]
            if any(sc.is_diode_or_led for sc in sig_comps):
                v_diff = max(0.0, abs(known_v) - 1.8)
                is_led_path = True
            else:
                # 若是两颗电阻串联分压节点则按分压比例算；若为开漏/数字上拉网则按最坏对地压差；
                # 避免把接 IC 模拟/电源滤波脚的 10Ω 串联滤波电阻误当对地短路！
                other_rs = [sc for sc in sig_comps if sc.is_resistor and sc.resistance_ohm]
                is_pullup_bus = bool(re.search(r"(?:SDA|SCL|NRST|RST|RESET|BOOT|INT|KEY|BTN|SW\d|EN\b|CS\b)", sig_net, re.IGNORECASE))
                if len(other_rs) == 1:
                    r_other = other_rs[0].resistance_ohm or 0.0
                    v_diff = abs(known_v) * r_val / (r_val + r_other)
                elif is_pullup_bus or r_val >= 1000.0:
                    v_diff = abs(known_v)  # 仅对上拉/数字网按最坏对侧短路压差评估
                else:
                    continue

        if v_diff is None or v_diff <= 0:
            continue
        p_w = (v_diff * v_diff) / r_val
        p_mw = p_w * 1000.0
        if comp.rated_power_w is None:
            if p_mw >= 30.0:
                ctx.add_finding(
                    rule_id="SCH-RES-POWER",
                    status="DOUBT",
                    severity="WARN",
                    title=f"电阻 {comp.designator} 缺失额定功率与可识别封装",
                    message=f"{comp.designator} 实算功耗 {p_mw:.1f}mW，但未提供 Power(Watts) 且封装 {comp.footprint_raw or '空'} 无法识别。",
                    designators=[comp.designator],
                    nets=[n1, n2],
                    page_uuid=comp.page_uuid,
                    measured={"power_mw": round(p_mw, 3), "v_diff_v": round(v_diff, 3), "resistance_ohm": r_val},
                    doubt_reason="电阻缺少额定功率与标准封装尺寸，无法完成降额校验。",
                    suggestion="补充电阻封装（如 0603/0805/1206）或 Power(Watts) 属性。",
                )
            continue

        rated_mw = comp.rated_power_w * 1000.0
        derated_mw = rated_mw * derate_max
        ratio = p_w / comp.rated_power_w
        formula = f"P = {v_diff:.2f}^2 / {r_val:g} = {p_mw:.3f} mW vs {rated_mw:.1f} mW ({comp.footprint_norm or comp.footprint_raw} rated, {ratio * 100:.1f}% load)"

        if comp.max_working_voltage_v is not None and v_diff > comp.max_working_voltage_v:
            fid = ctx.add_finding(
                rule_id="SCH-RES-POWER",
                status="FAIL",
                severity="FATAL",
                title=f"电阻 {comp.designator} 跨压 {v_diff:.1f}V 超封装耐压上限 {comp.max_working_voltage_v:.0f}V",
                message=f"{comp.designator} ({comp.footprint_norm}) 两端压差 {v_diff:.2f}V 超过最高工作电压 {comp.max_working_voltage_v:.0f}V。",
                designators=[comp.designator],
                nets=[n1, n2],
                page_uuid=comp.page_uuid,
                primitive_ids=[comp.primitive_id],
                measured={"v_diff_v": round(v_diff, 3), "power_mw": round(p_mw, 3)},
                threshold={"max_working_voltage_v": comp.max_working_voltage_v},
                formula_evidence=formula,
                suggestion="改用更大耐压封装（如 1206/2512）或多颗串联分压。",
            )
            ctx.add_work_order(
                fid,
                [comp.designator],
                "ERR_RESERVED_KEY_FORBIDDEN",
                "解决耐压超标需更换更大封装或串联分压，严禁向 properties 写 Footprint 保留键。",
                ["方案 A：手动换用更大封装高压电阻。", "方案 B：拆为两颗同阻值串联分压。"],
            )
        elif p_w > comp.rated_power_w:
            r_par2 = r_val * 2.0
            p_par2 = p_mw / 2.0
            r_par3 = r_val * 3.0
            p_par3 = p_mw / 3.0
            fid = ctx.add_finding(
                rule_id="SCH-RES-POWER",
                status="FAIL",
                severity="FATAL",
                title=f"{comp.designator} ({comp.footprint_norm or comp.footprint_raw} {_fmt_ohm(r_val)}) 功耗 {p_mw:.1f}mW > {rated_mw:.0f}mW 严重过载",
                message=f"{comp.designator} 跨接在 {n1} 与 {n2} 间（压差 {v_diff:.2f}V），实算功耗 {p_mw:.3f}mW 超过 {comp.footprint_norm or comp.footprint_raw} 额定功率 {rated_mw:.1f}mW（{ratio * 100:.1f}% 过载必烧毁）；受白名单红线约束拒改封装，已生成受控改版工单。",
                designators=[comp.designator],
                nets=[n1, n2],
                page_uuid=comp.page_uuid,
                primitive_ids=[comp.primitive_id],
                measured={"power_mw": round(p_mw, 3), "v_diff_v": round(v_diff, 3), "resistance_ohm": r_val, "load_ratio": round(ratio, 4)},
                threshold={"rated_mw": round(rated_mw, 1), "derated_mw": round(derated_mw, 1)},
                formula_evidence=formula,
                suggestion=f"方案 A：手动换 1210 (500mW) 或 2512 (1W) 封装；方案 B：保持 {comp.footprint_norm or '原'} 封装拆 2 颗 {_fmt_ohm(r_par2)} 并联（单颗 {p_par2:.1f}mW）或 3 颗 {_fmt_ohm(r_par3)} 并联（单颗 {p_par3:.1f}mW）。",
            )
            ctx.add_work_order(
                fid,
                [comp.designator],
                "ERR_RESERVED_KEY_FORBIDDEN",
                f"{comp.designator} ({comp.footprint_norm or comp.footprint_raw} {_fmt_ohm(r_val)}) 功耗 {p_mw:.1f}mW 超过 {rated_mw:.1f}mW 额定上限，需换大封装或拆并联电阻；严禁向 properties 写入 Footprint 保留键或自动更改物理封装。",
                [
                    f"方案 A（升级封装保持单颗）：手动替换为 1210 (500mW, 负载 {p_mw / 500 * 100:.1f}%) 或 2512 (1000mW, 负载 {p_mw / 1000 * 100:.1f}%) 封装 {_fmt_ohm(r_val)} 电阻",
                    f"方案 B（保持 {comp.footprint_norm or '原'} 封装并联分担）：手动拆为 2 颗 {_fmt_ohm(r_par2)} 并联（单颗 {p_par2:.1f}mW < {rated_mw:.0f}mW）；满足 60% 降额改 3 颗 {_fmt_ohm(r_par3)} 并联（单颗 {p_par3:.1f}mW）",
                ],
            )
        elif p_w > comp.rated_power_w * derate_max:
            st = "DOUBT" if (tier == "standard" or is_led_path) else "FAIL"
            sev = "WARN" if st == "DOUBT" else "ERROR"
            fid = ctx.add_finding(
                rule_id="SCH-RES-POWER",
                status=st,
                severity=sev,
                title=f"{comp.designator} 功耗 {p_mw:.1f}mW 超过降额上限 {derated_mw:.1f}mW",
                message=f"{formula}，虽未超额定 {rated_mw:.1f}mW，但超过 {tier} 档 {derate_max * 100:.0f}% 降额阈值（{derated_mw:.1f}mW）。",
                designators=[comp.designator],
                nets=[n1, n2],
                page_uuid=comp.page_uuid,
                primitive_ids=[comp.primitive_id],
                measured={"power_mw": round(p_mw, 3), "v_diff_v": round(v_diff, 3), "resistance_ohm": r_val, "load_ratio": round(ratio, 4)},
                threshold={"rated_mw": round(rated_mw, 1), "derated_mw": round(derated_mw, 1)},
                formula_evidence=formula,
                doubt_reason="功耗位于降额线与额定值之间，请结合实际占空比/LED 压降与散热条件确认。" if st == "DOUBT" else None,
                suggestion="建议升级一档封装（如 0805→1206）或改双电阻并联留足热裕量。",
            )
            if st == "FAIL":
                ctx.add_work_order(
                    fid,
                    [comp.designator],
                    "ERR_RESERVED_KEY_FORBIDDEN",
                    "超出热降额上限需升级封装或并联分流，禁止自动修改封装。",
                    ["手动升级一档电阻封装或采用双电阻并联。"],
                )


def _check_cap_voltage(ctx: _Ctx, rails: dict[str, RailInfo]) -> None:
    k_cap = ctx.rules["min_cap_voltage_derating_ratio"]
    for comp in ctx.g.components.values():
        if not comp.is_capacitor or len(comp.pins) != 2:
            continue
        p_list = list(comp.pins.values())
        n1, n2 = p_list[0].net, p_list[1].net
        if not n1 or not n2 or n1 == n2:
            continue
        # 跳过晶振负载电容（OSC_IN/OSC_OUT/XI/XO）
        if any(_XTAL_PIN_RE.match(t) for n in (n1, n2) for ep in ctx.g.nets.get(n, []) for t in _split_pin_tokens(ep.pin_name)):
            continue
        ri1, ri2 = rails.get(n1), rails.get(n2)
        v1 = ri1.voltage_v if ri1 else None
        v2 = ri2.voltage_v if ri2 else None
        if v1 is None or v2 is None:
            if (ri1 and ri1.confidence == "DOUBT") or (ri2 and ri2.confidence == "DOUBT"):
                ctx.add_finding(
                    rule_id="SCH-CAP-VOLTAGE",
                    status="DOUBT",
                    severity="WARN",
                    title=f"电容 {comp.designator} 所接网络 ({n1}/{n2}) 电压未知",
                    message=f"{comp.designator} 跨接在 {n1} 与 {n2} 间，存在未知电压电源轨或匿名网，无法核验 ≥{k_cap:.1f}× 耐压降额。",
                    designators=[comp.designator],
                    nets=[n1, n2],
                    page_uuid=comp.page_uuid,
                    doubt_reason="无法推断电容两端直流工作电压，请核实耐压裕量。",
                    suggestion="在 drc_rules.yaml 的 power_nets 中声明轨压并确认电容额定耐压。",
                )
            continue
        v_app = abs(v1 - v2)
        if v_app <= 0.1:
            continue
        v_req = round(v_app * k_cap, 2)
        if comp.rated_voltage_v is None:
            ctx.add_finding(
                rule_id="SCH-CAP-VOLTAGE",
                status="DOUBT",
                severity="WARN",
                title=f"电容 {comp.designator} 缺失耐压属性（轨压 {v_app:.2f}V，要求 ≥{v_req:.1f}V）",
                message=f"{comp.designator} ({comp.value_raw}) 跨接 {v_app:.2f}V 直流压差，但未解析出额定耐压属性。",
                designators=[comp.designator],
                nets=[n1, n2],
                page_uuid=comp.page_uuid,
                measured={"applied_v": round(v_app, 3)},
                threshold={"min_rated_v": v_req, "derating_ratio": k_cap},
                doubt_reason="电容缺少额定耐压参数，无法验证 ≥1.5× 轨压降额，请人工核对 BOM/料号。",
                suggestion=f"确认 {comp.designator} 额定耐压 ≥ {v_req:.1f}V（推荐选用高一档耐压）。",
            )
            continue
        if comp.rated_voltage_v < v_req:
            sev = "FATAL" if comp.rated_voltage_v < v_app else "ERROR"
            fid = ctx.add_finding(
                rule_id="SCH-CAP-VOLTAGE",
                status="FAIL",
                severity=sev,
                title=f"电容 {comp.designator} 耐压不足 ({comp.rated_voltage_v:g}V < {v_req:.1f}V)",
                message=f"{comp.designator} 跨接 {v_app:.2f}V 轨，额定耐压 {comp.rated_voltage_v:g}V 低于 {k_cap:.1f}× 降额门槛 {v_req:.1f}V（ERR_VOLTAGE_MARGIN_INSUFFICIENT）。",
                designators=[comp.designator],
                nets=[n1, n2],
                page_uuid=comp.page_uuid,
                primitive_ids=[comp.primitive_id],
                measured={"rated_v": comp.rated_voltage_v, "applied_v": round(v_app, 3)},
                threshold={"min_rated_v": v_req, "derating_ratio": k_cap},
                formula_evidence=f"V_rating({comp.rated_voltage_v:g}V) < {k_cap:.1f} * {v_app:.2f}V = {v_req:.2f}V",
                suggestion=f"更换为同封装耐压 ≥ {v_req:.1f}V 的高耐压基础库电容。",
            )
            if comp.footprint_norm and comp.capacitance_f:
                cands = [
                    c
                    for c in ctx.kb.get("standard_cap_parts", {}).get(comp.footprint_norm, [])
                    if abs(float(c["farad"]) - comp.capacitance_f) / comp.capacitance_f <= 0.05 and float(c["voltage_v"]) >= v_req
                ]
                if cands:
                    c_best = min(cands, key=lambda x: float(x["voltage_v"]))
                    ctx.add_replace_action(
                        fid,
                        comp,
                        target_lcsc_id=c_best["lcsc_id"],
                        target_device_name=c_best["device_name"],
                        expected_footprint=c_best["footprint"],
                        fallback_props={"Value": c_best["value"]},
                    )
        else:
            ctx.add_finding(
                rule_id="SCH-CAP-VOLTAGE",
                status="PASS",
                severity="INFO",
                title=f"电容 {comp.designator} 耐压 {comp.rated_voltage_v:g}V 合规",
                message=f"{comp.designator} 跨压 {v_app:.2f}V，耐压 {comp.rated_voltage_v:g}V ≥ {v_req:.1f}V。",
                designators=[comp.designator],
                nets=[n1, n2],
                page_uuid=comp.page_uuid,
                measured={"rated_v": comp.rated_voltage_v, "applied_v": round(v_app, 3)},
                threshold={"min_rated_v": v_req, "derating_ratio": k_cap},
            )


def _match_ic_spec(comp: CompNode, kb: dict[str, Any]) -> dict[str, Any] | None:
    ident = comp.full_ident
    for spec in kb.get("ic_supply_specs", []):
        if re.search(spec["pattern"], ident, re.IGNORECASE):
            return spec
    return None


def _check_voltage_domains(ctx: _Ctx, rails: dict[str, RailInfo]) -> None:
    # 1. IC 供电轨电压合规检查 (SCH-VOLT-IC-SUPPLY)
    ic_v_map: dict[str, float] = {}
    for comp in ctx.g.components.values():
        if not comp.is_ic:
            continue
        v_sup, sup_net = _ic_supply_voltage(comp, rails)
        if v_sup is not None:
            ic_v_map[comp.designator] = v_sup
        spec = _match_ic_spec(comp, ctx.kb)
        if not spec or v_sup is None:
            continue
        v_min, v_max = float(spec["v_min"]), float(spec["v_max"])
        if v_sup < v_min - 0.05 or v_sup > v_max + 0.05:
            sev = "FATAL" if v_sup > v_max + 0.05 else "ERROR"
            reason = f"超过最高耐压 {v_max}V（必烧毁）" if v_sup > v_max else f"低于最低工作电压 {v_min}V（无法正常工作）"
            fid = ctx.add_finding(
                rule_id="SCH-VOLT-IC-SUPPLY",
                status="FAIL",
                severity=sev,
                title=f"{comp.designator} ({spec['family']}) 误接 {v_sup:g}V 电源轨 ({sup_net})",
                message=f"{comp.designator} ({comp.mpn or spec['family']}) 额定供电 [{v_min}V, {v_max}V]，实接 {sup_net} ({v_sup:g}V)，{reason}。",
                designators=[comp.designator],
                nets=[sup_net] if sup_net else [],
                page_uuid=comp.page_uuid,
                primitive_ids=[comp.primitive_id],
                measured={"supply_v": v_sup},
                threshold={"v_min_v": v_min, "v_max_v": v_max},
                formula_evidence=f"V_rail({v_sup:g}V) not in [{v_min}V, {v_max}V]",
                suggestion=f"更换为适配 {v_sup:g}V 供电的同封装 Pin-to-Pin 芯片，或调整供电轨电压。",
            )
            rep = spec.get("replacement_3v3") if v_sup < v_min else None
            if rep and float(rep["v_min"]) <= v_sup <= float(rep["v_max"]):
                orig_fam = normalize_ic_package_family(comp.footprint_raw)
                exp_fam = str(rep["expected_footprint_family"]).upper()
                pin_ok = len(comp.pins) == 0 or len(comp.pins) == int(rep["expected_pin_count"])
                if (orig_fam == exp_fam or not orig_fam) and pin_ok:
                    ctx.add_replace_action(
                        fid,
                        comp,
                        target_lcsc_id=rep["target_lcsc_id"],
                        target_device_name=rep["target_device_name"],
                        expected_footprint=comp.footprint_raw or exp_fam,
                        require_pin_to_pin=True,
                        expected_pin_count=int(rep["expected_pin_count"]),
                        fallback_props=None,
                    )
                    ctx.findings[-1]["suggestion"] = (
                        f"已生成 Pin-to-Pin 同封装白名单替换计划：{comp.designator} → {rep['target_device_name']} ({rep['target_lcsc_id']})。"
                    )
                else:
                    ctx.add_work_order(
                        fid,
                        [comp.designator],
                        "ERR_RESERVED_KEY_FORBIDDEN",
                        f"原器件封装 {orig_fam} / 引脚数 {len(comp.pins)} 与目标 {rep['target_device_name']} ({exp_fam}, {rep['expected_pin_count']}P) 不匹配，拒绝跨封装自动替换。",
                        [f"手动替换为与 {orig_fam} 同封装的 3.3V 兼容逻辑芯片（如 74LVC04）。"],
                    )

    # 2. 跨电压域信号直连检查 + 两阶段 FT 5V 容忍零误报豁免 (SCH-VOLT-CROSS-SIGNAL)
    shifter_pats = [re.compile(p, re.IGNORECASE) for p in ctx.kb.get("level_shifter_ics", [])]
    user_ft_exempts = {
        (str(item.get("designator") or "").upper(), str(item.get("pin") or "").upper()): str(item.get("reason") or "drc_rules.yaml 豁免")
        for item in ctx.rules["valid_5v_tolerant_pins"]
        if isinstance(item, dict)
    }

    for net, eps in ctx.g.nets.items():
        if _is_ground_net(net, rails) or (net in rails and rails[net].voltage_v is not None):
            continue
        ic_eps: list[tuple[CompNode, PinNode, float]] = []
        has_shifter = False
        for ep in eps:
            c = ctx.g.components.get(ep.designator)
            if not c or not c.is_ic:
                continue
            if any(p.search(c.full_ident) for p in shifter_pats):
                has_shifter = True
            if c.designator in ic_v_map:
                ic_eps.append((c, ep, ic_v_map[c.designator]))
        if has_shifter or len({c.designator for c, _, _ in ic_eps}) < 2:
            continue
        v_hi = max(v for _, _, v in ic_eps)
        v_lo = min(v for _, _, v in ic_eps)
        if v_hi - v_lo <= 0.7:
            continue

        # 检查每个低压端引脚是否具备 5V 容忍能力
        hi_des = sorted({c.designator for c, _, v in ic_eps if v >= v_hi - 0.1})
        for lo_c, lo_p, lo_v in ic_eps:
            if lo_v > v_lo + 0.1:
                continue
            pin_tokens = [t.upper() for t in _split_pin_tokens(lo_p.pin_name)]
            is_analog = any(re.match(r"^ADC\d*|AIN\d*|DAC\d*", t) for t in pin_tokens) and "ADC" in net.upper()

            # 豁免 1: 用户 drc_rules.yaml 显式白名单
            u_reason = next(
                (user_ft_exempts[(lo_c.designator.upper(), tk)] for tk in (*pin_tokens, lo_p.pin_number.upper()) if (lo_c.designator.upper(), tk) in user_ft_exempts),
                None,
            )
            if u_reason:
                ctx.add_finding(
                    rule_id="SCH-VOLT-CROSS-SIGNAL",
                    status="PASS",
                    severity="INFO",
                    title=f"跨压信号 {net} ({lo_c.designator}.{lo_p.pin_name}) 已按白名单豁免",
                    message=f"{net} 连接 {v_hi:g}V 器件 {hi_des} 与 {lo_v:g}V 引脚 {lo_c.designator}.{lo_p.pin_name}，命中合规豁免（{u_reason}）。",
                    designators=[lo_c.designator, *hi_des],
                    nets=[net],
                    page_uuid=lo_c.page_uuid,
                    measured={"high_rail_v": v_hi, "low_rail_v": lo_v},
                    threshold={"max_delta_v": 0.7},
                    exempted=True,
                    exemption_reason=u_reason,
                )
                continue

            # 豁免 2: 74LVC 等原生 5V 容忍输入芯片
            spec = _match_ic_spec(lo_c, ctx.kb)
            if spec and spec.get("io_5v_tolerant") and v_hi <= 5.5:
                ctx.add_finding(
                    rule_id="SCH-VOLT-CROSS-SIGNAL",
                    status="PASS",
                    severity="INFO",
                    title=f"跨压信号 {net} ({lo_c.designator}) 原生 5V 容忍放行",
                    message=f"{lo_c.designator} ({spec['family']}) 支持 5V 容忍输入（最高 5.5V），直连 {v_hi:g}V 合法。",
                    designators=[lo_c.designator, *hi_des],
                    nets=[net],
                    page_uuid=lo_c.page_uuid,
                    exempted=True,
                    exemption_reason=f"VERIFIED_5V_TOLERANT_IC: {spec['family']} inputs are 5V-tolerant",
                )
                continue

            # 豁免 3: 内置 MCU FT 引脚表（满足 TC-01b STM32 FT 5V 容忍零误报）
            ft_status = _lookup_mcu_ft_status(lo_c, pin_tokens, lo_v, v_hi, is_analog, ctx.kb)
            if ft_status == "FT_PASS":
                ctx.add_finding(
                    rule_id="SCH-VOLT-CROSS-SIGNAL",
                    status="PASS",
                    severity="INFO",
                    title=f"跨压信号 {net} ({lo_c.designator}.{lo_p.pin_name}) 命中 FT 5V 容忍放行",
                    message=f"{lo_c.designator} ({lo_c.mpn}) 的 {lo_p.pin_name} 在 {lo_v:g}V 供电下属官方 FT (Five-volt Tolerant) 引脚，直连 {v_hi:g}V 信号合法（TC-01b 合法例外）。",
                    designators=[lo_c.designator, *hi_des],
                    nets=[net],
                    page_uuid=lo_c.page_uuid,
                    measured={"high_rail_v": v_hi, "low_rail_v": lo_v},
                    threshold={"max_delta_v": 0.7},
                    exempted=True,
                    exemption_reason=f"VERIFIED_5V_TOLERANT_FT: {lo_c.mpn} {lo_p.pin_name} is FT (5V-tolerant) at VDD={lo_v:g}V",
                )
            elif ft_status == "NON_FT_FAIL" or (spec and spec.get("strictly_no_5v_tolerant")):
                ctx.add_finding(
                    rule_id="SCH-VOLT-CROSS-SIGNAL",
                    status="FAIL",
                    severity="ERROR",
                    title=f"跨电压域直连 {net}：{v_hi:g}V 直灌非 5V 容忍脚 {lo_c.designator}.{lo_p.pin_name} ({lo_v:g}V)",
                    message=f"信号网 {net} 将 {v_hi:g}V 器件 {hi_des} 直接连至非 5V 容忍低压脚 {lo_c.designator}.{lo_p.pin_name} ({lo_c.mpn}, {lo_v:g}V)，易击穿 IO 钳位二极管！",
                    designators=[lo_c.designator, *hi_des],
                    nets=[net],
                    page_uuid=lo_c.page_uuid,
                    primitive_ids=[lo_c.primitive_id],
                    measured={"high_rail_v": v_hi, "low_rail_v": lo_v},
                    threshold={"max_delta_v": 0.7},
                    formula_evidence=f"V_high({v_hi:g}V) - V_low({lo_v:g}V) = {v_hi - lo_v:.2f}V > 0.7V (non-5V-tolerant pin)",
                    suggestion="在跨压信号线上增加双向电平转换芯片（TXS0108/BSS138）或电阻分压网络。",
                )
            else:
                ctx.add_finding(
                    rule_id="SCH-VOLT-CROSS-SIGNAL",
                    status="DOUBT",
                    severity="WARN",
                    title=f"跨压信号 {net}：{lo_c.designator}.{lo_p.pin_name} ({lo_v:g}V) 直连 {v_hi:g}V，待核实 5V 容忍",
                    message=f"网络 {net} 连接 {v_hi:g}V 器件 {hi_des} 与 {lo_v:g}V 引脚 {lo_c.designator}.{lo_p.pin_name} ({lo_c.mpn})，本地精简表未收录其 5V 容忍属性。",
                    designators=[lo_c.designator, *hi_des],
                    nets=[net],
                    page_uuid=lo_c.page_uuid,
                    measured={"high_rail_v": v_hi, "low_rail_v": lo_v},
                    threshold={"max_delta_v": 0.7},
                    formula_evidence=f"V_high({v_hi:g}V) - V_low({lo_v:g}V) = {v_hi - lo_v:.2f}V > 0.7V",
                    doubt_reason=f"需调用模块④查 {lo_c.mpn} 手册核实 {lo_p.pin_name} 是否标注 FT (5V-tolerant)，无证据绝不静默放行。",
                    candidate_exemption={
                        "tag": "CROSS_VOLTAGE_CANDIDATE",
                        "query_hint": f"{lo_c.mpn or lo_c.designator} {lo_p.pin_name} FT 5V tolerant",
                    },
                    suggestion="调用 pdf_datasheet_locate.py 查验引脚 I/O structure；确认 FT 后留痕豁免，否则加电平转换。",
                )


def _lookup_mcu_ft_status(
    comp: CompNode,
    pin_tokens: list[str],
    vdd_v: float,
    v_hi: float,
    is_analog: bool,
    kb: dict[str, Any],
) -> str:
    ident_up = comp.full_ident.upper()
    for fam, info in kb.get("mcu_ft_pins", {}).items():
        if fam.upper() in ident_up:
            ft_set = {p.upper() for p in info.get("ft_pins", [])}
            non_ft_set = {p.upper() for p in info.get("non_ft_pins", [])}
            if any(t in non_ft_set for t in pin_tokens) or is_analog:
                return "NON_FT_FAIL"
            if any(t in ft_set for t in pin_tokens) and vdd_v >= float(info.get("vdd_min_for_ft_v", 2.0)) and v_hi <= min(5.5, vdd_v + 4.0):
                return "FT_PASS"
            return "UNKNOWN"
    return "UNKNOWN"


def _check_mcu_minsys(ctx: _Ctx, rails: dict[str, RailInfo]) -> None:
    for comp in ctx.g.components.values():
        if not comp.is_ic:
            continue
        is_mcu = bool(_MCU_FAMILY_RE.search(comp.full_ident)) or (
            len(comp.pins) >= 20
            and any(_PWR_PIN_RE.match(t) for p in comp.pins.values() for t in _split_pin_tokens(p.pin_name))
            and any(_RESET_PIN_RE.match(t) for p in comp.pins.values() for t in _split_pin_tokens(p.pin_name))
        )
        if not is_mcu:
            continue
        ident_up = comp.full_ident.upper()
        is_esp32 = "ESP32" in ident_up
        is_stm_like = bool(re.search(r"STM32|GD32|CH32|AT32", ident_up))

        # 5a. 电源/地引脚完整性 (SCH-MCU-POWER-PINS)
        vdd_pins, gnd_pins, vdda_pins = [], [], []
        float_pwr: list[str] = []
        float_epad: list[str] = []
        short_pwr_gnd: list[str] = []
        for p in comp.pins.values():
            toks = [t.upper() for t in _split_pin_tokens(p.pin_name)]
            if any(_PWR_PIN_RE.match(t) for t in toks):
                vdd_pins.append(p)
                if any(t == "VDDA" for t in toks):
                    vdda_pins.append(p)
                if p.no_connected or not p.net or len(ctx.g.nets.get(p.net, [])) <= 1:
                    float_pwr.append(f"{p.pin_name}(#{p.pin_number})")
                    ctx.flagged_float_pins.add((comp.designator, p.pin_number))
                elif _is_ground_net(p.net, rails):
                    short_pwr_gnd.append(f"{p.pin_name}->{p.net}")
            elif any(_GND_PIN_RE.match(t) for t in toks):
                gnd_pins.append(p)
                if p.no_connected or not p.net or len(ctx.g.nets.get(p.net, [])) <= 1:
                    if any(t in ("EP", "EPAD") for t in toks):
                        float_epad.append(f"{p.pin_name}(#{p.pin_number})")
                    else:
                        float_pwr.append(f"{p.pin_name}(#{p.pin_number})")
                        ctx.flagged_float_pins.add((comp.designator, p.pin_number))

        if short_pwr_gnd:
            ctx.add_finding(
                rule_id="SCH-MCU-POWER-PINS",
                status="FAIL",
                severity="FATAL",
                title=f"MCU {comp.designator} 电源脚与地短接 ({', '.join(short_pwr_gnd)})",
                message=f"MCU {comp.designator} 电源引脚被直接连至地网：{short_pwr_gnd}，上电短路！",
                designators=[comp.designator],
                nets=[p.net for p in vdd_pins if p.net],
                page_uuid=comp.page_uuid,
                suggestion="立即更正电源引脚连接至正确供电轨。",
            )
        if float_pwr:
            ctx.add_finding(
                rule_id="SCH-MCU-POWER-PINS",
                status="FAIL",
                severity="FATAL",
                title=f"MCU {comp.designator} 关键电源/地引脚悬空 ({', '.join(float_pwr)})",
                message=f"MCU {comp.designator} ({comp.mpn}) 存在悬空或 NC 电源/地引脚：{float_pwr}，将导致芯片无法启动或 ADC/PLL 异常。",
                designators=[comp.designator],
                nets=[],
                page_uuid=comp.page_uuid,
                primitive_ids=[comp.primitive_id],
                suggestion="将所有 VDD/VDDA/VBAT 接供电轨，VSS/VSSA 接地。",
            )
        if float_epad:
            ctx.add_finding(
                rule_id="SCH-MCU-POWER-PINS",
                status="DOUBT",
                severity="WARN",
                title=f"MCU {comp.designator} 底部散热焊盘 EPAD 悬空",
                message=f"{comp.designator} 散热焊盘 {float_epad} 未连接，部分 QFN 芯片要求 EPAD 必须接地。",
                designators=[comp.designator],
                nets=[],
                page_uuid=comp.page_uuid,
                doubt_reason="请对照手册确认 EPAD 是否要求接 GND。",
                suggestion="如手册要求接地，将 EPAD 连至 GND 并打散热过孔。",
            )
        # VDDA vs VDD 压差核查
        vdd_vs = [rails[p.net].voltage_v for p in vdd_pins if p.net in rails and rails[p.net].voltage_v and not any(t.upper() == "VDDA" for t in _split_pin_tokens(p.pin_name))]
        vdda_vs = [rails[p.net].voltage_v for p in vdda_pins if p.net in rails and rails[p.net].voltage_v]
        if vdd_vs and vdda_vs and abs(vdda_vs[0] - vdd_vs[0]) > 0.3:
            ctx.add_finding(
                rule_id="SCH-MCU-POWER-PINS",
                status="FAIL",
                severity="ERROR",
                title=f"MCU {comp.designator} VDDA ({vdda_vs[0]}V) 与 VDD ({vdd_vs[0]}V) 压差超 0.3V",
                message=f"{comp.designator} 模拟供电 VDDA ({vdda_vs[0]}V) 与数字供电 VDD ({vdd_vs[0]}V) 不一致，违反数据手册约束。",
                designators=[comp.designator],
                nets=[p.net for p in vdda_pins if p.net],
                page_uuid=comp.page_uuid,
                suggestion="保证 VDDA 与 VDD 同电压供电（可经磁珠滤波）。",
            )

        # 5b. BOOT / Strapping 引脚核查 (SCH-MCU-BOOT，含 BOOT_0 -> BOOT0 拼写漂移定位)
        boot0 = next((p for p in comp.pins.values() if any(t.upper() == "BOOT0" for t in _split_pin_tokens(p.pin_name))), None)
        if boot0:
            bn = boot0.net
            deg = len(ctx.g.nets.get(bn, [])) if bn else 0
            if boot0.no_connected or not bn or deg <= 1:
                ctx.flagged_float_pins.add((comp.designator, boot0.pin_number))
                # 搜索拼写漂移配对网（如 BOOT_0 vs BOOT0）
                canon = re.sub(r"[_\-\s]", "", bn or "").upper()
                typo_target = next(
                    (
                        cand
                        for cand, eps in ctx.g.nets.items()
                        if cand != bn and re.sub(r"[_\-\s]", "", cand).upper() == (canon or "BOOT0") and len(eps) >= 1
                    ),
                    None,
                )
                if bn and typo_target:
                    fid = ctx.add_finding(
                        rule_id="SCH-MCU-BOOT",
                        status="FAIL",
                        severity="ERROR",
                        title=f"MCU {comp.designator} BOOT0 网标拼写漂移 ({bn} → {typo_target})",
                        message=f"MCU {comp.designator}.BOOT0 挂在孤立网络 '{bn}'，而图中另存在 '{typo_target}' 网络，导致 BOOT0 实际悬空无法稳定启动。",
                        designators=[comp.designator],
                        nets=[bn, typo_target],
                        page_uuid=comp.page_uuid,
                        primitive_ids=[comp.primitive_id],
                        suggestion=f"将错标网络 '{bn}' 重命名为 '{typo_target}'。",
                    )
                    ctx.add_rename_net_actions(fid, bn, typo_target)
                else:
                    ctx.add_finding(
                        rule_id="SCH-MCU-BOOT",
                        status="FAIL",
                        severity="ERROR",
                        title=f"MCU {comp.designator} BOOT0 引脚悬空/未下拉",
                        message=f"{comp.designator}.BOOT0（网络 {bn or '悬空'}）未接下拉电阻或 GND，上电后启动模式随机漂移。",
                        designators=[comp.designator],
                        nets=[bn] if bn else [],
                        page_uuid=comp.page_uuid,
                        primitive_ids=[comp.primitive_id],
                        suggestion="将 BOOT0 经 10kΩ 电阻下拉至 GND（或直接接 GND）。",
                    )
            elif bn in rails and rails[bn].voltage_v and rails[bn].voltage_v > 0:
                ctx.add_finding(
                    rule_id="SCH-MCU-BOOT",
                    status="DOUBT",
                    severity="WARN",
                    title=f"MCU {comp.designator} BOOT0 直接硬拉高至 {bn}",
                    message=f"{comp.designator}.BOOT0 直接连至正电源 {bn}，上电将恒定进入系统 Bootloader 而非用户 Flash。",
                    designators=[comp.designator],
                    nets=[bn],
                    page_uuid=comp.page_uuid,
                    doubt_reason="请确认是否刻意固定进入串口下载模式。",
                    suggestion="正常量产/运行应用应经 10kΩ 下拉至 GND。",
                )

        # 5c. 复位脚检查 (SCH-MCU-RESET)
        rst_pin = next((p for p in comp.pins.values() if any(_RESET_PIN_RE.match(t) for t in _split_pin_tokens(p.pin_name))), None)
        if rst_pin:
            rn = rst_pin.net
            if _is_ground_net(rn, rails):
                ctx.add_finding(
                    rule_id="SCH-MCU-RESET",
                    status="FAIL",
                    severity="FATAL",
                    title=f"MCU {comp.designator} 复位脚 {rst_pin.pin_name} 短接至 GND",
                    message=f"{comp.designator}.{rst_pin.pin_name} 被直接接至地网 {rn}，MCU 将永久处于复位态无法运行。",
                    designators=[comp.designator],
                    nets=[rn] if rn else [],
                    page_uuid=comp.page_uuid,
                    suggestion="断开复位脚对地直连，改接规范 RC 复位电路。",
                )
            elif is_stm_like and rn and rn in rails and rails[rn].voltage_v and rails[rn].voltage_v > 0:
                ctx.add_finding(
                    rule_id="SCH-MCU-RESET",
                    status="FAIL",
                    severity="ERROR",
                    title=f"MCU {comp.designator} NRST 硬短接电源 {rn}",
                    message=f"STM32/CH32 类 NRST 直接硬短接 {rn} 会阻断内部看门狗复位与 SWD 硬件复位！",
                    designators=[comp.designator],
                    nets=[rn],
                    page_uuid=comp.page_uuid,
                    suggestion="断开 NRST 与 VDD 直连，挂 100nF 电容到 GND（可按需加 10kΩ 上拉）。",
                )
            elif is_esp32 and (not rn or len(ctx.g.nets.get(rn, [])) <= 1):
                ctx.flagged_float_pins.add((comp.designator, rst_pin.pin_number))
                ctx.add_finding(
                    rule_id="SCH-MCU-RESET",
                    status="FAIL",
                    severity="ERROR",
                    title=f"ESP32 {comp.designator} {rst_pin.pin_name} 悬空缺上拉",
                    message=f"{comp.designator}.{rst_pin.pin_name} 悬空，ESP32 必须外接 10kΩ 上拉至 3V3 + 0.1~1µF 电容到 GND 才能上电复位启动。",
                    designators=[comp.designator],
                    nets=[rn] if rn else [],
                    page_uuid=comp.page_uuid,
                    suggestion="补加 10kΩ 上拉电阻至 3V3 与 100nF/1µF 延时电容到 GND。",
                )
            elif is_stm_like and rn:
                has_cap = any(
                    ctx.g.components[ep.designator].is_capacitor
                    and _is_ground_net(_two_pin_other_net(ctx.g.components[ep.designator], rn), rails)
                    for ep in ctx.g.nets.get(rn, [])
                    if ep.designator in ctx.g.components
                )
                if not has_cap:
                    ctx.add_finding(
                        rule_id="SCH-MCU-RESET",
                        status="DOUBT",
                        severity="WARN",
                        title=f"MCU {comp.designator} NRST 未检出接地去耦电容",
                        message=f"{comp.designator}.NRST ({rn}) 未挂接地滤波电容，工业环境易受干扰误复位。",
                        designators=[comp.designator],
                        nets=[rn],
                        page_uuid=comp.page_uuid,
                        doubt_reason="虽然芯片内置弱上拉，但建议 NRST 就近挂 100nF 电容到 GND 防干扰复位。",
                        suggestion="在 NRST 与 GND 间加 100nF 滤波电容。",
                    )

        # 5d. SWD 调试脚与去耦电容数量初检 (SCH-MCU-DEBUG-DECAP)
        swd_pins = [p for p in comp.pins.values() if any(t.upper() in ("SWDIO", "SWCLK", "SWDCLK") for t in _split_pin_tokens(p.pin_name))]
        if swd_pins:
            bad_swd = [p for p in swd_pins if p.net and (_is_ground_net(p.net, rails) or (p.net in rails and rails[p.net].voltage_v))]
            if bad_swd:
                ctx.add_finding(
                    rule_id="SCH-MCU-DEBUG-DECAP",
                    status="FAIL",
                    severity="ERROR",
                    title=f"MCU {comp.designator} SWD 调试脚短接电源/地",
                    message=f"{comp.designator} 调试脚 {[f'{p.pin_name}->{p.net}' for p in bad_swd]} 直接短接电源或地，无法烧录调试。",
                    designators=[comp.designator],
                    nets=[p.net for p in bad_swd if p.net],
                    page_uuid=comp.page_uuid,
                    suggestion="释放 SWDIO/SWCLK 调试口并引出至烧录排针或测试点。",
                )
            elif all(not p.net or len(ctx.g.nets.get(p.net, [])) <= 1 for p in swd_pins):
                ctx.add_finding(
                    rule_id="SCH-MCU-DEBUG-DECAP",
                    status="DOUBT",
                    severity="WARN",
                    title=f"MCU {comp.designator} 未引出 SWD 调试接口",
                    message=f"{comp.designator} 的 SWDIO/SWCLK 均未连接任何排针或测试点。",
                    designators=[comp.designator],
                    nets=[],
                    page_uuid=comp.page_uuid,
                    doubt_reason="未引出 SWD 烧录口，请确认是否完全依赖串口/USB Bootloader 烧录。",
                    suggestion="建议引出 SWDIO/SWCLK/GND 测试点或 4P 调试排针。",
                )

        # 去耦电容数量初检
        vdd_nets = {p.net for p in vdd_pins if p.net and not _is_ground_net(p.net, rails)}
        if vdd_nets:
            decap_ids: set[str] = set()
            for vn in vdd_nets:
                for ep in ctx.g.nets.get(vn, []):
                    peer = ctx.g.components.get(ep.designator)
                    if peer and peer.is_capacitor and _is_ground_net(_two_pin_other_net(peer, vn), rails):
                        if peer.capacitance_f is None or (1e-8 <= peer.capacitance_f <= 2.2e-6):
                            decap_ids.add(peer.designator)
            n_vdd = len(vdd_pins)
            if len(decap_ids) == 0:
                ctx.add_finding(
                    rule_id="SCH-MCU-DEBUG-DECAP",
                    status="FAIL",
                    severity="ERROR",
                    title=f"MCU {comp.designator} 电源轨 {sorted(vdd_nets)} 缺少高频去耦电容",
                    message=f"{comp.designator} 共 {n_vdd} 个电源脚，但在 {sorted(vdd_nets)} 到 GND 间检出 0 颗 100nF 级去耦电容。",
                    designators=[comp.designator],
                    nets=sorted(vdd_nets),
                    page_uuid=comp.page_uuid,
                    measured={"decap_count": 0, "vdd_pin_count": n_vdd},
                    threshold={"min_decap_count": max(1, n_vdd - 1)},
                    suggestion="为每组 VDD/VDDA 引脚就近配置 1 颗 100nF 去耦电容到 GND。",
                )
            elif len(decap_ids) < max(1, n_vdd - 1):
                ctx.add_finding(
                    rule_id="SCH-MCU-DEBUG-DECAP",
                    status="DOUBT",
                    severity="WARN",
                    title=f"MCU {comp.designator} 去耦电容数量偏少 ({len(decap_ids)} < {n_vdd} 电源脚)",
                    message=f"{comp.designator} 含 {n_vdd} 个电源脚，仅检出 {len(decap_ids)} 颗 100nF 级去耦电容 ({sorted(decap_ids)})。",
                    designators=[comp.designator, *sorted(decap_ids)],
                    nets=sorted(vdd_nets),
                    page_uuid=comp.page_uuid,
                    measured={"decap_count": len(decap_ids), "vdd_pin_count": n_vdd},
                    threshold={"recommended_decap_count": n_vdd},
                    doubt_reason="去耦电容颗数少于 MCU 电源脚数，建议确认每个 VDD/VDDA 脚均就近去耦。",
                    suggestion="按每对 VDD/VSS 至少 1 颗 100nF 补齐并配合 PCB 规则 PCB-05 核查物理距离。",
                )


# ==============================================================================
# 六、原生 SCH_Drc 双形态兼容融合与总入口
# ==============================================================================


def normalize_native_sch_drc(raw_drc: Any) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """兼容 01 归一结构、V4.1.126 扁平数组与旧版 3 层嵌套树三种原生 SCH_Drc 形态。"""
    items: list[dict[str, Any]] = []
    counts = {"fatal_error": 0, "error": 0, "warn": 0}
    if not raw_drc:
        return items, counts

    def _norm_sev(s: str) -> str:
        low = (s or "warn").lower()
        if "fatal" in low:
            return "fatalError"
        if "err" in low:
            return "error"
        return "warn"

    if isinstance(raw_drc, dict) and isinstance(raw_drc.get("items"), list):
        src_list = raw_drc["items"]
    elif isinstance(raw_drc, list):
        src_list = raw_drc
    else:
        return items, counts

    def _walk_tree(node: dict[str, Any], inherited_sev: str = "warn", inherited_rule: str = "UNKNOWN") -> None:
        sev = _norm_sev(str(node.get("type") or node.get("severity") or inherited_sev))
        if isinstance(node.get("list"), list):
            next_rule = str(node.get("rule") or node.get("name") or inherited_rule).strip().upper().replace(" ", "_")
            for child in node["list"]:
                if isinstance(child, dict):
                    _walk_tree(child, sev, next_rule)
            return
        prims = node.get("primitives")
        if isinstance(prims, list):
            rule = str(node.get("rule") or node.get("name") or inherited_rule).strip().upper().replace(" ", "_")
            items.append({"severity": sev, "rule": rule, "net": node.get("net"), "primitives": prims})
        else:
            rule = str(node.get("rule") or inherited_rule).strip().upper().replace(" ", "_")
            items.append(
                {
                    "severity": sev,
                    "rule": rule,
                    "net": node.get("net"),
                    "primitives": [
                        {
                            "primitive_id": str(node.get("primitiveId") or node.get("primitive_id") or ""),
                            "sheet": str(node.get("sheet") or ""),
                            "designator": str(node.get("designator") or ""),
                            "name": str(node.get("name") or node.get("explanation") or ""),
                        }
                    ],
                }
            )

    for elem in src_list:
        if isinstance(elem, dict):
            _walk_tree(elem)

    for it in items:
        sev = it["severity"]
        cnt = max(1, len(it.get("primitives") or []))
        if sev == "fatalError":
            counts["fatal_error"] += cnt
        elif sev == "error":
            counts["error"] += cnt
        else:
            counts["warn"] += cnt
    return items, counts


def _merge_native_drc(ctx: _Ctx, native_drc_raw: Any) -> dict[str, int]:
    items, counts = normalize_native_sch_drc(native_drc_raw)
    for it in items:
        sev = it["severity"]
        rule = str(it["rule"] or "UNKNOWN").upper()
        rule_id = f"NATIVE-SCH-{rule}"
        prims = it.get("primitives") or []
        if rule == "CHECKFLOATPIN":
            # 与已由增强规则接管的电源/BOOT/Type-C 悬空脚去重
            prims = [
                p
                for p in prims
                if (str(p.get("designator") or ""), str(p.get("name") or "")) not in ctx.flagged_float_pins
            ]
            if not prims:
                continue
        des_list = sorted({str(p.get("designator") or "") for p in prims if p.get("designator")})
        pids = [str(p.get("primitive_id") or p.get("primitiveId") or "") for p in prims if p.get("primitive_id") or p.get("primitiveId")]
        sheet_uuid = str(prims[0].get("sheet") or "") if prims else ""
        if sev in ("fatalError", "error"):
            ctx.add_finding(
                rule_id=rule_id,
                status="FAIL",
                severity="FATAL" if sev == "fatalError" else "ERROR",
                title=f"原生原理图 DRC 报错：{rule} ({len(prims)} 处)",
                message=f"嘉立创EDA 原生 SCH_Drc 检出 {sev} 级违规 {rule}，涉及 {len(prims)} 个图元（位号：{des_list or '见图元ID'}）。",
                designators=des_list,
                nets=[str(it["net"])] if it.get("net") else [],
                page_uuid=sheet_uuid,
                primitive_ids=pids[:20],
                source="native_sch_drc",
                suggestion=f"按原生 SCH_Drc 规则 {rule} 修复对应原理图连线或属性。",
            )
        else:
            ctx.add_finding(
                rule_id=rule_id,
                status="DOUBT",
                severity="WARN",
                title=f"原生原理图 DRC 警告：{rule} ({len(prims)} 处)",
                message=f"嘉立创EDA 原生 SCH_Drc 检出 {len(prims)} 处 {rule} 警告（位号：{des_list or '见图元ID'}）。",
                designators=des_list,
                nets=[str(it["net"])] if it.get("net") else [],
                page_uuid=sheet_uuid,
                primitive_ids=pids[:20],
                doubt_reason=f"原生 ERC/DRC {rule} 警告（如未用引脚悬空或属性与编码不匹配），请工程师确认是否符合预期。",
                source="native_sch_drc",
                suggestion="对确认未用的 GPIO 可按需补标 NO_CONNECT；对 ATTRMATCHCODE 建议用同封装匹配立创料号 replace。",
            )
    return counts


def _extract_rules(effective_rules: dict[str, Any]) -> dict[str, Any]:
    er = effective_rules or {}
    tier = str(er.get("effective_tier") or (er.get("profile") or {}).get("tier") or "standard").lower()
    if tier not in TIER_SCH_DEFAULTS:
        tier = "standard"
    base = dict(TIER_SCH_DEFAULTS[tier])
    ov = dict(er.get("overrides") or {})
    sch_alias = dict(er.get("schematic") or {})
    # 向后兼容别名归一化
    alias_map = {
        "cap_voltage_margin_min": "min_cap_voltage_derating_ratio",
        "resistor_power_derating_max": "max_resistor_power_ratio",
        "dcdc_vout_tol_pct": "dcdc_vout_tol_pct",
        "i2c_pullup_min_ohm": "i2c_pullup_min_ohm",
        "i2c_pullup_max_ohm": "i2c_pullup_max_ohm",
        "typec_cc_tol_pct": "typec_cc_tol_pct",
        "dcdc_vref_overrides": "dcdc_vref_overrides",
    }
    for old_k, new_k in alias_map.items():
        if old_k in sch_alias and new_k not in ov:
            ov[new_k] = sch_alias[old_k]

    cap_ratio = max(1.5, float(ov.get("min_cap_voltage_derating_ratio", base["min_cap_voltage_derating_ratio"])))
    res_ratio = min(0.80, float(ov.get("max_resistor_power_ratio", base["max_resistor_power_ratio"])))
    dcdc_tol = min(10.0, float(ov.get("dcdc_vout_tol_pct", base["dcdc_vout_tol_pct"])))
    cc_tol = min(10.0, float(ov.get("typec_cc_tol_pct", base["typec_cc_tol_pct"])))
    i2c_min = max(500.0, float(ov.get("i2c_pullup_min_ohm", base["i2c_pullup_min_ohm"])))
    i2c_max = min(47000.0, float(ov.get("i2c_pullup_max_ohm", base["i2c_pullup_max_ohm"])))

    af = dict(er.get("schematic_autofix") or {})
    ex = dict(er.get("exemptions") or {})
    return {
        "effective_tier": tier,
        "min_cap_voltage_derating_ratio": cap_ratio,
        "max_resistor_power_ratio": res_ratio,
        "dcdc_vout_tol_pct": dcdc_tol,
        "typec_cc_tol_pct": cc_tol,
        "i2c_pullup_min_ohm": i2c_min,
        "i2c_pullup_max_ohm": i2c_max,
        "dcdc_vref_overrides": dict(ov.get("dcdc_vref_overrides") or {}),
        "power_nets": dict(er.get("power_nets") or {}),
        "autofix_enabled": bool(af.get("enabled", True)),
        "allow_replace_same_footprint": bool(af.get("allow_replace_same_footprint", True)),
        "allow_update_value_fallback": bool(
            af.get("allow_update_value_fallback", sch_alias.get("autofix_allow_update_fallback", True))
        ),
        "allow_netlabel_and_wire_rename": bool(af.get("allow_netlabel_and_wire_rename", True)),
        "allow_add_no_connect": bool(af.get("allow_add_no_connect", True)),
        "valid_5v_tolerant_pins": list(ex.get("valid_5v_tolerant_pins") or ex.get("voltage_tolerant_pins") or []),
        "typec_non_ufp_connectors": list(ex.get("typec_non_ufp_connectors") or []),
    }


def run_sch_precheck(
    sch_snapshot: dict[str, Any],
    effective_rules: dict[str, Any],
    *,
    kb_path: Path | None = None,
) -> dict[str, Any]:
    """模块一原理图增强预检主入口（100% 离线确定性纯 Python）。"""
    kb = load_kb(kb_path)
    rules = _extract_rules(effective_rules)
    graph = build_sch_graph(sch_snapshot, kb)
    rails = infer_rail_voltages(graph, rules["power_nets"], kb)
    ctx = _Ctx(graph, rules, kb)

    # 五大烧板坑确定性检查
    _check_typec_cc(ctx, rails)
    _check_uart_and_ch340(ctx, rails)
    _check_i2c(ctx, rails)
    fb_resistors = _check_dcdc_feedback(ctx, rails)
    _check_resistor_power(ctx, rails, fb_resistors)
    _check_cap_voltage(ctx, rails)
    _check_voltage_domains(ctx, rails)
    _check_mcu_minsys(ctx, rails)

    # 原生 SCH_Drc 融合与去重
    native_counts = _merge_native_drc(ctx, sch_snapshot.get("native_drc"))

    fix_plan = {
        "schema_version": "1.0.0",
        "project_id": graph.project_id,
        "actions": ctx.actions,
        "rejected_work_orders": ctx.work_orders,
    }
    return {
        "findings": ctx.findings,
        "fix_plan": fix_plan,
        "native_sch_drc_counts": native_counts,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="原理图烧板坑确定性预检与白名单修复计划生成器")
    ap.add_argument("--snapshot", required=True, help="sch_snapshot.json 路径")
    ap.add_argument("--rules-json", default=None, help="可选 effective_rules.json 路径")
    ap.add_argument("--out", default=None, help="输出结果 JSON 路径（默认打印到 stdout）")
    args = ap.parse_args(argv)
    snap = json.loads(Path(args.snapshot).read_text(encoding="utf-8"))
    rules = json.loads(Path(args.rules_json).read_text(encoding="utf-8")) if args.rules_json else {}
    res = run_sch_precheck(snap, rules)
    text = json.dumps(res, ensure_ascii=False, indent=2)
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
    else:
        print(text)
    return 1 if any(f["status"] == "FAIL" and not f["exempted"] for f in res["findings"]) else 0


if __name__ == "__main__":
    raise SystemExit(main())
