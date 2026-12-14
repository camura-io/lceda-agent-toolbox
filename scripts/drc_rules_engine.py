"""模块一规则配置加载、6 维精密分级与嘉立创硬底线钳位引擎（仅标准库 + PyYAML）。

核心职责（严格对齐 00_review_and_synthesis.md 与 04_rules_tiering_skill_and_tests.md）：
1. 加载默认基线 rules/drc_rules.default.yaml，兼容解析用户 drc_rules.yaml 与历史别名；
2. 6 维只读自动分级（D1 有效铜层、D2 最小引脚距、D3 双指标密度与双面、D4 电源域、D5 高速/晶振、D6 近极限）；
3. 5 向硬底线钳位（FLOOR / CEILING / LOCK_TRUE / LOCK_SUPERSET / CROSS_FIELD）输出 RULE_FLOOR_CLAMPED；
4. 独立校验 overrides.dcdc_vref_overrides 字典，并将引擎内部 13 项策略打包入只读 effective_rules.tier_behavior；
5. 提供 --validate 离线毫秒级预检 CLI（--strict-config 遇钳位返回退出码 12，语法错返回 13）。
"""

from __future__ import annotations

import argparse
import copy
import json
import math
import re
import sys
from pathlib import Path
from typing import Any

import yaml

MIL_TO_MM = 0.0254
DEFAULT_RULES_PATH = Path(__file__).resolve().parent.parent / "rules" / "drc_rules.default.yaml"

TIER_ORDER = {"standard": 1, "precision": 2, "strict": 3}
TIER_LABELS = {"standard": "L1 常规打样档", "precision": "L2 精密板档", "strict": "L3 严苛/高密/混压档"}

# V4.1.126 T3 实测精确 9 个 EDA 系统保留键（LOCK_SUPERSET 不可删减）
EDA_RESERVED_KEYS: tuple[str, ...] = (
    "Symbol",
    "SymbolName",
    "Device",
    "DeviceName",
    "Devices",
    "Footprint",
    "FootprintName",
    "Footprints",
    "Unique ID",
)
POLICY_PROTECTED_SCH_KEYS: tuple[str, ...] = (
    "Designator",
    "Add into BOM",
    "Convert to PCB",
    "Add into PCB",
)

_ALLOWED_TOP_SECTIONS = {
    "schema_version", "profile", "power_nets", "overrides",
    "schematic", "schematic_autofix", "exemptions", "disclaimer",
}
_VALID_ENUMS = {
    "tier": {"auto", "standard", "precision", "strict"},
    "target_process": {"jlc_free", "jlc_standard", "jlc_precision"},
    "smt_line": {"economy", "standard", "hand_solder"},
    "board_edge_cut": {"cnc", "vcut"},
    "copper_source": {"auto", "explicit"},
}

# 网络与封装分类正则（已实测排除 BOOT0/BOOT1/SWDIO/SWCLK 假阳性）
_RE_GND = re.compile(r"^(?:A|P|D|E|C|S)?GND\d*$|^VSS[A-Z0-9_]*$|^GNDA\d*$|^COM\d*$", re.I)
_RE_PWR_EXCLUDE = re.compile(r"(?:_EN|_PG|_PGOOD|_GOOD|_SENSE|_DET|_FAULT|_OK|_FLAG|_CTRL|_MON)$", re.I)
_RE_PWR_NET = re.compile(
    r"^(?:VBUS\d*|VBAT\d*|VIN\d*|VOUT\d*|VCC[A-Z0-9_]*|VDD[A-Z0-9_]*|AVDD[A-Z0-9_]*|DVDD[A-Z0-9_]*|"
    r"PWR[A-Z0-9_]*|POWER[A-Z0-9_]*|RAIL[A-Z0-9_]*|V_?\d+V\d*|SYS_?\d+V\d*|\+?\d+(?:\.\d+)?V\d*|\+?\d+V\d+)$",
    re.I,
)
_RE_VOLT_VAL = re.compile(r"(?:^|[^0-9A-Z])(\d+)[Vv](\d+)(?:$|[^0-9])|(?:^|[^0-9A-Z])(\d+(?:\.\d+)?)[Vv](?:$|[^0-9A-Z])")
_RE_SW_NODE_EXCLUDE = re.compile(r"^(?:BOOT\d*|SWDIO|SWCLK|SWO|SW\d*_?KEY.*|KEY\d*)$", re.I)
_RE_SW_NODE = re.compile(r"^(?:(?:BUCK|BOOST|DCDC|REG\d*|SMPS)_?SW\d*|SW\d*|LX\d*|PH\d*|PHASE\d*)$", re.I)
_RE_HV_AC = re.compile(r"^(?:AC[_-]|MAINS|HV[_-]|LINE_?AC|NEUTRAL|220V|110V)", re.I)
_RE_HS_L3 = re.compile(r"(?:^|_)(?:RGMII|RMII|MDIO|MDI[PN]\d*|ETH\d*|MIPI|SDIO|DDR\d*|PCIE|HDMI|RF\d*|ANT\d*|ANTENNA)(?:$|_|\d)", re.I)
_RE_HS_L2 = re.compile(r"(?:^|_)(?:USB_?[DP]M?|USB_?[DP]|CAN[HL]\d*|RS485|AVDD|VREF\d*|AIN\d*|OSC_?(?:IN|OUT)|XTAL\d*|HSE_?(?:IN|OUT)|LSE_?(?:IN|OUT))(?:$|_)", re.I)
_RE_XTAL_DES = re.compile(r"^[YX]\d+$", re.I)
_RE_XTAL_FP = re.compile(r"(?:CRYSTAL|XTAL|HC-?49|OSC|3225|2016|5032|2520)", re.I)
_RE_PKG_L3 = re.compile(r"(?:^|[^A-Z0-9])(?:BGA|FBGA|TFBGA|VFBGA|WLCSP|0201|01005)(?:$|[^A-Z0-9])", re.I)
_RE_PKG_L2 = re.compile(r"(?:^|[^A-Z0-9])(?:0402|QFN|LQFP|TQFP|LGA|TYPE-?C|USB-?C)(?:$|[^A-Z0-9])", re.I)


class RulesConfigError(RuntimeError):
    """规则文件解析或 Schema 校验失败异常（退出码 13）。"""

    def __init__(self, code: str, message: str, details: Any = None) -> None:
        super().__init__(f"[{code}] {message}")
        self.code = code
        self.message = message
        self.details = details


def _is_valid_pos_num(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val)) and float(val) > 0.0


def _layer_bucket(layers: int) -> str:
    if layers >= 6:
        return "layers_6_plus"
    if layers >= 4:
        return "layers_4"
    return "layers_1_2"


def _tier_max(a: str, b: str) -> str:
    return a if TIER_ORDER[a] >= TIER_ORDER[b] else b


def load_default_rules(path: Path | None = None) -> dict[str, Any]:
    """加载内置默认规则配置（默认 rules/drc_rules.default.yaml）。"""
    target = Path(path) if path else DEFAULT_RULES_PATH
    if not target.is_file():
        raise RulesConfigError("ERR_CONFIG_SCHEMA_INVALID", f"默认规则文件不存在: {target}")
    try:
        data = yaml.safe_load(target.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise RulesConfigError("ERR_CONFIG_SCHEMA_INVALID", f"默认规则 YAML 解析失败: {exc}") from exc
    if not isinstance(data, dict):
        raise RulesConfigError("ERR_CONFIG_SCHEMA_INVALID", "默认规则 YAML 顶层必须为字典")
    return data


def _load_user_yaml(user_rules_path: Path | None) -> dict[str, Any]:
    if user_rules_path is None:
        return {}
    p = Path(user_rules_path)
    if not p.is_file():
        raise RulesConfigError("ERR_CONFIG_SCHEMA_INVALID", f"自定义规则文件不存在: {p}")
    try:
        raw = yaml.safe_load(p.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise RulesConfigError("ERR_CONFIG_SCHEMA_INVALID", f"自定义规则 YAML 语法错误: {exc}") from exc
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise RulesConfigError("ERR_CONFIG_SCHEMA_INVALID", "自定义规则 YAML 顶层必须为映射对象")
    return raw


def _normalize_user_config(raw: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """规范化用户配置与向后兼容别名，并收集未知键。"""
    unknown_keys: list[str] = []
    for k in raw:
        if k not in _ALLOWED_TOP_SECTIONS:
            unknown_keys.append(str(k))

    norm: dict[str, Any] = {
        "profile": {},
        "power_nets": {},
        "overrides": {},
        "schematic_autofix": {},
        "exemptions": {},
    }

    # 1) profile
    prof = raw.get("profile")
    if prof is not None:
        if not isinstance(prof, dict):
            raise RulesConfigError("ERR_CONFIG_SCHEMA_INVALID", "profile 必须为映射对象")
        prof_copy = copy.deepcopy(prof)
        if "edge_cut_mode" in prof_copy and "board_edge_cut" not in prof_copy:
            prof_copy["board_edge_cut"] = prof_copy.pop("edge_cut_mode")
        elif "edge_cut_mode" in prof_copy:
            prof_copy.pop("edge_cut_mode")
        # 兼容旧版顶层铜厚键
        ct = dict(prof_copy.get("copper_thickness") or {})
        if "copper_thickness" in prof_copy and not isinstance(prof_copy["copper_thickness"], dict):
            raise RulesConfigError("ERR_CONFIG_SCHEMA_INVALID", "profile.copper_thickness 必须为映射对象")
        for old_k, new_k in (("copper_weight_outer_oz", "outer_oz"), ("copper_weight_inner_oz", "inner_oz")):
            if old_k in prof_copy:
                val = prof_copy.pop(old_k)
                ct.setdefault(new_k, val)
        if ct:
            prof_copy["copper_thickness"] = ct
        allowed_prof = {"tier", "target_process", "smt_line", "board_edge_cut", "copper_thickness"}
        for k in list(prof_copy):
            if k not in allowed_prof:
                unknown_keys.append(f"profile.{k}")
                prof_copy.pop(k)
        norm["profile"] = prof_copy

    # 2) power_nets
    pn = raw.get("power_nets")
    if pn is not None:
        if not isinstance(pn, dict):
            raise RulesConfigError("ERR_CONFIG_SCHEMA_INVALID", "power_nets 必须为映射对象")
        for net_name, cfg in pn.items():
            if not isinstance(cfg, dict):
                raise RulesConfigError("ERR_CONFIG_SCHEMA_INVALID", f"power_nets.{net_name} 必须为对象")
            for num_k in ("voltage_v", "max_current_a"):
                if num_k in cfg and cfg[num_k] is not None and not _is_valid_pos_num(cfg[num_k]):
                    raise RulesConfigError("ERR_CONFIG_SCHEMA_INVALID", f"power_nets.{net_name}.{num_k} 必须为正数: {cfg[num_k]!r}")
            if "is_plane_or_pour_ok" in cfg and not isinstance(cfg["is_plane_or_pour_ok"], bool):
                raise RulesConfigError("ERR_CONFIG_SCHEMA_INVALID", f"power_nets.{net_name}.is_plane_or_pour_ok 必须为布尔值")
            norm["power_nets"][str(net_name)] = dict(cfg)

    # 3) overrides + schematic.* 兼容别名
    ov = raw.get("overrides")
    if ov is not None:
        if not isinstance(ov, dict):
            raise RulesConfigError("ERR_CONFIG_SCHEMA_INVALID", "overrides 必须为映射对象")
        ov_copy = copy.deepcopy(ov)
        for old_k, new_k in (
            ("decoupling_max_dist_mm", "max_decouple_dist_mm"),
            ("ipc2221_temp_rise_c", "ipc_max_temp_rise_c"),
        ):
            if old_k in ov_copy:
                val = ov_copy.pop(old_k)
                ov_copy.setdefault(new_k, val)
        norm["overrides"] = ov_copy

    # 4) schematic_autofix
    af = raw.get("schematic_autofix")
    if af is not None:
        if not isinstance(af, dict):
            raise RulesConfigError("ERR_CONFIG_SCHEMA_INVALID", "schematic_autofix 必须为映射对象")
        norm["schematic_autofix"] = copy.deepcopy(af)

    # schematic.* 向后兼容别名映射（对齐 02）
    sch_sec = raw.get("schematic")
    if sch_sec is not None:
        if not isinstance(sch_sec, dict):
            raise RulesConfigError("ERR_CONFIG_SCHEMA_INVALID", "schematic 必须为映射对象")
        sch_alias_ov = {
            "cap_voltage_margin_min": "min_cap_voltage_derating_ratio",
            "resistor_power_derating_max": "max_resistor_power_ratio",
            "dcdc_vout_tol_pct": "dcdc_vout_tol_pct",
            "i2c_pullup_min_ohm": "i2c_pullup_min_ohm",
            "i2c_pullup_max_ohm": "i2c_pullup_max_ohm",
            "typec_cc_tol_pct": "typec_cc_tol_pct",
            "dcdc_vref_overrides": "dcdc_vref_overrides",
        }
        for sk, sv in sch_sec.items():
            if sk in sch_alias_ov:
                norm["overrides"].setdefault(sch_alias_ov[sk], sv)
            elif sk == "autofix_allow_update_fallback":
                norm["schematic_autofix"].setdefault("allow_update_value_fallback", sv)
            else:
                unknown_keys.append(f"schematic.{sk}")

    # 5) exemptions
    ex = raw.get("exemptions")
    if ex is not None:
        if not isinstance(ex, dict):
            raise RulesConfigError("ERR_CONFIG_SCHEMA_INVALID", "exemptions 必须为映射对象")
        ex_copy = copy.deepcopy(ex)
        if "edge_connectors" in ex_copy:
            raw_ec = ex_copy.pop("edge_connectors")
            ex_copy.setdefault("edge_connector_whitelist", raw_ec)
        if "voltage_tolerant_pins" in ex_copy:
            raw_vt = ex_copy.pop("voltage_tolerant_pins")
            ex_copy.setdefault("valid_5v_tolerant_pins", raw_vt)
        if "edge_connector_whitelist" in ex_copy:
            wl = ex_copy["edge_connector_whitelist"]
            if not isinstance(wl, list):
                raise RulesConfigError("ERR_CONFIG_SCHEMA_INVALID", "exemptions.edge_connector_whitelist 必须为列表")
            norm_wl = []
            for item in wl:
                if isinstance(item, str):
                    norm_wl.append({"designator": item, "reason": "用户配置白名单"})
                elif isinstance(item, dict) and item.get("designator"):
                    norm_wl.append({"designator": str(item["designator"]), "reason": str(item.get("reason") or "用户配置白名单")})
                else:
                    raise RulesConfigError("ERR_CONFIG_SCHEMA_INVALID", f"非法 edge_connector_whitelist 项: {item!r}")
            ex_copy["edge_connector_whitelist"] = norm_wl
        allowed_ex = {
            "edge_connector_whitelist", "allow_no_silkscreen", "sensitive_nets",
            "valid_5v_tolerant_pins", "typec_non_ufp_connectors", "non_bom_mechanical_designators",
        }
        for k in list(ex_copy):
            if k not in allowed_ex:
                unknown_keys.append(f"exemptions.{k}")
                ex_copy.pop(k)
        norm["exemptions"] = ex_copy

    return norm, unknown_keys


def _infer_voltage_from_net(net_name: str) -> float | None:
    u = net_name.strip().upper()
    if not u or _RE_GND.match(u):
        return None
    if u in {"VBUS", "USB_VBUS", "VBUS_5V"} or u.startswith("VBUS"):
        return 5.0
    m = _RE_VOLT_VAL.search(u)
    if not m:
        return None
    if m.group(1) and m.group(2):
        return float(f"{m.group(1)}.{m.group(2)}")
    if m.group(3):
        return float(m.group(3))
    return None


def _extract_snapshot_metrics(pcb_snapshot: dict[str, Any], power_nets: dict[str, Any]) -> dict[str, Any]:
    """从 pcb_snapshot.json (Schema 1.0.0) 提取 6 维客观分级指标。"""
    layers_obj = pcb_snapshot.get("layers") or {}
    active_layers = layers_obj.get("active_copper_count")
    if active_layers is None:
        active_layers = len(layers_obj.get("active_copper_layers") or []) or 2
    active_layers = int(active_layers)

    # 板面积
    outline = pcb_snapshot.get("board_outline") or {}
    area_cm2 = outline.get("area_cm2")
    if not area_cm2 or float(area_cm2) <= 0:
        w_mm = float(outline.get("width_mm") or 0.0)
        h_mm = float(outline.get("height_mm") or 0.0)
        area_cm2 = (w_mm / 10.0) * (h_mm / 10.0) if (w_mm > 0 and h_mm > 0) else 0.0
    area_cm2 = float(area_cm2)

    # 器件、引脚距、密度与双面判定
    comps = pcb_snapshot.get("components") or []
    standalone_pads = pcb_snapshot.get("standalone_pads") or []
    top_smd_comps = 0
    bottom_smd_comps = 0
    smd_comps = 0
    total_pads = len(standalone_pads)
    min_pitch_mm: float | None = None
    min_pitch_des = ""
    pkg_l3_hits: list[str] = []
    pkg_l2_hits: list[str] = []
    xtal_comps: list[str] = []

    for c in comps:
        des = str(c.get("designator") or "")
        fp = str(c.get("footprint_name") or c.get("name") or "")
        pads = c.get("pads") or []
        pad_count = int(c.get("pad_count") if c.get("pad_count") is not None else len(pads))
        total_pads += pad_count

        t_smd = c.get("smd_pad_count_top")
        b_smd = c.get("smd_pad_count_bottom")
        if t_smd is None or b_smd is None:
            t_smd = sum(1 for p in pads if (p.get("is_smd") or p.get("hole") is None) and int(p.get("layer") or c.get("layer") or 1) == 1)
            b_smd = sum(1 for p in pads if (p.get("is_smd") or p.get("hole") is None) and int(p.get("layer") or c.get("layer") or 1) == 2)
        if int(t_smd) > 0:
            top_smd_comps += 1
        if int(b_smd) > 0:
            bottom_smd_comps += 1
        if int(t_smd) > 0 or int(b_smd) > 0:
            smd_comps += 1

        if _RE_PKG_L3.search(fp):
            pkg_l3_hits.append(f"{des}({fp})")
        elif _RE_PKG_L2.search(fp):
            pkg_l2_hits.append(f"{des}({fp})")
        if _RE_XTAL_DES.match(des) or _RE_XTAL_FP.search(fp):
            xtal_comps.append(des or fp)

        # 同器件两两焊盘中心最小欧氏距离
        if len(pads) >= 2:
            pts = []
            for p in pads:
                if p.get("x_mm") is not None and p.get("y_mm") is not None:
                    pts.append((float(p["x_mm"]), float(p["y_mm"])))
                elif p.get("x_mil") is not None and p.get("y_mil") is not None:
                    pts.append((float(p["x_mil"]) * MIL_TO_MM, float(p["y_mil"]) * MIL_TO_MM))
            for i in range(len(pts)):
                x1, y1 = pts[i]
                for j in range(i + 1, len(pts)):
                    d = math.hypot(x1 - pts[j][0], y1 - pts[j][1])
                    if d > 1e-4 and (min_pitch_mm is None or d < min_pitch_mm):
                        min_pitch_mm = d
                        min_pitch_des = f"{des}({fp})" if fp else des

    is_double_sided_smd = (top_smd_comps > 0 and bottom_smd_comps > 0)
    smd_comp_density = (smd_comps / area_cm2) if area_cm2 > 0 else 0.0
    pad_density = (total_pads / area_cm2) if area_cm2 > 0 else 0.0

    # 网络与电源/高速特征
    net_names: set[str] = set()
    for n in pcb_snapshot.get("nets") or []:
        if isinstance(n, dict) and n.get("net"):
            net_names.add(str(n["net"]).strip())
        elif isinstance(n, str) and n.strip():
            net_names.add(n.strip())
    nl_nets = ((pcb_snapshot.get("netlist") or {}).get("nets") or {})
    if isinstance(nl_nets, dict):
        net_names.update(str(k).strip() for k in nl_nets if str(k).strip())
    for k in power_nets:
        net_names.add(str(k).strip())

    # 电源域、电压、电流、开关节点
    pn_upper = {str(k).strip().upper(): v for k, v in power_nets.items()}
    power_domains: list[str] = []
    max_voltage_v = 0.0
    max_current_a = 0.0
    switch_nodes: list[str] = []
    hv_ac_hits: list[str] = []
    hs_l3_hits: list[str] = []
    hs_l2_hits: list[str] = []

    for net in sorted(net_names):
        nu = net.upper()
        if _RE_HV_AC.match(nu):
            hv_ac_hits.append(net)
        if not _RE_SW_NODE_EXCLUDE.match(nu) and _RE_SW_NODE.match(nu):
            switch_nodes.append(net)
        if _RE_HS_L3.search(nu):
            hs_l3_hits.append(net)
        elif _RE_HS_L2.search(nu):
            hs_l2_hits.append(net)

        is_declared_pwr = nu in pn_upper
        if is_declared_pwr or (not _RE_GND.match(nu) and not _RE_PWR_EXCLUDE.search(nu) and _RE_PWR_NET.match(nu)):
            power_domains.append(net)
            if is_declared_pwr:
                cfg = pn_upper[nu]
                if cfg.get("voltage_v") is not None:
                    max_voltage_v = max(max_voltage_v, float(cfg["voltage_v"]))
                if cfg.get("max_current_a") is not None:
                    max_current_a = max(max_current_a, float(cfg["max_current_a"]))
            v_inf = _infer_voltage_from_net(net)
            if v_inf is not None:
                max_voltage_v = max(max_voltage_v, v_inf)

    hs_feat = pcb_snapshot.get("high_speed_features") or {}
    diff_pairs = list(hs_feat.get("differential_pairs") or [])
    eq_len_groups = list(hs_feat.get("equal_length_groups") or [])

    # 走线宽与过孔孔径极限
    min_trace_mil: float | None = None
    for coll in ("copper_lines", "copper_arcs", "copper_polylines"):
        for seg in pcb_snapshot.get(coll) or []:
            w = seg.get("line_width_mil")
            if w is None and seg.get("line_width_mm") is not None:
                w = float(seg["line_width_mm"]) / MIL_TO_MM
            if w is not None and float(w) > 0:
                wf = float(w)
                if min_trace_mil is None or wf < min_trace_mil:
                    min_trace_mil = wf

    min_via_hole_mm: float | None = None
    for via in pcb_snapshot.get("vias") or []:
        h = via.get("hole_diameter_mm")
        if h is None and via.get("hole_diameter_mil") is not None:
            h = float(via["hole_diameter_mil"]) * MIL_TO_MM
        if h is not None and float(h) > 0:
            hf = float(h)
            if min_via_hole_mm is None or hf < min_via_hole_mm:
                min_via_hole_mm = hf

    return {
        "active_copper_layers": active_layers,
        "board_area_cm2": area_cm2,
        "top_smd_comp_count": top_smd_comps,
        "bottom_smd_comp_count": bottom_smd_comps,
        "smd_comp_count": smd_comps,
        "total_pad_count": total_pads,
        "is_double_sided_smd": is_double_sided_smd,
        "smd_comp_density": smd_comp_density,
        "pad_density": pad_density,
        "min_pitch_mm": min_pitch_mm,
        "min_pitch_des": min_pitch_des,
        "pkg_l3_hits": pkg_l3_hits,
        "pkg_l2_hits": pkg_l2_hits,
        "power_domains": power_domains,
        "max_voltage_v": max_voltage_v,
        "max_current_a": max_current_a,
        "switch_nodes": switch_nodes,
        "hv_ac_hits": hv_ac_hits,
        "diff_pair_count": len(diff_pairs),
        "eq_len_group_count": len(eq_len_groups),
        "xtal_comps": xtal_comps,
        "hs_l3_hits": hs_l3_hits,
        "hs_l2_hits": hs_l2_hits,
        "min_trace_mil": min_trace_mil,
        "min_via_hole_mm": min_via_hole_mm,
    }


def classify_board_tier(pcb_snapshot: dict[str, Any] | None, rules_cfg: dict[str, Any]) -> dict[str, Any]:
    """根据 PCB 只读快照执行 6 维自动精密分级（standard / precision / strict）。"""
    prof = rules_cfg.get("profile") or {}
    tier_mode = str(prof.get("tier") or "auto")
    power_nets = rules_cfg.get("power_nets") or {}

    if pcb_snapshot is None:
        fallback_layers = int(rules_cfg.get("_layers_override") or 2)
        auto_tier = "strict" if fallback_layers >= 6 else ("precision" if fallback_layers >= 4 else "standard")
        effective_tier = auto_tier if tier_mode == "auto" else tier_mode
        return {
            "auto_tier": auto_tier,
            "effective_tier": effective_tier,
            "tier_mode": tier_mode,
            "manual_downgrade": tier_mode != "auto" and TIER_ORDER[effective_tier] < TIER_ORDER[auto_tier],
            "active_copper_layers": fallback_layers,
            "tier_evidence": [{
                "dimension_id": "D1",
                "indicator": "active_copper_layers",
                "measured": f"{fallback_layers} 层（无 PCB 快照离线推断）",
                "triggered_tier": auto_tier,
                "evidence_zh": f"未提供 PCB 快照，按 {fallback_layers} 层默认推断为 {TIER_LABELS[auto_tier]}",
            }],
        }

    m = _extract_snapshot_metrics(pcb_snapshot, power_nets)
    evidence: list[dict[str, Any]] = []

    # D1 有效铜层数
    layers = m["active_copper_layers"]
    d1 = "strict" if layers >= 6 else ("precision" if layers >= 4 else "standard")
    evidence.append({
        "dimension_id": "D1",
        "indicator": "active_copper_layers",
        "measured": f"{layers} 层",
        "triggered_tier": d1,
        "evidence_zh": f"有效铜层数 {layers} 层" + ("（≥6层触发严苛档）" if d1 == "strict" else "（4层触发精密档）" if d1 == "precision" else "（1~2层常规）"),
    })

    # D2 最小引脚距与精密封装
    mp = m["min_pitch_mm"]
    if (mp is not None and mp <= 0.405) or m["pkg_l3_hits"]:
        d2 = "strict"
        ev2 = f"命中严苛封装/细间距：min_pitch={mp:.3f}mm" if mp is not None else ""
        if m["pkg_l3_hits"]:
            ev2 = (ev2 + "；" if ev2 else "") + f"封装={','.join(m['pkg_l3_hits'][:3])}"
    elif (mp is not None and mp <= 0.505) or m["pkg_l2_hits"]:
        d2 = "precision"
        ev2 = f"最小引脚距 {mp:.3f}mm ({m['min_pitch_des']}) 落入 (0.405, 0.505]mm" if (mp is not None and mp <= 0.505) else f"含精密封装 {','.join(m['pkg_l2_hits'][:3])}"
    else:
        d2 = "standard"
        ev2 = f"最小引脚距 {mp:.3f}mm > 0.505mm 且无精密封装" if mp is not None else "未检出多焊盘细间距器件"
    evidence.append({
        "dimension_id": "D2",
        "indicator": "min_pin_pitch_mm",
        "measured": f"{mp:.3f} mm" if mp is not None else "N/A",
        "triggered_tier": d2,
        "evidence_zh": ev2,
    })

    # D3 贴片密度与双面贴片（双指标校准：免疫底面 0 焊盘二维码，防单面 LED 阵列误跳 L3）
    cd = m["smd_comp_density"]
    pd = m["pad_density"]
    dbl = m["is_double_sided_smd"]
    if pd > 35.0 or (dbl and cd > 4.0):
        d3 = "strict"
        ev3 = f"高密布局：焊盘密度 {pd:.2f} pads/cm²，双面={dbl}，贴片密度 {cd:.2f} 个/cm²"
    elif cd > 2.0 or pd > 12.0 or dbl:
        d3 = "precision"
        ev3 = f"Top={m['top_smd_comp_count']}/Bottom={m['bottom_smd_comp_count']} SMD（双面={dbl}），密度 {cd:.2f} 个/cm²、{pd:.2f} pads/cm²"
    else:
        d3 = "standard"
        ev3 = f"单面贴片，密度 {cd:.2f} 个/cm²、{pd:.2f} pads/cm²"
    evidence.append({
        "dimension_id": "D3",
        "indicator": "smd_density_and_sides",
        "measured": f"comp={cd:.2f}/cm², pad={pd:.2f}/cm², double_sided={dbl}",
        "triggered_tier": d3,
        "evidence_zh": ev3,
    })

    # D4 电源域、大电流与混压特征
    p_cnt = len(m["power_domains"])
    vmax = m["max_voltage_v"]
    imax = m["max_current_a"]
    if vmax >= 24.0 or imax > 5.0 or m["hv_ac_hits"]:
        d4 = "strict"
        ev4 = f"强电/大电流混压：maxV={vmax}V, maxI={imax}A, HV={m['hv_ac_hits'][:3]}"
    elif p_cnt >= 3 or imax >= 2.0 or vmax > 5.5 or m["switch_nodes"]:
        d4 = "precision"
        ev4 = f"{p_cnt} 路电源域({','.join(m['power_domains'][:4])}), maxV={vmax}V, maxI={imax}A"
        if m["switch_nodes"]:
            ev4 += f", 开关节点={','.join(m['switch_nodes'][:3])}"
    else:
        d4 = "standard"
        ev4 = f"{p_cnt} 路低压小电流电源域 (maxV={vmax}V, maxI={imax}A)"
    evidence.append({
        "dimension_id": "D4",
        "indicator": "power_domains_and_rating",
        "measured": f"domains={p_cnt}, max_v={vmax}V, max_i={imax}A",
        "triggered_tier": d4,
        "evidence_zh": ev4,
    })

    # D5 高速/差分/晶振/精密模拟
    if m["eq_len_group_count"] > 0 or m["hs_l3_hits"]:
        d5 = "strict"
        ev5 = f"高速/射频特征：eqLen={m['eq_len_group_count']}, nets={','.join(m['hs_l3_hits'][:4])}"
    elif m["diff_pair_count"] > 0 or m["hs_l2_hits"] or m["xtal_comps"]:
        d5 = "precision"
        parts = []
        if m["diff_pair_count"] > 0:
            parts.append(f"差分对={m['diff_pair_count']}")
        if m["hs_l2_hits"]:
            parts.append(f"精密信号={','.join(m['hs_l2_hits'][:4])}")
        if m["xtal_comps"]:
            parts.append(f"外部晶振={','.join(m['xtal_comps'][:3])}")
        ev5 = "，".join(parts)
    else:
        d5 = "standard"
        ev5 = "仅常规低速信号，无外部晶振/差分对/精密模拟"
    evidence.append({
        "dimension_id": "D5",
        "indicator": "high_speed_and_analog",
        "measured": f"diff={m['diff_pair_count']}, xtal={len(m['xtal_comps'])}, l2_nets={len(m['hs_l2_hits'])}, l3_nets={len(m['hs_l3_hits'])}",
        "triggered_tier": d5,
        "evidence_zh": ev5,
    })

    # D6 触碰工艺近极限
    mt = m["min_trace_mil"]
    mv = m["min_via_hole_mm"]
    if (mt is not None and mt <= 4.05) or (mv is not None and mv <= 0.205):
        d6 = "strict"
        ev6 = f"触碰工艺严苛极限：min_trace={mt}mil, min_via_hole={mv}mm"
    elif (mt is not None and mt < 4.95) or (mv is not None and mv < 0.249):
        d6 = "precision"
        ev6 = f"触碰精密工艺近极限：min_trace={mt}mil, min_via_hole={mv}mm"
    else:
        d6 = "standard"
        ev6 = f"最小线宽 {mt} mil、最小过孔 {mv} mm，未触近极限"
    evidence.append({
        "dimension_id": "D6",
        "indicator": "near_process_limit",
        "measured": f"min_trace_mil={mt}, min_via_hole_mm={mv}",
        "triggered_tier": d6,
        "evidence_zh": ev6,
    })

    auto_tier = "standard"
    for item in evidence:
        auto_tier = _tier_max(auto_tier, item["triggered_tier"])

    effective_tier = auto_tier if tier_mode == "auto" else tier_mode
    return {
        "auto_tier": auto_tier,
        "effective_tier": effective_tier,
        "tier_mode": tier_mode,
        "manual_downgrade": tier_mode != "auto" and TIER_ORDER[effective_tier] < TIER_ORDER[auto_tier],
        "active_copper_layers": layers,
        "tier_evidence": evidence,
    }


def _resolve_layer_or_cut(val: Any, *, layers: int, edge_cut: str) -> Any:
    if not isinstance(val, dict):
        return val
    if "layers_1_2" in val or "layers_4_plus" in val:
        return val["layers_4_plus"] if layers >= 4 else val["layers_1_2"]
    if "cnc" in val or "vcut" in val:
        return val[edge_cut]
    return copy.deepcopy(val)


def _build_hard_limits(default_cfg: dict[str, Any], *, layers: int, outer_oz: float, edge_cut: str, target_process: str) -> dict[str, tuple[str, float, str, str, str]]:
    """按板级特征动态生成不可变硬底线表：key -> (direction, limit, unit, clause_id, desc_zh)。"""
    hf = default_cfg["hard_floors"]
    by_l = hf["by_layer_count"][_layer_bucket(layers)]
    tw_floor = float(hf["copper_2oz"]["min_trace_width_mil"]) if outer_oz >= 2.0 else float(by_l["min_trace_width_mil"])
    ts_floor = float(hf["copper_2oz"]["min_trace_spacing_mil"]) if outer_oz >= 2.0 else float(by_l["min_trace_spacing_mil"])
    edge_floor = float(hf["board_edge"]["vcut_min_mm"] if edge_cut == "vcut" else hf["board_edge"]["cnc_min_mm"])
    silk = hf["silkscreen"]
    elec = hf["electrical_and_schematic"]
    fp = hf["free_prototype"]

    limits: dict[str, tuple[str, float, str, str, str]] = {
        "min_trace_width_mil": ("FLOOR", tw_floor, "mil", "JLC-PCB-TRACE-W", f"{layers}层({outer_oz}oz)最小铜线宽"),
        "min_trace_spacing_mil": ("FLOOR", ts_floor, "mil", "JLC-PCB-TRACE-S", f"{layers}层({outer_oz}oz)最小铜线距"),
        "min_via_hole_mm": ("FLOOR", float(by_l["min_via_hole_mm"]), "mm", "JLC-PCB-VIA-HOLE", f"{layers}层板过孔钻孔内径"),
        "min_via_diameter_mm": ("FLOOR", float(by_l["min_via_diameter_mm"]), "mm", "JLC-PCB-VIA-DIA", f"{layers}层板过孔焊盘外径"),
        "min_via_annular_ring_mm": ("FLOOR", float(by_l["min_via_annular_ring_mm"]), "mm", "JLC-PCB-VIA-RING", "过孔最小单边环宽"),
        "min_via_hole_to_hole_mm": ("FLOOR", float(by_l["min_via_hole_to_hole_mm"]), "mm", "JLC-PCB-VIA-H2H", f"{layers}层板异网过孔孔壁间距"),
        "min_board_edge_mm": ("FLOOR", edge_floor, "mm", "JLC-PCB-EDGE-CLR", f"{edge_cut.upper()}板边安全距离"),
        "min_silk_line_width_mil": ("FLOOR", float(silk["min_silk_line_width_mil"]), "mil", "JLC-PCB-SILK-W", "丝印最小线宽"),
        "min_silk_font_height_mil": ("FLOOR", float(silk["min_silk_font_height_mil"]), "mil", "JLC-PCB-SILK-H", "丝印最小字高"),
        "min_solder_mask_bridge_mm": ("FLOOR", float(by_l["min_solder_mask_bridge_mm"]), "mm", "JLC-PCB-SM-BRIDGE", f"{layers}层板最小阻焊桥边距"),
        "crystal_keepout_margin_mm": ("FLOOR", float(elec["crystal_keepout_margin_mm"]), "mm", "ELEC-XTAL-KEEPOUT", "晶振敏感禁布区外扩边界"),
        "min_cap_voltage_derating_ratio": ("FLOOR", float(elec["min_cap_voltage_derating_ratio"]), "x", "ELEC-CAP-DERATING", "电容最低耐压降额系数"),
        "min_creepage_hv_mm": ("FLOOR", float(elec["min_creepage_hv_mm"]), "mm", "ELEC-HV-CREEPAGE", "≥48V强电网络最小爬电距离"),
        "i2c_pullup_min_ohm": ("FLOOR", float(elec["i2c_pullup_min_ohm"]), "ohm", "ELEC-I2C-PU-MIN", "I2C上拉电阻最小安全阻值"),
        "i2c_pullup_max_ohm": ("CEILING", float(elec["i2c_pullup_max_ohm"]), "ohm", "ELEC-I2C-PU-MAX", "I2C上拉电阻最大允许阻值"),
        "typec_cc_tol_pct": ("CEILING", float(elec["typec_cc_tol_pct"]), "%", "ELEC-TYPEC-CC-TOL", "Type-C CC下拉阻值最大容差"),
        "dcdc_vout_tol_pct": ("CEILING", float(elec["dcdc_vout_tol_pct"]), "%", "ELEC-DCDC-VOUT-TOL", "DC-DC理论分压输出最大允许偏差"),
        "ipc_max_temp_rise_c": ("CEILING", float(elec["ipc_max_temp_rise_c"]), "C", "ELEC-IPC2221-DT-MAX", "IPC-2221最高允许温升"),
        "max_decouple_dist_mm": ("CEILING", float(elec["max_decouple_dist_mm"]), "mm", "ELEC-DECOUPLE-MAX", "去耦电容到IC电源脚最大距离"),
        "max_crystal_cap_asymmetry_mm": ("CEILING", float(elec["max_crystal_cap_asymmetry_mm"]), "mm", "ELEC-XTAL-SYM-MAX", "晶振负载电容最大不对称距离差"),
        "max_resistor_power_ratio": ("CEILING", float(elec["max_resistor_power_ratio"]), "ratio", "ELEC-RES-DERATING", "原理图电阻最大功率负载率"),
    }
    if target_process == "jlc_free":
        limits["max_free_board_width_mm"] = ("CEILING", float(fp["max_free_board_width_mm"]), "mm", "JLC-FREE-SIZE-100", "免费打样板框最大宽度")
        limits["max_free_board_height_mm"] = ("CEILING", float(fp["max_free_board_height_mm"]), "mm", "JLC-FREE-SIZE-100", "免费打样板框最大高度")
    else:
        # 付费工艺放宽尺寸限制，但仍需正数校验（设极高物理上限 1000mm）
        limits["max_free_board_width_mm"] = ("CEILING", 1000.0, "mm", "JLC-STD-SIZE-MAX", "标准板框最大宽度")
        limits["max_free_board_height_mm"] = ("CEILING", 1000.0, "mm", "JLC-STD-SIZE-MAX", "标准板框最大高度")
    return limits


def _make_clamp_event(
    clause_id: str,
    param_path: str,
    direction: str,
    unit: str,
    requested: Any,
    clamped: Any,
    hard_limit: Any,
    tier_default: Any,
    ctx: dict[str, Any],
    reason_zh: str,
) -> dict[str, Any]:
    return {
        "code": "RULE_FLOOR_CLAMPED",
        "clause_id": clause_id,
        "param_path": param_path,
        "direction": direction,
        "unit": unit,
        "requested_value": requested,
        "clamped_value": clamped,
        "hard_limit_value": hard_limit,
        "tier_default_value": tier_default,
        "context": ctx,
        "reason_zh": reason_zh,
    }


def resolve_effective_rules(
    user_rules_path: Path | None,
    pcb_snapshot: dict[str, Any] | None = None,
    *,
    default_rules_path: Path | None = None,
    strict_config: bool = False,
    layers_override: int | None = None,
) -> dict[str, Any]:
    """三层合并规则、执行 6 维自动分级与 5 向硬底线钳位，返回 effective_rules 与 config_audit。"""
    default_cfg = load_default_rules(default_rules_path)
    user_raw = _load_user_yaml(user_rules_path)
    user_norm, unknown_keys = _normalize_user_config(user_raw)

    # 1) 合并并强校验 profile 枚举
    profile = copy.deepcopy(default_cfg["profile"])
    for k, v in user_norm["profile"].items():
        if k == "copper_thickness":
            profile["copper_thickness"].update(v)
        else:
            profile[k] = v

    for enum_key in ("tier", "target_process", "smt_line", "board_edge_cut"):
        if profile[enum_key] not in _VALID_ENUMS[enum_key]:
            raise RulesConfigError(
                "ERR_CONFIG_SCHEMA_INVALID",
                f"profile.{enum_key} 非法枚举值: {profile[enum_key]!r}，允许 {sorted(_VALID_ENUMS[enum_key])}",
            )
    ct = profile["copper_thickness"]
    if ct.get("source") not in _VALID_ENUMS["copper_source"]:
        raise RulesConfigError("ERR_CONFIG_SCHEMA_INVALID", f"profile.copper_thickness.source 非法: {ct.get('source')!r}")
    for oz_k, allowed_oz in (("outer_oz", (1.0, 2.0)), ("inner_oz", (0.5, 1.0))):
        val = ct.get(oz_k)
        if not _is_valid_pos_num(val) or float(val) not in allowed_oz:
            raise RulesConfigError("ERR_CONFIG_SCHEMA_INVALID", f"profile.copper_thickness.{oz_k} 必须属于 {allowed_oz}，收到 {val!r}")
        ct[oz_k] = float(val)

    # 2) 合并 power_nets 与 exemptions
    power_nets = copy.deepcopy(default_cfg.get("power_nets") or {})
    power_nets.update(user_norm["power_nets"])

    exemptions = copy.deepcopy(default_cfg.get("exemptions") or {})
    for k, v in user_norm["exemptions"].items():
        exemptions[k] = v

    # 3) 6 维精密自动分级
    tier_input = {"profile": profile, "power_nets": power_nets}
    if layers_override is not None:
        tier_input["_layers_override"] = int(layers_override)
    tier_res = classify_board_tier(pcb_snapshot, tier_input)
    effective_tier = tier_res["effective_tier"]
    layers = int(layers_override) if (pcb_snapshot is None and layers_override is not None) else int(tier_res["active_copper_layers"])
    outer_oz = float(ct["outer_oz"])
    edge_cut = str(profile["board_edge_cut"])
    target_process = str(profile["target_process"])

    ctx = {
        "active_copper_layers": layers,
        "outer_oz": outer_oz,
        "board_edge_cut": edge_cut,
        "resolved_tier": effective_tier,
    }

    # 4) 展开当前档位预设与动态硬底线
    tier_cfg = default_cfg["tiers"][effective_tier]
    tier_defaults: dict[str, Any] = {
        k: _resolve_layer_or_cut(v, layers=layers, edge_cut=edge_cut)
        for k, v in tier_cfg["overrides"].items()
    }
    tier_behavior: dict[str, Any] = {
        k: _resolve_layer_or_cut(v, layers=layers, edge_cut=edge_cut)
        for k, v in tier_cfg["tier_behavior"].items()
    }
    hard_limits = _build_hard_limits(default_cfg, layers=layers, outer_oz=outer_oz, edge_cut=edge_cut, target_process=target_process)

    # 2oz 铜厚时自动抬升档位默认线宽/线距不低于 8.0mil
    for k in ("min_trace_width_mil", "min_trace_spacing_mil"):
        if float(tier_defaults[k]) < hard_limits[k][1]:
            tier_defaults[k] = hard_limits[k][1]

    # 5) 合并与 5 向硬底线钳位
    effective_overrides = copy.deepcopy(tier_defaults)
    floor_clamps: list[dict[str, Any]] = []
    tradeoff_notices: list[dict[str, Any]] = []

    # 5a) 独立分流非标量字典 overrides.dcdc_vref_overrides
    user_ov = copy.deepcopy(user_norm["overrides"])
    if "dcdc_vref_overrides" in user_ov:
        vref_map = user_ov.pop("dcdc_vref_overrides")
        if not isinstance(vref_map, dict):
            raise RulesConfigError("ERR_CONFIG_SCHEMA_INVALID", "overrides.dcdc_vref_overrides 必须为映射字典")
        validated_vrefs = dict(tier_defaults.get("dcdc_vref_overrides") or {})
        for ic_name, vref in vref_map.items():
            if not isinstance(ic_name, str) or not ic_name.strip():
                raise RulesConfigError("ERR_CONFIG_SCHEMA_INVALID", "overrides.dcdc_vref_overrides 键名必须为非空芯片型号字符串")
            if not _is_valid_pos_num(vref) or not (0.1 <= float(vref) <= 15.0):
                raise RulesConfigError("ERR_CONFIG_SCHEMA_INVALID", f"overrides.dcdc_vref_overrides.{ic_name} 超出合理基准范围(0.1~15V): {vref!r}")
            validated_vrefs[ic_name.strip().upper()] = float(vref)
        effective_overrides["dcdc_vref_overrides"] = validated_vrefs

    # 5b) 标量 FLOOR / CEILING 钳位
    for key, req in user_ov.items():
        if key not in hard_limits:
            unknown_keys.append(f"overrides.{key}")
            continue
        if not _is_valid_pos_num(req):
            raise RulesConfigError("ERR_CONFIG_SCHEMA_INVALID", f"overrides.{key} 必须为正数，收到 {req!r}")
        req_f = float(req)
        direction, limit_val, unit, clause_id, desc = hard_limits[key]
        tier_val = float(tier_defaults[key])

        if direction == "FLOOR":
            if req_f < limit_val:
                effective_overrides[key] = limit_val
                floor_clamps.append(_make_clamp_event(
                    clause_id, f"overrides.{key}", "FLOOR", unit, req_f, limit_val, limit_val, tier_val, ctx,
                    f"{desc}硬底线为 ≥{limit_val}{unit}，配置值 {req_f}{unit} 越界放宽，已强制钳回 {limit_val}{unit}。",
                ))
            else:
                effective_overrides[key] = req_f
                if req_f < tier_val:
                    tradeoff_notices.append({
                        "code": "RULE_RELAXED_BELOW_TIER",
                        "param_path": f"overrides.{key}",
                        "message_zh": f"overrides.{key}={req_f}{unit} 低于 {TIER_LABELS[effective_tier]} 推荐值 {tier_val}{unit}（未破硬底线，已生效留痕）。",
                    })
        elif direction == "CEILING":
            if req_f > limit_val:
                effective_overrides[key] = limit_val
                floor_clamps.append(_make_clamp_event(
                    clause_id, f"overrides.{key}", "CEILING", unit, req_f, limit_val, limit_val, tier_val, ctx,
                    f"{desc}硬上限为 ≤{limit_val}{unit}，配置值 {req_f}{unit} 越界放宽，已强制钳回 {limit_val}{unit}。",
                ))
            else:
                effective_overrides[key] = req_f
                if req_f > tier_val:
                    tradeoff_notices.append({
                        "code": "RULE_RELAXED_BELOW_TIER",
                        "param_path": f"overrides.{key}",
                        "message_zh": f"overrides.{key}={req_f}{unit} 宽松于 {TIER_LABELS[effective_tier]} 推荐值 {tier_val}{unit}（未破硬上限，已生效留痕）。",
                    })

    # 5c) 跨字段几何一致性钳位：过孔外径 >= 孔径 + 2 * 最小环宽
    req_dia_floor = round(float(effective_overrides["min_via_hole_mm"]) + 2.0 * float(effective_overrides["min_via_annular_ring_mm"]), 4)
    if float(effective_overrides["min_via_diameter_mm"]) < req_dia_floor:
        old_dia = float(effective_overrides["min_via_diameter_mm"])
        effective_overrides["min_via_diameter_mm"] = req_dia_floor
        floor_clamps.append(_make_clamp_event(
            "JLC-PCB-VIA-DIA", "overrides.min_via_diameter_mm", "CROSS_FIELD", "mm",
            old_dia, req_dia_floor, req_dia_floor, float(tier_defaults["min_via_diameter_mm"]), ctx,
            f"有效孔径 {effective_overrides['min_via_hole_mm']}mm + 2×环宽 {effective_overrides['min_via_annular_ring_mm']}mm 要求外径 ≥{req_dia_floor}mm，已自动上钳。",
        ))

    # 5d) schematic_autofix 安全锁校验（LOCK_TRUE / LOCK_SUPERSET）
    autofix = copy.deepcopy(default_cfg["schematic_autofix"])
    allowed_af_keys = set(autofix.keys())
    for k, v in user_norm["schematic_autofix"].items():
        if k not in allowed_af_keys:
            unknown_keys.append(f"schematic_autofix.{k}")
            continue
        if k == "forbid_pcb_write":
            if not isinstance(v, bool):
                raise RulesConfigError("ERR_CONFIG_SCHEMA_INVALID", f"schematic_autofix.forbid_pcb_write 必须为布尔值: {v!r}")
            if v is False:
                autofix["forbid_pcb_write"] = True
                floor_clamps.append(_make_clamp_event(
                    "SEC-NO-PCB-WRITE", "schematic_autofix.forbid_pcb_write", "LOCK_TRUE", "bool",
                    False, True, True, True, ctx,
                    "PCB 100% 只读为系统不可解锁红线，配置 forbid_pcb_write=false 已强制钳回 true。",
                ))
        elif k == "forbid_reserved_keys":
            if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
                raise RulesConfigError("ERR_CONFIG_SCHEMA_INVALID", "schematic_autofix.forbid_reserved_keys 必须为字符串列表")
            missing = [rk for rk in EDA_RESERVED_KEYS if rk not in v]
            if missing:
                merged = list(EDA_RESERVED_KEYS) + [x for x in v if x not in EDA_RESERVED_KEYS]
                autofix["forbid_reserved_keys"] = merged
                floor_clamps.append(_make_clamp_event(
                    "SEC-SCH-RESERVED-KEYS", "schematic_autofix.forbid_reserved_keys", "LOCK_SUPERSET", "keys",
                    v, merged, list(EDA_RESERVED_KEYS), list(EDA_RESERVED_KEYS), ctx,
                    f"禁止删减 V4.1.126 EDA 9 个系统保留键（缺失 {missing}），已强制补全防 PARAM_INVALID。",
                ))
            else:
                autofix["forbid_reserved_keys"] = list(v)
        else:
            if not isinstance(v, bool):
                raise RulesConfigError("ERR_CONFIG_SCHEMA_INVALID", f"schematic_autofix.{k} 必须为布尔值: {v!r}")
            autofix[k] = v

    # 6) 显式工艺口径声明与手动降档提醒
    if target_process != "jlc_free" or profile["smt_line"] == "standard":
        tradeoff_notices.append({
            "code": "CFG-TRADEOFF",
            "param_path": "profile",
            "message_zh": f"当前使用工艺口径 target_process={target_process}, smt_line={profile['smt_line']}（非免费打样/经济型单面门槛）。",
        })
    if tier_res["manual_downgrade"]:
        tradeoff_notices.append({
            "code": "TIER_MANUAL_DOWNGRADE_WARN",
            "param_path": "profile.tier",
            "message_zh": f"6 维只读自动判定为 {TIER_LABELS[tier_res['auto_tier']]}，用户手动降级为 {TIER_LABELS[effective_tier]}；硬底线钳位依然强制生效。",
        })

    effective_rules = {
        "schema_version": "1.0",
        "effective_tier": effective_tier,
        "effective_tier_label": TIER_LABELS[effective_tier],
        "active_copper_layers": layers,
        "profile": profile,
        "power_nets": power_nets,
        "overrides": effective_overrides,
        "tier_behavior": tier_behavior,
        "schematic_autofix": autofix,
        "exemptions": exemptions,
        "hard_floors": {k: {"direction": v[0], "limit": v[1], "unit": v[2], "clause_id": v[3]} for k, v in hard_limits.items()},
        "ipc2221": copy.deepcopy(default_cfg["ipc2221"]),
        "disclaimer": default_cfg.get("disclaimer", ""),
    }
    config_audit = {
        "rules_file": str(user_rules_path) if user_rules_path else None,
        "strict_config": bool(strict_config),
        "tier_mode": tier_res["tier_mode"],
        "auto_tier": tier_res["auto_tier"],
        "effective_tier": effective_tier,
        "clamped_count": len(floor_clamps),
        "tier_evidence": tier_res["tier_evidence"],
        "floor_clamps": floor_clamps,
        "tradeoff_notices": tradeoff_notices,
        "unknown_keys": unknown_keys,
    }
    return {
        "effective_rules": effective_rules,
        "config_audit": config_audit,
        "strict_rejected": bool(strict_config and len(floor_clamps) > 0),
    }


def main(argv: list[str] | None = None) -> int:
    """离线规则干跑校验 CLI：不启动 lceda-pro，毫秒级校验 YAML 语法与硬底线。"""
    parser = argparse.ArgumentParser(description="嘉立创EDA DRC 规则配置离线预检与硬底线钳位验证")
    parser.add_argument("--validate", required=True, help="待校验的 drc_rules.yaml 文件路径")
    parser.add_argument("--layers", type=int, default=2, choices=(1, 2, 4, 6, 8), help="目标板有效铜层数（用于查硬底线，默认 2）")
    parser.add_argument("--strict-config", action="store_true", help="存在任意 RULE_FLOOR_CLAMPED 时返回退出码 12")
    parser.add_argument("--default-rules", default=None, help="可选覆盖默认规则基线 YAML 路径")
    parser.add_argument("--json", action="store_true", dest="as_json", help="以 JSON 格式输出校验结果")
    args = parser.parse_args(argv)

    try:
        res = resolve_effective_rules(
            Path(args.validate),
            pcb_snapshot=None,
            default_rules_path=Path(args.default_rules) if args.default_rules else None,
            strict_config=args.strict_config,
            layers_override=args.layers,
        )
    except RulesConfigError as exc:
        err_obj = {"ok": False, "exit_code": 13, "error": {"code": exc.code, "message": exc.message}}
        print(json.dumps(err_obj, ensure_ascii=False, indent=2) if args.as_json else f"[ERROR] {exc}")
        return 13

    rc = 12 if res["strict_rejected"] else 0
    if args.as_json:
        print(json.dumps({"ok": rc == 0, "exit_code": rc, **res}, ensure_ascii=False, indent=2))
    else:
        ca = res["config_audit"]
        print(f"规则校验完成 | 档位={ca['effective_tier']} | 层数={args.layers}L | 钳位={ca['clamped_count']} | 未知键={len(ca['unknown_keys'])}")
        for ev in ca["floor_clamps"]:
            print(f"  [RULE_FLOOR_CLAMPED] {ev['param_path']}: {ev['requested_value']} -> {ev['clamped_value']} ({ev['clause_id']}) {ev['reason_zh']}")
        for uk in ca["unknown_keys"]:
            print(f"  [CONFIG_UNKNOWN_KEY] {uk}")
    return rc


if __name__ == "__main__":
    sys.exit(main())
