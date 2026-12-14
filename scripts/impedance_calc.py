"""Pure-Python JLCPCB controlled-impedance measurement & analytical estimator.

Zero external C extensions (100% Python standard library). Combines:
1. Hammerstad-Jensen (1980) microstrip with finite copper thickness & coated
   solder-mask Delta-epsilon_eff adjustment.
2. Kirschning-Jansen (1984) edge-coupled differential microstrip odd-mode
   coupling plus finite-thickness solder-mask-filled sidewall mutual capacitance.
3. Wheeler (1978) symmetric / asymmetric dual-stripline & differential stripline
   formulas for inner-layer high-speed routing.
4. Automated geometric extraction from PCB snapshots (dominant length-weighted
   trace width W, parallel coupled edge-to-edge gap S, total length & skew dL,
   and adjacent reference plane continuity).
"""

from __future__ import annotations

from collections import defaultdict
import json
import math
from pathlib import Path
import re
from typing import Any, Callable

MIL_TO_MM: float = 0.0254
MM_TO_MIL: float = 1.0 / MIL_TO_MM
ETA0: float = 376.730313668
ETA0_OVER_2PI: float = ETA0 / (2.0 * math.pi)
C0_VAC: float = 299792458.0
EPS0: float = 8.8541878128e-12
OZ_TO_MM: float = 0.035

DEFAULT_STACKUPS_PATH: Path = Path(__file__).resolve().parent.parent / "data" / "jlc_stackups.json"

DISCLAIMER_ZH: str = (
    "解析公式估算（Hammerstad-Jensen / Kirschning-Jansen ±5%~8%），未计入局部铜皮共面耦合、"
    "蚀刻梯形因子与压合流胶偏差，最终受控阻抗认证须以嘉立创下单选定叠层及厂内 2D 场解算为准。"
)

GND_NET_RE = re.compile(r"^(?:[ADPF]?GND|VSS[AD]?|COM|PGND|AGND|DGND)(?:_.*)?$", re.IGNORECASE)
POWER_NET_RE = re.compile(
    r"^(?:VBUS|VCC|VDD[A-Z0-9_]*|VBAT|VIN|VOUT|VSYS|VREG|VREF|AVDD|DVDD|PVDD|HV|"
    r"VMOTOR|VMOT|PWR|POWER|\+?\d+(?:V\d*|\.\d+V)|-\d+V\d*)$",
    re.IGNORECASE,
)

# High-speed single-ended net patterns (excluding slow control/crystal/power lines)
SE_HIGHSPEED_RE = re.compile(
    r"(?:^|_)(?:RF|ANT|WIFI|BLE|LORA|GPS_RF|50OHM|SDIO|QSPI|OSPI|DDR|SDRAM|RMII|RGMII|"
    r"CLK|MCLK|BCLK|SCLK|PCIE|HDMI|MIPI|ETH)(?:_|\d|$)",
    re.IGNORECASE,
)
NON_HS_EXCLUDE_RE = re.compile(
    r"(?:OSC_?IN|OSC_?OUT|XTAL|XIN|XOUT|I2C_CLK|SWD_?CLK|JTAG_?CLK|RTC_?CLK|"
    r"LED|KEY|BTN|SW\d|MOTOR|BUZZ|SPK|MIC|BAT|"
    r"_(?:EN|RST|RESET|INT|DET|PG|FAULT|CS|NSS|CTRL|SHDN|PD|PU))$",
    re.IGNORECASE,
)

# Differential pair stem-suffix matching patterns: (pos_regex, neg_suffix_builder, default_ohm_hint)
# Ordered from most specific to general.
_DIFF_SUFFIX_RULES: list[tuple[re.Pattern[str], str, str | None]] = [
    (re.compile(r"^(.+?)(_?D)P$", re.IGNORECASE), r"\1\2M", None),
    (re.compile(r"^(.+?)(_?D)\+$", re.IGNORECASE), r"\1\2-", None),
    (re.compile(r"^(D)P$", re.IGNORECASE), r"\1M", "usb"),
    (re.compile(r"^(D)\+$", re.IGNORECASE), r"\1-", "usb"),
    (re.compile(r"^(.+?)(_?TX|_?RX|_?TD|_?RD|_?CLK|_?DATA|_?D\d?|_?LANE\d?|_?CH\d?)(_?)P$", re.IGNORECASE), r"\1\2\3N", None),
    (re.compile(r"^(.+?)(_?TX|_?RX|_?TD|_?RD|_?CLK|_?DATA|_?D\d?|_?LANE\d?|_?CH\d?)\+$", re.IGNORECASE), r"\1\2-", None),
    (re.compile(r"^(CAN\d*_?)H$", re.IGNORECASE), r"\1L", "can"),
    (re.compile(r"^(RS485\d*_?|UART485_?|MODBUS_?|485_?)A$", re.IGNORECASE), r"\1B", "can"),
    (re.compile(r"^(.+?)_P$", re.IGNORECASE), r"\1_N", None),
    (re.compile(r"^(.+?)\+$", re.IGNORECASE), r"\1-", None),
]

_DIFF_GENERIC_ALLOWED_STEM_RE = re.compile(
    r"(?:USB|OTG|ETH|MDI|HDMI|MIPI|CSI|DSI|LVDS|PCIE|SATA|SERDES|SGMII|RGMII|DIFF|CLK|DDR|CAN|485|DP|DM|TMDS|HS|TX|RX)",
    re.IGNORECASE,
)
_DIFF_USB_RE = re.compile(r"(?:USB|OTG|^D[PM+-]$|_D[PM+-]$|90OHM)", re.IGNORECASE)
_DIFF_120_RE = re.compile(r"(?:CAN|485|MODBUS|120OHM)", re.IGNORECASE)


# ==============================================================================
# Stackup Library Loader
# ==============================================================================


_BUILTIN_FALLBACK_STACKUPS: dict[str, Any] = {
    "schema_version": "1.0",
    "solder_mask": {"er": 3.8, "thickness_mm": 0.020, "effective_k": 0.35},
    "target_impedance_defaults": {
        "usb_diff_ohm": 90.0,
        "generic_diff_ohm": 100.0,
        "can_rs485_diff_ohm": 120.0,
        "single_ended_ohm": 50.0,
        "default_tolerance_pct": 10.0,
        "default_diff_spacing_mil": 6.0,
    },
    "stackups": [
        {"stackup_id": "JLC02161H-FR4", "layers": 2, "outer_copper_mm": 0.035, "inner_copper_mm": 0.0, "dielectric_h_mm": 1.53, "er": 4.5, "is_default": True},
        {"stackup_id": "JLC04161H-7628", "layers": 4, "outer_copper_mm": 0.035, "inner_copper_mm": 0.0152, "dielectric_h_mm": 0.2104, "er": 4.4, "inner_h1_mm": 0.2104, "inner_h2_mm": 1.065, "inner_er": 4.5, "is_default": True},
        {"stackup_id": "JLC04161H-2116", "layers": 4, "outer_copper_mm": 0.035, "inner_copper_mm": 0.0152, "dielectric_h_mm": 0.1164, "er": 4.16, "inner_h1_mm": 0.1164, "inner_h2_mm": 1.265, "inner_er": 4.4, "is_default": False},
        {"stackup_id": "JLC04161H-3313", "layers": 4, "outer_copper_mm": 0.035, "inner_copper_mm": 0.0152, "dielectric_h_mm": 0.0994, "er": 4.1, "inner_h1_mm": 0.0994, "inner_h2_mm": 1.265, "inner_er": 4.35, "is_default": False},
        {"stackup_id": "JLC06161H-3313", "layers": 6, "outer_copper_mm": 0.035, "inner_copper_mm": 0.0152, "dielectric_h_mm": 0.0994, "er": 4.1, "inner_h1_mm": 0.1088, "inner_h2_mm": 0.55, "inner_er": 4.3, "is_default": True},
        {"stackup_id": "JLC06161H-2116", "layers": 6, "outer_copper_mm": 0.035, "inner_copper_mm": 0.0152, "dielectric_h_mm": 0.1164, "er": 4.16, "inner_h1_mm": 0.127, "inner_h2_mm": 0.30, "inner_er": 4.35, "is_default": False},
    ],
}


def load_jlc_stackups(path: Path | str | None = None) -> dict[str, Any]:
    """Load JLCPCB stackup library JSON with built-in fallback."""
    target = Path(path) if path is not None else DEFAULT_STACKUPS_PATH
    if target.is_file():
        return json.loads(target.read_text(encoding="utf-8"))
    return json.loads(json.dumps(_BUILTIN_FALLBACK_STACKUPS))


def select_stackups_for_layer_count(stackup_db: dict[str, Any], active_copper_layers: int) -> list[dict[str, Any]]:
    """Select candidate JLCPCB stackups matching board layer count (2L / 4L / 6L+)."""
    all_s = list(stackup_db.get("stackups") or [])
    if active_copper_layers <= 2:
        bucket = 2
    elif active_copper_layers <= 4:
        bucket = 4
    else:
        bucket = 6
    matched = [s for s in all_s if int(s.get("layers") or 0) == bucket]
    return matched or all_s


# ==============================================================================
# Analytical Impedance Formulas (Pure Stdlib Math)
# ==============================================================================


def _hj_eps_eff(u: float, er: float) -> float:
    """Hammerstad-Jensen (1980) bare microstrip static effective permittivity."""
    a = (
        1.0
        + (1.0 / 49.0) * math.log((u**4 + (u / 52.0) ** 2) / (u**4 + 0.432))
        + (1.0 / 18.7) * math.log(1.0 + (u / 18.1) ** 3)
    )
    b = 0.564 * ((er - 0.9) / (er + 3.0)) ** 0.053
    return 0.5 * (er + 1.0) + 0.5 * (er - 1.0) * (1.0 + 10.0 / u) ** (-a * b)


def _hj_z0_air(u: float) -> float:
    """Hammerstad-Jensen (1980) homogeneous air-filled microstrip impedance."""
    f_u = 6.0 + (2.0 * math.pi - 6.0) * math.exp(-((30.666 / u) ** 0.7528))
    return ETA0_OVER_2PI * math.log(f_u / u + math.sqrt(1.0 + (2.0 / u) ** 2))


def _hj_delta_u(u: float, th: float, er: float) -> tuple[float, float]:
    """Hammerstad-Jensen finite copper thickness effective width increment."""
    coth_val = 1.0 / math.tanh(math.sqrt(6.517 * u))
    du1 = (th / math.pi) * math.log(1.0 + (4.0 * math.e) / (th * coth_val * coth_val))
    dur = 0.5 * (1.0 + 1.0 / math.cosh(math.sqrt(max(er - 1.0, 0.0)))) * du1
    return (du1, dur)


def calc_microstrip_se_ohm(
    w_mm: float,
    h_mm: float,
    t_mm: float,
    er: float,
    *,
    sm_er: float = 3.8,
    sm_t_mm: float = 0.020,
    sm_k: float = 0.35,
) -> float:
    """Single-ended coated microstrip characteristic impedance Z0 (ohms)."""
    h = max(h_mm, 1e-4)
    u = max(w_mm / h, 1e-4)
    th = max(t_mm / h, 1e-6)
    _, dur = _hj_delta_u(u, th, er)
    u_r = u + dur
    eps_bare = _hj_eps_eff(u_r, er)
    d_eps_sm = sm_k * (sm_er - 1.0) * (1.0 - math.exp(-1.55 * (sm_t_mm / h))) if sm_t_mm > 0.0 else 0.0
    eps_eff = eps_bare + d_eps_sm
    return _hj_z0_air(u_r) / math.sqrt(max(eps_eff, 1.0))


def calc_microstrip_diff_ohm(
    w_mm: float,
    s_mm: float,
    h_mm: float,
    t_mm: float,
    er: float,
    *,
    sm_er: float = 3.8,
    sm_t_mm: float = 0.020,
    sm_k: float = 0.35,
) -> float:
    """Edge-coupled coated differential microstrip impedance Z_diff = 2 * Z_odd (ohms)."""
    h = max(h_mm, 1e-4)
    u = max(w_mm / h, 1e-4)
    g = max(s_mm / h, 1e-3)

    # 1. Kirschning & Jansen (1984) zero-thickness static odd mode
    eps_se0 = _hj_eps_eff(u, er)
    z0_se0 = _hj_z0_air(u) / math.sqrt(eps_se0)
    b0 = 0.747 * er / (0.15 + er)
    c0 = b0 - (b0 - 0.207) * math.exp(-0.414 * u)
    d0 = 0.593 + 0.694 * math.exp(-0.562 * u)
    a0 = 0.7287 * (eps_se0 - 0.5 * (er + 1.0)) * (1.0 - math.exp(-0.179 * u))
    eps_o0 = (0.5 * (er + 1.0) + a0 - eps_se0) * math.exp(-c0 * (g**d0)) + eps_se0

    q1 = 0.8695 * (u**0.194)
    q2 = 1.0 + 0.7519 * g + 0.189 * (g**2.31)
    q3 = (
        0.1975
        + (16.6 + (8.4 / g) ** 6) ** (-0.387)
        + (1.0 / 241.0) * math.log((g**10) / (1.0 + (g / 3.4) ** 10))
    )
    q4 = (2.0 * q1 / q2) / ((u**q3) * math.exp(-g) + (2.0 - math.exp(-g)) * (u ** (-q3)))
    q5 = 1.794 + 1.14 * math.log(1.0 + 0.638 / (g + 0.517 * (g**2.43)))
    q6 = (
        0.2305
        + (1.0 / 281.3) * math.log((g**10) / (1.0 + (g / 5.8) ** 10))
        + (1.0 / 5.1) * math.log(1.0 + 0.598 * (g**1.154))
    )
    q7 = (10.0 + 190.0 * g * g) / (1.0 + 82.3 * (g**3))
    q8 = math.exp(-6.5 - 0.95 * math.log(g) - min((g / 0.15) ** 5, 60.0))
    q9 = math.log(q7) * (q8 + 1.0 / 16.5)
    q10 = (1.0 / q2) * (q2 * q4 - q5 * math.exp(math.log(u) * q6 * (u ** (-q9))))

    denom = 1.0 - (z0_se0 / ETA0) * q10 * math.sqrt(eps_se0)
    z0_o0 = z0_se0 * math.sqrt(eps_se0 / max(eps_o0, 1.0)) / max(denom, 0.1)

    # 2. Finite copper thickness + solder-mask coating baseline scaling
    z0_se_coated = calc_microstrip_se_ohm(w_mm, h, t_mm, er, sm_er=sm_er, sm_t_mm=sm_t_mm, sm_k=sm_k)
    d_eps_sm = sm_k * (sm_er - 1.0) * (1.0 - math.exp(-1.55 * (sm_t_mm / h))) if sm_t_mm > 0.0 else 0.0
    eps_se_coated = eps_se0 + d_eps_sm
    z0_o_base = z0_o0 * (z0_se_coated / z0_se0)

    # 3. Facing sidewall parallel-plate mutual capacitance across gap (filled with SM if coated)
    er_gap = sm_er if sm_t_mm > 0.0 else 1.0
    c_o_base = math.sqrt(max(eps_o0 * (eps_se_coated / eps_se0), 1.0)) / (C0_VAC * max(z0_o_base, 1.0))
    c_sidewall = 2.0 * EPS0 * er_gap * (max(t_mm, 0.0) / max(s_mm, 1e-4))
    c_o_total = c_o_base + 0.85 * c_sidewall
    z0_o_final = z0_o_base * math.sqrt(c_o_base / max(c_o_total, 1e-18))
    return 2.0 * z0_o_final


def _stripline_sym_se_ohm(w_mm: float, b_mm: float, t_mm: float, er: float) -> float:
    """Wheeler (1978) continuous wide/narrow symmetric stripline Z0 (ohms)."""
    b = max(b_mm, t_mm + 1e-4)
    w = max(w_mm, 1e-4)
    t = max(t_mm, 1e-6)
    m = 6.0 * (b - t) / max(3.0 * b - t, 1e-6)
    inner_sq = (t / (2.0 * (b - t) + t)) ** 2 + (0.0796 * t / (w + 1.1 * t)) ** m
    dw = (t / math.pi) * (1.0 - 0.5 * math.log(max(inner_sq, 1e-18)))
    w_eff = max(w + dw, 1e-4)
    q = 4.0 * (b - t) / (math.pi * w_eff)
    return (30.0 / math.sqrt(max(er, 1.0))) * math.log(1.0 + q * (2.0 * q + math.sqrt(4.0 * q * q + 6.27)))


def calc_stripline_se_ohm(w_mm: float, h1_mm: float, h2_mm: float, t_mm: float, er: float) -> float:
    """Single-ended symmetric/asymmetric stripline Z0 via dual-plane harmonic blend."""
    z1 = _stripline_sym_se_ohm(w_mm, 2.0 * max(h1_mm, 1e-4) + t_mm, t_mm, er)
    z2 = _stripline_sym_se_ohm(w_mm, 2.0 * max(h2_mm, 1e-4) + t_mm, t_mm, er)
    return 2.0 * z1 * z2 / max(z1 + z2, 1e-6)


def calc_stripline_diff_ohm(w_mm: float, s_mm: float, h1_mm: float, h2_mm: float, t_mm: float, er: float) -> float:
    """Edge-coupled differential stripline impedance Z_diff (ohms)."""
    z0_se = calc_stripline_se_ohm(w_mm, h1_mm, h2_mm, t_mm, er)
    b_eff = 2.0 * min(max(h1_mm, 1e-4), max(h2_mm, 1e-4)) + max(t_mm, 0.0)
    coupling = 1.0 - 0.347 * math.exp(-2.9 * max(s_mm, 1e-4) / max(b_eff, 1e-4))
    z_diff_base = 2.0 * z0_se * max(coupling, 0.35)
    # Mild sidewall capacitance check for tight inner-layer gaps
    z_o_base = 0.5 * z_diff_base
    c_o_base = math.sqrt(max(er, 1.0)) / (C0_VAC * max(z_o_base, 1.0))
    c_sidewall = 2.0 * EPS0 * er * (max(t_mm, 0.0) / max(s_mm, 1e-4))
    z_o_final = z_o_base * math.sqrt(c_o_base / max(c_o_base + 0.5 * c_sidewall, 1e-18))
    return 2.0 * z_o_final


def solve_width_for_impedance(
    target_ohm: float,
    calc_fn: Callable[[float], float],
    *,
    lo_mm: float = 0.05,
    hi_mm: float = 8.0,
    iterations: int = 50,
) -> float:
    """Monotone bisection solver returning trace width (mm) that yields target_ohm."""
    lo, hi = lo_mm, hi_mm
    # Wider trace -> lower impedance
    if calc_fn(lo) <= target_ohm:
        return lo
    if calc_fn(hi) >= target_ohm:
        return hi
    for _ in range(iterations):
        mid = 0.5 * (lo + hi)
        if calc_fn(mid) > target_ohm:
            lo = mid
        else:
            hi = mid
    return 0.5 * (lo + hi)


# ==============================================================================
# High-Speed Net / Differential Pair Discovery
# ==============================================================================


def _classify_diff_target_ohm(pair_label: str, hint: str | None = None) -> float:
    if hint == "usb" or _DIFF_USB_RE.search(pair_label):
        return 90.0
    if hint == "can" or _DIFF_120_RE.search(pair_label):
        return 120.0
    if "100OHM" in pair_label.upper():
        return 100.0
    return 100.0


def _classify_se_target_ohm(net_name: str) -> float:
    up = net_name.upper()
    if "75OHM" in up:
        return 75.0
    return 50.0


def _is_gnd_or_power(net: str) -> bool:
    s = (net or "").strip()
    return not s or bool(GND_NET_RE.match(s)) or bool(POWER_NET_RE.match(s))


def discover_high_speed_targets(
    pcb: dict[str, Any], segs: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Discover explicit & heuristic differential pairs and high-speed single-ended nets."""
    all_net_names: dict[str, str] = {}  # UPPER -> canonical original spelling
    for n in pcb.get("nets") or []:
        nn = str(n.get("net") or "").strip() if isinstance(n, dict) else str(n).strip()
        if nn:
            all_net_names.setdefault(nn.upper(), nn)
    for s in segs:
        nn = str(s.get("net") or "").strip()
        if nn:
            all_net_names.setdefault(nn.upper(), nn)

    targets: list[dict[str, Any]] = []
    consumed_upper: set[str] = set()

    # 1. Explicit differential pairs from EDA rules
    hs = pcb.get("high_speed_features") or {}
    for dp in hs.get("differential_pairs") or []:
        if not isinstance(dp, dict):
            continue
        p_net = str(dp.get("positiveNet") or dp.get("positive_net") or "").strip()
        n_net = str(dp.get("negativeNet") or dp.get("negative_net") or "").strip()
        if not (p_net and n_net):
            continue
        if p_net.upper() in consumed_upper and n_net.upper() in consumed_upper:
            continue
        name = str(dp.get("name") or "").strip() or f"{p_net} / {n_net}"
        label = f"{p_net} / {n_net}"
        target_ohm = _classify_diff_target_ohm(f"{name} {label}")
        targets.append(
            {
                "pair_or_net": label,
                "nets": [p_net, n_net],
                "kind": "differential",
                "target_ohm": target_ohm,
                "tolerance_pct": 10.0,
                "source": "eda_differential_pair",
            }
        )
        consumed_upper.add(p_net.upper())
        consumed_upper.add(n_net.upper())

    # 2. Heuristic differential pair matching
    for up_name in sorted(all_net_names.keys()):
        if up_name in consumed_upper:
            continue
        orig_p = all_net_names[up_name]
        if _is_gnd_or_power(orig_p) or NON_HS_EXCLUDE_RE.search(orig_p):
            continue
        for pat, repl, hint in _DIFF_SUFFIX_RULES:
            m = pat.match(orig_p)
            if not m:
                continue
            cand_n = pat.sub(repl, orig_p)
            cand_n_up = cand_n.upper()
            if cand_n_up == up_name or cand_n_up in consumed_upper or cand_n_up not in all_net_names:
                continue
            # For generic _P/_N or +/- suffixes, require stem to carry high-speed context
            if pat.pattern in (r"^(.+?)_P$", r"^(.+?)\+$") and not _DIFF_GENERIC_ALLOWED_STEM_RE.search(orig_p):
                continue
            orig_n = all_net_names[cand_n_up]
            if _is_gnd_or_power(orig_n):
                continue
            label = f"{orig_p} / {orig_n}"
            target_ohm = _classify_diff_target_ohm(label, hint)
            targets.append(
                {
                    "pair_or_net": label,
                    "nets": [orig_p, orig_n],
                    "kind": "differential",
                    "target_ohm": target_ohm,
                    "tolerance_pct": 10.0,
                    "source": "heuristic_pair",
                }
            )
            consumed_upper.add(up_name)
            consumed_upper.add(cand_n_up)
            break

    # 3. Single-ended high-speed nets
    for up_name in sorted(all_net_names.keys()):
        if up_name in consumed_upper:
            continue
        orig = all_net_names[up_name]
        if _is_gnd_or_power(orig) or NON_HS_EXCLUDE_RE.search(orig):
            continue
        if SE_HIGHSPEED_RE.search(orig):
            targets.append(
                {
                    "pair_or_net": orig,
                    "nets": [orig],
                    "kind": "single_ended",
                    "target_ohm": _classify_se_target_ohm(orig),
                    "tolerance_pct": 10.0,
                    "source": "heuristic_single_ended",
                }
            )
            consumed_upper.add(up_name)

    return targets


# ==============================================================================
# Automated Geometric Measurement & Reference Plane Continuity Check
# ==============================================================================


def _seg_len_mil(s: dict[str, Any]) -> float:
    """Return segment length in mil regardless of whether caller precomputed len_mil/length_mil."""
    if s.get("len_mil") is not None:
        return float(s["len_mil"])
    if s.get("length_mil") is not None:
        return float(s["length_mil"])
    return math.hypot(float(s["ex"]) - float(s["sx"]), float(s["ey"]) - float(s["sy"]))


def _weighted_mode(samples: list[tuple[float, float]], bucket_step: float = 0.1) -> float | None:
    """Return length-weighted mode (rounded to bucket_step) from (value, weight) samples."""
    if not samples:
        return None
    buckets: dict[int, float] = defaultdict(float)
    weighted_sum: dict[int, float] = defaultdict(float)
    for val, w in samples:
        if w <= 0.0:
            continue
        k = int(round(val / bucket_step))
        buckets[k] += w
        weighted_sum[k] += val * w
    if not buckets:
        return None
    best_k = max(buckets.keys(), key=lambda k: (buckets[k], -k))
    return weighted_sum[best_k] / buckets[best_k]


def _measure_parallel_spacing_mil(
    segs_p: list[dict[str, Any]], segs_n: list[dict[str, Any]]
) -> tuple[float | None, float]:
    """Measure overlap-length-weighted edge-to-edge parallel gap S (mil) & total coupled length (mil)."""
    by_ly_p: dict[int, list[dict[str, Any]]] = defaultdict(list)
    by_ly_n: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for s in segs_p:
        if _seg_len_mil(s) >= 4.0:
            by_ly_p[s["layer"]].append(s)
    for s in segs_n:
        if _seg_len_mil(s) >= 4.0:
            by_ly_n[s["layer"]].append(s)

    gap_samples: list[tuple[float, float]] = []
    total_coupled_mil = 0.0

    for ly in set(by_ly_p.keys()) & set(by_ly_n.keys()):
        for sp in by_ly_p[ly]:
            lp = _seg_len_mil(sp)
            ux = (sp["ex"] - sp["sx"]) / lp
            uy = (sp["ey"] - sp["sy"]) / lp
            for sn in by_ly_n[ly]:
                ln_ = _seg_len_mil(sn)
                vx = (sn["ex"] - sn["sx"]) / ln_
                vy = (sn["ey"] - sn["sy"]) / ln_
                # Parallel within ~10 degrees (cos 10° ≈ 0.9848)
                if abs(ux * vx + uy * vy) < 0.985:
                    continue
                t1 = (sn["sx"] - sp["sx"]) * ux + (sn["sy"] - sp["sy"]) * uy
                t2 = (sn["ex"] - sp["sx"]) * ux + (sn["ey"] - sp["sy"]) * uy
                ov = min(lp, max(t1, t2)) - max(0.0, min(t1, t2))
                if ov < 4.0:
                    continue
                perp = abs((sn["sx"] - sp["sx"]) * (-uy) + (sn["sy"] - sp["sy"]) * ux)
                edge_gap = perp - 0.5 * (sp["w_mil"] + sn["w_mil"])
                if 0.5 <= edge_gap <= 60.0:
                    gap_samples.append((edge_gap, ov))
                    total_coupled_mil += ov

    mode_gap = _weighted_mode(gap_samples, bucket_step=0.1)
    return (mode_gap, total_coupled_mil)


def _copper_layer_stack_order(pcb: dict[str, Any]) -> list[dict[str, Any]]:
    """Return active copper layers ordered from Top (1) through Inner layers to Bottom (2)."""
    layers_info = pcb.get("layers") or {}
    active_list = list(layers_info.get("active_copper_layers") or [])
    by_id: dict[int, dict[str, Any]] = {int(ly["id"]): ly for ly in active_list if ly.get("id") is not None}

    # Prefer physical stackup order if available
    stack_ids: list[int] = []
    for sly in (pcb.get("stackup") or {}).get("layers") or []:
        if sly.get("kind") == "copper" and sly.get("layer_id") is not None:
            lid = int(sly["layer_id"])
            if lid not in stack_ids:
                stack_ids.append(lid)

    if stack_ids:
        ordered = [by_id.get(lid, {"id": lid, "name": f"L{lid}", "type": "SIGNAL"}) for lid in stack_ids]
        for lid, info in by_id.items():
            if lid not in stack_ids:
                ordered.append(info)
        return ordered

    # Fallback canonical EDA ordering: 1 (Top), 15..N (Inner sorted), 2 (Bottom)
    inner = sorted(lid for lid in by_id if lid not in (1, 2))
    order_ids = ([1] if 1 in by_id else []) + inner + ([2] if 2 in by_id else [])
    if not order_ids:
        return [{"id": 1, "name": "TopLayer", "type": "SIGNAL"}, {"id": 2, "name": "BottomLayer", "type": "SIGNAL"}]
    return [by_id[lid] for lid in order_ids]


def _check_ref_plane_continuity(
    pcb: dict[str, Any],
    route_segs: list[dict[str, Any]],
    dominant_layer_id: int,
    n_layers: int,
) -> str:
    """Inspect adjacent copper layer(s) for continuous GND/PWR reference plane coverage."""
    if not route_segs:
        return "无已布铜走线（待布线后核查相邻参考地连续性）"

    ordered = _copper_layer_stack_order(pcb)
    id_list = [int(ly["id"]) for ly in ordered]
    ly_info_by_id = {int(ly["id"]): ly for ly in ordered}

    # Collect pours / poured_regions / fills per copper layer
    pours_by_layer: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for src_key in ("poured_regions", "pours", "fills"):
        for item in pcb.get(src_key) or []:
            ly = int(item.get("layer") or 0)
            if ly in ly_info_by_id:
                pours_by_layer[ly].append(item)

    def _adjacent_for(lid: int) -> list[int]:
        if lid not in id_list:
            return []
        idx = id_list.index(lid)
        res = []
        if idx - 1 >= 0:
            res.append(id_list[idx - 1])
        if idx + 1 < len(id_list):
            res.append(id_list[idx + 1])
        return res

    def _coverage_for_layer_pair(sig_ly: int) -> tuple[str, list[str]]:
        adjs = _adjacent_for(sig_ly)
        ly_segs = [s for s in route_segs if s["layer"] == sig_ly]
        if not adjs or not ly_segs:
            return ("missing", [])
        tot_len = sum(_seg_len_mil(s) for s in ly_segs) or 1.0
        best_status = "missing"
        details: list[str] = []
        for adj_id in adjs:
            adj_meta = ly_info_by_id.get(adj_id) or {}
            adj_type = str(adj_meta.get("type") or "").upper()
            adj_name = str(adj_meta.get("name") or f"L{adj_id}")
            adj_pours = pours_by_layer.get(adj_id) or []

            gnd_cov_len = 0.0
            pwr_cov_len = 0.0
            pwr_nets_seen: set[str] = set()
            for s in ly_segs:
                mx, my = 0.5 * (s["sx"] + s["ex"]), 0.5 * (s["sy"] + s["ey"])
                hit_gnd = False
                hit_pwr = False
                for p in adj_pours:
                    box = p.get("bbox_mil")
                    if not isinstance(box, dict):
                        continue
                    if (
                        float(box.get("min_x_mil", 1e9)) - 1.0 <= mx <= float(box.get("max_x_mil", -1e9)) + 1.0
                        and float(box.get("min_y_mil", 1e9)) - 1.0 <= my <= float(box.get("max_y_mil", -1e9)) + 1.0
                    ):
                        pnet = str(p.get("net") or "").strip()
                        if GND_NET_RE.match(pnet):
                            hit_gnd = True
                        elif pnet:
                            hit_pwr = True
                            pwr_nets_seen.add(pnet)
                if hit_gnd:
                    gnd_cov_len += _seg_len_mil(s)
                elif hit_pwr:
                    pwr_cov_len += _seg_len_mil(s)

            gnd_ratio = gnd_cov_len / tot_len
            pwr_ratio = pwr_cov_len / tot_len

            if adj_type == "PLANE":
                # Negative plane layer in EDA (check pour nets if populated, else assume plane intact)
                if gnd_ratio >= 0.85 or (not adj_pours):
                    best_status = "gnd_ok"
                    details.append(f"{adj_name}(L{adj_id}) GND内电层连续")
                elif pwr_ratio >= 0.85:
                    if best_status != "gnd_ok":
                        best_status = "pwr_ref"
                    pn = "/".join(sorted(pwr_nets_seen)[:2]) or "PWR"
                    details.append(f"{adj_name}(L{adj_id}) {pn}参考平面")
                elif gnd_ratio + pwr_ratio >= 0.85:
                    if best_status not in ("gnd_ok",):
                        best_status = "split_plane"
                    details.append(f"{adj_name}(L{adj_id}) 跨GND/电源分割面")
                else:
                    if best_status == "missing":
                        best_status = "partial"
                    details.append(f"{adj_name}(L{adj_id}) 内电层覆盖{int((gnd_ratio+pwr_ratio)*100)}%")
            else:
                if gnd_ratio >= 0.85:
                    best_status = "gnd_ok"
                    details.append(f"{adj_name}(L{adj_id}) GND铺铜覆盖{int(gnd_ratio*100)}%")
                elif pwr_ratio >= 0.85:
                    if best_status != "gnd_ok":
                        best_status = "pwr_ref"
                    pn = "/".join(sorted(pwr_nets_seen)[:2]) or "PWR"
                    details.append(f"{adj_name}(L{adj_id}) {pn}铺铜参考")
                elif gnd_ratio + pwr_ratio >= 0.30:
                    if best_status == "missing":
                        best_status = "partial"
                    details.append(f"{adj_name}(L{adj_id}) 铺铜仅覆盖{int((gnd_ratio+pwr_ratio)*100)}%（存在跨分割风险）")
        return (best_status, details)

    # Check all layers that carry >=15% of the route length
    by_layer_len: dict[int, float] = defaultdict(float)
    for s in route_segs:
        by_layer_len[s["layer"]] += _seg_len_mil(s)
    total_len = sum(by_layer_len.values()) or 1.0
    sig_layers = [ly for ly, ln_ in sorted(by_layer_len.items(), key=lambda kv: -kv[1]) if ln_ / total_len >= 0.15]
    if not sig_layers:
        sig_layers = [dominant_layer_id]

    if n_layers <= 2:
        st, dets = _coverage_for_layer_pair(dominant_layer_id)
        if st == "gnd_ok":
            return f"2层板底层铺铜参考（{'; '.join(dets)}，1.6mm厚介质阻抗偏高）"
        return "2层板无连续完整参考地平面（微带阻抗不可控，建议升4层或改共面波导）"

    statuses: list[tuple[int, str, list[str]]] = []
    for ly in sig_layers:
        st, dets = _coverage_for_layer_pair(ly)
        statuses.append((ly, st, dets))

    if len(statuses) >= 2:
        desc_parts = [f"L{ly}→{('/'.join(d) if d else '无连续参考面')}" for ly, _, d in statuses]
        return f"换层布线（{'；'.join(desc_parts)}，换层过孔旁须补回流地孔/缝合电容）"

    _, st0, dets0 = statuses[0]
    if st0 == "gnd_ok":
        return f"相邻参考地连续（{'; '.join(dets0)}）"
    if st0 == "pwr_ref":
        return f"参考电源平面（{'; '.join(dets0)}，建议就近补去耦/缝合电容）"
    if st0 == "split_plane":
        return f"疑似跨参考平面分割（{'; '.join(dets0)}，需人工核查回流路径）"
    if st0 == "partial":
        return f"参考面不连续（{'; '.join(dets0)}）"
    return "未检测到相邻完整参考地平面（可能存在跨分割或未铺铜）"


# ==============================================================================
# Public Entry Point
# ==============================================================================


def estimate_board_impedances(
    pcb_snapshot: dict[str, Any],
    segs: list[dict[str, Any]],
    *,
    stackups_path: Path | str | None = None,
    outer_oz: float = 1.0,
    inner_oz: float = 0.5,
) -> list[dict[str, Any]]:
    """Measure all detected high-speed nets/pairs and estimate impedance across JLCPCB stackups."""
    targets = discover_high_speed_targets(pcb_snapshot, segs)
    if not targets:
        return []

    stackup_db = load_jlc_stackups(stackups_path)
    sm_cfg = stackup_db.get("solder_mask") or {}
    sm_er = float(sm_cfg.get("er", 3.8))
    sm_t_mm = float(sm_cfg.get("thickness_mm", 0.020))
    sm_k = float(sm_cfg.get("effective_k", 0.35))
    defaults_cfg = stackup_db.get("target_impedance_defaults") or {}
    default_s_mil = float(defaults_cfg.get("default_diff_spacing_mil", 6.0))

    layers_info = pcb_snapshot.get("layers") or {}
    active_list = layers_info.get("active_copper_layers") or []
    n_layers = int(layers_info.get("active_copper_count") or len(active_list) or 2)
    layer_name_map = {int(ly["id"]): str(ly.get("name") or f"L{ly['id']}") for ly in active_list if ly.get("id") is not None}
    layer_name_map.setdefault(1, "TopLayer")
    layer_name_map.setdefault(2, "BottomLayer")

    candidate_stackups = select_stackups_for_layer_count(stackup_db, n_layers)

    # Index segments and net lengths by uppercase net name
    segs_by_net: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for s in segs:
        nu = str(s.get("net") or "").strip().upper()
        if nu:
            segs_by_net[nu].append(s)

    net_len_mil_map: dict[str, float] = {}
    for n in pcb_snapshot.get("nets") or []:
        if isinstance(n, dict) and n.get("net"):
            net_len_mil_map[str(n["net"]).strip().upper()] = float(n.get("length_mil") or 0.0)

    results: list[dict[str, Any]] = []

    for tgt in targets:
        kind = tgt["kind"]
        nets = tgt["nets"]
        target_ohm = float(tgt["target_ohm"])
        tol_pct = float(tgt["tolerance_pct"])

        route_segs: list[dict[str, Any]] = []
        per_net_len_mil: list[float] = []
        for nn in nets:
            nu = nn.upper()
            n_segs = segs_by_net.get(nu) or []
            route_segs.extend(n_segs)
            seg_len = sum(_seg_len_mil(s) for s in n_segs)
            per_net_len_mil.append(seg_len if seg_len > 0.0 else net_len_mil_map.get(nu, 0.0))

        # Dominant routed layer & trace width
        layer_lens: dict[int, float] = defaultdict(float)
        width_samples: list[tuple[float, float]] = []
        for s in route_segs:
            sl = _seg_len_mil(s)
            layer_lens[s["layer"]] += sl
            if s["w_mil"] > 0.0:
                width_samples.append((s["w_mil"], max(sl, 0.1)))

        dom_layer_id = max(layer_lens.keys(), key=lambda k: layer_lens[k]) if layer_lens else 1
        is_outer = dom_layer_id in (1, 2)
        topology = "microstrip" if is_outer else "stripline"

        w_mil = _weighted_mode(width_samples, bucket_step=0.1)
        w_mm = w_mil * MIL_TO_MM if w_mil is not None else None

        # Differential spacing & length skew
        s_mil: float | None = None
        s_mm: float | None = None
        assumed_s_mil: float | None = None
        length_skew_mm: float | None = None

        if kind == "differential" and len(nets) == 2:
            s_p = segs_by_net.get(nets[0].upper()) or []
            s_n = segs_by_net.get(nets[1].upper()) or []
            s_mil, _coupled = _measure_parallel_spacing_mil(s_p, s_n)
            if s_mil is not None:
                s_mm = s_mil * MIL_TO_MM
            else:
                assumed_s_mil = default_s_mil
            length_mm = 0.5 * (per_net_len_mil[0] + per_net_len_mil[1]) * MIL_TO_MM
            length_skew_mm = abs(per_net_len_mil[0] - per_net_len_mil[1]) * MIL_TO_MM
        else:
            length_mm = (per_net_len_mil[0] if per_net_len_mil else 0.0) * MIL_TO_MM

        ref_plane_status = _check_ref_plane_continuity(pcb_snapshot, route_segs, dom_layer_id, n_layers)

        # Evaluate each candidate JLCPCB stackup
        calc_s_mm = s_mm if s_mm is not None else (default_s_mil * MIL_TO_MM)
        stackup_results: list[dict[str, Any]] = []

        for stk in candidate_stackups:
            stk_id = str(stk["stackup_id"])
            t_outer = max(outer_oz * OZ_TO_MM, float(stk.get("outer_copper_mm") or 0.035))
            t_inner = float(stk.get("inner_copper_mm") or max(inner_oz * OZ_TO_MM, 0.0152))

            if is_outer:
                h_mm = float(stk["dielectric_h_mm"])
                er = float(stk["er"])
                if kind == "differential":
                    fn = lambda w, _s=calc_s_mm, _h=h_mm, _t=t_outer, _er=er: calc_microstrip_diff_ohm(
                        w, _s, _h, _t, _er, sm_er=sm_er, sm_t_mm=sm_t_mm, sm_k=sm_k
                    )
                else:
                    fn = lambda w, _h=h_mm, _t=t_outer, _er=er: calc_microstrip_se_ohm(
                        w, _h, _t, _er, sm_er=sm_er, sm_t_mm=sm_t_mm, sm_k=sm_k
                    )
            else:
                h1 = float(stk.get("inner_h1_mm") or stk["dielectric_h_mm"])
                h2 = float(stk.get("inner_h2_mm") or h1)
                h_mm = h1
                er = float(stk.get("inner_er") or stk["er"])
                if kind == "differential":
                    fn = lambda w, _s=calc_s_mm, _h1=h1, _h2=h2, _t=t_inner, _er=er: calc_stripline_diff_ohm(
                        w, _s, _h1, _h2, _t, _er
                    )
                else:
                    fn = lambda w, _h1=h1, _h2=h2, _t=t_inner, _er=er: calc_stripline_se_ohm(
                        w, _h1, _h2, _t, _er
                    )

            rec_w_mm = solve_width_for_impedance(target_ohm, fn)
            rec_w_mil = rec_w_mm * MM_TO_MIL

            if w_mm is not None and w_mm > 0.0:
                est_ohm = fn(w_mm)
                delta_pct = (est_ohm - target_ohm) / target_ohm * 100.0
                within_tol = abs(delta_pct) <= tol_pct + 1e-6
            else:
                est_ohm = None
                delta_pct = None
                within_tol = False

            stackup_results.append(
                {
                    "stackup_id": stk_id,
                    "dielectric_h_mm": round(h_mm, 4),
                    "er": round(er, 3),
                    "estimated_ohm": round(est_ohm, 2) if est_ohm is not None else None,
                    "delta_pct": round(delta_pct, 2) if delta_pct is not None else None,
                    "within_tolerance": within_tol,
                    "recommended_width_mil": round(rec_w_mil, 2),
                    "recommended_width_mm": round(rec_w_mm, 4),
                }
            )

        # Select recommended stackup (closest to target impedance; fallback default)
        evaluated = [sr for sr in stackup_results if sr["delta_pct"] is not None]
        if evaluated:
            best_sr = min(evaluated, key=lambda sr: abs(sr["delta_pct"]))
        else:
            default_ids = {s["stackup_id"] for s in candidate_stackups if s.get("is_default")}
            best_sr = next((sr for sr in stackup_results if sr["stackup_id"] in default_ids), stackup_results[0])

        rec_stk_id = best_sr["stackup_id"]
        if w_mil is not None and best_sr["estimated_ohm"] is not None:
            gap_desc = (
                f"、实测平行净距 {s_mil:.2f}mil({s_mm:.3f}mm)"
                if (kind == "differential" and s_mil is not None and s_mm is not None)
                else (f"、未检出明显平行耦合段(按默认{default_s_mil:.1f}mil估算)" if kind == "differential" else "")
            )
            skew_desc = f"、长度差 ΔL={length_skew_mm:.2f}mm" if length_skew_mm is not None else ""
            tol_tag = "落入±10%容差内" if best_sr["within_tolerance"] else "超出±10%容差"
            summary_zh = (
                f"{tgt['pair_or_net']}（目标 {target_ohm:.0f}Ω {'差分' if kind == 'differential' else '单端'}，"
                f"主布线层 L{dom_layer_id} {layer_name_map.get(dom_layer_id, '')}）：实测主线宽 {w_mil:.2f}mil({w_mm:.3f}mm)"
                f"{gap_desc}{skew_desc}；最佳匹配叠层 {rec_stk_id} 估算 {best_sr['estimated_ohm']:.1f}Ω"
                f"（偏差 {best_sr['delta_pct']:+.1f}%，{tol_tag}），推荐目标线宽 {best_sr['recommended_width_mil']:.2f}mil"
                f"({best_sr['recommended_width_mm']:.3f}mm)；参考面：{ref_plane_status}。"
            )
        else:
            summary_zh = (
                f"{tgt['pair_or_net']}（目标 {target_ohm:.0f}Ω）：暂未检出铜走线，"
                f"推荐默认叠层 {rec_stk_id} 目标线宽 {best_sr['recommended_width_mil']:.2f}mil({best_sr['recommended_width_mm']:.3f}mm)。"
            )

        results.append(
            {
                "pair_or_net": tgt["pair_or_net"],
                "nets": list(nets),
                "kind": kind,
                "target_ohm": round(target_ohm, 1),
                "tolerance_pct": round(tol_pct, 1),
                "layer_id": dom_layer_id,
                "layer_name": layer_name_map.get(dom_layer_id, f"L{dom_layer_id}"),
                "topology": topology,
                "measured_width_mil": round(w_mil, 2) if w_mil is not None else None,
                "measured_width_mm": round(w_mm, 4) if w_mm is not None else None,
                "measured_spacing_mil": round(s_mil, 2) if s_mil is not None else None,
                "measured_spacing_mm": round(s_mm, 4) if s_mm is not None else None,
                "assumed_spacing_mil": round(assumed_s_mil, 2) if assumed_s_mil is not None else None,
                "length_mm": round(length_mm, 2),
                "length_skew_mm": round(length_skew_mm, 2) if length_skew_mm is not None else None,
                "ref_plane_status": ref_plane_status,
                "stackup_results": stackup_results,
                "recommended_stackup": rec_stk_id,
                "summary_zh": summary_zh,
                "disclaimer_zh": DISCLAIMER_ZH,
            }
        )

    return results
