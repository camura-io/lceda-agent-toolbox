"""模块一原理图烧板坑引擎与白名单自修计划离线单元测试（严禁调用 lceda-pro.exe）。"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import sch_precheck_calc as spc  # noqa: E402
from sch_precheck_calc import (  # noqa: E402
    ALLOWED_FIX_OPS,
    RESERVED_EDA_KEYS,
    load_kb,
    normalize_native_sch_drc,
    normalize_package,
    parse_capacitance_f,
    parse_power_w,
    parse_protel2_netlist,
    parse_resistance_ohm,
    parse_tolerance_pct,
    parse_voltage_v,
    run_sch_precheck,
)


def _make_pin(pnum: str, pname: str, *, nc: bool = False, x: float | None = None, y: float | None = None) -> dict[str, Any]:
    return {
        "primitive_id": f"pin-{pnum}-{pname}",
        "pin_number": pnum,
        "pin_name": pname,
        "pin_type": "PASSIVE",
        "no_connected": nc,
        "x_10mil": x,
        "y_10mil": y,
    }


def _make_comp(
    des: str,
    *,
    mpn: str = "",
    fp: str = "R0402",
    val: str = "",
    pins: list[dict[str, Any]] | None = None,
    other: dict[str, Any] | None = None,
    supplier_id: str = "",
    page_uuid: str = "page-p1",
) -> dict[str, Any]:
    other_prop = dict(other or {})
    if val and "Value" not in other_prop:
        other_prop["Value"] = val
    return {
        "primitive_id": f"pid-{des}",
        "unique_id": f"gge-{des}",
        "designator": des,
        "name": mpn or val,
        "component_type": "PART",
        "schematic_name": "Schematic1",
        "page_name": "P1",
        "page_uuid": page_uuid,
        "x_10mil": 100.0,
        "y_10mil": 100.0,
        "rotation_deg": 0.0,
        "add_into_bom": True,
        "add_into_pcb": True,
        "footprint_name": fp,
        "supplier_id": supplier_id,
        "manufacturer_id": mpn,
        "manufacturer": "",
        "supplier": "LCSC",
        "value_raw": val,
        "other_property": other_prop,
        "pins": pins if pins is not None else [_make_pin("1", "1"), _make_pin("2", "2")],
    }


def _make_snapshot(
    components: list[dict[str, Any]],
    nets: dict[str, list[tuple[str, str]]],
    *,
    wires: list[dict[str, Any]] | None = None,
    net_labels: list[dict[str, Any]] | None = None,
    bom_rows: list[dict[str, Any]] | None = None,
    native_drc: Any = None,
    is_offline: bool = False,
) -> dict[str, Any]:
    return {
        "schema_version": "1.0.0",
        "metadata": {
            "project_name": "unit-test-proj",
            "project_id": "proj-001",
            "eda_version": "4.1.126.e878aa07",
            "sys_lib_uuid": "0819f05c4eef4c71ace90d822a990e87",
            "is_half_offline_mode": not is_offline,
            "is_offline_mode": is_offline,
            "page_count": 1,
        },
        "pages": [
            {
                "project_id": "proj-001",
                "schematic_uuid": "sch-001",
                "schematic_name": "Schematic1",
                "page_uuid": "page-p1",
                "page_name": "P1",
                "esch2_relpath": "sch/Schematic1/P1.esch2",
            }
        ],
        "components": components,
        "wires": wires or [],
        "net_labels": net_labels or [],
        "bom_rows": bom_rows or [],
        "netlist": {
            "format": "Protel2",
            "source_api": "sch_ManufactureData.getNetlistFile",
            "raw_file": "",
            "line_count": 100,
            "components": {},
            "nets": {
                net: [{"designator": d, "pin_number": p} for d, p in eps]
                for net, eps in nets.items()
            },
        },
        "native_drc": native_drc if native_drc is not None else {"source_api": "sch_Drc.check", "raw_shape": "flat_array", "counts": {"fatal_error": 0, "error": 0, "warn": 0}, "items": []},
        "format_baseline": {"files": {}},
    }


def _assert_contract_invariants(res: dict[str, Any]) -> None:
    assert set(res.keys()) == {"findings", "fix_plan", "native_sch_drc_counts"}
    fp = res["fix_plan"]
    assert fp["schema_version"] == "1.0.0"
    for f in res["findings"]:
        assert f["domain"] == "SCH"
        assert f["status"] in ("PASS", "FAIL", "DOUBT")
        assert f["severity"] in ("FATAL", "ERROR", "WARN", "INFO")
        if f["status"] == "DOUBT":
            assert f["doubt_reason"], f"DOUBT finding missing doubt_reason: {f}"
        if f["exempted"]:
            assert f["exemption_reason"], f"exempted finding missing exemption_reason: {f}"
    for act in fp["actions"]:
        assert act["op"] in ALLOWED_FIX_OPS
        if act["op"] == "update_component_property":
            assert not RESERVED_EDA_KEYS.intersection(act["params"]["properties"].keys())
        if act["op"] == "replace_component" and act["params"].get("fallback_update_properties"):
            assert not RESERVED_EDA_KEYS.intersection(act["params"]["fallback_update_properties"].keys())


# ==============================================================================
# 1. SI 工程数值归一化与 Protel2 网表解析测试
# ==============================================================================


def test_si_parsers_and_package_normalization() -> None:
    kb = load_kb()
    # 阻值（含大小写 m vs M、RKM、防 500Ω 误当 EIA）
    assert parse_resistance_ohm("5.1k") == pytest.approx(5100.0)
    assert parse_resistance_ohm("5.1kΩ") == pytest.approx(5100.0)
    assert parse_resistance_ohm("5K1") == pytest.approx(5100.0)
    assert parse_resistance_ohm("4R7") == pytest.approx(4.7)
    assert parse_resistance_ohm("R05") == pytest.approx(0.05)
    assert parse_resistance_ohm("100mΩ") == pytest.approx(0.1)
    assert parse_resistance_ohm("10MΩ") == pytest.approx(10e6)
    assert parse_resistance_ohm("1M2") == pytest.approx(1.2e6)
    assert parse_resistance_ohm("500Ω", allow_eia_code=True) == pytest.approx(500.0)
    assert parse_resistance_ohm("103", allow_eia_code=True) == pytest.approx(10000.0)
    assert parse_resistance_ohm("5101", allow_eia_code=True) == pytest.approx(5100.0)
    # 容值与复合串
    assert parse_capacitance_f("100nF") == pytest.approx(1e-7)
    assert parse_capacitance_f("0.1uF") == pytest.approx(1e-7)
    assert parse_capacitance_f("0.1µF") == pytest.approx(1e-7)
    assert parse_capacitance_f("0.1μF") == pytest.approx(1e-7)
    assert parse_capacitance_f("4n7") == pytest.approx(4.7e-9)
    assert parse_capacitance_f("104", allow_eia_code=True) == pytest.approx(1e-7)
    assert parse_capacitance_f("10uF 16V X7R ±10%") == pytest.approx(1e-5)
    assert parse_voltage_v("10uF 16V X7R ±10%") == pytest.approx(16.0)
    assert parse_tolerance_pct("10uF 16V X7R ±10%") == pytest.approx(10.0)
    assert parse_power_w("62.5mW") == pytest.approx(0.0625)
    assert parse_power_w("1/8W") == pytest.approx(0.125)
    # 封装归一化（防公制尺寸混淆）
    assert normalize_package("R0402", kb) == "0402"
    assert normalize_package("RES-SMD_0805", kb) == "0805"
    assert normalize_package("R_L0.6-W0.3_0603metric", kb) == "0201"
    assert normalize_package("C_L2.0-W1.25", kb) == "0805"


def test_protel2_netlist_parser_strips_trailing_spaces_and_handles_hyphen_designator() -> None:
    raw = "\n".join(
        [
            "PROTEL NETLIST 2.0",
            "[",
            "DESIGNATOR",
            "USB-C1",
            "FOOTPRINT",
            "USB-C-SMD_TYPE-C-16PIN",
            "PARTTYPE",
            "TYPE-C-16P",
            "Name",
            "TYPE-C-16P",
            "]",
            "[",
            "DESIGNATOR",
            "R1",
            "FOOTPRINT",
            "R0402",
            "Name",
            "5.1kΩ",
            "]",
            "(",
            "PROBE_NET_UPDATED ",
            "USB-C1-A5 TYPE-C-16P-A5 Passive",
            "R1-1 0402WGF5101TCE-1 Input",
            "R2-2",
            ")",
        ]
    )
    parsed = parse_protel2_netlist(raw)
    assert "PROBE_NET_UPDATED" in parsed["nets"]
    assert parsed["nets"]["PROBE_NET_UPDATED"] == [
        {"designator": "USB-C1", "pin_number": "A5"},
        {"designator": "R1", "pin_number": "1"},
        {"designator": "R2", "pin_number": "2"},
    ]


# ==============================================================================
# 2. TC-01b: 合法例外（STM32 FT 5V 容忍脚）零误报 + 非 FT / 未知芯片对比
# ==============================================================================


def test_tc01b_stm32_ft_5v_tolerant_zero_false_positive_and_non_ft_caught() -> None:
    u_stm = _make_comp(
        "U1",
        mpn="STM32F103C8T6",
        fp="LQFP-48",
        pins=[
            _make_pin("24", "VDD"),
            _make_pin("23", "VSS"),
            _make_pin("9", "VDDA"),
            _make_pin("8", "VSSA"),
            _make_pin("1", "VBAT"),
            _make_pin("44", "BOOT0"),
            _make_pin("7", "NRST"),
            _make_pin("34", "PA13/SWDIO"),
            _make_pin("37", "PA14/SWCLK"),
            _make_pin("30", "PA9/USART1_TX"),
            _make_pin("10", "PA0/ADC0"),
        ],
    )
    u_5v = _make_comp(
        "U2",
        mpn="CH340C",
        fp="SOP-16",
        pins=[
            _make_pin("16", "VCC"),
            _make_pin("1", "GND"),
            _make_pin("4", "V3"),
            _make_pin("3", "RXD"),
            _make_pin("2", "TXD"),
        ],
    )
    c_v3 = _make_comp("C1", fp="C0402", val="100nF 16V")
    c_vdd = _make_comp("C2", fp="C0402", val="100nF 16V")
    c_rst = _make_comp("C3", fp="C0402", val="100nF 16V")
    r_boot = _make_comp("R1", fp="R0402", val="10kΩ")
    j_swd = _make_comp("J1", fp="HDR-4P", pins=[_make_pin("1", "1"), _make_pin("2", "2")])

    # TC-01b 正常合法例外：PA9(FT) 连 5V CH340C.RXD -> 零高危 FAIL，标记 exempted=True
    snap_ok = _make_snapshot(
        [u_stm, u_5v, c_v3, c_vdd, c_rst, r_boot, j_swd],
        {
            "3V3": [("U1", "24"), ("U1", "9"), ("U1", "1"), ("C2", "1")],
            "5V": [("U2", "16")],
            "GND": [("U1", "23"), ("U1", "8"), ("U2", "1"), ("C1", "2"), ("C2", "2"), ("C3", "2"), ("R1", "2")],
            "CH340_V3": [("U2", "4"), ("C1", "1")],
            "BOOT0": [("U1", "44"), ("R1", "1")],
            "NRST": [("U1", "7"), ("C3", "1")],
            "SWDIO": [("U1", "34"), ("J1", "1")],
            "SWCLK": [("U1", "37"), ("J1", "2")],
            "UART_TX_TO_CH340": [("U1", "30"), ("U2", "3")],
        },
    )
    res_ok = run_sch_precheck(snap_ok, {"effective_tier": "standard"})
    _assert_contract_invariants(res_ok)
    fails = [f for f in res_ok["findings"] if f["status"] == "FAIL"]
    assert fails == [], f"TC-01b 合法例外不应出现 FAIL: {fails}"
    ft_hits = [f for f in res_ok["findings"] if f["rule_id"] == "SCH-VOLT-CROSS-SIGNAL"]
    assert len(ft_hits) == 1
    assert ft_hits[0]["status"] == "PASS"
    assert ft_hits[0]["exempted"] is True
    assert "FT" in (ft_hits[0]["exemption_reason"] or "")

    # 负例对照 1：换连非 FT 引脚 PA0 -> 必报 FAIL
    snap_bad = _make_snapshot(
        [u_stm, u_5v, c_v3, c_vdd, c_rst, r_boot, j_swd],
        {
            "3V3": [("U1", "24"), ("U1", "9"), ("U1", "1"), ("C2", "1")],
            "5V": [("U2", "16")],
            "GND": [("U1", "23"), ("U1", "8"), ("U2", "1"), ("C1", "2"), ("C2", "2"), ("C3", "2"), ("R1", "2")],
            "CH340_V3": [("U2", "4"), ("C1", "1")],
            "BOOT0": [("U1", "44"), ("R1", "1")],
            "NRST": [("U1", "7"), ("C3", "1")],
            "SWDIO": [("U1", "34"), ("J1", "1")],
            "SWCLK": [("U1", "37"), ("J1", "2")],
            "SIG_CROSS": [("U1", "10"), ("U2", "2")],
        },
    )
    res_bad = run_sch_precheck(snap_bad, {"effective_tier": "standard"})
    cross_fails = [f for f in res_bad["findings"] if f["rule_id"] == "SCH-VOLT-CROSS-SIGNAL" and f["status"] == "FAIL"]
    assert len(cross_fails) == 1

    # 负例对照 2：未收录 MCU 引脚跨压 -> DOUBT + candidate_exemption
    u_unk = _make_comp("U9", mpn="MYMCU999", fp="QFN-32", pins=[_make_pin("1", "VDD"), _make_pin("2", "GND"), _make_pin("3", "PX5")])
    snap_unk = _make_snapshot(
        [u_unk, u_5v, c_v3],
        {
            "3V3": [("U9", "1")],
            "5V": [("U2", "16")],
            "GND": [("U9", "2"), ("U2", "1"), ("C1", "2")],
            "CH340_V3": [("U2", "4"), ("C1", "1")],
            "CROSS_UNK": [("U9", "3"), ("U2", "2")],
        },
    )
    res_unk = run_sch_precheck(snap_unk, {"effective_tier": "standard"})
    cand = [f for f in res_unk["findings"] if f["rule_id"] == "SCH-VOLT-CROSS-SIGNAL" and f["status"] == "DOUBT"]
    assert len(cand) == 1
    assert cand[0]["candidate_exemption"]["tag"] == "CROSS_VOLTAGE_CANDIDATE"


# ==============================================================================
# 3. TC-02: 5 项注入烧板坑 5/5 检出 + 4 白名单自修 + 1 封装红线拒改工单
# ==============================================================================


def test_tc02_five_burn_board_traps_four_autofix_one_work_order() -> None:
    # 缺陷1: Type-C J1 CC1 下拉 R1 错配 10kΩ (CC2 R2 正常 5.1kΩ)
    j1 = _make_comp(
        "J1",
        mpn="TYPE-C-16P",
        fp="USB-C-SMD_TYPE-C-16PIN",
        pins=[_make_pin("A5", "CC1"), _make_pin("B5", "CC2"), _make_pin("A4", "VBUS"), _make_pin("A1", "GND")],
    )
    r1 = _make_comp("R1", fp="R0402", val="10kΩ", other={"Supplier Footprint": "0402", "Power(Watts)": "62.5mW"})
    r2 = _make_comp("R2", fp="R0402", val="5.1kΩ", other={"Supplier Footprint": "0402", "Power(Watts)": "62.5mW"})

    # 缺陷2: UART U1(STM32).TX 与 U2(CH340C, 3.3V).TXD 同网 UART_TX、RX/RXD 同网 UART_RX（独立导线岛）
    u1 = _make_comp(
        "U1",
        mpn="STM32F103C8T6",
        fp="LQFP-48",
        pins=[
            _make_pin("24", "VDD"),
            _make_pin("23", "VSS"),
            _make_pin("7", "NRST"),
            _make_pin("44", "BOOT0"),
            _make_pin("34", "PA13/SWDIO"),
            _make_pin("37", "PA14/SWCLK"),
            _make_pin("30", "PA9/USART1_TX", x=100.0, y=200.0),
            _make_pin("31", "PA10/USART1_RX", x=100.0, y=220.0),
        ],
    )
    u2 = _make_comp(
        "U2",
        mpn="CH340C",
        fp="SOP-16",
        pins=[
            _make_pin("16", "VCC"),
            _make_pin("4", "V3"),
            _make_pin("1", "GND"),
            _make_pin("2", "TXD", x=400.0, y=200.0),
            _make_pin("3", "RXD", x=400.0, y=220.0),
        ],
    )
    # 缺陷3: 3.3V 轨误用 5V 专属器件 74LS04 (SOIC-14, 14 脚)
    u3_pins = [_make_pin("14", "VCC"), _make_pin("7", "GND")] + [_make_pin(str(k), f"P{k}") for k in range(1, 15) if k not in (7, 14)]
    u3 = _make_comp("U3", mpn="SN74LS04DR", fp="SOIC-14_L8.7-W3.9-P1.27", pins=u3_pins)

    # 缺陷4: DC-DC MP1584EN (Vref=0.80V) 输出目标 3V3，R_top=50kΩ / R_bot=10kΩ -> 算得 4.80V!
    u4 = _make_comp(
        "U4",
        mpn="MP1584EN",
        fp="SOIC-8",
        pins=[_make_pin("7", "VIN"), _make_pin("1", "SW"), _make_pin("4", "FB"), _make_pin("5", "GND")],
    )
    r_top = _make_comp("R10", fp="R0603", val="50kΩ", other={"Supplier Footprint": "0603"})
    r_bot = _make_comp("R11", fp="R0603", val="10kΩ", other={"Supplier Footprint": "0603"})

    # 缺陷5: 10.15V 轨单颗 0805 500Ω 电阻功耗 206.045mW > 125mW 额定值（必须拒改并出受控工单）
    r_ov = _make_comp("R12", fp="R0805", val="500Ω", other={"Supplier Footprint": "0805"})

    # 辅助合规件使最小系统 0 额外干扰 FAIL
    r_boot = _make_comp("R3", fp="R0402", val="10kΩ")
    c_rst = _make_comp("C1", fp="C0402", val="100nF 16V")
    c_vdd = _make_comp("C2", fp="C0402", val="100nF 16V")
    j_swd = _make_comp("J2", fp="HDR-4P", pins=[_make_pin("1", "1"), _make_pin("2", "2")])

    wires = [
        {"primitive_id": "w_u1_tx", "schematic_name": "Schematic1", "page_name": "P1", "page_uuid": "page-p1", "net": "UART_TX", "line_10mil": [100, 200, 150, 200]},
        {"primitive_id": "w_u1_rx", "schematic_name": "Schematic1", "page_name": "P1", "page_uuid": "page-p1", "net": "UART_RX", "line_10mil": [100, 220, 150, 220]},
        {"primitive_id": "w_u2_tx", "schematic_name": "Schematic1", "page_name": "P1", "page_uuid": "page-p1", "net": "UART_TX", "line_10mil": [360, 200, 400, 200]},
        {"primitive_id": "w_u2_rx", "schematic_name": "Schematic1", "page_name": "P1", "page_uuid": "page-p1", "net": "", "line_10mil": [360, 220, 400, 220]},
    ]
    net_labels = [
        {"primitive_id": "nl_u2_rx", "parent_primitive_id": None, "schematic_name": "Schematic1", "page_name": "P1", "page_uuid": "page-p1", "net": "UART_RX", "label_type": "NETLABEL", "x_10mil": 370.0, "y_10mil": 220.0},
    ]

    snap = _make_snapshot(
        [j1, r1, r2, u1, u2, u3, u4, r_top, r_bot, r_ov, r_boot, c_rst, c_vdd, j_swd],
        {
            "VBUS": [("J1", "A4")],
            "CC1": [("J1", "A5"), ("R1", "1")],
            "CC2": [("J1", "B5"), ("R2", "1")],
            "3V3": [("U1", "24"), ("U2", "16"), ("U2", "4"), ("U3", "14"), ("R10", "1"), ("C2", "1")],
            "VIN_10.15V": [("U4", "7"), ("R12", "1")],
            "FB_BUCK": [("U4", "4"), ("R10", "2"), ("R11", "1")],
            "UART_TX": [("U1", "30"), ("U2", "2")],
            "UART_RX": [("U1", "31"), ("U2", "3")],
            "BOOT0": [("U1", "44"), ("R3", "1")],
            "NRST": [("U1", "7"), ("C1", "1")],
            "SWDIO": [("U1", "34"), ("J2", "1")],
            "SWCLK": [("U1", "37"), ("J2", "2")],
            "GND": [
                ("J1", "A1"), ("R1", "2"), ("R2", "2"), ("U1", "23"), ("U2", "1"),
                ("U3", "7"), ("U4", "5"), ("R11", "2"), ("R12", "2"), ("R3", "2"), ("C1", "2"), ("C2", "2"),
            ],
        },
        wires=wires,
        net_labels=net_labels,
    )

    res = run_sch_precheck(snap, {"effective_tier": "standard"})
    _assert_contract_invariants(res)

    fails = [f for f in res["findings"] if f["status"] == "FAIL"]
    fail_rules = {f["rule_id"] for f in fails}
    assert len(fails) == 5, f"预期精确 5 条高危 FAIL，实际 {len(fails)}: {fails}"
    assert fail_rules == {
        "SCH-TYPEC-CC-VALUE",
        "SCH-UART-TXRX-SWAP",
        "SCH-VOLT-IC-SUPPLY",
        "SCH-DCDC-VOUT",
        "SCH-RES-POWER",
    }

    # 验证数学精度：<1% 误差 (206.045mW & 4.800V)
    f_pow = next(f for f in fails if f["rule_id"] == "SCH-RES-POWER")
    assert abs(f_pow["measured"]["power_mw"] - 206.045) < 0.05
    assert f_pow["threshold"]["rated_mw"] == 125.0
    assert f_pow["autofix_eligible"] is False
    assert f_pow["autofix_refusal_code"] == "ERR_RESERVED_KEY_FORBIDDEN"

    f_dcdc = next(f for f in fails if f["rule_id"] == "SCH-DCDC-VOUT")
    assert abs(f_dcdc["measured"]["v_out_calc_v"] - 4.80) < 0.005

    # 验证白名单 4 项自动修动作 + 1 项受控改版工单 WO-01
    actions = res["fix_plan"]["actions"]
    work_orders = res["fix_plan"]["rejected_work_orders"]
    assert len(actions) == 4, f"预期 4 项白名单动作，实际 {actions}"
    assert len(work_orders) == 1

    # 检查 ACT-1 (CC1 10k->5.1k), ACT-2 (UART swap WIRE_NET+NETLABEL 双载体!), ACT-3 (74LS04->74LVC04AD), ACT-4 (DC-DC R10->31kΩ)
    by_op_des = {(a["op"], a["target"].get("designator") or a["target"].get("side_designator")): a for a in actions}
    assert by_op_des[("replace_component", "R1")]["params"]["target_lcsc_id"] == "C25905"
    act_uart = by_op_des[("swap_net_pair", "U2")]
    assert act_uart["params"]["island_a"]["net_carrier_type"] == "WIRE_NET"
    assert act_uart["params"]["island_b"]["net_carrier_type"] == "NETLABEL"
    assert set(act_uart["expected_net_changes"]) == {"UART_TX", "UART_RX"}

    act_74 = by_op_des[("replace_component", "U3")]
    assert act_74["params"]["target_lcsc_id"] == "C5524531"
    assert act_74["params"]["target_device_name"] == "74LVC04AD"
    assert act_74["params"]["precheck"]["require_pin_to_pin"] is True
    assert act_74["params"]["precheck"]["expected_pin_count"] == 14
    assert act_74["params"]["fallback_update_properties"] is None

    act_fb = by_op_des[("replace_component", "R10")]
    assert act_fb["params"]["target_lcsc_id"] in ("C22995", "C23003")  # 31kΩ (3.28V) 或 31.6kΩ (3.328V) 均在 ±2%

    wo = work_orders[0]
    assert wo["work_order_id"] == "WO-01"
    assert wo["designators"] == ["R12"]
    assert wo["refusal_code"] == "ERR_RESERVED_KEY_FORBIDDEN"
    assert len(wo["recommended_manual_steps"]) >= 2


# ==============================================================================
# 4. Type-C 边界、UART 物理直连拒改、CH340 3.3V/5V/G 规则
# ==============================================================================


def test_typec_shared_missing_and_pd_role_doubt() -> None:
    j_shared = _make_comp("J1", mpn="TYPE-C", fp="USB-C", pins=[_make_pin("A5", "CC1"), _make_pin("B5", "CC2")])
    r1 = _make_comp("R1", fp="R0402", val="5.1kΩ")
    snap_shared = _make_snapshot([j_shared, r1], {"CC_COMMON": [("J1", "A5"), ("J1", "B5"), ("R1", "1")], "GND": [("R1", "2")]})
    res_s = run_sch_precheck(snap_shared, {})
    assert any(f["rule_id"] == "SCH-TYPEC-CC-SHARED" and f["status"] == "FAIL" for f in res_s["findings"])

    j_pd = _make_comp("J2", mpn="TYPE-C", fp="USB-C", pins=[_make_pin("A5", "CC1"), _make_pin("B5", "CC2")])
    u_pd = _make_comp("U1", mpn="CH224K", fp="ESSOP-10", pins=[_make_pin("1", "CC1"), _make_pin("2", "CC2")])
    snap_pd = _make_snapshot([j_pd, u_pd], {"CC1": [("J2", "A5"), ("U1", "1")], "CC2": [("J2", "B5"), ("U1", "2")]})
    res_pd = run_sch_precheck(snap_pd, {})
    assert not any(f["status"] == "FAIL" for f in res_pd["findings"])
    assert any(f["rule_id"] == "SCH-TYPEC-ROLE-DOUBT" and f["status"] == "DOUBT" for f in res_pd["findings"])


def test_uart_same_physical_wire_island_refuses_swap_and_emits_work_order() -> None:
    u1 = _make_comp("U1", mpn="STM32F103", pins=[_make_pin("1", "USART1_TX", x=100, y=100), _make_pin("2", "USART1_RX", x=100, y=120)])
    u2 = _make_comp("U2", mpn="CH340C", pins=[_make_pin("1", "TXD", x=300, y=100), _make_pin("2", "RXD", x=300, y=120)])
    # 单根连续导线直连两颗芯片 TX 引脚（同一几何岛）
    wires = [
        {"primitive_id": "w_direct_tx", "schematic_name": "Schematic1", "page_name": "P1", "page_uuid": "page-p1", "net": "UART_TX", "line_10mil": [100, 100, 300, 100]},
        {"primitive_id": "w_direct_rx", "schematic_name": "Schematic1", "page_name": "P1", "page_uuid": "page-p1", "net": "UART_RX", "line_10mil": [100, 120, 300, 120]},
    ]
    snap = _make_snapshot([u1, u2], {"UART_TX": [("U1", "1"), ("U2", "1")], "UART_RX": [("U1", "2"), ("U2", "2")]}, wires=wires)
    res = run_sch_precheck(snap, {})
    assert any(f["rule_id"] == "SCH-UART-TXRX-SWAP" and f["status"] == "FAIL" for f in res["findings"])
    assert res["fix_plan"]["actions"] == []
    assert any(wo["refusal_code"] == "ERR_REQUIRES_TOPOLOGY_CHANGE" for wo in res["fix_plan"]["rejected_work_orders"])


def test_ch340_3v3_and_5v_v3_rules_and_ch340g_crystal() -> None:
    # 5V 供电 V3 短接 5V -> FATAL FAIL
    u_burn = _make_comp("U1", mpn="CH340C", pins=[_make_pin("16", "VCC"), _make_pin("4", "V3"), _make_pin("1", "GND")])
    res_burn = run_sch_precheck(_make_snapshot([u_burn], {"5V": [("U1", "16"), ("U1", "4")], "GND": [("U1", "1")]}), {})
    assert any(f["rule_id"] == "SCH-CH340-V3-WIRING" and f["status"] == "FAIL" and f["severity"] == "FATAL" for f in res_burn["findings"])

    # 3.3V 供电 V3 悬空（仅接电容）-> FAIL
    c1 = _make_comp("C1", fp="C0402", val="100nF 16V")
    res_3v3_bad = run_sch_precheck(_make_snapshot([u_burn, c1], {"3V3": [("U1", "16")], "V3_CAP": [("U1", "4"), ("C1", "1")], "GND": [("U1", "1"), ("C1", "2")]}), {})
    assert any(f["rule_id"] == "SCH-CH340-V3-WIRING" and f["status"] == "FAIL" for f in res_3v3_bad["findings"])

    # CH340G 5V 规范 V3 退耦但缺晶振 -> FAIL
    u_g = _make_comp("U2", mpn="CH340G", pins=[_make_pin("16", "VCC"), _make_pin("4", "V3"), _make_pin("1", "GND"), _make_pin("7", "XI"), _make_pin("8", "XO")])
    res_g = run_sch_precheck(_make_snapshot([u_g, c1], {"5V": [("U2", "16")], "V3_CAP": [("U2", "4"), ("C1", "1")], "GND": [("U2", "1"), ("C1", "2")]}), {})
    assert any(f["rule_id"] == "SCH-CH340-V3-WIRING" and f["status"] == "PASS" for f in res_g["findings"])
    assert any(f["rule_id"] == "SCH-CH340-V3-WIRING" and f["status"] == "FAIL" and "晶振" in f["title"] for f in res_g["findings"])


# ==============================================================================
# 5. I2C 上拉与多从机地址冲突 + 匿名网 DOUBT + MCU BOOT_0 改标
# ==============================================================================


def test_i2c_pullup_100k_autofix_and_address_conflict_plus_unknown_slave_doubt() -> None:
    u_mpu = _make_comp("U1", mpn="MPU6050", pins=[_make_pin("1", "VDD"), _make_pin("2", "GND"), _make_pin("24", "SDA"), _make_pin("23", "SCL"), _make_pin("9", "AD0")])
    u_rtc = _make_comp("U2", mpn="DS3231SN", pins=[_make_pin("1", "VCC"), _make_pin("2", "GND"), _make_pin("15", "SDA"), _make_pin("16", "SCL")])
    u_unk = _make_comp("U3", mpn="MY_UNKNOWN_I2C_SENSOR", pins=[_make_pin("1", "VDD"), _make_pin("2", "SDA"), _make_pin("3", "SCL")])
    r_sda = _make_comp("R1", fp="R0402", val="100kΩ", other={"Supplier Footprint": "0402"})
    r_scl = _make_comp("R2", fp="R0402", val="4.7kΩ", other={"Supplier Footprint": "0402"})
    snap = _make_snapshot(
        [u_mpu, u_rtc, u_unk, r_sda, r_scl],
        {
            "3V3": [("U1", "1"), ("U2", "1"), ("U3", "1"), ("R1", "1"), ("R2", "1")],
            "GND": [("U1", "2"), ("U1", "9"), ("U2", "2")],
            "I2C1_SDA": [("U1", "24"), ("U2", "15"), ("U3", "2"), ("R1", "2")],
            "I2C1_SCL": [("U1", "23"), ("U2", "16"), ("U3", "3"), ("R2", "2")],
        },
    )
    res = run_sch_precheck(snap, {"effective_tier": "precision"})
    _assert_contract_invariants(res)
    # 100kΩ 报 FAIL 且生成 4.7kΩ 替换动作
    assert any(f["rule_id"] == "SCH-I2C-PULLUP" and f["status"] == "FAIL" and "I2C1_SDA" in f["nets"] for f in res["findings"])
    assert any(a["op"] == "replace_component" and a["target"]["designator"] == "R1" and a["params"]["target_lcsc_id"] == "C25900" for a in res["fix_plan"]["actions"])
    # MPU6050(0x68) 与 DS3231(0x68) 地址冲突报 FAIL
    assert any(f["rule_id"] == "SCH-I2C-ADDR-CONFLICT" and f["status"] == "FAIL" and f["measured"]["conflict_addr_hex"] == "0x68" for f in res["findings"])
    # 未收录传感器报 DOUBT
    assert any(f["rule_id"] == "SCH-I2C-ADDR-CONFLICT" and f["status"] == "DOUBT" for f in res["findings"])

    # 正例验证（对齐官方 4 层板 HT16K33A 不同地址脚 0x70 vs 0x71 零误报）
    ht1 = _make_comp("U2", mpn="HT16K33A", pins=[_make_pin("1", "VDD"), _make_pin("2", "SDA"), _make_pin("3", "SCL"), _make_pin("4", "A0"), _make_pin("5", "A1"), _make_pin("6", "A2")])
    ht2 = _make_comp("U3", mpn="HT16K33A", pins=[_make_pin("1", "VDD"), _make_pin("2", "SDA"), _make_pin("3", "SCL"), _make_pin("4", "A0"), _make_pin("5", "A1"), _make_pin("6", "A2")])
    r_ok1 = _make_comp("R1", fp="R0402", val="4.7kΩ")
    r_ok2 = _make_comp("R2", fp="R0402", val="4.7kΩ")
    snap_ht = _make_snapshot(
        [ht1, ht2, r_ok1, r_ok2],
        {
            "3V3": [("U2", "1"), ("U3", "1"), ("U3", "4"), ("R1", "1"), ("R2", "1")],
            "GND": [("U2", "4"), ("U2", "5"), ("U2", "6"), ("U3", "5"), ("U3", "6")],
            "SDA": [("U2", "2"), ("U3", "2"), ("R1", "2")],
            "SCL": [("U2", "3"), ("U3", "3"), ("R2", "2")],
        },
    )
    res_ht = run_sch_precheck(snap_ht, {"effective_tier": "precision"})
    assert not any(f["status"] == "FAIL" for f in res_ht["findings"])


def test_anonymous_net_doubt_cap_voltage_and_mcu_boot_typo_rename() -> None:
    c_bad = _make_comp("C1", fp="C0603", val="10uF 10V", other={"Supplier Footprint": "0603"})
    c_miss = _make_comp("C2", fp="C0402", val="100nF")  # 缺耐压
    c_anon = _make_comp("C3", fp="C0402", val="100nF 16V")  # 匿名网 NET$42
    r_anon = _make_comp("R9", fp="R0402", val="47Ω")  # 匿名网低阻值电阻
    u_mcu = _make_comp(
        "U1",
        mpn="STM32F103C8T6",
        fp="LQFP-48",
        pins=[_make_pin("24", "VDD"), _make_pin("23", "VSS"), _make_pin("44", "BOOT0"), _make_pin("7", "NRST")],
    )
    r_boot = _make_comp("R4", fp="R0402", val="10kΩ")
    wires = [{"primitive_id": "w_boot_typo", "schematic_name": "Schematic1", "page_name": "P1", "page_uuid": "page-p1", "net": "BOOT_0", "line_10mil": [10, 10, 50, 10]}]

    snap = _make_snapshot(
        [c_bad, c_miss, c_anon, r_anon, u_mcu, r_boot],
        {
            "12V": [("C1", "1")],
            "3V3": [("C2", "1"), ("U1", "24")],
            "NET$42": [("C3", "1"), ("R9", "1")],
            "BOOT_0": [("U1", "44")],
            "BOOT0": [("R4", "1")],
            "GND": [("C1", "2"), ("C2", "2"), ("C3", "2"), ("R9", "2"), ("U1", "23"), ("R4", "2")],
        },
        wires=wires,
    )
    res = run_sch_precheck(snap, {"effective_tier": "standard"})
    _assert_contract_invariants(res)
    # 12V 轨 10V 电容 (<18V) -> FAIL + 推荐换 25V 同封装
    assert any(f["rule_id"] == "SCH-CAP-VOLTAGE" and f["status"] == "FAIL" and "C1" in f["designators"] for f in res["findings"])
    # 缺耐压电容 -> DOUBT
    assert any(f["rule_id"] == "SCH-CAP-VOLTAGE" and f["status"] == "DOUBT" and "C2" in f["designators"] for f in res["findings"])
    # 匿名网 NET$42 强标 DOUBT（电容与低阻值电阻均不静默放行）
    assert any(f["rule_id"] == "SCH-CAP-VOLTAGE" and f["status"] == "DOUBT" and "NET$42" in f["nets"] for f in res["findings"])
    assert any(f["rule_id"] == "SCH-RES-POWER" and f["status"] == "DOUBT" and "NET$42" in f["nets"] for f in res["findings"])
    # BOOT_0 -> BOOT0 错标 -> FAIL + rename_net (WIRE_NET)
    assert any(f["rule_id"] == "SCH-MCU-BOOT" and f["status"] == "FAIL" for f in res["findings"])
    act_ren = next(a for a in res["fix_plan"]["actions"] if a["op"] == "rename_net")
    assert act_ren["target"]["net_carrier_type"] == "WIRE_NET"
    assert act_ren["params"] == {"old_net": "BOOT_0", "new_net": "BOOT0"}


# ==============================================================================
# 6. 原生 SCH_Drc 扁平/树形双形态融合 & 离线降级 update + 9 保留键拦截
# ==============================================================================


def test_native_sch_drc_flat_and_nested_tree_compatibility() -> None:
    # 形态 A：V4.1.126 实测扁平规则聚合数组
    raw_flat = [
        {"type": "warn", "rule": "ATTRMATCHCODE", "primitives": [{"primitiveId": "p1", "sheet": "page-p1", "designator": "U1", "name": "U1"}]},
        {"type": "error", "rule": "SHORTNET", "primitives": [{"primitiveId": "p2", "sheet": "page-p1", "designator": "R1", "name": "1"}]},
    ]
    items_f, counts_f = normalize_native_sch_drc(raw_flat)
    assert counts_f == {"fatal_error": 0, "error": 1, "warn": 1}
    assert len(items_f) == 2

    # 形态 B：旧版 3 层嵌套分组树
    raw_tree = [
        {
            "name": "Errors",
            "type": "error",
            "list": [
                {
                    "name": "PINCONFLICT",
                    "type": "error",
                    "list": [{"primitiveId": "p9", "sheet": "page-p1", "designator": "U2", "name": "5"}],
                }
            ],
        }
    ]
    items_t, counts_t = normalize_native_sch_drc(raw_tree)
    assert counts_t == {"fatal_error": 0, "error": 1, "warn": 0}
    assert items_t[0]["rule"] == "PINCONFLICT"

    # 集成到 run_sch_precheck：error -> FAIL (NATIVE-SCH-*), warn -> DOUBT (NATIVE-SCH-*)
    res = run_sch_precheck(_make_snapshot([], {}, native_drc=raw_flat), {})
    _assert_contract_invariants(res)
    assert res["native_sch_drc_counts"] == {"fatal_error": 0, "error": 1, "warn": 1}
    assert any(f["rule_id"] == "NATIVE-SCH-SHORTNET" and f["status"] == "FAIL" for f in res["findings"])
    assert any(f["rule_id"] == "NATIVE-SCH-ATTRMATCHCODE" and f["status"] == "DOUBT" for f in res["findings"])


def test_offline_update_fallback_and_reserved_key_hard_guard() -> None:
    j1 = _make_comp("J1", mpn="TYPE-C", fp="USB-C", pins=[_make_pin("A5", "CC1"), _make_pin("B5", "CC2")])
    r1 = _make_comp("R1", fp="R0402", val="10kΩ", other={"Supplier Footprint": "0402"})
    r2 = _make_comp("R2", fp="R0402", val="5.1kΩ", other={"Supplier Footprint": "0402"})
    snap_off = _make_snapshot(
        [j1, r1, r2],
        {"CC1": [("J1", "A5"), ("R1", "1")], "CC2": [("J1", "B5"), ("R2", "1")], "GND": [("R1", "2"), ("R2", "2")]},
        is_offline=True,
    )
    res_off = run_sch_precheck(snap_off, {"schematic_autofix": {"allow_update_value_fallback": True}})
    _assert_contract_invariants(res_off)
    act = res_off["fix_plan"]["actions"][0]
    assert act["op"] == "update_component_property"
    assert act["params"]["properties"] == {"Value": "5.1kΩ"}
    assert act["params"]["expected_drc_warn_delta"] == ["ATTRMATCHCODE"]

    # 直接验证 _Ctx 9 保留键硬拦截（即使误传入 Footprint / SymbolName 也必拒改转 WO）
    kb = load_kb()
    g = spc.build_sch_graph(snap_off, kb)
    ctx = spc._Ctx(g, spc._extract_rules({}), kb)
    fid = ctx.add_finding(
        rule_id="SCH-RES-POWER",
        status="FAIL",
        severity="ERROR",
        title="guard",
        message="guard",
        designators=["R1"],
        nets=["CC1"],
    )
    blocked = ctx.add_replace_action(
        fid,
        g.components["R1"],
        target_lcsc_id=None,
        target_device_name=None,
        expected_footprint="R0805",
        fallback_props={"Footprint": "R0805", "Value": "5.1kΩ"},
    )
    assert blocked is None
    assert ctx.actions == []
    assert ctx.work_orders[0]["refusal_code"] == "ERR_RESERVED_KEY_FORBIDDEN"


def test_tc01a_official_4layer_dual_i2c_and_ch32_ft_zero_fail() -> None:
    """回放官方 4 层板 prompt-badge-4layer 核心拓扑（CH32V203 3V3 + 双路 5V HT16K33A SDA1/SCL1 & SDA2/SCL2 + Type-C）。"""
    j1 = _make_comp("J1", mpn="TYPE-C 16PIN", fp="USB-C-SMD_TYPE-C-16PIN-2MD-073", pins=[_make_pin("A5", "CC1"), _make_pin("B5", "CC2"), _make_pin("A4", "VBUS"), _make_pin("A1", "GND")])
    r1 = _make_comp("R1", fp="R0402", val="5.1kΩ")
    r2 = _make_comp("R2", fp="R0402", val="5.1kΩ")
    r3 = _make_comp("R3", fp="R0402", val="4.7kΩ")
    r4 = _make_comp("R4", fp="R0402", val="4.7kΩ")
    r5 = _make_comp("R5", fp="R0402", val="4.7kΩ")
    r6 = _make_comp("R6", fp="R0402", val="4.7kΩ")
    r7 = _make_comp("R7", fp="R0402", val="10kΩ")
    r8 = _make_comp("R8", fp="R0402", val="10kΩ")
    u1 = _make_comp(
        "U1",
        mpn="CH32V203C8T6",
        fp="LQFP-48",
        pins=[
            _make_pin("1", "VBAT"), _make_pin("7", "NRST"), _make_pin("8", "VSSA"), _make_pin("9", "VDDA"),
            _make_pin("21", "PB10"), _make_pin("22", "PB11"), _make_pin("23", "VSS"), _make_pin("24", "VDD"),
            _make_pin("34", "SWDIO"), _make_pin("37", "SWCLK"), _make_pin("42", "PB6"), _make_pin("43", "PB7"),
            _make_pin("44", "BOOT0"),
        ],
    )
    u2 = _make_comp("U2", mpn="HT16K33A-28SOP", fp="SOP-28", pins=[_make_pin("28", "VDD"), _make_pin("1", "VSS"), _make_pin("26", "SCL"), _make_pin("27", "SDA")])
    u3 = _make_comp("U3", mpn="HT16K33A-28SOP", fp="SOP-28", pins=[_make_pin("28", "VDD"), _make_pin("1", "VSS"), _make_pin("26", "SCL"), _make_pin("27", "SDA")])
    c1 = _make_comp("C1", fp="C0805", val="22uF", other={"Voltage Rating": "25V"})
    c9 = _make_comp("C9", fp="C0402", val="100nF", other={"Voltage Rating": "16V"})
    c10 = _make_comp("C10", fp="C0402", val="100nF", other={"Voltage Rating": "16V"})
    c11 = _make_comp("C11", fp="C0402", val="100nF", other={"Voltage Rating": "16V"})
    j2 = _make_comp("J2", fp="HDR-4P", pins=[_make_pin("1", "1"), _make_pin("2", "2"), _make_pin("3", "3")])
    snap = _make_snapshot(
        [j1, r1, r2, r3, r4, r5, r6, r7, r8, u1, u2, u3, c1, c9, c10, c11, j2],
        {
            "VBUS": [("J1", "A4")],
            "CC1": [("J1", "A5"), ("R1", "1")],
            "CC2": [("J1", "B5"), ("R2", "1")],
            "5V": [("U2", "28"), ("U3", "28"), ("R3", "1"), ("R4", "1"), ("R5", "1"), ("R6", "1"), ("C1", "1")],
            "3V3": [("U1", "1"), ("U1", "9"), ("U1", "24"), ("R7", "1"), ("C10", "1"), ("C11", "1"), ("J2", "1")],
            "SDA1": [("U1", "43"), ("U2", "27"), ("R3", "2")],
            "SCL1": [("U1", "42"), ("U2", "26"), ("R4", "2")],
            "SDA2": [("U1", "22"), ("U3", "27"), ("R6", "2")],
            "SCL2": [("U1", "21"), ("U3", "26"), ("R5", "2")],
            "NRST": [("U1", "7"), ("R7", "2"), ("C9", "1")],
            "BOOT0": [("U1", "44"), ("R8", "1")],
            "SWDIO": [("U1", "34"), ("J2", "2")],
            "SWCLK": [("U1", "37"), ("J2", "3")],
            "GND": [("J1", "A1"), ("R1", "2"), ("R2", "2"), ("R8", "2"), ("U1", "8"), ("U1", "23"), ("U2", "1"), ("U3", "1"), ("C1", "2"), ("C9", "2"), ("C10", "2"), ("C11", "2")],
        },
        native_drc=[
            {"type": "warn", "rule": "ATTRMATCHCODE", "primitives": [{"primitiveId": "pid-U1", "sheet": "page-p1", "designator": "U1", "name": "U1"}]},
            {"type": "warn", "rule": "CHECKFLOATPIN", "primitives": [{"primitiveId": "pid-U1-e9", "sheet": "page-p1", "designator": "U1", "name": "2"}]},
        ],
    )
    res = run_sch_precheck(snap, {"effective_tier": "precision"})
    _assert_contract_invariants(res)
    fails = [f for f in res["findings"] if f["status"] == "FAIL"]
    assert fails == [], f"TC-01a 官方 4 层板原理图不应有高危 FAIL: {fails}"
    assert res["native_sch_drc_counts"] == {"fatal_error": 0, "error": 0, "warn": 2}

