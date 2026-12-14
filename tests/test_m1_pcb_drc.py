"""Offline unit & benchmark test suite for scripts/geom2d.py and scripts/pcb_enhanced_drc.py.

100% offline (never launches lceda-pro.exe), zero external C dependencies.
Covers:
- B4 negative angles (-90), rotated OBB/Circle/Capsule/SAT/Liang-Barsky, ARC/R/CIRCLE/CARC
- C1 V4.1.126 outline raw_source mismatch fallback (PCB-04.4)
- All 8 PCB rules (PCB-01..PCB-08), Native DRC deduplication & failedItems>0 breaker
- 4 Honest Boundary DOUBT triggers (PCB-BOUNDARY-*)
- TC-03 4 hard FAILs + VDD_AUX DOUBT
- Day 0 official 4-layer board replay (295 comps / 719 pads / 380 vias / 2475 lines) < 1s & 0 FAIL
"""

from __future__ import annotations

import json
import math
import sys
import time
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import geom2d  # noqa: E402
from geom2d import (  # noqa: E402
    BBox,
    MIL_TO_MM,
    MM_TO_MIL,
    OBB,
    UniformGrid,
    build_pad_geom,
    discretize_arc,
    discretize_source,
    mil_to_mm,
    mm_to_mil,
    norm_deg,
    pad_to_pad_edge_dist,
    pad_to_seg_dist,
    pad_vs_aabb_overlap_mil,
    point_in_polygon,
    polygon_signed_area,
    reconstruct_board_outline,
    sat_obb_overlap,
    seg_intersects_aabb,
    seg_to_obb_dist,
)
from pcb_enhanced_drc import (  # noqa: E402
    ipc2221_max_current_a,
    ipc2221_required_width_mil,
    parse_cap_nf,
    parse_protel2_netlist,
    run_pcb_enhanced_drc,
)

DAY0_B1_B6_JSON = Path(r"C:\lceda_work\day0_probe\b1_b6_pcb_results.json")


def _rect_outline_snapshot(w_mm: float = 60.0, h_mm: float = 40.0) -> dict[str, Any]:
    w_mil, h_mil = mm_to_mil(w_mm), mm_to_mil(h_mm)
    return {
        "polylines": [
            {
                "primitive_id": "outline-1",
                "layer": 11,
                "line_width_mil": 10.0,
                "raw_source": ["R", 0.0, 0.0, w_mil, h_mil, 0.0, 0.0],
                "bbox_raw_mil": {"min_x_mil": -5.0, "min_y_mil": -h_mil - 5.0, "max_x_mil": w_mil + 5.0, "max_y_mil": 5.0},
            }
        ],
        "lines": [],
        "arcs": [],
        "bbox_net_mil": {"min_x_mil": 0.0, "min_y_mil": -h_mil, "max_x_mil": w_mil, "max_y_mil": 0.0},
        "width_mil": w_mil,
        "height_mil": h_mil,
        "width_mm": w_mm,
        "height_mm": h_mm,
        "area_cm2": (w_mm * h_mm) / 100.0,
    }


def _base_pcb_snapshot(n_layers: int = 2, w_mm: float = 60.0, h_mm: float = 40.0) -> dict[str, Any]:
    active_ids = [1, 2] if n_layers <= 2 else [1, 15, 16, 2]
    stack_layers = [
        {"z_index": 1000, "layer_id": 1, "kind": "copper", "name": "Top", "thickness_mil": 1.378},
        {"z_index": 9000, "layer_id": 2, "kind": "copper", "name": "Bottom", "thickness_mil": 1.378},
    ]
    if n_layers >= 4:
        stack_layers.insert(1, {"z_index": 1001, "layer_id": 15, "kind": "copper", "name": "Inner1", "thickness_mil": 1.37795})
        stack_layers.insert(2, {"z_index": 1003, "layer_id": 16, "kind": "copper", "name": "Inner2", "thickness_mil": 1.37795})
    return {
        "schema_version": "1.0.0",
        "metadata": {"project_name": "test_board", "pcb_write_ops_count": 0},
        "layers": {"active_copper_count": n_layers, "active_copper_ids": active_ids, "active_copper_layers": []},
        "stackup": {
            "unit_raw": "mil",
            "total_thickness_mm": 1.6,
            "inner_copper_default_1oz_suspect": n_layers >= 4,
            "layers": stack_layers,
        },
        "eda_rule_config": {"config_name": "JLCPCB", "layer_count_mismatch_warning": False},
        "high_speed_features": {"differential_pairs": [], "equal_length_groups": [], "net_classes": []},
        "board_outline": _rect_outline_snapshot(w_mm, h_mm),
        "components": [],
        "standalone_pads": [],
        "copper_lines": [],
        "copper_arcs": [],
        "copper_polylines": [],
        "vias": [],
        "pours": [],
        "poured_regions": [],
        "regions": [],
        "fills": [],
        "silkscreen": {"designator_visibility_map": {}, "attributes_visible": [], "strings": []},
        "ratlines": {"total": 0, "truncated": False, "items": []},
        "nets": [],
        "netlist": {"format": "Protel2", "components": {}, "nets": {}},
        "native_drc": {
            "source_api": "pcb_Drc.checkDetailed",
            "state": "passed",
            "total_count": 0,
            "failed_items": 0,
            "incomplete_result": False,
            "groups": [],
            "violations": [],
        },
    }


def _make_smd_pad(
    pid: str, num: str, net: str, x_mil: float, y_mil: float, w_mil: float = 20.0, h_mil: float = 20.0,
    layer: int = 1, rot: float = 0.0, shape: str = "RECT"
) -> dict[str, Any]:
    return {
        "primitive_id": pid,
        "pad_number": num,
        "net": net,
        "layer": layer,
        "x_mil": x_mil,
        "y_mil": y_mil,
        "x_mm": round(mil_to_mm(x_mil), 4),
        "y_mm": round(mil_to_mm(y_mil), 4),
        "rotation_deg": norm_deg(rot),
        "raw_rotation_deg": rot,
        "shape_type": shape,
        "local_width_mil": w_mil,
        "local_height_mil": h_mil,
        "pad_raw": [shape, w_mil, h_mil, 0] if shape == "RECT" else [shape, w_mil, h_mil],
        "hole": None,
        "is_smd": True,
        "metallization": True,
    }


# ==============================================================================
# 1. Pure-Python 2D Geometry Kernel Tests (geom2d.py)
# ==============================================================================


def test_norm_deg_and_units() -> None:
    assert MIL_TO_MM == 0.0254
    assert norm_deg(-90) == 270.0
    assert norm_deg(-180) == 180.0
    assert norm_deg(360) == 0.0
    assert norm_deg(450) == 90.0
    assert math.isclose(mil_to_mm(3800.0), 96.52, abs_tol=1e-6)
    assert math.isclose(mm_to_mil(25.4), 1000.0, abs_tol=1e-6)


def test_b4_rotated_pad_obb_capsule_circle() -> None:
    # Real V4.1.126 Day 0 B4 values: C4 (180 deg), C6 (90 deg), C1 (-90 deg)
    c4_pad = _make_smd_pad("p1", "1", "5V", 2486.5, -1690.0, 19.7, 21.3, layer=1, rot=180.0)
    c6_pad = _make_smd_pad("p2", "1", "3V3", 2232.6, -1194.5, 19.7, 21.3, layer=1, rot=90.0)
    c1_pad = _make_smd_pad("p3", "1", "5V", 2350.0, -1760.6, 55.5, 53.1, layer=1, rot=-90.0)

    g4, g6, g1 = build_pad_geom(c4_pad), build_pad_geom(c6_pad), build_pad_geom(c1_pad)
    # 180 deg preserves local width=19.7, height=21.3
    assert math.isclose(g4.aabb.width, 19.7, abs_tol=1e-4)
    assert math.isclose(g4.aabb.height, 21.3, abs_tol=1e-4)
    # 90 deg swaps global width=21.3, height=19.7!
    assert math.isclose(g6.aabb.width, 21.3, abs_tol=1e-4)
    assert math.isclose(g6.aabb.height, 19.7, abs_tol=1e-4)
    # -90 deg (normalized to 270) swaps 55.5 x 53.1 -> global width=53.1, height=55.5!
    assert math.isclose(g1.aabb.width, 53.1, abs_tol=1e-4)
    assert math.isclose(g1.aabb.height, 55.5, abs_tol=1e-4)

    # OVAL Capsule exact edge distance
    oval_pad = _make_smd_pad("p4", "1", "GND", 100.0, 100.0, 40.0, 20.0, rot=90.0, shape="OVAL")
    go = build_pad_geom(oval_pad)
    assert go.kind == "CAPSULE"
    # Vertical capsule: x in [90, 110], y in [80, 120]; line at x=120 has exact edge distance 10.0 mil
    assert math.isclose(pad_to_seg_dist(go, 120.0, 50.0, 120.0, 150.0), 10.0, abs_tol=1e-4)

    # Round ELLIPSE -> CIRCLE
    rnd_pad = _make_smd_pad("p5", "1", "GND", 0.0, 0.0, 60.0, 60.0, shape="ELLIPSE")
    gr = build_pad_geom(rnd_pad)
    assert gr.kind == "CIRCLE"
    assert math.isclose(pad_to_seg_dist(gr, 40.0, -50.0, 40.0, 50.0), 10.0, abs_tol=1e-4)


def test_sat_obb_overlap_and_liang_barsky() -> None:
    o1 = OBB.from_center_size(100.0, 100.0, 20.0, 40.0, rot_deg=90.0)  # global 40x20: x=[80,120], y=[90,110]
    o2 = OBB.from_aabb(BBox(114.0, 95.0, 130.0, 105.0))
    hit, pen = sat_obb_overlap(o1, o2)
    assert hit is True
    assert math.isclose(pen, 6.0, abs_tol=1e-4)

    # 45-deg rotated square (side 20, diagonal half-extent 10*sqrt(2) ≈ 14.142)
    o45 = OBB.from_center_size(0.0, 0.0, 20.0, 20.0, rot_deg=45.0)
    assert seg_to_obb_dist(20.0, -10.0, 20.0, 10.0, o45) == pytest.approx(20.0 - 10.0 * math.sqrt(2.0), abs=1e-3)
    assert seg_intersects_aabb(-10.0, -10.0, 10.0, 10.0, -5.0, -5.0, 5.0, 5.0) is True
    assert seg_intersects_aabb(10.0, 0.0, 20.0, 10.0, -5.0, -5.0, 5.0, 5.0) is False


def test_discretize_r_arc_circle_carc() -> None:
    # Real PCB1.epcb2 rounded-rect board outline: ["R", 0, 0, 3800, 1950, 0, 130]
    chains = discretize_source(["R", 0, 0, 3800, 1950, 0, 130])
    assert len(chains) == 1
    box = BBox.from_points(chains[0])
    assert math.isclose(box.width, 3800.0, abs_tol=0.5)
    assert math.isclose(box.height, 1950.0, abs_tol=0.5)
    assert math.isclose(box.min_y, -1950.0, abs_tol=0.5)
    assert math.isclose(box.max_y, 0.0, abs_tol=0.5)

    # Real PCB1.epcb2 quarter arc: [28.401, 19.671, "ARC", -90, 34.401, 13.671] (center (28.401, 13.671), r=6)
    arc_pts = discretize_arc(28.401, 19.671, -90.0, 34.401, 13.671)
    assert len(arc_pts) >= 4
    for px, py in arc_pts:
        assert math.isclose(math.hypot(px - 28.401, py - 13.671), 6.0, abs_tol=1e-3)

    # Real PCB1.epcb2 near-full circle arc: [-133.464, -159.842, "ARC", 359.27234, -133.364, -159.842]
    full_arc = discretize_arc(-133.464, -159.842, 359.27234, -133.364, -159.842)
    assert len(full_arc) >= 16

    # CIRCLE & 5-arg CARC
    c_chains = discretize_source([["CIRCLE", 1786.2, -1735.6, 28.0]])
    assert len(c_chains) == 1 and len(c_chains[0]) >= 24
    carc_chains = discretize_source(["CARC", 0.0, 0.0, 100.0, 0.0, 90.0])
    assert len(carc_chains) == 1
    assert math.isclose(carc_chains[0][-1][0], 0.0, abs_tol=1e-3)
    assert math.isclose(carc_chains[0][-1][1], 100.0, abs_tol=1e-3)


def test_c1_outline_source_bbox_mismatch_fallback() -> None:
    # Exact V4.1.126 Day 0 C1 bug sample from b1_b6_pcb_results.json L2703-2733
    pcb = _base_pcb_snapshot(n_layers=4)
    pcb["board_outline"] = {
        "polylines": [
            {
                "primitive_id": "01db18834abaf944",
                "layer": 11,
                "line_width_mil": 10.0,
                "raw_source": [3043.1, -1191.03, "L", 3388.52, -1104.91, 3415.19, -1120.93, 3452.93, -1272.3, 3436.9, -1298.97, 3091.48],
                "bbox_raw_mil": {"min_x_mil": -5.0, "min_y_mil": -1955.0, "max_x_mil": 3805.0, "max_y_mil": 5.0},
            }
        ],
        "lines": [],
        "arcs": [],
    }
    # Place normal component safely at center (1900, -1000) -> MUST NOT trigger edge FAIL!
    pcb["components"].append(
        {
            "primitive_id": "c-mid",
            "designator": "R10",
            "layer": 1,
            "x_mil": 1900.0,
            "y_mil": -1000.0,
            "pad_count": 2,
            "smd_pad_count_top": 2,
            "smd_pad_count_bottom": 0,
            "pads": [
                _make_smd_pad("p1", "1", "SIG1", 1880.0, -1000.0),
                _make_smd_pad("p2", "2", "GND", 1920.0, -1000.0),
            ],
        }
    )

    outline = reconstruct_board_outline(pcb["board_outline"])
    assert len(outline.source_bbox_mismatches) == 1
    assert math.isclose(mil_to_mm(outline.width_mil), 96.52, abs_tol=1e-3)
    assert math.isclose(mil_to_mm(outline.height_mil), 49.53, abs_tol=1e-3)

    res = run_pcb_enhanced_drc(pcb, {"effective_tier": "precision", "profile": {"copper_thickness": {"source": "explicit", "outer_oz": 1.0, "inner_oz": 0.5}}})
    rids = {f["rule_id"]: f["status"] for f in res["findings"]}
    assert rids.get("PCB-04.4") == "DOUBT"
    assert not any(f["rule_id"] == "PCB-04.2" and f["status"] == "FAIL" for f in res["findings"])


def test_open_outline_chaining_and_gap_doubt() -> None:
    # 4 lines with 1.0 mil endpoint jitter -> should snap closed (< 2.0 mil)
    closed_bo = {
        "polylines": [],
        "lines": [
            {"start_x_mil": 0.0, "start_y_mil": 0.0, "end_x_mil": 1000.0, "end_y_mil": 0.0},
            {"start_x_mil": 1000.8, "start_y_mil": -0.5, "end_x_mil": 1000.0, "end_y_mil": -800.0},
            {"start_x_mil": 1000.0, "start_y_mil": -800.0, "end_x_mil": 0.0, "end_y_mil": -800.0},
            {"start_x_mil": 0.0, "start_y_mil": -800.0, "end_x_mil": 0.4, "end_y_mil": -0.4},
        ],
        "arcs": [],
    }
    om_ok = reconstruct_board_outline(closed_bo)
    assert len(om_ok.outer_ring) == 4
    assert om_ok.open_gaps == []

    # Remove 1 segment -> open gap must trigger PCB-04.3 DOUBT
    open_bo = {
        "polylines": [],
        "lines": closed_bo["lines"][:3],
        "arcs": [],
        "bbox_net_mil": {"min_x_mil": 0.0, "min_y_mil": -800.0, "max_x_mil": 1000.0, "max_y_mil": 0.0},
    }
    om_open = reconstruct_board_outline(open_bo)
    assert len(om_open.open_gaps) >= 1


# ==============================================================================
# 2. Individual Rules (PCB-01 .. PCB-08), Native Fusion & Honest Boundaries
# ==============================================================================


def test_pcb_01_u6_immune_and_fine_pitch_epad() -> None:
    pcb = _base_pcb_snapshot(n_layers=2)
    # Top component + bottom 0-pad QR code U6 (add_into_bom=True!) -> MUST NOT trigger PCB-01.1!
    pcb["components"] = [
        {
            "primitive_id": "c-r1",
            "designator": "R1",
            "layer": 1,
            "x_mil": 500.0,
            "y_mil": -500.0,
            "footprint_name": "R0402",
            "add_into_bom": True,
            "pad_count": 2,
            "pads": [
                _make_smd_pad("p1", "1", "SIG1", 483.5, -500.0, 19.7, 21.3, layer=1),
                _make_smd_pad("p2", "2", "GND", 516.5, -500.0, 19.7, 21.3, layer=1),
            ],
        },
        {
            "primitive_id": "c-u6",
            "designator": "U6",
            "layer": 2,
            "x_mil": 700.0,
            "y_mil": -700.0,
            "footprint_name": "JLC-QRCODE-5x5",
            "add_into_bom": True,
            "pad_count": 0,
            "smd_pad_count_top": 0,
            "smd_pad_count_bottom": 0,
            "pads": [],
        },
        # QFN with 0.50mm (19.69 mil) pitch + large center EPAD -> MUST NOT false-fail PCB-01.4!
        {
            "primitive_id": "c-qfn",
            "designator": "U2",
            "layer": 1,
            "x_mil": 1200.0,
            "y_mil": -600.0,
            "footprint_name": "QFN-16_0.5mm",
            "add_into_bom": True,
            "pad_count": 7,
            "pads": [
                _make_smd_pad(f"qp{k}", str(k + 1), f"S{k}", 1170.0 + k * 19.69, -640.0, 10.0, 20.0, layer=1)
                for k in range(6)
            ] + [_make_smd_pad("qep", "EP", "GND", 1220.0, -600.0, 120.0, 120.0, layer=1)],
        },
    ]
    res = run_pcb_enhanced_drc(pcb, {"profile": {"smt_line": "economy"}})
    assert not any(f["rule_id"].startswith("PCB-01") and f["status"] == "FAIL" for f in res["findings"])

    # Now add 0201 + 0.30mm fine-pitch IC + bottom SMD -> all 3 MUST FAIL!
    pcb["components"].append(
        {
            "primitive_id": "c-r0201",
            "designator": "R99",
            "layer": 1,
            "x_mil": 900.0,
            "y_mil": -500.0,
            "footprint_name": "R0201",
            "pad_count": 2,
            "pads": [
                _make_smd_pad("r99-1", "1", "S1", 890.0, -500.0, 10.0, 10.0, layer=1),
                _make_smd_pad("r99-2", "2", "GND", 910.0, -500.0, 10.0, 10.0, layer=1),
            ],
        }
    )
    pcb["components"].append(
        {
            "primitive_id": "c-bot",
            "designator": "R_BOT",
            "layer": 2,
            "x_mil": 800.0,
            "y_mil": -800.0,
            "footprint_name": "R0603",
            "pad_count": 2,
            "pads": [
                _make_smd_pad("rb-1", "1", "S1", 770.0, -800.0, 30.0, 30.0, layer=2),
                _make_smd_pad("rb-2", "2", "GND", 830.0, -800.0, 30.0, 30.0, layer=2),
            ],
        }
    )
    pcb["components"].append(
        {
            "primitive_id": "c-fine",
            "designator": "U_FINE",
            "layer": 1,
            "x_mil": 1500.0,
            "y_mil": -500.0,
            "footprint_name": "WLQFP-0.3mm",
            "pad_count": 6,
            "pads": [
                _make_smd_pad(f"fp{k}", str(k + 1), f"N{k}", 1500.0 + k * 11.81, -500.0, 6.0, 18.0, layer=1)
                for k in range(6)
            ],
        }
    )
    res2 = run_pcb_enhanced_drc(pcb, {"profile": {"smt_line": "economy"}})
    fail_ids = {f["rule_id"] for f in res2["findings"] if f["status"] == "FAIL"}
    assert {"PCB-01.1", "PCB-01.2", "PCB-01.4"} <= fail_ids


def test_pcb_02_ipc2221_inner_05oz_and_pour_stub() -> None:
    # Verify formula precision against verified reference table
    assert math.isclose(ipc2221_required_width_mil(2.0, 10.0, 1.0, False, 1.0), 30.76, abs_tol=0.1)
    assert math.isclose(ipc2221_required_width_mil(2.0, 10.0, 0.5, True, 1.0), 160.06, abs_tol=0.2)
    assert math.isclose(ipc2221_max_current_a(8.0, 10.0, 1.0, False, 1.0), 0.753, abs_tol=0.01)

    pcb = _base_pcb_snapshot(n_layers=4)
    # 5V has full Inner2 pour + short 40 mil stub on Top -> should NOT fail!
    pcb["poured_regions"] = [
        {"primitive_id": "pr-5v", "net": "5V", "layer": 16, "bbox_mil": {"min_x_mil": 0.0, "min_y_mil": -1500.0, "max_x_mil": 2300.0, "max_y_mil": 0.0}}
    ]
    pcb["copper_lines"] = [
        {"primitive_id": "l-5v-stub", "net": "5V", "layer": 1, "start_x_mil": 500.0, "start_y_mil": -500.0, "end_x_mil": 540.0, "end_y_mil": -500.0, "line_width_mil": 8.0},
        # VBUS_2A on inner layer (80 mil would pass if wrongly using 1oz, but MUST FAIL under conservative 0.5oz!)
        {"primitive_id": "l-vbus-in", "net": "VBUS_2A", "layer": 15, "start_x_mil": 400.0, "start_y_mil": -400.0, "end_x_mil": 1200.0, "end_y_mil": -400.0, "line_width_mil": 90.0},
        # Undeclared 3V3 pure-trace -> MUST DOUBT
        {"primitive_id": "l-3v3", "net": "3V3", "layer": 1, "start_x_mil": 600.0, "start_y_mil": -600.0, "end_x_mil": 1200.0, "end_y_mil": -600.0, "line_width_mil": 10.0},
    ]
    rules = {
        "effective_tier": "precision",
        "profile": {"copper_thickness": {"source": "auto", "outer_oz": 1.0, "inner_oz": 0.5}},
        "power_nets": {
            "5V": {"max_current_a": 2.0, "voltage_v": 5.0},
            "VBUS_2A": {"max_current_a": 2.0, "voltage_v": 5.0},
        },
    }
    res = run_pcb_enhanced_drc(pcb, rules)
    by_id = [(f["rule_id"], f["status"], f["nets"]) for f in res["findings"]]
    assert ("PCB-02.3", "DOUBT", []) in by_id
    assert ("PCB-02.1", "FAIL", ["VBUS_2A"]) in by_id
    assert ("PCB-02.2", "DOUBT", ["3V3"]) in by_id
    assert not any(f["nets"] == ["5V"] and f["status"] == "FAIL" for f in res["findings"])


def test_pcb_03_380_vias_l2_pass_and_h2h_rules() -> None:
    pcb = _base_pcb_snapshot(n_layers=4, w_mm=96.52, h_mm=49.53)
    # 380 official-4-layer-spec vias: 12/20.6 mil = 0.3048/0.5232 mm (ring 0.1092 mm) well spaced
    for idx in range(380):
        row, col = divmod(idx, 38)
        x_mil = 100.0 + col * 95.0
        y_mil = -100.0 - row * 170.0
        pcb["vias"].append(
            {
                "primitive_id": f"v-{idx}",
                "net": "GND",
                "x_mil": x_mil,
                "y_mil": y_mil,
                "hole_diameter_mil": 12.0,
                "diameter_mil": 20.6,
                "hole_diameter_mm": 0.3048,
                "diameter_mm": 0.5232,
                "annular_ring_mm": 0.1092,
                "via_type": "THROUGH",
            }
        )
    res = run_pcb_enhanced_drc(
        pcb,
        {"effective_tier": "precision", "profile": {"copper_thickness": {"source": "explicit", "outer_oz": 1.0, "inner_oz": 0.5}}},
    )
    assert not any(f["rule_id"].startswith("PCB-03") for f in res["findings"])

    # Calibrated 4L+ diff-net hole-to-hole wall gap: <0.30 FAIL, [0.30, 0.35) DOUBT (L1/L2), >=0.35 PASS
    # Add:
    #  - NET_A <-> NET_B wall gap 0.25mm (< 0.30mm floor) -> FAIL
    #  - NET_C <-> NET_D wall gap 0.32mm ([0.30, 0.35) in L2) -> DOUBT
    #  - NET_E <-> NET_F wall gap 0.392mm (>= 0.35mm, official 4L board real pair) -> PASS
    #  - GND <-> GND same-net wall gap 0.32mm (>= 0.25mm floor) -> PASS
    pcb["vias"].extend(
        [
            {"primitive_id": "v-f1", "net": "NET_A", "x_mil": 1000.0, "y_mil": -1800.0, "hole_diameter_mm": 0.30, "diameter_mm": 0.55, "annular_ring_mm": 0.125, "via_type": 0},
            {"primitive_id": "v-f2", "net": "NET_B", "x_mil": 1000.0 + mm_to_mil(0.55), "y_mil": -1800.0, "hole_diameter_mm": 0.30, "diameter_mm": 0.55, "annular_ring_mm": 0.125, "via_type": 0},
            {"primitive_id": "v-d1", "net": "NET_C", "x_mil": 1300.0, "y_mil": -1800.0, "hole_diameter_mm": 0.30, "diameter_mm": 0.55, "annular_ring_mm": 0.125, "via_type": 0},
            {"primitive_id": "v-d2", "net": "NET_D", "x_mil": 1300.0 + mm_to_mil(0.62), "y_mil": -1800.0, "hole_diameter_mm": 0.30, "diameter_mm": 0.55, "annular_ring_mm": 0.125, "via_type": 0},
            {"primitive_id": "v-p1", "net": "NET_E", "x_mil": 1600.0, "y_mil": -1800.0, "hole_diameter_mm": 0.3048, "diameter_mm": 0.5232, "annular_ring_mm": 0.1092, "via_type": 0},
            {"primitive_id": "v-p2", "net": "NET_F", "x_mil": 1600.0 + mm_to_mil(0.6968), "y_mil": -1800.0, "hole_diameter_mm": 0.3048, "diameter_mm": 0.5232, "annular_ring_mm": 0.1092, "via_type": 0},
            {"primitive_id": "v-s1", "net": "GND", "x_mil": 1900.0, "y_mil": -1800.0, "hole_diameter_mm": 0.30, "diameter_mm": 0.55, "annular_ring_mm": 0.125, "via_type": 0},
            {"primitive_id": "v-s2", "net": "GND", "x_mil": 1900.0 + mm_to_mil(0.62), "y_mil": -1800.0, "hole_diameter_mm": 0.30, "diameter_mm": 0.55, "annular_ring_mm": 0.125, "via_type": 0},
        ]
    )
    res2 = run_pcb_enhanced_drc(pcb, {"effective_tier": "precision"})
    h2h_fails = [f for f in res2["findings"] if f["rule_id"] == "PCB-03.4" and f["status"] == "FAIL"]
    h2h_doubts = [f for f in res2["findings"] if f["rule_id"] == "PCB-03.4" and f["status"] == "DOUBT"]
    assert len(h2h_fails) == 1 and set(h2h_fails[0]["nets"]) == {"NET_A", "NET_B"}
    assert len(h2h_doubts) == 1 and set(h2h_doubts[0]["nets"]) == {"NET_C", "NET_D"} and h2h_doubts[0]["doubt_reason"]

    # 4L L3 (strict): threshold is 0.45mm so 0.392mm (NET_E<->NET_F) MUST FAIL
    res_strict = run_pcb_enhanced_drc(pcb, {"effective_tier": "strict"})
    strict_h2h_nets = [set(f["nets"]) for f in res_strict["findings"] if f["rule_id"] == "PCB-03.4" and f["status"] == "FAIL"]
    assert {"NET_A", "NET_B"} in strict_h2h_nets
    assert {"NET_C", "NET_D"} in strict_h2h_nets
    assert {"NET_E", "NET_F"} in strict_h2h_nets

    # 2L board keeps hard floor = 0.45mm unchanged: 0.40mm diff-net MUST FAIL
    pcb_2l = _base_pcb_snapshot(n_layers=2)
    pcb_2l["vias"] = [
        {"primitive_id": "v2-1", "net": "SIG1", "x_mil": 500.0, "y_mil": -500.0, "hole_diameter_mm": 0.30, "diameter_mm": 0.55, "annular_ring_mm": 0.125, "via_type": 0},
        {"primitive_id": "v2-2", "net": "SIG2", "x_mil": 500.0 + mm_to_mil(0.70), "y_mil": -500.0, "hole_diameter_mm": 0.30, "diameter_mm": 0.55, "annular_ring_mm": 0.125, "via_type": 0},
    ]
    res_2l = run_pcb_enhanced_drc(pcb_2l, {"effective_tier": "standard"})
    assert any(f["rule_id"] == "PCB-03.4" and f["status"] == "FAIL" and set(f["nets"]) == {"SIG1", "SIG2"} for f in res_2l["findings"])


def test_pcb_04_edge_connector_shield_and_vcut() -> None:
    pcb = _base_pcb_snapshot(n_layers=2, w_mm=105.0, h_mm=50.0)
    # Type-C J1 overhanging bottom edge (y = -50mm = -1968.5 mil)
    pcb["components"].append(
        {
            "primitive_id": "c-j1",
            "designator": "J1",
            "layer": 1,
            "x_mil": 1000.0,
            "y_mil": -1900.0,
            "footprint_name": "USB-C-SMD_TYPE-C-16PIN",
            "bbox_mil": {"min_x_mil": 800.0, "min_y_mil": -2006.0, "max_x_mil": 1200.0, "max_y_mil": -1750.0},
            "pad_count": 2,
            "pads": [_make_smd_pad("jp1", "A1", "GND", 1000.0, -1850.0, 20.0, 40.0)],
        }
    )
    # Ordinary resistor pad 0.10mm from edge -> FAIL
    pcb["components"].append(
        {
            "primitive_id": "c-rbad",
            "designator": "R5",
            "layer": 1,
            "x_mil": 500.0,
            "y_mil": -14.0,
            "footprint_name": "R0402",
            "pad_count": 2,
            "pads": [_make_smd_pad("rp1", "1", "SIG1", 500.0, -14.0, 20.0, 20.0)],  # edge at y=-4 mil = 0.10mm!
        }
    )
    res = run_pcb_enhanced_drc(pcb, {"effective_tier": "precision", "profile": {"target_process": "jlc_free", "board_edge_cut": "cnc"}})
    assert any(f["rule_id"] == "PCB-04.1" and f["status"] == "FAIL" for f in res["findings"])
    assert any(f["rule_id"] == "PCB-04.5" and f["status"] == "DOUBT" and "J1" in f["designators"] for f in res["findings"])
    assert any(f["rule_id"] == "PCB-04.2" and f["status"] == "FAIL" and "R5" in f["designators"] for f in res["findings"])

    # Whitelisting J1 turns PCB-04.5 into exempted PASS
    res_wl = run_pcb_enhanced_drc(
        pcb,
        {
            "effective_tier": "precision",
            "profile": {"target_process": "jlc_standard", "board_edge_cut": "cnc"},
            "exemptions": {"edge_connector_whitelist": [{"designator": "J1", "reason": "板边Type-C"}]},
        },
    )
    j1_fs = [f for f in res_wl["findings"] if "J1" in f["designators"] and f["rule_id"] == "PCB-04.5"]
    assert len(j1_fs) == 1 and j1_fs[0]["exempted"] is True and j1_fs[0]["status"] == "PASS"


def test_pcb_05_06_07_08_and_native_dedup() -> None:
    assert math.isclose(parse_cap_nf("100nF") or 0.0, 100.0)
    assert math.isclose(parse_cap_nf("0.1uF") or 0.0, 100.0)
    assert math.isclose(parse_cap_nf("104") or 0.0, 100.0)
    assert math.isclose(parse_cap_nf("22uF") or 0.0, 22000.0)
    assert math.isclose(parse_cap_nf("20pF") or 0.0, 0.02)

    pcb = _base_pcb_snapshot(n_layers=4, w_mm=80.0, h_mm=60.0)
    # PCB-05: U1 (6 pins) with 3V3 pad far from C1 (6mm > 3mm L2)
    pcb["components"].append(
        {
            "primitive_id": "c-u1",
            "designator": "U1",
            "layer": 1,
            "x_mil": 500.0,
            "y_mil": -500.0,
            "footprint_name": "SOIC-8",
            "add_into_bom": True,
            "pad_count": 6,
            "pads": [
                _make_smd_pad("u1-1", "1", "3V3", 500.0, -500.0, 20.0, 30.0),
                _make_smd_pad("u1-2", "2", "GND", 550.0, -500.0, 20.0, 30.0),
                _make_smd_pad("u1-3", "3", "SIG1", 600.0, -500.0, 20.0, 30.0),
                _make_smd_pad("u1-4", "4", "SIG2", 650.0, -500.0, 20.0, 30.0),
                _make_smd_pad("u1-5", "5", "SIG3", 700.0, -500.0, 20.0, 30.0),
                _make_smd_pad("u1-6", "6", "SIG4", 750.0, -500.0, 20.0, 30.0),
            ],
        }
    )
    pcb["components"].append(
        {
            "primitive_id": "c-c1",
            "designator": "C1",
            "layer": 1,
            "x_mil": 500.0 + mm_to_mil(6.0),
            "y_mil": -500.0,
            "footprint_name": "C0402",
            "other_property": {"Value": "100nF"},
            "add_into_bom": True,
            "pad_count": 2,
            "pads": [
                _make_smd_pad("c1-1", "1", "3V3", 500.0 + mm_to_mil(6.0), -500.0, 20.0, 20.0),
                _make_smd_pad("c1-2", "2", "GND", 533.0 + mm_to_mil(6.0), -500.0, 20.0, 20.0),
            ],
        }
    )
    # PCB-06: Y1 on Top, non-GND intruder trace on adjacent layer Inner1(15)
    pcb["components"].append(
        {
            "primitive_id": "c-y1",
            "designator": "Y1",
            "layer": 1,
            "x_mil": 1500.0,
            "y_mil": -1000.0,
            "footprint_name": "SMD-3225",
            "bbox_mil": {"min_x_mil": 1440.0, "min_y_mil": -1050.0, "max_x_mil": 1560.0, "max_y_mil": -950.0},
            "add_into_bom": True,
            "pad_count": 4,
            "pads": [
                _make_smd_pad("y1-1", "1", "OSC_IN", 1450.0, -960.0),
                _make_smd_pad("y1-2", "2", "GND", 1550.0, -960.0),
                _make_smd_pad("y1-3", "3", "OSC_OUT", 1550.0, -1040.0),
                _make_smd_pad("y1-4", "4", "GND", 1450.0, -1040.0),
            ],
        }
    )
    pcb["copper_lines"].append(
        {"primitive_id": "l-int", "net": "SPI_CLK", "layer": 15, "start_x_mil": 1350.0, "start_y_mil": -1000.0, "end_x_mil": 1650.0, "end_y_mil": -1000.0, "line_width_mil": 6.0}
    )

    # PCB-07: deep silk overlap on C1.1 (6 mil) + grazing silk overlap on U1.1 (1.2 mil) + thin 4 mil silk
    pcb["silkscreen"]["attributes_visible"] = [
        {
            "primitive_id": "silk-deep",
            "layer": 3,
            "text": "C1",
            "font_size_mil": 40.0,
            "line_width_mil": 6.0,
            "bbox_mil": {"min_x_mil": 500.0 + mm_to_mil(6.0) - 4.0, "min_y_mil": -510.0, "max_x_mil": 500.0 + mm_to_mil(6.0) + 40.0, "max_y_mil": -470.0},
        },
        {
            "primitive_id": "silk-graze",
            "layer": 3,
            "text": "U1",
            "font_size_mil": 40.0,
            "line_width_mil": 4.0,
            "bbox_mil": {"min_x_mil": 509.0, "min_y_mil": -510.0, "max_x_mil": 540.0, "max_y_mil": -490.0},
        },
    ]

    # PCB-08: Protel2 anonymous net isomorphism + U6 0-pad extra + 1 ratline deduplicating 2 native No Connection!
    sch_nl_txt = """PROTEL NETLIST 2.0
[
DESIGNATOR
U1
FOOTPRINT
SOIC-8
]
[
DESIGNATOR
C1
FOOTPRINT
C0402
]
(
3V3
U1-1
C1-1
)
(
NET$12
U1-3
U1-4
)
"""
    pcb_nl_txt = """PROTEL NETLIST 2.0
[
DESIGNATOR
U1
FOOTPRINT
SOIC-8
]
[
DESIGNATOR
C1
FOOTPRINT
C0402
]
[
DESIGNATOR
U6
FOOTPRINT
JLC-QRCODE-5x5
]
(
3V3
U1-1
C1-1
)
(
NET$99
U1-3
U1-4
)
"""
    pcb["components"].append(
        {"primitive_id": "c-u6", "designator": "U6", "layer": 2, "x_mil": 1000.0, "y_mil": -800.0, "footprint_name": "JLC-QRCODE-5x5", "add_into_bom": True, "pad_count": 0, "pads": []}
    )
    pcb["netlist"] = parse_protel2_netlist(pcb_nl_txt)
    sch_snap = {"components": [], "netlist": parse_protel2_netlist(sch_nl_txt)}
    pcb["ratlines"] = {
        "total": 1,
        "truncated": False,
        "items": [
            {
                "primitive_id": "rat-1",
                "net": "3V3",
                "start_id": "c1-1",
                "end_id": "u1-1",
                "start_x_mil": 500.0 + mm_to_mil(6.0),
                "start_y_mil": -500.0,
                "end_x_mil": 500.0,
                "end_y_mil": -500.0,
                "length_mil": mm_to_mil(6.0),
            }
        ],
    }
    pcb["native_drc"] = {
        "source_api": "pcb_Drc.checkDetailed",
        "state": "failed",
        "total_count": 3,
        "failed_items": 0,
        "incomplete_result": False,
        "violations": [
            {"global_index": "err4", "rule_name": "Common", "error_type": "No Connection", "layer_ids": [1], "x_mil": 500.0, "y_mil": -500.0, "obj1": "u1-1", "obj1_type": "SMD Pad"},
            {"global_index": "err5", "rule_name": "Common", "error_type": "No Connection", "layer_ids": [1], "x_mil": 500.0 + mm_to_mil(6.0), "y_mil": -500.0, "obj1": "c1-1", "obj1_type": "SMD Pad"},
            {"global_index": "err3", "rule_name": "Import Changes", "error_type": "Netlist Error", "layer_ids": [], "x_mil": 0.0, "y_mil": 0.0, "obj1": "", "obj1_type": "Schematic Netlist"},
        ],
    }

    res = run_pcb_enhanced_drc(pcb, {"effective_tier": "precision"}, sch_snapshot=sch_snap)
    findings = res["findings"]
    assert all(f["autofix_eligible"] is False for f in findings)

    # Check each targeted finding
    assert any(f["rule_id"] == "PCB-05.1" and f["status"] == "FAIL" for f in findings)
    assert any(f["rule_id"] == "PCB-06.1" and f["status"] == "FAIL" and "SPI_CLK" in f["nets"] for f in findings)
    assert any(f["rule_id"] == "PCB-07.1" and f["status"] == "FAIL" for f in findings)
    assert any(f["rule_id"] == "PCB-07.2" and f["status"] == "DOUBT" for f in findings)
    assert any(f["rule_id"] == "PCB-07.3" and f["status"] == "FAIL" for f in findings)
    # Anonymous net NET$12 <-> NET$99 MUST NOT emit PCB-08.3 FAIL!
    assert not any(f["rule_id"] == "PCB-08.3" and f["status"] == "FAIL" for f in findings)
    # U6 0-pad emits PCB-08.4 DOUBT and absorbs Import Changes native err3
    u6_doubt = [f for f in findings if f["rule_id"] == "PCB-08.4" and f["status"] == "DOUBT"]
    assert len(u6_doubt) == 1 and "err3" in u6_doubt[0]["measured"].get("linked_native_drc_indices", [])
    # Ratline deduplicates both native No Connection err4 & err5
    rat_f = [f for f in findings if f["rule_id"] == "PCB-08.5" and f["status"] == "FAIL"]
    assert len(rat_f) == 1
    assert set(rat_f[0]["measured"].get("linked_native_drc_indices", [])) == {"err4", "err5"}
    assert not any(f["rule_id"].startswith("NATIVE-PCB-") for f in findings)


def test_pcb_06_crystal_silk_inflated_bbox_immune_and_closest_pt() -> None:
    """V4.1.126 getPrimitivesBBox([compId]) includes silkscreen text; PCB-06 MUST use physical pad envelope."""
    pcb = _base_pcb_snapshot(n_layers=4, w_mm=96.52, h_mm=49.53)
    # Physical pads span x=[1440, 1560], y=[-1055, -945] (center=(1500, -1000)).
    # Silkscreen "Y1" text sits 2.9mm (114.2 mil) to the left, inflating bbox_mil.min_x_mil to 1325.8!
    pcb["components"] = [
        {
            "primitive_id": "c-y1",
            "designator": "Y1",
            "layer": 1,
            "x_mil": 1500.0,
            "y_mil": -1000.0,
            "footprint_name": "SMD-3225",
            "bbox_mil": {"min_x_mil": 1440.0 - mm_to_mil(2.9), "min_y_mil": -1055.0, "max_x_mil": 1560.0, "max_y_mil": -945.0},
            "pad_count": 4,
            "pads": [
                _make_smd_pad("y1-1", "1", "OSC_IN", 1450.0, -960.0, 20.0, 30.0),
                _make_smd_pad("y1-2", "2", "GND", 1550.0, -960.0, 20.0, 30.0),
                _make_smd_pad("y1-3", "3", "OSC_OUT", 1550.0, -1040.0, 20.0, 30.0),
                _make_smd_pad("y1-4", "4", "GND", 1450.0, -1040.0, 20.0, 30.0),
            ],
        }
    ]
    # COL14 at 2.35mm and KEY at 2.08mm left of Y1 physical pad edge (1440 mil):
    # both fall INSIDE silk-inflated bbox + 1.5mm, but cleanly OUTSIDE true pad envelope + 1.5mm!
    x_col14 = 1440.0 - mm_to_mil(2.35)
    x_key = 1440.0 - mm_to_mil(2.08)
    pcb["copper_lines"] = [
        {"primitive_id": "l-col14", "net": "COL14", "layer": 1, "start_x_mil": x_col14, "start_y_mil": -1150.0, "end_x_mil": x_col14, "end_y_mil": -850.0, "line_width_mil": 6.0},
        {"primitive_id": "l-key", "net": "KEY", "layer": 1, "start_x_mil": x_key, "start_y_mil": -1150.0, "end_x_mil": x_key, "end_y_mil": -850.0, "line_width_mil": 6.0},
        # Genuine long intruder starting at x=1490 running all the way to x=2600 (midpoint x=2045 far away!)
        # Closest point to Y1 center (1500, -1000) is (1500, -1000), NOT midpoint (2045, -1000).
        {"primitive_id": "l-bad-long", "net": "FAST_CLK", "layer": 1, "start_x_mil": 1490.0, "start_y_mil": -1000.0, "end_x_mil": 2600.0, "end_y_mil": -1000.0, "line_width_mil": 6.0},
    ]

    res = run_pcb_enhanced_drc(pcb, {"effective_tier": "precision"})
    p61 = [f for f in res["findings"] if f["rule_id"] == "PCB-06.1"]
    assert len(p61) == 1, f"Expected only FAST_CLK, got {[(f['nets'], f['location']) for f in p61]}"
    assert p61[0]["nets"] == ["FAST_CLK"]
    assert p61[0]["status"] == "FAIL"
    # Verify reported location is closest point (1500, -1000), not long segment midpoint (2045, -1000)
    assert math.isclose(p61[0]["location"]["x_mil"], 1500.0, abs_tol=1.0)
    assert math.isclose(p61[0]["location"]["y_mil"], -1000.0, abs_tol=1.0)


def test_native_drc_failed_items_incomplete_breaker_and_boundaries() -> None:
    pcb = _base_pcb_snapshot(n_layers=4)
    pcb["eda_rule_config"] = {"config_name": "JLCPCB Capability(Two Layers Board)", "layer_count_mismatch_warning": True}
    pcb["nets"] = [{"net": "USB_DP", "length_mil": 500.0}, {"net": "USB_DM", "length_mil": 500.0}]
    pcb["components"] = [
        {
            "primitive_id": "c-ldo",
            "designator": "U4",
            "name": "AMS1117-3.3",
            "footprint_name": "SOT-223",
            "layer": 1,
            "x_mil": 800.0,
            "y_mil": -500.0,
            "bbox_mil": {"min_x_mil": 700.0, "min_y_mil": -600.0, "max_x_mil": 900.0, "max_y_mil": -400.0},
            "pad_count": 3,
            "pads": [
                _make_smd_pad("u4-1", "1", "GND", 750.0, -550.0),
                _make_smd_pad("u4-2", "2", "3V3", 800.0, -550.0),
                _make_smd_pad("u4-3", "3", "5V", 850.0, -550.0),
            ],
        },
        {
            "primitive_id": "c-ov",
            "designator": "C99",
            "name": "CAP-TH",
            "footprint_name": "ECAP-8mm",
            "layer": 1,
            "x_mil": 820.0,
            "y_mil": -500.0,
            "bbox_mil": {"min_x_mil": 750.0, "min_y_mil": -580.0, "max_x_mil": 920.0, "max_y_mil": -420.0},
            "pad_count": 2,
            "pads": [_make_smd_pad("c99-1", "1", "3V3", 780.0, -500.0), _make_smd_pad("c99-2", "2", "GND", 860.0, -500.0)],
        },
    ]
    pcb["native_drc"] = {
        "source_api": "pcb_Drc.checkDetailed",
        "state": "incomplete",
        "total_count": 0,
        "failed_items": 2,
        "incomplete_result": True,
        "violations": [],
    }
    rules = {
        "effective_tier": "precision",
        "power_nets": {"5V": {"voltage_v": 5.0, "max_current_a": 1.0}, "3V3": {"voltage_v": 3.3, "max_current_a": 0.5}},
    }
    res = run_pcb_enhanced_drc(pcb, rules)
    assert res["incomplete_result"] is True
    assert res["native_pcb_drc_counts"]["failed_items"] == 2
    rids = {f["rule_id"]: f["status"] for f in res["findings"]}
    assert rids["NATIVE-PCB-INCOMPLETE"] == "DOUBT"
    assert rids["PCB-BOUNDARY-RULE-TEMPLATE"] == "DOUBT"
    assert rids["PCB-BOUNDARY-IMPEDANCE"] == "DOUBT"
    assert rids["PCB-BOUNDARY-3D"] == "DOUBT"
    assert rids["PCB-BOUNDARY-THERMAL"] == "DOUBT"


# ==============================================================================
# 3. End-to-End TC-03 Faulty Board & Day 0 4-Layer Scale Replay Benchmark
# ==============================================================================


def test_tc03_faulty_board_4_hard_fails_and_vdd_aux_doubt() -> None:
    """TC-03 acceptance simulation: 4 hard PCB FAILs + 1 undeclared power net DOUBT."""
    pcb = _base_pcb_snapshot(n_layers=2, w_mm=60.0, h_mm=40.0)
    # 1) Top SMD + 1 bottom SMD resistor R_BOT1 -> PCB-01.1 FAIL
    pcb["components"] = [
        {
            "primitive_id": "c-r1",
            "designator": "R1",
            "layer": 1,
            "x_mil": 400.0,
            "y_mil": -400.0,
            "footprint_name": "R0603",
            "pad_count": 2,
            "pads": [_make_smd_pad("r1-1", "1", "PWR_2A", 370.0, -400.0), _make_smd_pad("r1-2", "2", "GND", 430.0, -400.0)],
        },
        {
            "primitive_id": "c-rbot1",
            "designator": "R_BOT1",
            "layer": 2,
            "x_mil": 600.0,
            "y_mil": -600.0,
            "footprint_name": "R0603",
            "pad_count": 2,
            "pads": [_make_smd_pad("rb1-1", "1", "SIG1", 570.0, -600.0, layer=2), _make_smd_pad("rb1-2", "2", "GND", 630.0, -600.0, layer=2)],
        },
        # 4) Crystal Y1 with interfering trace SIG_NOISE inside 1.5mm zone -> PCB-06.1 FAIL
        {
            "primitive_id": "c-y1",
            "designator": "Y1",
            "layer": 1,
            "x_mil": 1500.0,
            "y_mil": -800.0,
            "footprint_name": "SMD-3225",
            "bbox_mil": {"min_x_mil": 1440.0, "min_y_mil": -850.0, "max_x_mil": 1560.0, "max_y_mil": -750.0},
            "pad_count": 4,
            "pads": [
                _make_smd_pad("y-1", "1", "OSC_IN", 1450.0, -760.0),
                _make_smd_pad("y-2", "2", "GND", 1550.0, -760.0),
                _make_smd_pad("y-3", "3", "OSC_OUT", 1550.0, -840.0),
                _make_smd_pad("y-4", "4", "GND", 1450.0, -840.0),
            ],
        },
        # Load caps for Y1 so PCB-06.2 passes cleanly
        {
            "primitive_id": "c-c7",
            "designator": "C7",
            "layer": 1,
            "x_mil": 1400.0,
            "y_mil": -760.0,
            "footprint_name": "C0402",
            "other_property": {"Value": "20pF"},
            "pad_count": 2,
            "pads": [_make_smd_pad("c7-1", "1", "OSC_IN", 1410.0, -760.0), _make_smd_pad("c7-2", "2", "GND", 1377.0, -760.0)],
        },
        {
            "primitive_id": "c-c8",
            "designator": "C8",
            "layer": 1,
            "x_mil": 1600.0,
            "y_mil": -840.0,
            "footprint_name": "C0402",
            "other_property": {"Value": "20pF"},
            "pad_count": 2,
            "pads": [_make_smd_pad("c8-1", "1", "OSC_OUT", 1590.0, -840.0), _make_smd_pad("c8-2", "2", "GND", 1623.0, -840.0)],
        },
    ]
    # 2) PWR_2A bottleneck 8 mil (< 30.76 mil) -> PCB-02.1 FAIL; 5) undeclared VDD_AUX -> PCB-02.2 DOUBT
    pcb["copper_lines"] = [
        {"primitive_id": "l-pwr2a", "net": "PWR_2A", "layer": 1, "start_x_mil": 370.0, "start_y_mil": -400.0, "end_x_mil": 900.0, "end_y_mil": -400.0, "line_width_mil": 8.0},
        {"primitive_id": "l-vddaux", "net": "VDD_AUX", "layer": 1, "start_x_mil": 400.0, "start_y_mil": -1000.0, "end_x_mil": 1000.0, "end_y_mil": -1000.0, "line_width_mil": 10.0},
        {"primitive_id": "l-xtal-bad", "net": "SIG_NOISE", "layer": 1, "start_x_mil": 1400.0, "start_y_mil": -800.0, "end_x_mil": 1600.0, "end_y_mil": -800.0, "line_width_mil": 6.0},
    ]
    # 3) 2L via drill 0.22mm (< 0.30mm floor) -> PCB-03.1 FAIL
    pcb["vias"] = [
        {"primitive_id": "v-bad", "net": "GND", "x_mil": 800.0, "y_mil": -600.0, "hole_diameter_mm": 0.22, "diameter_mm": 0.55, "annular_ring_mm": 0.165, "via_type": "THROUGH"}
    ]

    # Clamped effective_rules (after drc_rules_engine clamps 0.15->0.30 & 45C->30C -> tier L2 precision)
    effective_rules = {
        "effective_tier": "precision",
        "profile": {"smt_line": "economy", "target_process": "jlc_free", "board_edge_cut": "cnc"},
        "overrides": {"min_via_hole_mm": 0.30, "ipc_max_temp_rise_c": 10.0},
        "power_nets": {"PWR_2A": {"voltage_v": 5.0, "max_current_a": 2.0}},
    }
    res = run_pcb_enhanced_drc(pcb, effective_rules)
    fails = [f for f in res["findings"] if f["status"] == "FAIL"]
    doubts = [f for f in res["findings"] if f["status"] == "DOUBT"]

    fail_ids = {f["rule_id"] for f in fails}
    assert {"PCB-01.1", "PCB-02.1", "PCB-03.1", "PCB-06.1"} <= fail_ids
    for f in fails:
        assert f["location"] is not None
        assert "x_mm" in f["location"] and "x_mil" in f["location"]
        assert f["autofix_eligible"] is False

    assert any(f["rule_id"] == "PCB-02.2" and "VDD_AUX" in f["nets"] and f["doubt_reason"] for f in doubts)


def test_day0_4layer_replay_and_performance_under_1s() -> None:
    """Replay Day 0 official 4-layer board scale (295 comps / 719 pads / 380 vias / 2475 lines).

    Verifies TC-01a zero false FAILs + honest DOUBTs + pure-Python runtime << 1.0s.
    """
    pcb = _base_pcb_snapshot(n_layers=4, w_mm=96.52, h_mm=49.53)
    pcb["eda_rule_config"] = {"config_name": "JLCPCB Capability(Two Layers Board)", "layer_count_mismatch_warning": True}
    pcb["nets"] = [{"net": "GND"}, {"net": "5V"}, {"net": "3V3"}, {"net": "VBUS"}, {"net": "USB_DP"}, {"net": "USB_DM"}]

    # Inject exact real Day 0 C1 outline & picked samples if probe JSON exists on machine
    if DAY0_B1_B6_JSON.is_file():
        probe = json.loads(DAY0_B1_B6_JSON.read_text(encoding="utf-8"))["value"]
        out_s = probe["primsProbe"]["value"]["outlineSample"]
        pcb["board_outline"]["polylines"] = [
            {
                "primitive_id": out_s["id"],
                "layer": 11,
                "line_width_mil": out_s["lineWidth"],
                "raw_source": out_s["srcPreview"],
                "bbox_raw_mil": out_s["bbox"],
            }
        ]

    # 256 LEDs (hidden designators) + 38 regular top components + 1 bottom 0-pad U6 = 295 components
    vis_map: dict[str, bool] = {}
    for i in range(256):
        row, col = divmod(i, 32)
        cx, cy = 250.0 + col * 100.0, -250.0 - row * 120.0
        cid = f"led-{i + 1}"
        vis_map[cid] = False
        pcb["components"].append(
            {
                "primitive_id": cid,
                "designator": f"LED{i + 1}",
                "layer": 1,
                "x_mil": cx,
                "y_mil": cy,
                "footprint_name": "LED0402",
                "add_into_bom": True,
                "pad_count": 2,
                "pads": [
                    _make_smd_pad(f"{cid}-1", "1", f"COL{col}", cx - 16.5, cy, 19.7, 21.3),
                    _make_smd_pad(f"{cid}-2", "2", f"ROW{row}", cx + 16.5, cy, 19.7, 21.3),
                ],
            }
        )
    # J1 Type-C overhanging bottom edge by 0.96mm
    vis_map["c-j1"] = True
    pcb["components"].append(
        {
            "primitive_id": "c-j1",
            "designator": "J1",
            "layer": 1,
            "x_mil": 1900.0,
            "y_mil": -1787.0,
            "footprint_name": "USB-C-SMD_TYPE-C-16PIN-2MD-073",
            "bbox_mil": {"min_x_mil": 1706.1, "min_y_mil": -1987.86, "max_x_mil": 2093.9, "max_y_mil": -1671.84},
            "add_into_bom": True,
            "pad_count": 16,
            "pads": [
                _make_smd_pad(f"j1-p{k}", str(k + 1), "VBUS" if k == 1 else "GND", 1774.0 + k * 19.7, -1693.5, 11.8, 43.3)
                for k in range(16)
            ],
        }
    )
    # Bottom 0-pad U6 QR code
    vis_map["c-u6"] = False
    pcb["components"].append(
        {
            "primitive_id": "c-u6",
            "designator": "U6",
            "layer": 2,
            "x_mil": 1905.0,
            "y_mil": -1805.0,
            "footprint_name": "JLC-QRCODE-5x5",
            "add_into_bom": True,
            "pad_count": 0,
            "pads": [],
        }
    )
    # 37 additional top passives (total 295 comps)
    for k in range(37):
        cid = f"c-p{k}"
        vis_map[cid] = True
        cx, cy = 200.0 + (k % 10) * 320.0, -1350.0 - (k // 10) * 100.0
        pcb["components"].append(
            {
                "primitive_id": cid,
                "designator": f"R{k + 1}",
                "layer": 1,
                "x_mil": cx,
                "y_mil": cy,
                "footprint_name": "R0402",
                "add_into_bom": True,
                "pad_count": 2,
                "pads": [
                    _make_smd_pad(f"{cid}-1", "1", "3V3", cx - 16.5, cy, 19.7, 21.3),
                    _make_smd_pad(f"{cid}-2", "2", "GND", cx + 16.5, cy, 19.7, 21.3),
                ],
            }
        )
    pcb["silkscreen"]["designator_visibility_map"] = vis_map
    pcb["silkscreen"]["attributes_visible"] = [
        {"primitive_id": "attr-j1", "layer": 3, "text": "J1", "font_size_mil": 45.0, "line_width_mil": 6.0, "bbox_mil": {"min_x_mil": 1718.95, "min_y_mil": -1662.8, "max_x_mil": 1755.05, "max_y_mil": -1617.8}}
    ]
    pcb["silkscreen"]["strings"] = [
        {"primitive_id": f"str-{i}", "layer": 3, "text": str(i), "font_size_mil": 34.0, "line_width_mil": 6.0, "bbox_mil": {"min_x_mil": 100.0 + i * 50.0, "min_y_mil": -120.0, "max_x_mil": 130.0 + i * 50.0, "max_y_mil": -86.0}}
        for i in range(60)
    ]

    # 380 vias (0.3048 / 0.5232 mm, ring 0.1092 mm)
    for idx in range(380):
        row, col = divmod(idx, 38)
        pcb["vias"].append(
            {
                "primitive_id": f"v-{idx}",
                "net": "GND",
                "x_mil": 120.0 + col * 92.0,
                "y_mil": -120.0 - row * 170.0,
                "hole_diameter_mm": 0.3048,
                "diameter_mm": 0.5232,
                "annular_ring_mm": 0.1092,
                "via_type": "THROUGH",
            }
        )
    # 2475 copper lines (width 5..15 mil) safely inside board
    pcb["poured_regions"] = [
        {"primitive_id": "p-5v", "net": "5V", "layer": 16, "bbox_mil": {"min_x_mil": 0.0, "min_y_mil": -1950.0, "max_x_mil": 3800.0, "max_y_mil": 0.0}}
    ]
    for i in range(2475):
        row, col = divmod(i, 50)
        sx = 100.0 + col * 70.0
        sy = -100.0 - row * 35.0
        net = "5V" if i < 200 else ("3V3" if i < 400 else f"COL{i % 32}")
        pcb["copper_lines"].append(
            {
                "primitive_id": f"ln-{i}",
                "net": net,
                "layer": 1 if i < 1965 else 2,
                "start_x_mil": sx,
                "start_y_mil": sy,
                "end_x_mil": sx + 40.0,
                "end_y_mil": sy,
                "line_width_mil": 8.0 if net in ("5V", "3V3") else 5.0,
            }
        )

    t0 = time.perf_counter()
    res = run_pcb_enhanced_drc(pcb, {"effective_tier": "precision", "profile": {"smt_line": "economy", "target_process": "jlc_free"}})
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    fails = [f for f in res["findings"] if f["status"] == "FAIL"]
    doubts = [f for f in res["findings"] if f["status"] == "DOUBT"]
    doubt_ids = {f["rule_id"] for f in doubts}

    assert fails == [], f"TC-01a 4-layer baseline had unexpected FAILs: {fails}"
    assert elapsed_ms < 1000.0, f"Performance budget exceeded: {elapsed_ms:.1f}ms >= 1000ms"
    assert {"PCB-02.2", "PCB-02.3", "PCB-04.5", "PCB-07.4", "PCB-BOUNDARY-IMPEDANCE", "PCB-BOUNDARY-RULE-TEMPLATE"} <= doubt_ids
    if DAY0_B1_B6_JSON.is_file():
        assert "PCB-04.4" in doubt_ids
    # 256 hidden LEDs must be folded into exactly 1 DOUBT!
    led_hidden = [f for f in doubts if f["rule_id"] == "PCB-07.4"]
    assert len(led_hidden) == 1 and led_hidden[0]["measured"]["hidden_designator_count"] == 256


def test_no_pcb_and_empty_native_drc_graceful() -> None:
    # 1) lceda_cli.py returns metadata.has_pcb=False for schematic-only projects
    res_no_pcb = run_pcb_enhanced_drc({"metadata": {"has_pcb": False}}, {})
    assert res_no_pcb["findings"] == []
    assert res_no_pcb["incomplete_result"] is False
    assert res_no_pcb["native_pcb_drc_counts"]["state"] == "no_pcb"

    # 2) Missing/empty native_drc dict must not spuriously trip incomplete_result
    pcb = _base_pcb_snapshot(n_layers=2)
    pcb["native_drc"] = {}
    res_empty_nd = run_pcb_enhanced_drc(pcb, {"effective_tier": "standard"})
    assert res_empty_nd["incomplete_result"] is False


def test_cross_module_drc_rules_engine_handoff(tmp_path: Path) -> None:
    """Verify package-style import & live handoff with drc_rules_engine.resolve_effective_rules()."""
    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))
    from scripts import drc_rules_engine, pcb_enhanced_drc

    user_yaml = tmp_path / "drc_rules.yaml"
    user_yaml.write_text(
        "\n".join(
            [
                "schema_version: '1.0'",
                "profile:",
                "  tier: auto",
                "  target_process: jlc_free",
                "  smt_line: economy",
                "  board_edge_cut: cnc",
                "overrides:",
                "  min_via_hole_mm: 0.15",
                "  ipc_max_temp_rise_c: 45",
                "power_nets:",
                "  PWR_2A:",
                "    voltage_v: 5.0",
                "    max_current_a: 2.0",
            ]
        ),
        encoding="utf-8",
    )

    pcb = _base_pcb_snapshot(n_layers=2, w_mm=60.0, h_mm=40.0)
    pcb["components"] = [
        {
            "primitive_id": "c-r1",
            "designator": "R1",
            "layer": 1,
            "x_mil": 400.0,
            "y_mil": -400.0,
            "footprint_name": "R0603",
            "pad_count": 2,
            "pads": [_make_smd_pad("r1-1", "1", "PWR_2A", 370.0, -400.0), _make_smd_pad("r1-2", "2", "GND", 430.0, -400.0)],
        },
        {
            "primitive_id": "c-rbot",
            "designator": "R_BOT1",
            "layer": 2,
            "x_mil": 600.0,
            "y_mil": -600.0,
            "footprint_name": "R0603",
            "pad_count": 2,
            "pads": [_make_smd_pad("rb-1", "1", "SIG1", 570.0, -600.0, layer=2), _make_smd_pad("rb-2", "2", "GND", 630.0, -600.0, layer=2)],
        },
        {
            "primitive_id": "c-y1",
            "designator": "Y1",
            "layer": 1,
            "x_mil": 1500.0,
            "y_mil": -800.0,
            "footprint_name": "SMD-3225",
            "bbox_mil": {"min_x_mil": 1440.0, "min_y_mil": -850.0, "max_x_mil": 1560.0, "max_y_mil": -750.0},
            "pad_count": 4,
            "pads": [
                _make_smd_pad("y-1", "1", "OSC_IN", 1450.0, -760.0),
                _make_smd_pad("y-2", "2", "GND", 1550.0, -760.0),
                _make_smd_pad("y-3", "3", "OSC_OUT", 1550.0, -840.0),
                _make_smd_pad("y-4", "4", "GND", 1450.0, -840.0),
            ],
        },
    ]
    pcb["copper_lines"] = [
        {"primitive_id": "l-pwr", "net": "PWR_2A", "layer": 1, "start_x_mil": 370.0, "start_y_mil": -400.0, "end_x_mil": 900.0, "end_y_mil": -400.0, "line_width_mil": 8.0},
        {"primitive_id": "l-aux", "net": "VDD_AUX", "layer": 1, "start_x_mil": 400.0, "start_y_mil": -1000.0, "end_x_mil": 1000.0, "end_y_mil": -1000.0, "line_width_mil": 10.0},
        {"primitive_id": "l-xtal", "net": "SIG_NOISE", "layer": 1, "start_x_mil": 1400.0, "start_y_mil": -800.0, "end_x_mil": 1600.0, "end_y_mil": -800.0, "line_width_mil": 6.0},
    ]
    pcb["vias"] = [
        {"primitive_id": "v-bad", "net": "GND", "x_mil": 800.0, "y_mil": -600.0, "hole_diameter_mm": 0.22, "diameter_mm": 0.55, "annular_ring_mm": 0.165, "via_type": "through"}
    ]

    rules_res = drc_rules_engine.resolve_effective_rules(user_yaml, pcb_snapshot=pcb)
    eff = rules_res["effective_rules"]
    assert rules_res["config_audit"]["clamped_count"] >= 2
    assert eff["overrides"]["min_via_hole_mm"] == pytest.approx(0.30, abs=1e-6)
    assert eff["overrides"]["ipc_max_temp_rise_c"] <= 30.0

    res = pcb_enhanced_drc.run_pcb_enhanced_drc(pcb, eff)
    assert res["incomplete_result"] is False
    fails = {f["rule_id"] for f in res["findings"] if f["status"] == "FAIL"}
    doubts = [f for f in res["findings"] if f["status"] == "DOUBT"]
    assert {"PCB-01.1", "PCB-02.1", "PCB-03.1", "PCB-06.1"} <= fails
    assert any(f["rule_id"] == "PCB-02.2" and "VDD_AUX" in f["nets"] for f in doubts)
    assert all(f["autofix_eligible"] is False for f in res["findings"])
    assert all(f["doubt_reason"] for f in doubts)


# ==============================================================================
# 4. Upgrade Tests: JLCPCB Controlled-Impedance Estimator & Template Recheck
# ==============================================================================


def test_impedance_formulas_vs_jlc_stackups() -> None:
    """Validate Hammerstad-Jensen / Kirschning-Jansen / Wheeler formulas against JLCPCB official stackups."""
    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))
    from scripts.impedance_calc import (
        MIL_TO_MM,
        MM_TO_MIL,
        calc_microstrip_diff_ohm,
        calc_microstrip_se_ohm,
        calc_stripline_diff_ohm,
        calc_stripline_se_ohm,
        load_jlc_stackups,
        solve_width_for_impedance,
    )

    db = load_jlc_stackups()
    by_id = {s["stackup_id"]: s for s in db["stackups"]}
    assert {"JLC02161H-FR4", "JLC04161H-7628", "JLC04161H-2116", "JLC04161H-3313", "JLC06161H-3313", "JLC06161H-2116"} <= set(by_id.keys())

    # 1) 4-layer 50-ohm SE microstrip benchmarks (JLCPCB published: 7628 ~13.8mil, 2116 ~7.4mil, 3313 ~6.2mil)
    for sid, (lo_mil, hi_mil) in [
        ("JLC04161H-7628", (13.0, 15.0)),
        ("JLC04161H-2116", (7.0, 8.2)),
        ("JLC04161H-3313", (5.8, 6.9)),
    ]:
        s = by_id[sid]
        fn_se = lambda w, _s=s: calc_microstrip_se_ohm(w, _s["dielectric_h_mm"], _s["outer_copper_mm"], _s["er"])
        w50_mm = solve_width_for_impedance(50.0, fn_se)
        w50_mil = w50_mm * MM_TO_MIL
        assert lo_mil <= w50_mil <= hi_mil, f"{sid} 50ohm SE width {w50_mil:.2f}mil outside [{lo_mil}, {hi_mil}]"
        assert abs(fn_se(w50_mm) - 50.0) < 0.01

    # 2) 4-layer 90-ohm & 100-ohm differential benchmarks at S=5mil (and 3313 S=9.5mil / W=6.4mil -> ~90ohm)
    s2116 = by_id["JLC04161H-2116"]
    fn_d2116 = lambda w: calc_microstrip_diff_ohm(w, 5.0 * MIL_TO_MM, s2116["dielectric_h_mm"], s2116["outer_copper_mm"], s2116["er"])
    w90_2116 = solve_width_for_impedance(90.0, fn_d2116) * MM_TO_MIL
    w100_2116 = solve_width_for_impedance(100.0, fn_d2116) * MM_TO_MIL
    assert 5.8 <= w90_2116 <= 7.0, f"JLC04161H-2116 90ohm diff W={w90_2116:.2f}mil"
    assert 4.4 <= w100_2116 <= 5.5, f"JLC04161H-2116 100ohm diff W={w100_2116:.2f}mil"
    assert abs(fn_d2116(w90_2116 * MIL_TO_MM) - 90.0) < 0.05

    s3313 = by_id["JLC04161H-3313"]
    z_3313_ref = calc_microstrip_diff_ohm(6.4 * MIL_TO_MM, 9.5 * MIL_TO_MM, s3313["dielectric_h_mm"], s3313["outer_copper_mm"], s3313["er"])
    assert 85.0 <= z_3313_ref <= 98.0, f"JLC04161H-3313 90ohm ref Z={z_3313_ref:.2f}ohm"

    # 3) Physical monotonicity: wider trace lowers Z; tighter gap lowers Z_diff
    s7628 = by_id["JLC04161H-7628"]
    assert calc_microstrip_se_ohm(0.30, s7628["dielectric_h_mm"], 0.035, 4.4) < calc_microstrip_se_ohm(0.20, s7628["dielectric_h_mm"], 0.035, 4.4)
    assert calc_microstrip_diff_ohm(0.20, 0.12, s7628["dielectric_h_mm"], 0.035, 4.4) < calc_microstrip_diff_ohm(0.20, 0.30, s7628["dielectric_h_mm"], 0.035, 4.4)

    # 4) 6-layer inner stripline 50-ohm SE & 100-ohm diff sanity
    s6 = by_id["JLC06161H-3313"]
    fn_sl = lambda w: calc_stripline_se_ohm(w, s6["inner_h1_mm"], s6["inner_h2_mm"], s6["inner_copper_mm"], s6["inner_er"])
    w50_sl = solve_width_for_impedance(50.0, fn_sl) * MM_TO_MIL
    assert 5.0 <= w50_sl <= 7.0, f"JLC06161H-3313 inner stripline 50ohm W={w50_sl:.2f}mil"
    z_sl_diff = calc_stripline_diff_ohm(0.12, 0.15, s6["inner_h1_mm"], s6["inner_h2_mm"], s6["inner_copper_mm"], s6["inner_er"])
    assert 80.0 <= z_sl_diff <= 125.0


def test_impedance_auto_measurement_usb_and_single_ended() -> None:
    """End-to-end automated W/S/dL/ref-plane measurement & PCB-BOUNDARY-IMPEDANCE enrichment."""
    pcb = _base_pcb_snapshot(n_layers=4, w_mm=96.52, h_mm=49.53)
    pcb["poured_regions"] = [
        {"primitive_id": "pr-gnd", "net": "GND", "layer": 15, "bbox_mil": {"min_x_mil": 0.0, "min_y_mil": -1950.0, "max_x_mil": 3800.0, "max_y_mil": 0.0}},
        {"primitive_id": "pr-5v", "net": "5V", "layer": 16, "bbox_mil": {"min_x_mil": 0.0, "min_y_mil": -1950.0, "max_x_mil": 3800.0, "max_y_mil": 0.0}},
    ]
    pcb["nets"] = [
        {"net": "USB_DP", "length_mil": 1100.0},
        {"net": "USB_DM", "length_mil": 1160.0},
        {"net": "RF_ANT", "length_mil": 400.0},
        {"net": "CAN_H", "length_mil": 300.0},
        {"net": "CAN_L", "length_mil": 300.0},
    ]
    # USB_DP / USB_DM on Top (L1) with W=7.5mil, edge-to-edge gap S=6.2mil -> center-to-center = 13.7mil!
    # Plus short 5.0mil fanout stub (should not override dominant length-weighted width 7.5mil)
    # Length skew: USB_DM is 60 mil (~1.524 mm) longer than USB_DP
    pcb["copper_lines"] = [
        {"primitive_id": "u-p0", "net": "USB_DP", "layer": 1, "start_x_mil": 480.0, "start_y_mil": -500.0, "end_x_mil": 500.0, "end_y_mil": -500.0, "line_width_mil": 5.0},
        {"primitive_id": "u-p1", "net": "USB_DP", "layer": 1, "start_x_mil": 500.0, "start_y_mil": -500.0, "end_x_mil": 1500.0, "end_y_mil": -500.0, "line_width_mil": 7.5},
        {"primitive_id": "u-n1", "net": "USB_DM", "layer": 1, "start_x_mil": 500.0, "start_y_mil": -513.7, "end_x_mil": 1500.0, "end_y_mil": -513.7, "line_width_mil": 7.5},
        {"primitive_id": "u-n2", "net": "USB_DM", "layer": 1, "start_x_mil": 1500.0, "start_y_mil": -513.7, "end_x_mil": 1580.0, "end_y_mil": -513.7, "line_width_mil": 7.5},
        # Single-ended 50-ohm RF_ANT on Top (L1) with W=7.6mil (~50 ohm on JLC04161H-2116)
        {"primitive_id": "rf-1", "net": "RF_ANT", "layer": 1, "start_x_mil": 2000.0, "start_y_mil": -400.0, "end_x_mil": 2400.0, "end_y_mil": -400.0, "line_width_mil": 7.6},
        # Uncoupled orthogonal CAN_H / CAN_L (no parallel segment -> measured_spacing_mil=None, assumed 6.0mil)
        {"primitive_id": "can-h", "net": "CAN_H", "layer": 1, "start_x_mil": 600.0, "start_y_mil": -900.0, "end_x_mil": 900.0, "end_y_mil": -900.0, "line_width_mil": 6.0},
        {"primitive_id": "can-l", "net": "CAN_L", "layer": 1, "start_x_mil": 1200.0, "start_y_mil": -900.0, "end_x_mil": 1200.0, "end_y_mil": -1200.0, "line_width_mil": 6.0},
    ]

    res = run_pcb_enhanced_drc(pcb, {"effective_tier": "precision"})
    imps = res["impedance_estimates"]
    by_name = {x["pair_or_net"]: x for x in imps}
    assert set(by_name.keys()) == {"USB_DP / USB_DM", "CAN_H / CAN_L", "RF_ANT"}

    # Check USB_DP / USB_DM contract fields and measurements
    usb = by_name["USB_DP / USB_DM"]
    assert usb["kind"] == "differential"
    assert usb["target_ohm"] == 90.0
    assert usb["layer_id"] == 1
    assert usb["measured_width_mil"] == pytest.approx(7.5, abs=0.05)
    assert usb["measured_spacing_mil"] == pytest.approx(6.2, abs=0.05)
    assert usb["length_skew_mm"] == pytest.approx(60.0 * 0.0254, abs=0.05)
    assert "GND" in usb["ref_plane_status"]
    assert usb["recommended_stackup"] == "JLC04161H-2116"
    assert len(usb["stackup_results"]) == 3
    sr2116 = next(s for s in usb["stackup_results"] if s["stackup_id"] == "JLC04161H-2116")
    assert sr2116["within_tolerance"] is True
    assert abs(sr2116["estimated_ohm"] - 90.0) <= 6.0

    # Check RF_ANT single-ended
    rf = by_name["RF_ANT"]
    assert rf["kind"] == "single_ended"
    assert rf["target_ohm"] == 50.0
    assert rf["measured_width_mil"] == pytest.approx(7.6, abs=0.05)
    assert rf["measured_spacing_mil"] is None and rf["length_skew_mm"] is None
    assert rf["recommended_stackup"] == "JLC04161H-2116"

    # Check uncoupled CAN_H / CAN_L fallback assumption
    can = by_name["CAN_H / CAN_L"]
    assert can["target_ohm"] == 120.0
    assert can["measured_spacing_mil"] is None
    assert can["assumed_spacing_mil"] == pytest.approx(6.0, abs=0.05)

    # Check PCB-BOUNDARY-IMPEDANCE finding remains honest DOUBT with formula_evidence
    imp_f = [f for f in res["findings"] if f["rule_id"] == "PCB-BOUNDARY-IMPEDANCE"]
    assert len(imp_f) == 1
    assert imp_f[0]["status"] == "DOUBT"
    assert imp_f[0]["autofix_eligible"] is False
    assert "±5%~8%" in (imp_f[0]["doubt_reason"] or "")
    assert imp_f[0]["formula_evidence"] and "JLC04161H-2116" in imp_f[0]["formula_evidence"]


def test_template_recheck_pass_fail_and_fallback_branches() -> None:
    """Verify PCB-BOUNDARY-RULE-TEMPLATE consumption across PASS (0 new), FAIL (>0 new), DOUBT fallback, and incomplete."""
    # Branch 1: Executed in sandbox with 0 new violations -> PASS!
    pcb_ok = _base_pcb_snapshot(n_layers=4)
    pcb_ok["eda_rule_config"] = {"config_name": "JLCPCB Capability(Two Layers Board)", "layer_count_mismatch_warning": True}
    pcb_ok["template_recheck"] = {
        "triggered": True,
        "original_template_name": "JLCPCB Capability(Two Layers Board)",
        "matched_template_name": "JLCPCB Capability(Multi Layers Board)",
        "available_templates": ["JLCPCB Capability(Two Layers Board)", "JLCPCB Capability(Multi Layers Board)"],
        "recheck_executed": True,
        "recheck_error": None,
        "sandbox_epcb2_unchanged": True,
        "original_drc_total": 1,
        "recheck_drc": {"state": "passed", "total_count": 0, "failed_items": 0, "incomplete_result": False, "violations": [], "groups": []},
        "delta_new_count": 0,
        "delta_resolved_count": 1,
        "new_violations": [],
        "resolved_violations": [{"rule_name": "Common", "error_type": "Via Diameter"}],
    }
    res_ok = run_pcb_enhanced_drc(pcb_ok, {"effective_tier": "precision"})
    tpl_ok = [f for f in res_ok["findings"] if f["rule_id"] == "PCB-BOUNDARY-RULE-TEMPLATE"]
    assert len(tpl_ok) == 1 and tpl_ok[0]["status"] == "PASS" and tpl_ok[0]["autofix_eligible"] is False
    assert res_ok["template_recheck_summary"]["recheck_executed"] is True
    assert res_ok["template_recheck_summary"]["sandbox_epcb2_unchanged"] is True
    assert res_ok["incomplete_result"] is False

    # Branch 2: Executed in sandbox with 2 NEW violations -> 2 FAIL findings with exact mm/mil coords!
    pcb_new = _base_pcb_snapshot(n_layers=4)
    pcb_new["eda_rule_config"] = {"config_name": "JLCPCB Capability(Two Layers Board)", "layer_count_mismatch_warning": True}
    pcb_new["template_recheck"] = {
        "triggered": True,
        "original_template_name": "JLCPCB Capability(Two Layers Board)",
        "matched_template_name": "JLCPCB Capability(Multi Layers Board)",
        "available_templates": ["JLCPCB Capability(Two Layers Board)", "JLCPCB Capability(Multi Layers Board)"],
        "recheck_executed": True,
        "recheck_error": None,
        "sandbox_epcb2_unchanged": True,
        "original_drc_total": 0,
        "recheck_drc": {"state": "failed", "total_count": 2, "failed_items": 0, "incomplete_result": False, "violations": [], "groups": []},
        "delta_new_count": 2,
        "delta_resolved_count": 0,
        "new_violations": [
            {"global_index": "err1", "rule_name": "Track-Track", "error_type": "Clearance", "layer_ids": [15], "x_mil": 400.0, "y_mil": -300.0, "obj1": "ln-1", "obj1_type": "Track", "explanation": "Inner track clearance < 3.5mil", "min_distance_mil": 2.8, "clearance_mil": 3.5},
            {"global_index": "err2", "rule_name": "Hole-Track", "error_type": "Clearance", "layer_ids": [16], "x_mil": 800.0, "y_mil": -600.0, "obj1": "v-2", "obj1_type": "Via", "explanation": "Inner hole-to-copper < 8mil"},
        ],
        "resolved_violations": [],
    }
    res_new = run_pcb_enhanced_drc(pcb_new, {"effective_tier": "precision"})
    tpl_fails = [f for f in res_new["findings"] if f["rule_id"] == "PCB-BOUNDARY-RULE-TEMPLATE" and f["status"] == "FAIL"]
    assert len(tpl_fails) == 2
    assert tpl_fails[0]["location"]["x_mil"] == pytest.approx(400.0)
    assert tpl_fails[0]["location"]["x_mm"] == pytest.approx(400.0 * 0.0254, abs=1e-3)
    assert "Track-Track" in tpl_fails[0]["title"]

    # Branch 3: Recheck not executed -> falls back to DOUBT with recheck_error
    pcb_fb = _base_pcb_snapshot(n_layers=4)
    pcb_fb["eda_rule_config"] = {"config_name": "JLCPCB Capability(Two Layers Board)", "layer_count_mismatch_warning": True}
    pcb_fb["template_recheck"] = {
        "triggered": True,
        "original_template_name": "JLCPCB Capability(Two Layers Board)",
        "matched_template_name": None,
        "available_templates": [],
        "recheck_executed": False,
        "recheck_error": "no matching 4L template found",
        "sandbox_epcb2_unchanged": True,
        "original_drc_total": 0,
        "recheck_drc": None,
        "delta_new_count": 0,
        "delta_resolved_count": 0,
        "new_violations": [],
        "resolved_violations": [],
    }
    res_fb = run_pcb_enhanced_drc(pcb_fb, {"effective_tier": "precision"})
    tpl_fb = [f for f in res_fb["findings"] if f["rule_id"] == "PCB-BOUNDARY-RULE-TEMPLATE"]
    assert len(tpl_fb) == 1 and tpl_fb[0]["status"] == "DOUBT"
    assert "no matching 4L template found" in tpl_fb[0]["message"]

    # Branch 4: Recheck executed but failed_items > 0 -> DOUBT + incomplete_result=True!
    pcb_inc = _base_pcb_snapshot(n_layers=4)
    pcb_inc["template_recheck"] = {
        "triggered": True,
        "original_template_name": "Two Layers",
        "matched_template_name": "Four Layers",
        "recheck_executed": True,
        "sandbox_epcb2_unchanged": True,
        "original_drc_total": 0,
        "recheck_drc": {"state": "incomplete", "total_count": 0, "failed_items": 1, "incomplete_result": True, "violations": [], "groups": []},
        "delta_new_count": 0,
        "delta_resolved_count": 0,
        "new_violations": [],
        "resolved_violations": [],
    }
    res_inc = run_pcb_enhanced_drc(pcb_inc, {"effective_tier": "precision"})
    assert res_inc["incomplete_result"] is True
    assert any(f["rule_id"] == "PCB-BOUNDARY-RULE-TEMPLATE" and f["status"] == "DOUBT" for f in res_inc["findings"])
