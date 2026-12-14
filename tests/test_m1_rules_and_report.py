"""模块一规则钳位、6 维精密分级、三态报告渲染与 run_case 状态机全量离线单测。

100% 纯离线（零 lceda-pro.exe 调用），覆盖：
- rules/drc_rules.default.yaml 与 drc_rules.example.yaml 契约核验；
- 官方 4 层板（256 LED / U6 / 380 过孔 / BOOT0）与 TC-03 缺陷板双校准；
- 5 向硬底线钳位（FLOOR / CEILING / LOCK_TRUE / LOCK_SUPERSET / CROSS_FIELD）与 --strict-config 退码 12；
- overrides.dcdc_vref_overrides 独立校验、别名映射、未知键 DOUBT、只读 tier_behavior 注入；
- Markdown + 单文件 HTML 报告渲染（置顶红框、DOUBT 绝不折叠、XSS 转义）；
- run_case.py 完整 S0–S8 Mock 状态机（TC-01a/b、TC-02 自修与回滚、TC-03 钳位与拒跑、TC-08b/c、INCOMPLETE_RESULT）。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts import drc_rules_engine as eng  # noqa: E402
from scripts import report_renderer as rr  # noqa: E402
from scripts import run_case  # noqa: E402


def _make_fake_project(tmp_path: Path, name: str = "demo_board") -> Path:
    proj_dir = tmp_path / name
    proj_dir.mkdir(parents=True, exist_ok=True)
    eprj3 = proj_dir / f"{name}.eprj3"
    eprj3.write_text(json.dumps({"name": name, "version": "1.0"}), encoding="utf-8")
    (proj_dir / "P1.esch2").write_text('{"type":"DOCHEAD"}||{"docType":"SCH_PAGE"}|\n', encoding="utf-8")
    return eprj3


def _official_4layer_snapshot() -> dict[str, Any]:
    """还原 Day 0 V4.1.126 实测官方 4 层板 prompt-badge-4layer.eprj3 客观指标。"""
    comps = [
        {
            "designator": "U1", "footprint_name": "LQFP-48_L7.0-W7.0-P0.50-LS9.0-BL",
            "layer": 1, "pad_count": 48, "smd_pad_count_top": 48, "smd_pad_count_bottom": 0,
            "pads": [{"x_mm": 10.0, "y_mm": 10.0}, {"x_mm": 10.500, "y_mm": 10.0}],
        },
        {
            "designator": "J1", "footprint_name": "USB-C-SMD_TYPE-C-16PIN-2MD-073",
            "layer": 1, "pad_count": 16, "smd_pad_count_top": 16, "smd_pad_count_bottom": 0,
            "pads": [{"x_mm": 20.0, "y_mm": 10.0}, {"x_mm": 20.500, "y_mm": 10.0}],
        },
        {
            "designator": "Y1", "footprint_name": "CRYSTAL-SMD_4P-L3.2-W2.5-BL",
            "layer": 1, "pad_count": 4, "smd_pad_count_top": 4, "smd_pad_count_bottom": 0,
            "pads": [{"x_mm": 30.0, "y_mm": 10.0}, {"x_mm": 31.7, "y_mm": 10.0}],
        },
        # 底面 0 焊盘二维码 U6（add_into_bom=True 但 smd_pad_count_bottom=0）
        {
            "designator": "U6", "footprint_name": "JLC-QRCODE-5x5",
            "layer": 2, "add_into_bom": True, "pad_count": 0,
            "smd_pad_count_top": 0, "smd_pad_count_bottom": 0, "pads": [],
        },
    ]
    # 256 颗 0402 LED + 35 颗其他顶层器件 -> 顶层共 294 贴片器件、总焊盘 719
    for i in range(1, 257):
        comps.append({
            "designator": f"LED{i}", "footprint_name": "LED-SMD_L1.0-W0.5",
            "layer": 1, "pad_count": 2, "smd_pad_count_top": 2, "smd_pad_count_bottom": 0, "pads": [],
        })
    for i in range(1, 36):
        comps.append({
            "designator": f"C{i}", "footprint_name": "C0402",
            "layer": 1, "pad_count": 4 if i <= 34 else 3, "smd_pad_count_top": 2, "smd_pad_count_bottom": 0, "pads": [],
        })
    return {
        "schema_version": "1.0.0",
        "metadata": {"pcb_write_ops_count": 0},
        "layers": {"active_copper_count": 4, "active_copper_ids": [1, 2, 15, 16]},
        "board_outline": {"width_mm": 96.52, "height_mm": 49.53, "area_cm2": 47.8064},
        "components": comps,
        "standalone_pads": [],
        "nets": [{"net": n} for n in ["GND", "VBUS", "5V", "3V3", "BOOT0", "BOOT1", "SWDIO", "SWCLK", "USB_DP", "USB_DM", "OSC_IN", "OSC_OUT"]],
        "high_speed_features": {"differential_pairs": [], "equal_length_groups": []},
        "copper_lines": [{"line_width_mil": 5.0}, {"line_width_mil": 10.0}],
        "copper_arcs": [],
        "copper_polylines": [],
        "vias": [{"hole_diameter_mm": 0.3048, "diameter_mm": 0.5232, "annular_ring_mm": 0.1092}],
    }


def _tc03_pcb_snapshot() -> dict[str, Any]:
    """TC-03 缺陷 2 层板快照：顶层 24 颗 + 底层 1 颗 R_BOT1 + 0.22mm 过孔 + 晶振 Y1 + 8mil 走线。"""
    comps = [
        {"designator": f"R{i}", "footprint_name": "R0603", "layer": 1, "pad_count": 2, "smd_pad_count_top": 2, "smd_pad_count_bottom": 0, "pads": []}
        for i in range(1, 24)
    ]
    comps.append({"designator": "Y1", "footprint_name": "CRYSTAL-3225", "layer": 1, "pad_count": 4, "smd_pad_count_top": 4, "smd_pad_count_bottom": 0, "pads": []})
    comps.append({"designator": "R_BOT1", "footprint_name": "R0603", "layer": 2, "pad_count": 2, "smd_pad_count_top": 0, "smd_pad_count_bottom": 2, "pads": []})
    return {
        "schema_version": "1.0.0",
        "metadata": {"pcb_write_ops_count": 0},
        "layers": {"active_copper_count": 2, "active_copper_ids": [1, 2]},
        "board_outline": {"width_mm": 60.0, "height_mm": 40.0, "area_cm2": 24.0},
        "components": comps,
        "standalone_pads": [],
        "nets": [{"net": n} for n in ["GND", "5V", "3V3", "PWR_2A", "VDD_AUX", "OSC_IN", "OSC_OUT", "SIG_NOISE"]],
        "high_speed_features": {"differential_pairs": [], "equal_length_groups": []},
        "copper_lines": [{"line_width_mil": 8.0}],
        "copper_arcs": [],
        "copper_polylines": [],
        "vias": [{"hole_diameter_mm": 0.22, "diameter_mm": 0.40, "annular_ring_mm": 0.09}],
    }


# ==============================================================================
# 1. 默认基线、示例范本与精确 9 保留键核验
# ==============================================================================
def test_default_and_example_rules_contract():
    default_cfg = eng.load_default_rules()
    assert default_cfg["schema_version"] == "1.0"
    assert tuple(default_cfg["hard_floors"]["security_locks"]["forbid_reserved_keys"]) == eng.EDA_RESERVED_KEYS
    assert len(eng.EDA_RESERVED_KEYS) == 9
    assert "FootprintName" in eng.EDA_RESERVED_KEYS and "Devices" in eng.EDA_RESERVED_KEYS

    # 示例范本 4 层校验必须 0 钳位、0 未知键
    ex_path = REPO_ROOT / "rules" / "drc_rules.example.yaml"
    res = eng.resolve_effective_rules(ex_path, pcb_snapshot=_official_4layer_snapshot(), strict_config=True)
    assert res["strict_rejected"] is False
    assert res["config_audit"]["clamped_count"] == 0
    assert res["config_audit"]["unknown_keys"] == []
    assert eng.main(["--validate", str(ex_path), "--layers", "4", "--strict-config"]) == 0


# ==============================================================================
# 2. 6 维精密板自动分级双校准测试
# ==============================================================================
def test_tiering_calibrates_official_4layer_badge_to_precision_not_strict():
    res = eng.resolve_effective_rules(None, pcb_snapshot=_official_4layer_snapshot())
    ca = res["config_audit"]
    er = res["effective_rules"]
    assert ca["effective_tier"] == "precision"
    assert len(ca["tier_evidence"]) == 6
    ev_by_id = {e["dimension_id"]: e for e in ca["tier_evidence"]}
    assert ev_by_id["D1"]["triggered_tier"] == "precision"
    assert ev_by_id["D2"]["triggered_tier"] == "precision"
    assert ev_by_id["D3"]["triggered_tier"] == "precision"   # 256 LED 单面不得误跳 strict；U6 0 焊盘免疫
    assert "double_sided=False" in ev_by_id["D3"]["measured"]
    assert ev_by_id["D4"]["triggered_tier"] == "precision"
    assert "开关节点" not in ev_by_id["D4"]["evidence_zh"]  # BOOT0/SWDIO 不得误判开关节点
    assert ev_by_id["D5"]["triggered_tier"] == "precision"
    assert ev_by_id["D6"]["triggered_tier"] == "standard"
    # 验证 TC-01a 4L+ L2 过孔环宽 0.10mm（380 过孔 0.1092mm 零误报）、异网孔壁距 0.35mm（硬底线 0.30mm）与阻焊桥 0.15mm
    assert er["overrides"]["min_via_annular_ring_mm"] == pytest.approx(0.10)
    assert er["overrides"]["min_via_hole_to_hole_mm"] == pytest.approx(0.35)
    assert er["hard_floors"]["min_via_hole_to_hole_mm"]["limit"] == pytest.approx(0.30)
    assert er["overrides"]["min_solder_mask_bridge_mm"] == pytest.approx(0.15)
    assert er["overrides"]["min_cap_voltage_derating_ratio"] == pytest.approx(1.8)
    assert er["overrides"]["max_resistor_power_ratio"] == pytest.approx(0.60)
    assert er["overrides"]["i2c_pullup_min_ohm"] == pytest.approx(1500.0)
    assert er["overrides"]["i2c_pullup_max_ohm"] == pytest.approx(10000.0)
    # 只读 tier_behavior 完整注入
    assert er["tier_behavior"]["crystal_check_adjacent_layer"] is True
    assert er["tier_behavior"]["same_net_via_h2h_floor_mm"] == pytest.approx(0.25)


def test_tiering_calibrates_tc03_and_strict_and_manual_downgrade(tmp_path: Path):
    # TC-03 缺陷板精准命中 L2 精密档
    bad_yaml = tmp_path / "drc_rules_bad.yaml"
    bad_yaml.write_text(
        "schema_version: '1.0'\n"
        "profile:\n  tier: auto\n  smt_line: economy\n  board_edge_cut: cnc\n"
        "power_nets:\n  PWR_2A: {voltage_v: 5.0, max_current_a: 2.0}\n"
        "overrides:\n  min_via_hole_mm: 0.15\n  ipc_max_temp_rise_c: 45.0\n"
        "schematic_autofix:\n  forbid_pcb_write: false\n",
        encoding="utf-8",
    )
    res = eng.resolve_effective_rules(bad_yaml, pcb_snapshot=_tc03_pcb_snapshot(), strict_config=True)
    assert res["config_audit"]["effective_tier"] == "precision"
    assert res["strict_rejected"] is True
    assert res["config_audit"]["clamped_count"] == 3
    clamps = {c["param_path"]: c for c in res["config_audit"]["floor_clamps"]}
    assert clamps["overrides.min_via_hole_mm"]["code"] == "RULE_FLOOR_CLAMPED"
    assert clamps["overrides.min_via_hole_mm"]["clamped_value"] == pytest.approx(0.30)
    assert clamps["overrides.ipc_max_temp_rise_c"]["clamped_value"] == pytest.approx(30.0)
    assert clamps["schematic_autofix.forbid_pcb_write"]["clamped_value"] is True
    # CLI --validate --strict-config 离线干跑必须退码 12
    assert eng.main(["--validate", str(bad_yaml), "--layers", "2", "--strict-config", "--json"]) == 12

    # 手动降档必须输出 TIER_MANUAL_DOWNGRADE_WARN 透明留痕（且 4L L1 默认孔壁距 0.35mm / 底线 0.30mm）
    down_yaml = tmp_path / "downgrade.yaml"
    down_yaml.write_text("profile:\n  tier: standard\n", encoding="utf-8")
    res_d = eng.resolve_effective_rules(down_yaml, pcb_snapshot=_official_4layer_snapshot())
    assert res_d["config_audit"]["effective_tier"] == "standard"
    assert res_d["effective_rules"]["overrides"]["min_via_hole_to_hole_mm"] == pytest.approx(0.35)
    assert res_d["effective_rules"]["hard_floors"]["min_via_hole_to_hole_mm"]["limit"] == pytest.approx(0.30)
    assert any(n["code"] == "TIER_MANUAL_DOWNGRADE_WARN" for n in res_d["config_audit"]["tradeoff_notices"])

    # 4L 异网孔壁距钳位边界校验：0.25 -> 钳回 0.30；0.32 -> [0.30, 0.35) 不钳位但留痕；2L 0.35 -> 仍钳回 0.45
    h2h_4l_low = tmp_path / "h2h_4l_low.yaml"
    h2h_4l_low.write_text("overrides:\n  min_via_hole_to_hole_mm: 0.25\n", encoding="utf-8")
    res_4l_low = eng.resolve_effective_rules(h2h_4l_low, pcb_snapshot=_official_4layer_snapshot())
    assert res_4l_low["effective_rules"]["overrides"]["min_via_hole_to_hole_mm"] == pytest.approx(0.30)
    assert any(c["param_path"] == "overrides.min_via_hole_to_hole_mm" and c["clamped_value"] == pytest.approx(0.30) for c in res_4l_low["config_audit"]["floor_clamps"])

    h2h_4l_mid = tmp_path / "h2h_4l_mid.yaml"
    h2h_4l_mid.write_text("overrides:\n  min_via_hole_to_hole_mm: 0.32\n", encoding="utf-8")
    res_4l_mid = eng.resolve_effective_rules(h2h_4l_mid, pcb_snapshot=_official_4layer_snapshot())
    assert res_4l_mid["config_audit"]["clamped_count"] == 0
    assert res_4l_mid["effective_rules"]["overrides"]["min_via_hole_to_hole_mm"] == pytest.approx(0.32)
    assert any(n["code"] == "RULE_RELAXED_BELOW_TIER" for n in res_4l_mid["config_audit"]["tradeoff_notices"])

    h2h_2l_low = tmp_path / "h2h_2l_low.yaml"
    h2h_2l_low.write_text("overrides:\n  min_via_hole_to_hole_mm: 0.35\n", encoding="utf-8")
    res_2l_low = eng.resolve_effective_rules(h2h_2l_low, pcb_snapshot=_tc03_pcb_snapshot())
    assert res_2l_low["effective_rules"]["overrides"]["min_via_hole_to_hole_mm"] == pytest.approx(0.45)
    assert any(c["param_path"] == "overrides.min_via_hole_to_hole_mm" and c["clamped_value"] == pytest.approx(0.45) for c in res_2l_low["config_audit"]["floor_clamps"])

    # L3 严苛档触发（6层 / BGA / 24V），L3 4L+ 默认孔壁距保持 0.45mm
    l3_snap = _tc03_pcb_snapshot()
    l3_snap["layers"]["active_copper_count"] = 6
    res_l3 = eng.resolve_effective_rules(None, pcb_snapshot=l3_snap)
    assert res_l3["config_audit"]["effective_tier"] == "strict"
    assert res_l3["effective_rules"]["overrides"]["min_via_hole_to_hole_mm"] == pytest.approx(0.45)
    assert res_l3["effective_rules"]["hard_floors"]["min_via_hole_to_hole_mm"]["limit"] == pytest.approx(0.30)
    assert res_l3["effective_rules"]["tier_behavior"]["ipc_safety_factor"] == pytest.approx(1.25)
    assert res_l3["effective_rules"]["tier_behavior"]["crystal_require_keepout_region_strict"] is True


# ==============================================================================
# 3. 5 向钳位全覆盖、dcdc_vref_overrides 校验、别名与未知键检测
# ==============================================================================
def test_five_way_clamping_cross_field_locks_and_aliases(tmp_path: Path):
    y = tmp_path / "complex_bad.yaml"
    y.write_text(
        "schema_version: '1.0'\n"
        "profile:\n"
        "  edge_cut_mode: vcut\n"
        "  copper_thickness: {source: explicit, outer_oz: 2.0, inner_oz: 0.5}\n"
        "overrides:\n"
        "  min_trace_width_mil: 5.0\n"          # 2oz 硬底线 8.0 -> FLOOR 钳位
        "  min_board_edge_mm: 0.25\n"           # V-CUT 硬底线 0.40 -> FLOOR 钳位
        "  min_via_hole_mm: 0.40\n"             # 与外径 0.50 + 环宽 0.10 触发 CROSS_FIELD -> 外径上钳 0.60
        "  min_via_diameter_mm: 0.50\n"
        "  min_via_annular_ring_mm: 0.10\n"
        "  i2c_pullup_min_ohm: 200.0\n"         # FLOOR >= 500
        "  i2c_pullup_max_ohm: 100000.0\n"      # CEILING <= 47000
        "  typec_cc_tol_pct: 15.0\n"            # CEILING <= 10.0
        "  dcdc_vout_tol_pct: 12.0\n"           # CEILING <= 10.0
        "  decoupling_max_dist_mm: 12.0\n"      # 别名 + CEILING <= 8.0
        "  dcdc_vref_overrides:\n"
        "    mp1584en: 0.80\n"
        "    SY8089: 0.60\n"
        "  min_via_hol_mm: 0.30\n"              # 拼写错误 -> CONFIG_UNKNOWN_KEY
        "schematic:\n"
        "  cap_voltage_margin_min: 1.2\n"       # 别名 + FLOOR >= 1.5
        "  resistor_power_derating_max: 0.95\n" # 别名 + CEILING <= 0.80
        "  autofix_allow_update_fallback: false\n"
        "schematic_autofix:\n"
        "  forbid_pcb_write: false\n"           # LOCK_TRUE -> true
        "  forbid_reserved_keys: ['Footprint']\n"  # LOCK_SUPERSET -> 补全精确 9 键
        "exemptions:\n"
        "  edge_connectors: ['J1', 'USB1']\n"   # 别名字符串列表归一化
        "  voltage_tolerant_pins: [{designator: 'U1', pin: 'PA9', reason: 'FT'}]\n",
        encoding="utf-8",
    )
    res = eng.resolve_effective_rules(y, pcb_snapshot=None, layers_override=2)
    ov = res["effective_rules"]["overrides"]
    af = res["effective_rules"]["schematic_autofix"]
    ex = res["effective_rules"]["exemptions"]
    dirs = {c["direction"] for c in res["config_audit"]["floor_clamps"]}

    assert dirs == {"FLOOR", "CEILING", "LOCK_TRUE", "LOCK_SUPERSET", "CROSS_FIELD"}
    assert ov["min_trace_width_mil"] == pytest.approx(8.0)
    assert ov["min_board_edge_mm"] == pytest.approx(0.40)
    assert ov["min_via_diameter_mm"] == pytest.approx(0.60)
    assert ov["i2c_pullup_min_ohm"] == pytest.approx(500.0)
    assert ov["i2c_pullup_max_ohm"] == pytest.approx(47000.0)
    assert ov["typec_cc_tol_pct"] == pytest.approx(10.0)
    assert ov["dcdc_vout_tol_pct"] == pytest.approx(10.0)
    assert ov["max_decouple_dist_mm"] == pytest.approx(8.0)
    assert ov["min_cap_voltage_derating_ratio"] == pytest.approx(1.5)
    assert ov["max_resistor_power_ratio"] == pytest.approx(0.80)
    assert ov["dcdc_vref_overrides"] == {"MP1584EN": 0.80, "SY8089": 0.60}
    assert af["forbid_pcb_write"] is True
    assert af["allow_update_value_fallback"] is False
    assert set(eng.EDA_RESERVED_KEYS).issubset(set(af["forbid_reserved_keys"]))
    assert [x["designator"] for x in ex["edge_connector_whitelist"]] == ["J1", "USB1"]
    assert ex["valid_5v_tolerant_pins"][0]["pin"] == "PA9"
    assert "overrides.min_via_hol_mm" in res["config_audit"]["unknown_keys"]


def test_dcdc_vref_overrides_invalid_schema_returns_exit_13(tmp_path: Path):
    bad_vref = tmp_path / "bad_vref.yaml"
    bad_vref.write_text("overrides:\n  dcdc_vref_overrides:\n    MY_IC: -0.5\n", encoding="utf-8")
    with pytest.raises(eng.RulesConfigError) as exc_info:
        eng.resolve_effective_rules(bad_vref, pcb_snapshot=None)
    assert exc_info.value.code == "ERR_CONFIG_SCHEMA_INVALID"
    assert eng.main(["--validate", str(bad_vref), "--layers", "2"]) == 13


# ==============================================================================
# 4. 报告渲染器测试（Markdown + 单文件 HTML，DOUBT 常驻展开，防 XSS）
# ==============================================================================
def test_report_renderer_md_and_html_invariants(tmp_path: Path):
    sample_report = {
        "schema_version": "1.0.0",
        "run_meta": {"project_path": "C:/lceda_work/tc03/tc03.eprj3", "mode": "pcb-audit", "eda_version": "4.1.126", "finished_at": "2026-12-09T10:00:00Z"},
        "overall_status": "FAIL",
        "exit_code": 1,
        "errors": [],
        "integrity": {"original_unchanged": True, "original_file_count": 4, "pcb_write_ops_count": 0, "format_delta_new_errors": 0, "drc_checks_executed": True},
        "config_audit": {
            "rules_file": "drc_rules_bad.yaml", "strict_config": False, "tier_mode": "auto", "effective_tier": "precision", "clamped_count": 1,
            "tier_evidence": [{"dimension_id": "D6", "indicator": "near_process_limit", "measured": "0.22mm", "triggered_tier": "precision", "evidence_zh": "0.22mm 落入精密档"}],
            "floor_clamps": [{"code": "RULE_FLOOR_CLAMPED", "clause_id": "JLC-PCB-VIA-HOLE", "param_path": "overrides.min_via_hole_mm", "requested_value": 0.15, "clamped_value": 0.30, "unit": "mm", "reason_zh": "2层底线0.30mm"}],
            "tradeoff_notices": [],
        },
        "summary": {"total_findings": 3, "fail_count": 1, "doubt_count": 1, "pass_count": 1, "exempted_count": 0, "native_sch_drc_counts": {}, "native_pcb_drc_counts": {"state": "passed", "total_count": 0, "failed_items": 0}},
        "findings": [
            {
                "finding_id": "F-PCB-001", "domain": "PCB", "source": "pcb_enhanced", "rule_id": "PCB-03.1",
                "status": "FAIL", "severity": "ERROR", "title": "过孔钻孔跌破底线 <script>alert(1)</script>",
                "message": "VIA_BAD1 钻孔 0.22mm < 0.30mm", "designators": ["VIA_BAD1"], "nets": ["GND"],
                "location": {"layer": 1, "x_mm": 28.4, "y_mm": -15.2, "x_mil": 1118.1, "y_mil": -598.4},
                "measured": {"hole_mm": 0.22}, "threshold": {"min_hole_mm": 0.30},
                "formula_evidence": "0.22mm < 0.30mm", "doubt_reason": None, "suggestion": "改孔径 >=0.30mm", "exempted": False,
            },
            {
                "finding_id": "F-PCB-002", "domain": "PCB", "source": "pcb_enhanced", "rule_id": "PCB-02.2",
                "status": "DOUBT", "severity": "WARN", "title": "VDD_AUX 未声明电流",
                "message": "仅走 10 mil 线", "designators": [], "nets": ["VDD_AUX"], "location": None,
                "measured": {"width_mil": 10.0}, "threshold": {}, "doubt_reason": "未在 power_nets 声明 max_current_a",
                "suggestion": "补充 power_nets.VDD_AUX", "exempted": False,
            },
            {
                "finding_id": "F-PCB-003", "domain": "PCB", "source": "pcb_enhanced", "rule_id": "PCB-04.1",
                "status": "PASS", "severity": "INFO", "title": "免费打样板框尺寸合规",
                "message": "60x40mm <= 100x100mm", "designators": [], "nets": [], "location": None,
                "measured": {"width_mm": 60.0}, "threshold": {}, "doubt_reason": None, "suggestion": "", "exempted": False,
            },
        ],
        "doubt_checklist": None,
        "exempted_items": [],
        "autofix_summary": {
            "applied_actions": [{"action_id": "ACT-01", "op": "replace_component", "designator": "R1", "ok": True}],
            "rejected_work_orders": [{"work_order_id": "WO-01", "designators": ["R5"], "refusal_code": "ERR_RESERVED_KEY_FORBIDDEN", "reason": "0805 过载 206mW", "recommended_manual_steps": ["换 1206 500Ω"]}],
            "rolled_back": False,
            "post_verify": {"format_validate_delta_new_errors": 0, "sch_drc_delta_new_errors": 0, "non_fault_nets_unchanged_ok": True},
        },
    }
    paths = rr.write_reports(sample_report, tmp_path / "out")
    assert all(p.is_file() for p in paths.values())
    md = paths["md"].read_text(encoding="utf-8")
    ht = paths["html"].read_text(encoding="utf-8")

    # 置顶 RULE_FLOOR_CLAMPED 红框、双单位坐标、受控工单、SHA-256 凭证
    assert "RULE_FLOOR_CLAMPED" in md and md.index("RULE_FLOOR_CLAMPED") < md.index("一、执行摘要")
    assert "(28.40, -15.20) mm / (1118.1, -598.4) mil" in md
    assert "WO-01" in md and "VDD_AUX" in md

    # HTML 安全转义 + DOUBT 绝不放入 <details> 折叠
    assert "<script>alert(1)</script>" not in ht
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in ht
    doubt_idx = ht.index('id="doubt-section"')
    details_idx = ht.index("<details>")
    assert doubt_idx < details_idx  # DOUBT 常驻展开位于折叠 PASS 之前
    assert "复制坐标" in ht


# ==============================================================================
# 5. run_case.py S0–S8 端到端 Mock 状态机测试（TC-01/02/03/08b/c）
# ==============================================================================
def _install_mock_modules(
    monkeypatch: pytest.MonkeyPatch,
    *,
    fmt_before: dict[str, Any] | None = None,
    sch_snap: dict[str, Any] | None = None,
    pcb_snap: dict[str, Any] | None = None,
    sch_result: dict[str, Any] | None = None,
    pcb_result: dict[str, Any] | None = None,
    fix_result: dict[str, Any] | None = None,
    fix_exc: Exception | None = None,
    lifecycle_log: list[str] | None = None,
    pcb_call_log: list[dict[str, Any]] | None = None,
) -> None:
    log = lifecycle_log if lifecycle_log is not None else []
    p_log = pcb_call_log if pcb_call_log is not None else []

    class FakeErr(RuntimeError):
        def __init__(self, code: str, message: str, details: Any = None) -> None:
            super().__init__(f"[{code}] {message}")
            self.code, self.message, self.details = code, message, details

    class FakeCli:
        def __init__(self, exe_path: Any = None) -> None:
            self.exe = Path("mock/lceda-pro.exe")

        def version(self) -> dict[str, Any]:
            return {"raw": "JLCEDA Pro 4.1.126.e878aa07", "version": "4.1.126", "build": "e878aa07", "supported": True}

        def validate_project_sources(self, project_dir: Path, *, lenient: bool = True) -> dict[str, Any]:
            return fmt_before if fmt_before is not None else {"lenient_all_ok": True, "strict_total_errors": 0, "files": {}}

    class FakeSession:
        def __init__(self, cli: Any, project_path: Path, **kwargs: Any) -> None:
            self.kwargs = kwargs
            self.sandbox_project = project_path

        def __enter__(self) -> "FakeSession":
            log.append("session_enter")
            if self.kwargs.get("simulate_user_session"):
                raise FakeErr("ERR_EDITOR_CONCURRENT_LOCK", "检测到 origin:user 并发锁")
            return self

        def __exit__(self, *args: Any) -> None:
            log.append("session_exit")

        def collect_sch_snapshot(self) -> dict[str, Any]:
            return sch_snap or {"schema_version": "1.0.0", "native_drc": {}, "netlist": {}}

        def collect_pcb_snapshot(self, auto_recheck_template: bool = True) -> dict[str, Any]:
            p_log.append({"auto_recheck_template": auto_recheck_template})
            return pcb_snap or _official_4layer_snapshot()

        def apply_sch_fix_plan(self, fix_plan: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
            if fix_exc is not None:
                raise fix_exc
            return fix_result or {"applied_actions": [], "rejected_work_orders": [], "rolled_back": False, "post_verify": {}}

    fake_cli_mod = SimpleNamespace(
        EXIT_CODES=dict(run_case.DEFAULT_EXIT_CODES),
        LcedaCli=FakeCli,
        SandboxSession=FakeSession,
        LcedaCliError=FakeErr,
        compute_dir_sha256=run_case._compute_dir_sha256_safe,
    )
    fake_sch_mod = SimpleNamespace(run_sch_precheck=lambda snap, rules: sch_result or {"findings": [], "fix_plan": {"actions": [], "rejected_work_orders": []}, "native_sch_drc_counts": {"fatal_error": 0, "error": 0, "warn": 0}})
    fake_pcb_mod = SimpleNamespace(run_pcb_enhanced_drc=lambda snap, rules, sch_snapshot=None: pcb_result or {"findings": [], "native_pcb_drc_counts": {"total_count": 0, "failed_items": 0, "state": "passed"}, "incomplete_result": False})

    monkeypatch.setattr(run_case, "_load_cli_module", lambda: fake_cli_mod)
    monkeypatch.setattr(run_case, "_load_sch_module", lambda: fake_sch_mod)
    monkeypatch.setattr(run_case, "_load_pcb_module", lambda: fake_pcb_mod)


def test_run_case_tc01a_and_tc01b_baseline_and_exemptions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    eprj3 = _make_fake_project(tmp_path, "tc01a")
    _install_mock_modules(
        monkeypatch,
        pcb_snap=_official_4layer_snapshot(),
        pcb_result={
            "findings": [
                {"finding_id": "F-PCB-001", "domain": "PCB", "source": "pcb_enhanced", "rule_id": "PCB-02.2", "status": "DOUBT", "severity": "WARN", "title": "VBUS 未声明电流", "message": "未声明电流", "designators": [], "nets": ["VBUS"], "location": None, "measured": {}, "threshold": {}, "doubt_reason": "未声明", "suggestion": "补充 power_nets", "exempted": False},
                {"finding_id": "F-PCB-002", "domain": "PCB", "source": "pcb_enhanced", "rule_id": "PCB-08.4", "status": "DOUBT", "severity": "INFO", "title": "U6 二维码豁免", "message": "0 焊盘二维码", "designators": ["U6"], "nets": [], "location": None, "measured": {}, "threshold": {}, "doubt_reason": "无焊盘", "suggestion": "", "exempted": True, "exemption_reason": "0-pad QR"},
            ],
            "native_pcb_drc_counts": {"total_count": 0, "failed_items": 0, "state": "passed"},
            "incomplete_result": False,
        },
    )
    out_dir = tmp_path / "rep_tc01a"
    rc, rep = run_case.run_drc_pipeline(project=str(eprj3.parent), mode="audit", out_dir=str(out_dir))
    assert rc == 0
    assert rep["overall_status"] == "DOUBT"
    assert rep["config_audit"]["effective_tier"] == "precision"
    assert rep["summary"]["fail_count"] == 0
    assert rep["summary"]["doubt_count"] == 1
    assert rep["summary"]["exempted_count"] == 1
    assert all("U6" not in f.get("designators", []) for f in rep["findings"] if f["status"] == "FAIL")
    assert rep["integrity"]["pcb_write_ops_count"] == 0
    assert rep["integrity"]["original_unchanged"] is True
    assert (out_dir / "drc_report.html").is_file()

    # --fail-on-doubt 必须返 2
    rc_d, _ = run_case.run_drc_pipeline(project=str(eprj3), mode="audit", fail_on_doubt=True)
    assert rc_d == 2


def test_run_case_tc02_fix_4_applied_1_work_order_and_rollback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    eprj3 = _make_fake_project(tmp_path, "tc02")
    fails_5 = [
        {"finding_id": f"F-SCH-00{i}", "domain": "SCH", "source": "sch_precheck", "rule_id": rid, "status": "FAIL", "severity": "ERROR", "title": rid, "message": rid, "designators": [f"R{i}"], "nets": [], "location": None, "measured": {}, "threshold": {}, "doubt_reason": None, "suggestion": "fix", "exempted": False}
        for i, rid in enumerate(["SCH-TYPEC-CC-VALUE", "SCH-UART-TXRX-SWAP", "SCH-VOLT-IC-SUPPLY", "SCH-DCDC-VOUT", "SCH-RES-POWER"], start=1)
    ]
    fix_plan = {
        "schema_version": "1.0.0",
        "actions": [{"action_id": f"ACT-0{i}", "finding_id": f"F-SCH-00{i}", "op": "replace_component"} for i in range(1, 5)],
        "rejected_work_orders": [{"work_order_id": "WO-01", "finding_id": "F-SCH-005", "designators": ["R5"], "refusal_code": "ERR_RESERVED_KEY_FORBIDDEN", "reason": "0805 206.0mW > 125mW", "recommended_manual_steps": ["换 1206"]}],
    }
    _install_mock_modules(
        monkeypatch,
        sch_result={"findings": fails_5, "fix_plan": fix_plan, "native_sch_drc_counts": {"fatal_error": 0, "error": 0, "warn": 0}},
        fix_result={
            "applied_actions": [{"action_id": f"ACT-0{i}", "finding_id": f"F-SCH-00{i}", "op": "replace_component", "designator": f"R{i}", "ok": True} for i in range(1, 5)],
            "rejected_work_orders": fix_plan["rejected_work_orders"],
            "rolled_back": False,
            "post_verify": {"persist_ready_ok": True, "docs_consistent_ok": True, "format_validate_delta_new_errors": 0, "sch_drc_delta_new_errors": 0, "non_fault_nets_unchanged_ok": True},
        },
    )
    rc, rep = run_case.run_drc_pipeline(project=str(eprj3), mode="fix")
    assert rc == 0
    assert rep["summary"]["unresolved_high_risk_before"] == 5
    assert rep["summary"]["unresolved_high_risk_after"] == 0
    assert rep["integrity"]["sch_write_ops_count"] == 4
    assert rep["integrity"]["pcb_write_ops_count"] == 0
    assert rep["integrity"]["original_unchanged"] is True
    assert rep["autofix_summary"]["post_verify"]["sch_drc_delta_new_errors"] == 0
    assert rep["autofix_summary"]["post_verify"]["non_fault_nets_unchanged_ok"] is True

    # 回滚分支测试：rolled_back=True 必须返 43
    _install_mock_modules(
        monkeypatch,
        sch_result={"findings": fails_5, "fix_plan": fix_plan, "native_sch_drc_counts": {"fatal_error": 0, "error": 0, "warn": 0}},
        fix_result={"applied_actions": [], "rejected_work_orders": fix_plan["rejected_work_orders"], "rolled_back": True, "rollback_reason": "SCH_Drc 新增错误", "post_verify": {"sch_drc_delta_new_errors": 1}},
    )
    rc_rb, rep_rb = run_case.run_drc_pipeline(project=str(eprj3), mode="fix")
    assert rc_rb == 43
    assert rep_rb["autofix_summary"]["rolled_back"] is True


def test_run_case_tc03_clamp_strict_abort_and_incomplete_result(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    eprj3 = _make_fake_project(tmp_path, "tc03")
    bad_rules = tmp_path / "drc_rules_bad.yaml"
    bad_rules.write_text(
        "schema_version: '1.0'\nprofile:\n  tier: auto\n  smt_line: economy\n"
        "power_nets:\n  PWR_2A: {voltage_v: 5.0, max_current_a: 2.0}\n"
        "overrides:\n  min_via_hole_mm: 0.15\n  ipc_max_temp_rise_c: 45.0\n"
        "schematic_autofix:\n  forbid_pcb_write: false\n",
        encoding="utf-8",
    )
    lifecycle: list[str] = []
    pcb_findings = [
        {"finding_id": f"F-PCB-00{i}", "domain": "PCB", "source": "pcb_enhanced", "rule_id": rid, "status": "FAIL", "severity": "ERROR", "title": rid, "message": rid, "designators": [], "nets": [], "location": {"layer": 1, "x_mm": 10.0, "y_mm": -5.0, "x_mil": 393.7, "y_mil": -196.9}, "measured": {}, "threshold": {}, "doubt_reason": None, "suggestion": "fix", "exempted": False}
        for i, rid in enumerate(["PCB-01.1", "PCB-02.1", "PCB-03.1", "PCB-06.1"], start=1)
    ] + [
        {"finding_id": "F-PCB-005", "domain": "PCB", "source": "pcb_enhanced", "rule_id": "PCB-02.2", "status": "DOUBT", "severity": "WARN", "title": "VDD_AUX 未声明电流", "message": "未声明", "designators": [], "nets": ["VDD_AUX"], "location": None, "measured": {}, "threshold": {}, "doubt_reason": "未声明电流", "suggestion": "补充 power_nets", "exempted": False},
    ]
    _install_mock_modules(
        monkeypatch,
        pcb_snap=_tc03_pcb_snapshot(),
        pcb_result={"findings": pcb_findings, "native_pcb_drc_counts": {"total_count": 0, "failed_items": 0, "state": "passed"}, "incomplete_result": False},
        lifecycle_log=lifecycle,
    )

    # 1) --strict-config：S3 门禁拒跑退码 12，drc_checks_executed=False，且会话在报告落盘前已退出清理
    rc_s, rep_s = run_case.run_drc_pipeline(project=str(eprj3), mode="pcb-audit", rules=str(bad_rules), strict_config=True)
    assert rc_s == 12
    assert any(e["code"] == "RULE_FLOOR_CLAMPED" for e in rep_s["errors"])
    assert len(rep_s["config_audit"]["floor_clamps"]) == 3
    assert rep_s["integrity"]["drc_checks_executed"] is False
    assert rep_s["integrity"]["pcb_write_ops_count"] == 0
    assert rep_s["integrity"]["sch_write_ops_count"] == 0
    assert rep_s["integrity"]["original_unchanged"] is True
    assert lifecycle == ["session_enter", "session_exit"]

    # 2) 默认钳位模式跑通：退码 1，精密档 + 3 钳位 + 4 FAIL + VDD_AUX DOUBT
    rc, rep = run_case.run_drc_pipeline(project=str(eprj3), mode="pcb-audit", rules=str(bad_rules))
    assert rc == 1
    assert rep["config_audit"]["effective_tier"] == "precision"
    assert len(rep["config_audit"]["floor_clamps"]) == 3
    assert {f["rule_id"] for f in rep["findings"] if f["status"] == "FAIL"} == {"PCB-01.1", "PCB-02.1", "PCB-03.1", "PCB-06.1"}
    assert any("VDD_AUX" in f.get("nets", []) for f in rep["doubt_checklist"])
    assert rep["integrity"]["pcb_write_ops_count"] == 0
    assert rep["integrity"]["original_unchanged"] is True

    # 3) 原生 DRC failedItems > 0 -> incomplete_result=True 退码 2
    _install_mock_modules(
        monkeypatch,
        pcb_snap=_tc03_pcb_snapshot(),
        pcb_result={"findings": [pcb_findings[-1]], "native_pcb_drc_counts": {"total_count": 0, "failed_items": 2, "state": "incomplete"}, "incomplete_result": True},
    )
    rc_inc, rep_inc = run_case.run_drc_pipeline(project=str(eprj3), mode="pcb-audit")
    assert rc_inc == 2 and rep_inc["overall_status"] == "DOUBT"


def test_run_case_tc08b_and_tc08c_exception_guards(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    eprj3 = _make_fake_project(tmp_path, "tc08")

    # TC-08b: 损坏 .esch2 -> ERR_FORMAT_CORRUPTED (30), eda_invoked=False
    _install_mock_modules(monkeypatch, fmt_before={"lenient_all_ok": False, "strict_total_errors": 2, "files": {"P1.esch2": {"lenient_ok": False}}})
    rc_corrupt, rep_corrupt = run_case.run_drc_pipeline(project=str(eprj3), mode="fix")
    assert rc_corrupt == 30
    assert rep_corrupt["errors"][0]["code"] == "ERR_FORMAT_CORRUPTED"
    assert rep_corrupt["integrity"]["eda_invoked"] is False
    assert rep_corrupt["integrity"]["original_unchanged"] is True

    # TC-08c-1: 中文空格路径 + --no-autosandbox -> ERR_NON_ASCII_PATH (23), eda_invoked=False
    rc_ascii, rep_ascii = run_case.run_drc_pipeline(project=r"d:\嘉立创热身赛\tmp 工程", mode="audit", no_autosandbox=True)
    assert rc_ascii == 23
    assert rep_ascii["errors"][0]["code"] == "ERR_NON_ASCII_PATH"
    assert rep_ascii["integrity"]["eda_invoked"] is False

    # TC-08c-2: --simulate-user-session -> ERR_EDITOR_CONCURRENT_LOCK (24), eda_invoked=False
    _install_mock_modules(monkeypatch, fmt_before={"lenient_all_ok": True, "strict_total_errors": 0, "files": {}})
    rc_lock, rep_lock = run_case.run_drc_pipeline(project=str(eprj3), mode="audit", simulate_user_session=True)
    assert rc_lock == 24
    assert rep_lock["errors"][0]["code"] == "ERR_EDITOR_CONCURRENT_LOCK"
    assert rep_lock["integrity"]["eda_invoked"] is False
    assert rep_lock["integrity"]["original_unchanged"] is True

    # S0 非法 YAML 语法 -> ERR_CONFIG_SCHEMA_INVALID (13), eda_invoked=False
    bad_syntax = tmp_path / "broken.yaml"
    bad_syntax.write_text("overrides: [unclosed", encoding="utf-8")
    rc_cfg, rep_cfg = run_case.run_drc_pipeline(project=str(eprj3), mode="audit", rules=str(bad_syntax))
    assert rc_cfg == 13
    assert rep_cfg["errors"][0]["code"] == "ERR_CONFIG_SCHEMA_INVALID"
    assert rep_cfg["integrity"]["eda_invoked"] is False

    # 兼容真实 lceda_cli.validate_project_sources 返回结构 (ok=False, files[].ok=False) -> 30
    _install_mock_modules(
        monkeypatch,
        fmt_before={"ok": False, "lenient": True, "file_count": 1, "total_errors": 1, "files": {"SCH1.esch2": {"ok": False, "error_count": 1}}},
    )
    rc_real_fmt, rep_real_fmt = run_case.run_drc_pipeline(project=str(eprj3), mode="fix")
    assert rc_real_fmt == 30
    assert rep_real_fmt["errors"][0]["code"] == "ERR_FORMAT_CORRUPTED"


def test_run_case_real_engine_offline_integration_and_js_action_mapping(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """验证 run_case 与真实 sch_precheck_calc + pcb_enhanced_drc + drc_rules_engine + report_renderer 离线贯通（零 CLI 启动）。"""
    eprj3 = _make_fake_project(tmp_path, "integ")

    # 1) 验证 apply_sch_fix.js 真实返回结构（仅含 action_id 不含 finding_id）及异常回滚 summary
    fails_2 = [
        {"finding_id": "F-SCH-001", "domain": "SCH", "source": "sch_precheck", "rule_id": "SCH-TYPEC-CC-VALUE", "status": "FAIL", "severity": "ERROR", "title": "CC", "message": "CC", "designators": ["R1"], "nets": [], "location": None, "measured": {}, "threshold": {}, "doubt_reason": None, "suggestion": "fix", "exempted": False, "autofix_action_id": "ACT-01"},
        {"finding_id": "F-SCH-002", "domain": "SCH", "source": "sch_precheck", "rule_id": "SCH-RES-POWER", "status": "FAIL", "severity": "ERROR", "title": "PWR", "message": "PWR", "designators": ["R5"], "nets": [], "location": None, "measured": {}, "threshold": {}, "doubt_reason": None, "suggestion": "manual", "exempted": False, "autofix_action_id": "WO-01"},
    ]
    fix_plan = {
        "schema_version": "1.0.0",
        "actions": [{"action_id": "ACT-01", "finding_id": "F-SCH-001", "op": "replace_component"}],
        "rejected_work_orders": [{"work_order_id": "WO-01", "finding_id": "F-SCH-002", "designators": ["R5"], "refusal_code": "ERR_RESERVED_KEY_FORBIDDEN", "reason": "超额", "recommended_manual_steps": ["换 1206"]}],
    }
    _install_mock_modules(
        monkeypatch,
        fmt_before={"ok": True, "lenient": True, "file_count": 1, "total_errors": 0, "files": {"SCH1.esch2": {"ok": True, "error_count": 0}}},
        sch_result={"findings": fails_2, "fix_plan": fix_plan, "native_sch_drc_counts": {"fatal_error": 0, "error": 0, "warn": 0}},
        fix_result={
            "applied_actions": [{"action_id": "ACT-01", "op": "replace_component", "designator": "R1", "method_used": "replace", "ok": True}],
            "rejected_work_orders": fix_plan["rejected_work_orders"],
            "rolled_back": False,
            "post_verify": {"persist_ready_ok": True, "docs_consistent_ok": True, "format_validate_delta_new_errors": 0, "sch_drc_delta_new_errors": 0, "non_fault_nets_unchanged_ok": True},
        },
    )
    rc_ok, rep_ok = run_case.run_drc_pipeline(project=str(eprj3), mode="fix")
    assert rc_ok == 0
    assert rep_ok["summary"]["unresolved_high_risk_after"] == 0

    # 异常回滚分支（模拟 lceda_cli.apply_sch_fix_plan 抛出带 summary details 的 LcedaCliError）
    class FakeRollbackErr(RuntimeError):
        def __init__(self) -> None:
            self.code = "ERR_POST_VERIFY_REGRESSION"
            self.message = "写后 format validate 回归"
            self.details = {
                "applied_actions": [],
                "rejected_work_orders": fix_plan["rejected_work_orders"],
                "rolled_back": True,
                "rollback_reason": "delta_new_errors=1",
                "output_project_dir": None,
                "diff_files": [],
                "post_verify": {"format_validate_delta_new_errors": 1},
            }

    _install_mock_modules(
        monkeypatch,
        fmt_before={"ok": True, "lenient": True, "file_count": 1, "total_errors": 0, "files": {}},
        sch_result={"findings": fails_2, "fix_plan": fix_plan, "native_sch_drc_counts": {"fatal_error": 0, "error": 0, "warn": 0}},
        fix_exc=FakeRollbackErr(),
    )
    rc_exc, rep_exc = run_case.run_drc_pipeline(project=str(eprj3), mode="fix")
    assert rc_exc == 43
    assert rep_exc["autofix_summary"]["rolled_back"] is True
    assert rep_exc["integrity"]["format_delta_new_errors"] == 1

    # 2) 离线贯通真实 sch_precheck_calc + pcb_enhanced_drc + drc_rules_engine + report_renderer
    from scripts import pcb_enhanced_drc, sch_precheck_calc

    _install_mock_modules(
        monkeypatch,
        fmt_before={"ok": True, "lenient": True, "file_count": 1, "total_errors": 0, "files": {}},
        sch_snap={"schema_version": "1.0.0", "metadata": {"project_id": "p1"}, "pages": [], "components": [], "netlist": {"nets": {}}, "wires": [], "net_labels": [], "native_drc": {"items": []}},
        pcb_snap=_tc03_pcb_snapshot(),
    )
    monkeypatch.setattr(run_case, "_load_sch_module", lambda: sch_precheck_calc)
    monkeypatch.setattr(run_case, "_load_pcb_module", lambda: pcb_enhanced_drc)

    out_dir = tmp_path / "real_engine_out"
    rc_real, rep_real = run_case.run_drc_pipeline(project=str(eprj3), mode="audit", out_dir=str(out_dir))
    assert rc_real in (0, 1, 2)
    assert rep_real["config_audit"]["effective_tier"] == "precision"
    assert any(f["rule_id"] == "PCB-03.1" and f["status"] == "FAIL" for f in rep_real["findings"])
    assert (out_dir / "drc_report.json").is_file()
    assert (out_dir / "drc_report.md").is_file()
    assert (out_dir / "drc_report.html").is_file()


# ==============================================================================
# 6. 模块一自动化升级测试：模板复跑卡片、叠层阻抗估算表、HTML 筛选栏与 --no-template-recheck
# ==============================================================================
def test_report_renderer_pcb_automation_and_html_filter_bar(tmp_path: Path):
    sample_report = {
        "schema_version": "1.0.0",
        "run_meta": {"project_path": "C:/lceda_work/badge/badge.eprj3", "mode": "audit", "eda_version": "4.1.126", "finished_at": "2026-12-11T12:00:00Z"},
        "overall_status": "FAIL",
        "exit_code": 1,
        "errors": [],
        "integrity": {
            "original_unchanged": True,
            "original_file_count": 6,
            "pcb_write_ops_count": 0,
            "sandbox_template_recheck_performed": True,
            "sandbox_epcb2_unchanged": True,
            "format_delta_new_errors": 0,
            "drc_checks_executed": True,
        },
        "config_audit": {
            "rules_file": None, "strict_config": False, "tier_mode": "auto", "effective_tier": "precision", "clamped_count": 0,
            "tier_evidence": [{"dimension_id": "D1", "indicator": "copper_layers", "measured": "4L", "triggered_tier": "precision", "evidence_zh": "4层板"}],
            "floor_clamps": [], "tradeoff_notices": [],
        },
        "summary": {"total_findings": 3, "fail_count": 1, "doubt_count": 1, "pass_count": 1, "exempted_count": 0, "native_sch_drc_counts": {}, "native_pcb_drc_counts": {"state": "passed", "total_count": 0, "failed_items": 0}},
        "findings": [
            {"finding_id": "F-PCB-001", "domain": "PCB", "source": "pcb_enhanced", "rule_id": "PCB-05.1", "status": "FAIL", "severity": "ERROR", "title": "去耦过远", "message": "U1.1 距 C1 3.40mm", "designators": ["U1", "C1"], "nets": ["3V3"], "location": {"layer": 1, "x_mm": 12.0, "y_mm": 8.0, "x_mil": 472.4, "y_mil": 315.0}, "measured": {}, "threshold": {}, "doubt_reason": None, "suggestion": "靠近放置", "exempted": False},
            {"finding_id": "F-PCB-002", "domain": "PCB", "source": "pcb_enhanced", "rule_id": "PCB-BOUNDARY-IMPEDANCE", "status": "DOUBT", "severity": "WARN", "title": "USB 差分阻抗估算", "message": "实测 5.0mil/6.0mil", "designators": [], "nets": ["USB_DP", "USB_DM"], "location": None, "measured": {}, "threshold": {}, "doubt_reason": "解析估算±5%~8%", "suggestion": "核对叠层", "exempted": False},
            {"finding_id": "F-PCB-003", "domain": "PCB", "source": "pcb_enhanced", "rule_id": "PCB-BOUNDARY-RULE-TEMPLATE", "status": "PASS", "severity": "INFO", "title": "沙盒切4层模板复跑0新增", "message": "0新增违例", "designators": [], "nets": [], "location": None, "measured": {"delta_new_count": 0}, "threshold": {}, "doubt_reason": None, "suggestion": "", "exempted": False},
        ],
        "doubt_checklist": None,
        "exempted_items": [],
        "autofix_summary": None,
        "pcb_automation": {
            "template_recheck": {
                "triggered": True,
                "original_template_name": "JLCPCB 2-Layer <img src=x onerror=alert(1)>",
                "matched_template_name": "JLCPCB 4-Layer Capability",
                "available_templates": ["JLCPCB 2-Layer", "JLCPCB 4-Layer Capability"],
                "recheck_executed": True,
                "recheck_error": None,
                "sandbox_epcb2_unchanged": True,
                "original_drc_total": 1,
                "recheck_drc": {"state": "failed", "total_count": 1, "failed_items": 0, "incomplete_result": False, "violations": [], "groups": []},
                "delta_new_count": 1,
                "delta_resolved_count": 1,
                "new_violations": [
                    {"rule_name": "Clearance_4L", "error_type": "Track2Via", "obj1": "USB_DP", "obj2": "VIA12", "layer_ids": [1], "x_mm": 15.25, "y_mm": -6.5, "x_mil": 600.4, "y_mil": -255.9, "explanation": "间距 0.08mm < 0.09mm"},
                ],
                "resolved_violations": [
                    {"rule_name": "ViaHole_2L", "error_type": "ViaHole", "explanation": "2L 0.30mm 告警在 4L 下消除"},
                ],
            },
            "impedance_estimates": [
                {
                    "pair_or_net": "USB_DP / USB_DM",
                    "kind": "differential",
                    "target_ohm": 90.0,
                    "tolerance_pct": 10.0,
                    "layer_id": 1,
                    "measured_width_mil": 5.0,
                    "measured_width_mm": 0.127,
                    "measured_spacing_mil": 6.0,
                    "measured_spacing_mm": 0.1524,
                    "length_mm": 24.5,
                    "length_skew_mm": 0.12,
                    "ref_plane_status": "L15 GND 完整参考面",
                    "stackup_results": [
                        {"stackup_id": "JLC04161H-7628", "dielectric_h_mm": 0.2104, "er": 4.6, "estimated_ohm": 112.4, "delta_pct": 24.9, "within_tolerance": False, "recommended_width_mil": 9.8, "recommended_width_mm": 0.249},
                        {"stackup_id": "JLC04161H-3313", "dielectric_h_mm": 0.0994, "er": 4.05, "estimated_ohm": 89.2, "delta_pct": -0.9, "within_tolerance": True, "recommended_width_mil": 4.9, "recommended_width_mm": 0.124},
                    ],
                    "recommended_stackup": "JLC04161H-3313",
                    "summary_zh": "JLC04161H-3313 最接近 90Ω",
                    "disclaimer_zh": "解析估算误差 ±5%~8%，最终认证以嘉立创下单叠层为准。",
                }
            ],
        },
    }

    paths = rr.write_reports(sample_report, tmp_path / "auto_out")
    md = paths["md"].read_text(encoding="utf-8")
    ht = paths["html"].read_text(encoding="utf-8")

    # Markdown 卡片核验
    assert "🔄 沙盒自动切换工艺模板复跑对比" in md
    assert "JLCPCB 4-Layer Capability" in md
    assert "Clearance_4L" in md and "15.25, -6.50" in md
    assert "⚡ 嘉立创标准叠层受控阻抗自动估算表" in md
    assert "USB_DP / USB_DM" in md and "JLC04161H-7628" in md and "JLC04161H-3313" in md
    assert "ΔL=0.120 mm" in md and "±5%~8%" in md

    # HTML 卡片 + 零外部依赖筛选交互 + XSS 防护 + DOUBT 绝不折叠
    assert "id='template-recheck-section'" in ht
    assert "id='impedance-section'" in ht
    assert 'id="finding-filter-bar"' in ht
    assert 'data-filter="all"' in ht and 'data-filter="fail"' in ht and 'data-filter="doubt"' in ht and 'data-filter="pass"' in ht
    assert 'data-finding-group="fail"' in ht and 'data-finding-group="doubt"' in ht and 'data-finding-group="pass"' in ht
    assert "function filterFindings(mode)" in ht
    assert "<script src=" not in ht and 'rel="stylesheet"' not in ht
    assert "<img src=x onerror=alert(1)>" not in ht
    assert "&lt;img src=x onerror=alert(1)&gt;" in ht
    assert ht.index('id="doubt-section"') < ht.index("<details>")


def test_run_case_pcb_automation_and_no_template_recheck_flag(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    eprj3 = _make_fake_project(tmp_path, "auto_case")
    recheck_payload = {
        "triggered": True,
        "original_template_name": "JLCPCB 2-Layer",
        "matched_template_name": "JLCPCB 4-Layer",
        "available_templates": ["JLCPCB 2-Layer", "JLCPCB 4-Layer"],
        "recheck_executed": True,
        "recheck_error": None,
        "sandbox_epcb2_unchanged": True,
        "original_drc_total": 0,
        "recheck_drc": {"state": "passed", "total_count": 0, "failed_items": 0, "incomplete_result": False, "violations": [], "groups": []},
        "delta_new_count": 0,
        "delta_resolved_count": 0,
        "new_violations": [],
        "resolved_violations": [],
    }
    imp_payload = [
        {
            "pair_or_net": "USB_DP / USB_DM",
            "kind": "differential",
            "target_ohm": 90.0,
            "tolerance_pct": 10.0,
            "layer_id": 1,
            "measured_width_mil": 5.0,
            "measured_width_mm": 0.127,
            "measured_spacing_mil": 6.0,
            "measured_spacing_mm": 0.1524,
            "length_mm": 20.0,
            "length_skew_mm": 0.05,
            "ref_plane_status": "L15 GND",
            "stackup_results": [{"stackup_id": "JLC04161H-3313", "dielectric_h_mm": 0.0994, "er": 4.05, "estimated_ohm": 89.2, "delta_pct": -0.9, "within_tolerance": True, "recommended_width_mil": 4.9, "recommended_width_mm": 0.124}],
            "recommended_stackup": "JLC04161H-3313",
            "summary_zh": "达标",
            "disclaimer_zh": "解析估算 ±5%~8%",
        }
    ]

    # 1) 默认启用 auto_recheck_template=True，透传 pcb_automation 与 integrity 新字段
    snap_with_recheck = _official_4layer_snapshot()
    snap_with_recheck["template_recheck"] = recheck_payload
    call_log: list[dict[str, Any]] = []
    _install_mock_modules(
        monkeypatch,
        pcb_snap=snap_with_recheck,
        pcb_result={
            "findings": [],
            "native_pcb_drc_counts": {"state": "passed", "total_count": 0, "failed_items": 0},
            "incomplete_result": False,
            "template_recheck_summary": recheck_payload,
            "impedance_estimates": imp_payload,
        },
        pcb_call_log=call_log,
    )
    out1 = tmp_path / "out_default"
    rc1, rep1 = run_case.run_drc_pipeline(project=str(eprj3), mode="pcb-audit", out_dir=str(out1))
    assert rc1 == 0
    assert call_log == [{"auto_recheck_template": True}]
    assert rep1["integrity"]["pcb_write_ops_count"] == 0
    assert rep1["integrity"]["sandbox_template_recheck_performed"] is True
    assert rep1["integrity"]["sandbox_epcb2_unchanged"] is True
    assert rep1["pcb_automation"]["template_recheck"]["matched_template_name"] == "JLCPCB 4-Layer"
    assert len(rep1["pcb_automation"]["impedance_estimates"]) == 1
    assert "id='impedance-section'" in (out1 / "drc_report.html").read_text(encoding="utf-8")

    # 2) CLI --no-template-recheck 必须向 collect_pcb_snapshot 传入 auto_recheck_template=False
    call_log2: list[dict[str, Any]] = []
    _install_mock_modules(monkeypatch, pcb_snap=_official_4layer_snapshot(), pcb_call_log=call_log2)
    out2 = tmp_path / "out_no_recheck"
    rc2 = run_case.main(["--skill", "drc", "--project", str(eprj3), "--mode", "pcb-audit", "--no-template-recheck", "--out-dir", str(out2)])
    assert rc2 == 0
    assert call_log2 == [{"auto_recheck_template": False}]
    rep2 = json.loads((out2 / "drc_report.json").read_text(encoding="utf-8"))
    assert rep2["integrity"]["sandbox_template_recheck_performed"] is False
    assert rep2["integrity"]["sandbox_epcb2_unchanged"] is True
    assert rep2["pcb_automation"]["template_recheck"] is None

    # 3) 安全熔断：若沙盒复跑期间 .epcb2 意外变化（sandbox_epcb2_unchanged=False），必须立即返 40 (ERR_PCB_WRITE_FORBIDDEN)
    bad_snap = _official_4layer_snapshot()
    bad_snap["template_recheck"] = {**recheck_payload, "sandbox_epcb2_unchanged": False}
    _install_mock_modules(monkeypatch, pcb_snap=bad_snap)
    rc_bad, rep_bad = run_case.run_drc_pipeline(project=str(eprj3), mode="pcb-audit")
    assert rc_bad == 40
    assert rep_bad["errors"][0]["code"] == "ERR_PCB_WRITE_FORBIDDEN"
    assert rep_bad["integrity"]["sandbox_epcb2_unchanged"] is False
