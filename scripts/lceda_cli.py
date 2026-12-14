"""嘉立创EDA专业版 CLI (V4.1.118+) 核心沙盒封装与模块一数据契约底座（纯 Python 标准库）。

固化 Day 0 V4.1.126 实机探针避坑策略与模块一终审定案（01_cli_and_data_contract.md / 00_review_and_synthesis.md）：
1. 统一 subprocess.run(shell=False) 捕获 UTF-8 stdout，大输出支持临时文件重定向防管道阻塞，.strip() 去前导换行；
2. open 前强校验 .eprj3 存在，堵死不存在路径建幽灵无头会话的坑；
3. 即使只读操作也强制复制工程到纯英文短路径沙盒 + 串行锁，确保原工程 SHA-256 100% 不变（支持 --no-autosandbox 与 --simulate-user-session）；
4. 执行 notLoaded->loading->waitForReady 与 waitForDocumentReady(tabId||docUuid) 屏障；
5. 退出时仅对自建会话执行 session close --destroy + session abort 零泄漏，绝不碰 origin:user；
6. 封装多文件 format validate 基线差值门禁、PCB 静态写黑名单守卫、Schema 1.0.0 双端快照采集及两阶段原理图安全写回与自动回滚。
"""

from __future__ import annotations

import base64
import csv
import difflib
import hashlib
import io
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import uuid
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

MIN_CLI_VERSION = (4, 1, 118)
DEFAULT_SANDBOX_ROOT = Path(r"C:\lceda_work")
VALID_FORMAT_SUFFIXES = {".esch2", ".epcb2", ".epan2", ".ecfg"}
COMMON_EXE_CANDIDATES = (
    Path(r"D:\LCEDA_Pro\lceda-pro\lceda-pro.exe"),
    Path(r"C:\LCEDA_Pro\lceda-pro\lceda-pro.exe"),
    Path(r"C:\Program Files\LCEDA-Pro\lceda-pro\lceda-pro.exe"),
    Path(r"D:\Program Files\LCEDA-Pro\lceda-pro\lceda-pro.exe"),
)

MIL_TO_MM = 0.0254
MM_TO_MIL = 1.0 / MIL_TO_MM
JS_DIR = Path(__file__).resolve().parent / "js"

# V4.1.126 T3 实测精确 9 个 EDA 系统保留键（传入 update.properties 必报 PARAM_INVALID）
RESERVED_SCH_KEYS: frozenset[str] = frozenset({
    "Symbol",
    "SymbolName",
    "Device",
    "DeviceName",
    "Devices",
    "Footprint",
    "FootprintName",
    "Footprints",
    "Unique ID",
})
_RESERVED_SCH_KEYS_LOWER = frozenset(k.strip().lower() for k in RESERVED_SCH_KEYS)

# 独立策略防篡改键（不混入上述 EDA 9 保留键）
POLICY_PROTECTED_SCH_KEYS: frozenset[str] = frozenset({
    "Designator",
    "Add into BOM",
    "Convert to PCB",
    "Add into PCB",
})
_POLICY_PROTECTED_KEYS_LOWER = frozenset(k.strip().lower() for k in POLICY_PROTECTED_SCH_KEYS)

# 原理图白名单封闭 5 类写回动作
ALLOWED_FIX_OPS: frozenset[str] = frozenset({
    "replace_component",
    "update_component_property",
    "rename_net",
    "swap_net_pair",
    "set_no_connect",
})

# 模块一统一退出码注册表（对齐 01 §3.7 & 00 §4.5）
EXIT_CODES: dict[str, int] = {
    "PASS": 0,
    "DOUBT": 0,
    "FAIL": 1,
    "FAIL_ON_DOUBT": 2,
    "INCOMPLETE_RESULT": 2,
    "RULE_FLOOR_CLAMPED": 12,
    "ERR_CONFIG_SCHEMA_INVALID": 13,
    "ERR_CLI_NOT_FOUND": 20,
    "ERR_CLI_VERSION_TOO_OLD": 21,
    "ERR_VERSION_PARSE": 21,
    "ERR_PROJECT_NOT_FOUND": 22,
    "ERR_INVALID_PROJECT": 22,
    "ERR_NON_ASCII_PATH": 23,
    "ERR_EDITOR_CONCURRENT_LOCK": 24,
    "ERR_BRIDGE_LOCK_TIMEOUT": 25,
    "ERR_SANDBOX_LOCKED": 25,
    "ERR_CLI_TIMEOUT": 26,
    "ERR_PROJECT_NOT_READY": 27,
    "ERR_CLI_EXECUTION": 28,
    "ERR_OPEN_FAILED": 28,
    "ERR_INVOKE_FAILED": 28,
    "ERR_EMPTY_STDOUT": 28,
    "ERR_INVALID_JSON": 28,
    "ERR_DOCTOR_FAILED": 28,
    "ERR_MODE_QUERY_FAILED": 28,
    "ERR_SESSION_LIST_FAILED": 28,
    "ERR_FORMAT_CORRUPTED": 30,
    "ERR_UNSUPPORTED_FORMAT": 30,
    "ERR_FILE_NOT_FOUND": 30,
    "ERR_ORIGINAL_TAMPERED": 31,
    "ERR_PCB_WRITE_FORBIDDEN": 40,
    "ERR_RESERVED_KEY_FORBIDDEN": 41,
    "ERR_WRITE_BARRIER_FAILED": 42,
    "ERR_POST_VERIFY_REGRESSION": 43,
}

# PCB 物理只读静态黑名单正则（4 层物理隔离核心防线，常规路径 100% 不松动）
_PCB_FORBIDDEN_WRITE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("pcb_Primitive*.create/modify/delete/remove/setState_*", re.compile(r"\bpcb_Primitive\w*\s*\.\s*(?:create|modify|delete|remove|setState_\w*)\b")),
    ("pcb_Document.save/importChanges/rebuildCopperRegion/autoRouting/CommandGroup", re.compile(r"\bpcb_Document\s*\.\s*(?:save|importChanges|rebuildCopperRegion|startAutoRouting|autoRouting|beginCommandGroup|commitCommandGroup|rollbackCommandGroup)\b")),
    ("pcb_Drc.overwrite*", re.compile(r"\bpcb_Drc\s*\.\s*overwrite\w*\b")),
    ("pcb_Source*", re.compile(r"\bpcb_Source\w*\b")),
    ("pcb_Layer/pcb_Net write", re.compile(r"\b(?:pcb_Layer|pcb_Net)\s*\.\s*(?:create|modify|delete|remove|set\w*)\b")),
)

# 沙盒内存模板复跑专用受控守卫（严禁 save / 图元写 / Source / 图层网络写；仅允许白名单 pcb_Drc 方法）
_ALLOWED_TEMPLATE_RECHECK_DRC_METHODS: frozenset[str] = frozenset({
    "getAllRuleConfigurations",
    "getRuleConfiguration",
    "getCurrentRuleConfigurationName",
    "getCurrentRuleConfiguration",
    "overwriteCurrentRuleConfiguration",
    "checkDetailed",
    "check",
})
_PCB_TEMPLATE_RECHECK_FORBIDDEN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("any *.save()", re.compile(r"\.\s*save\s*\(")),
    ("pcb_Primitive*.create/modify/delete/remove/setState_*", re.compile(r"\bpcb_Primitive\w*\s*\.\s*(?:create|modify|delete|remove|setState_\w*)\b")),
    ("pcb_Document write/CommandGroup", re.compile(r"\bpcb_Document\s*\.\s*(?:save|importChanges|rebuildCopperRegion|startAutoRouting|autoRouting|beginCommandGroup|commitCommandGroup|rollbackCommandGroup)\b")),
    ("pcb_Source*/sch_Source*", re.compile(r"\b(?:pcb_Source|sch_Source)\w*\b")),
    ("pcb_Layer/pcb_Net write", re.compile(r"\b(?:pcb_Layer|pcb_Net)\s*\.\s*(?:create|modify|delete|remove|set\w*)\b")),
    ("sys_FileSystem write/delete", re.compile(r"\bsys_FileSystem\s*\.\s*(?:save\w*|delete\w*)\b")),
)
_PCB_DRC_METHOD_RE = re.compile(r"\bpcb_Drc\s*\.\s*(\w+)")
_JS_COMMENT_RE = re.compile(r"/\*[\s\S]*?\*/|(?<!:)//[^\r\n]*")

# 工程就绪屏障：规避 open 返回后初始 notLoaded 导致 waitForReady() 秒返 false
_JS_PROJECT_READY = """
const deadline = Date.now() + 30000, states = [];
while (Date.now() < deadline) {
  const st = await eda.dmt_Project.getReadyState();
  if (!states.length || states[states.length - 1] !== st) states.push(st);
  if (st === 'ready') return { ready: Boolean(await eda.dmt_Project.waitForReady(undefined, 15000)), states };
  if (st === 'loading') {
    const ok = await eda.dmt_Project.waitForReady(undefined, Math.max(1000, deadline - Date.now()));
    if (ok && (await eda.dmt_Project.getReadyState()) === 'ready') return { ready: true, states };
  }
  if (st === 'failed') throw new Error('工程加载失败: readyState=failed');
  await new Promise(r => setTimeout(r, 200));
}
throw new Error('等待工程加载超时: states=' + JSON.stringify(states));
""".strip()


class LcedaCliError(RuntimeError):
    """立创EDA CLI 底座统一异常，携带机器可读错误码。"""

    def __init__(self, code: str, message: str, details: Any = None) -> None:
        super().__init__(f"[{code}] {message}")
        self.code, self.message, self.details = code, message, details

    @property
    def exit_code(self) -> int:
        return EXIT_CODES.get(self.code, 28)


@dataclass
class CliResult:
    args: list[str]
    returncode: int
    stdout: str
    stderr: str
    data: dict[str, Any] | None = None


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _r4(val: float) -> float:
    return round(float(val), 4)


def _r2(val: float) -> float:
    return round(float(val), 2)


def _mil_to_mm(val: float | int | None) -> float | None:
    if val is None:
        return None
    return _r4(float(val) * MIL_TO_MM)


def _norm_angle(deg: float | int | None) -> float:
    v = float(deg or 0.0)
    r = ((v % 360.0) + 360.0) % 360.0
    return 0.0 if abs(r - 360.0) < 1e-9 else _r4(r)


def assert_js_pcb_readonly(js_code: str) -> None:
    """PCB 物理只读静态守卫：拦截任何试图在 JS 中写入 PCB 的 API 调用，触发即抛 ERR_PCB_WRITE_FORBIDDEN。"""
    stripped = _JS_COMMENT_RE.sub("", js_code or "")
    for label, pattern in _PCB_FORBIDDEN_WRITE_PATTERNS:
        m = pattern.search(stripped)
        if m:
            raise LcedaCliError(
                "ERR_PCB_WRITE_FORBIDDEN",
                f"PCB 物理只读守卫拦截到禁止写入调用 ({label}): {m.group(0)}",
                {"matched": m.group(0), "rule": label},
            )


def assert_js_sandbox_template_recheck_only(js_code: str) -> None:
    """沙盒内存规则模板复跑受控守卫：仅允许白名单 pcb_Drc 规则读取/内存切换/DRC 复跑，严禁 save 或任何图元写。"""
    stripped = _JS_COMMENT_RE.sub("", js_code or "")
    for label, pattern in _PCB_TEMPLATE_RECHECK_FORBIDDEN_PATTERNS:
        m = pattern.search(stripped)
        if m:
            raise LcedaCliError(
                "ERR_PCB_WRITE_FORBIDDEN",
                f"模板复跑守卫拦截到禁止写入/落盘调用 ({label}): {m.group(0)}",
                {"matched": m.group(0), "rule": label},
            )
    for method in _PCB_DRC_METHOD_RE.findall(stripped):
        if method not in _ALLOWED_TEMPLATE_RECHECK_DRC_METHODS:
            raise LcedaCliError(
                "ERR_PCB_WRITE_FORBIDDEN",
                f"模板复跑守卫拦截到未授权 pcb_Drc 方法: pcb_Drc.{method}",
                {"matched": f"pcb_Drc.{method}", "allowed": sorted(_ALLOWED_TEMPLATE_RECHECK_DRC_METHODS)},
            )


def parse_cli_json(stdout: str) -> dict[str, Any]:
    """去除 V4.1.126 输出的前导换行并解析 JSON 对象。"""
    text = (stdout or "").strip()
    if not text:
        raise LcedaCliError("ERR_EMPTY_STDOUT", "CLI 未返回任何输出")
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        raise LcedaCliError("ERR_INVALID_JSON", f"CLI 输出非合法 JSON: {exc}", text[:300]) from exc
    if not isinstance(parsed, dict):
        raise LcedaCliError("ERR_INVALID_JSON", "CLI JSON 顶层不是对象", parsed)
    return parsed


def check_safe_path(path: str | Path) -> Path:
    """校验工作路径必须为纯 ASCII 且不含空格。"""
    p = Path(path)
    raw = str(p)
    if not raw.isascii() or any(ch.isspace() for ch in raw):
        raise LcedaCliError("ERR_NON_ASCII_PATH", f"路径含中文/非 ASCII 或空格，禁止直接打开: {raw}")
    return p


def check_project_path(project_path: str | Path, *, require_safe_path: bool = False) -> Path:
    """强校验 .eprj3 工程存在（兼容传入含唯一 .eprj3 的工程目录），堵死 open 建幽灵会话的坑。"""
    p = Path(project_path)
    if p.is_dir():
        eprj_files = sorted(p.glob("*.eprj3"))
        if len(eprj_files) == 1:
            p = eprj_files[0]
        elif len(eprj_files) == 0:
            raise LcedaCliError("ERR_PROJECT_NOT_FOUND", f"目录中未找到 .eprj3 工程文件: {p}")
        else:
            raise LcedaCliError("ERR_INVALID_PROJECT", f"目录中存在多个 .eprj3 文件，请指定精确路径: {p}")
    if not p.is_file():
        raise LcedaCliError("ERR_PROJECT_NOT_FOUND", f"工程文件不存在: {p}")
    if p.suffix.lower() != ".eprj3":
        raise LcedaCliError("ERR_INVALID_PROJECT", f"仅支持 .eprj3 工程文件，当前为: {p.name}")
    if require_safe_path:
        check_safe_path(p)
    return p.resolve()


def compute_dir_sha256(root: str | Path) -> dict[str, str]:
    """计算目录下全部文件的 SHA-256 指纹表，核验原工程零变化。"""
    base = Path(root).resolve()
    return {fp.relative_to(base).as_posix(): hashlib.sha256(fp.read_bytes()).hexdigest() for fp in sorted(p for p in base.rglob("*") if p.is_file())}


def parse_bom_tsv(raw: bytes | str) -> list[dict[str, str]]:
    """解码嘉立创EDA导出的 CSV BOM（UTF-16LE BOM + Tab TSV）为字典列表。"""
    if isinstance(raw, (bytes, bytearray)):
        text = raw.decode("utf-16") if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else raw.decode("utf-8-sig")
    else:
        text = raw.lstrip("\ufeff")
    rows = []
    for row in csv.DictReader(io.StringIO(text, newline=""), delimiter="\t"):
        cleaned = {k.strip(): (v.strip() if isinstance(v, str) else "") for k, v in row.items() if k is not None}
        if any(cleaned.values()):
            rows.append(cleaned)
    return rows


def _normalize_bom_rows(raw_rows: list[dict[str, str]]) -> list[dict[str, Any]]:
    """将 parse_bom_tsv() 的原始字典列表规整为 sch_snapshot.json Schema 1.0.0 的 bom_rows[]。"""
    out: list[dict[str, Any]] = []
    for idx, r in enumerate(raw_rows, start=1):
        des_str = r.get("Designator", "")
        designators = [d.strip() for d in des_str.split(",") if d.strip()]
        try:
            no_val = int(r.get("No.", idx))
        except (TypeError, ValueError):
            no_val = idx
        try:
            qty_val = int(r.get("Quantity", len(designators)))
        except (TypeError, ValueError):
            qty_val = len(designators)
        out.append({
            "no": no_val,
            "quantity": qty_val,
            "comment": r.get("Comment", ""),
            "designators": designators,
            "footprint": r.get("Footprint", ""),
            "value": r.get("Value", ""),
            "manufacturer_part": r.get("Manufacturer Part", ""),
            "manufacturer": r.get("Manufacturer", ""),
            "supplier_part": r.get("Supplier Part", ""),
            "supplier": r.get("Supplier", ""),
        })
    return out


def parse_protel2_netlist(raw_text: str) -> dict[str, Any]:
    """解析 Protel2 2.0 网表为 {format, line_count, components, nets}（自动 .strip() 去尾空格）。"""
    lines = (raw_text or "").splitlines()
    components: dict[str, dict[str, str]] = {}
    nets: dict[str, list[dict[str, str]]] = {}

    i = 0
    n = len(lines)
    while i < n:
        tok = lines[i].strip()
        if tok == "[":
            i += 1
            kv: dict[str, str] = {}
            while i < n and lines[i].strip() != "]":
                key = lines[i].strip()
                val = lines[i + 1].strip() if i + 1 < n and lines[i + 1].strip() != "]" else ""
                if key:
                    kv[key] = val
                i += 2
            des = kv.get("DESIGNATOR") or kv.get("Designator") or ""
            if des:
                components[des] = {
                    "footprint": kv.get("FOOTPRINT") or kv.get("Footprint") or "",
                    "value": kv.get("Value") or kv.get("Name") or kv.get("PARTTYPE") or "",
                    "parttype": kv.get("PARTTYPE") or "",
                }
            while i < n and lines[i].strip() != "]":
                i += 1
            i += 1
        elif tok == "(":
            i += 1
            if i >= n:
                break
            net_name = lines[i].strip()
            i += 1
            pins: list[dict[str, str]] = []
            while i < n and lines[i].strip() != ")":
                pin_ref = lines[i].strip()
                if pin_ref:
                    # 实测 V4.1.126 Protel2 引脚行格式: "R2-1 0402WGF5101TCE-1 Input"（亦兼容简版 "R2-1"）
                    pin_tok = pin_ref.split(None, 1)[0]
                    if "-" in pin_tok:
                        head, tail = pin_tok.split("-", 1)
                        if head in components:
                            des, pin_num = head, tail
                        else:
                            des, pin_num = pin_tok.rsplit("-", 1)
                        pins.append({"designator": des.strip(), "pin_number": pin_num.strip()})
                i += 1
            if net_name:
                nets.setdefault(net_name, []).extend(pins)
            i += 1
        else:
            i += 1

    return {
        "format": "Protel2",
        "line_count": len(lines),
        "components": components,
        "nets": nets,
    }


def normalize_sch_drc(raw_drc: Any, source_api: str = "sch_Drc.check") -> dict[str, Any]:
    """双形态兼容解析原理图原生 DRC（V4.1.126 规则聚合扁平数组 + 旧版嵌套分组树）。"""
    items: list[dict[str, Any]] = []
    raw_shape = "flat_array"

    def _map_sev(val: Any) -> str:
        s = str(val or "warn").strip().lower()
        if "fatal" in s:
            return "fatalError"
        if "err" in s:
            return "error"
        return "warn"

    def _walk(node: Any, parent_sev: str = "warn", parent_rule: str = "") -> None:
        nonlocal raw_shape
        if isinstance(node, list):
            for el in node:
                _walk(el, parent_sev, parent_rule)
            return
        if not isinstance(node, dict):
            return
        if "list" in node and isinstance(node["list"], list):
            raw_shape = "nested_tree"
            sev = _map_sev(node.get("type") or node.get("severity") or node.get("name") or parent_sev)
            rule = str(node.get("rule") or node.get("name") or parent_rule)
            _walk(node["list"], sev, rule)
            return
        sev = _map_sev(node.get("type") or node.get("severity") or parent_sev)
        rule = str(node.get("rule") or node.get("ruleName") or node.get("errorType") or parent_rule or "UNKNOWN")
        prims_raw = node.get("primitives")
        prims: list[dict[str, Any]] = []
        if isinstance(prims_raw, list):
            for pr in prims_raw:
                if isinstance(pr, dict):
                    prims.append({
                        "primitive_id": str(pr.get("primitiveId") or pr.get("primitive_id") or ""),
                        "sheet": str(pr.get("sheet") or ""),
                        "designator": pr.get("designator"),
                        "name": pr.get("name"),
                    })
        items.append({
            "severity": sev,
            "rule": rule,
            "net": node.get("net"),
            "primitives": prims,
        })

    _walk(raw_drc)

    counts = {"fatal_error": 0, "error": 0, "warn": 0}
    by_rule: dict[str, int] = {}
    for it in items:
        occ = max(1, len(it["primitives"]))
        by_rule[it["rule"]] = by_rule.get(it["rule"], 0) + occ
        if it["severity"] == "fatalError":
            counts["fatal_error"] += occ
        elif it["severity"] == "error":
            counts["error"] += occ
        else:
            counts["warn"] += occ

    return {
        "source_api": source_api,
        "raw_shape": raw_shape,
        "counts": counts,
        "by_rule": by_rule,
        "items": items,
    }


def normalize_pcb_drc(raw_drc: Any, source_api: str = "pcb_Drc.checkDetailed") -> dict[str, Any]:
    """规整 PCB 原生 DRC（首选 checkDetailed + 树形 check 兜底），严守 failedItems>0 熔断与 mil/mm 双单位。"""
    violations: list[dict[str, Any]] = []
    groups: list[dict[str, Any]] = []

    if isinstance(raw_drc, dict) and "violations" in raw_drc:
        state = str(raw_drc.get("state") or "unknown")
        failed_items = int(raw_drc.get("failedItems") or 0)
        checked_at = raw_drc.get("checkedAt")
        for g in raw_drc.get("groups") or []:
            if isinstance(g, dict):
                groups.append({"name": str(g.get("name") or ""), "count": int(g.get("count") or 0)})
        for v in raw_drc.get("violations") or []:
            if not isinstance(v, dict):
                continue
            pos = v.get("position") or {}
            x_mil = float(pos["x"]) if "x" in pos and pos["x"] is not None else None
            y_mil = float(pos["y"]) if "y" in pos and pos["y"] is not None else None
            violations.append({
                "global_index": v.get("globalIndex"),
                "rule_name": str(v.get("ruleName") or ""),
                "error_type": str(v.get("errorType") or ""),
                "layer_ids": [int(lid) for lid in (v.get("layerIds") or [])],
                "x_mil": _r2(x_mil) if x_mil is not None else None,
                "y_mil": _r2(y_mil) if y_mil is not None else None,
                "x_mm": _mil_to_mm(x_mil),
                "y_mm": _mil_to_mm(y_mil),
                "obj1": v.get("obj1"),
                "obj1_type": v.get("obj1Type"),
                "obj2": v.get("obj2"),
                "obj2_type": v.get("obj2Type"),
                "explanation": str(v.get("explanation") or ""),
                "min_distance_mil": v.get("minDistance"),
                "clearance_mil": v.get("clearance"),
            })
        total_count = int(raw_drc.get("totalCount") if raw_drc.get("totalCount") is not None else len(violations))
        groups_sum = sum(g["count"] for g in groups)
        incomplete = failed_items > 0 or state.lower() == "incomplete"
        return {
            "source_api": source_api,
            "state": state,
            "total_count": total_count,
            "failed_items": failed_items,
            "incomplete_result": incomplete,
            "checked_at": checked_at,
            "groups_sum_differs_from_total": bool(groups) and (groups_sum != total_count),
            "groups": groups,
            "violations": violations,
        }

    # 降级：解析 3 层嵌套分组树 pcb_Drc.check(true, false, true)
    def _walk_tree(nodes: Any) -> None:
        if not isinstance(nodes, list):
            return
        for node in nodes:
            if not isinstance(node, dict):
                continue
            if isinstance(node.get("list"), list):
                _walk_tree(node["list"])
            else:
                expl = node.get("explanation")
                expl_str = expl.get("str", "") if isinstance(expl, dict) else str(expl or "")
                obj1 = node.get("obj1")
                obj2 = node.get("obj2")
                violations.append({
                    "global_index": node.get("globalIndex"),
                    "rule_name": str(node.get("ruleName") or ""),
                    "error_type": str(node.get("errorType") or ""),
                    "layer_ids": [],
                    "x_mil": None,
                    "y_mil": None,
                    "x_mm": None,
                    "y_mm": None,
                    "obj1": obj1.get("suffix") if isinstance(obj1, dict) else obj1,
                    "obj1_type": obj1.get("typeName") if isinstance(obj1, dict) else None,
                    "obj2": obj2.get("suffix") if isinstance(obj2, dict) else obj2,
                    "obj2_type": obj2.get("typeName") if isinstance(obj2, dict) else None,
                    "explanation": expl_str,
                    "min_distance_mil": None,
                    "clearance_mil": None,
                })

    if isinstance(raw_drc, list):
        for top in raw_drc:
            if isinstance(top, dict):
                groups.append({"name": str(top.get("name") or ""), "count": int(top.get("count") or 0)})
        _walk_tree(raw_drc)
        return {
            "source_api": "pcb_Drc.check_fallback",
            "state": "failed" if violations else "passed",
            "total_count": len(violations),
            "failed_items": 0,
            "incomplete_result": False,
            "checked_at": None,
            "groups_sum_differs_from_total": bool(groups) and (sum(g["count"] for g in groups) != len(violations)),
            "groups": groups,
            "violations": violations,
        }

    return {
        "source_api": source_api,
        "state": "incomplete",
        "total_count": 0,
        "failed_items": 1,
        "incomplete_result": True,
        "checked_at": None,
        "groups_sum_differs_from_total": False,
        "groups": [],
        "violations": [],
        "error": str(raw_drc),
    }


def _problem_error_fingerprints(problems: list[dict[str, Any]]) -> dict[str, int]:
    """提取与行号无关的 format validate ERROR 多重集指纹：CODE|DOCTYPE|TYPE|FIELD。"""
    counter: Counter[str] = Counter()
    for p in problems or []:
        if not isinstance(p, dict):
            continue
        if str(p.get("severity") or "").lower() != "error":
            continue
        fp = "|".join([
            str(p.get("code") or ""),
            str(p.get("docType") or ""),
            str(p.get("type") or ""),
            str(p.get("field") or ""),
        ])
        counter[fp] += 1
    return dict(sorted(counter.items()))


def compare_format_delta(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    """比较写回前后 format validate 错误指纹多重集差值（兼容旧工程 strikeout 零误杀）。"""
    before_files = before.get("files") if isinstance(before, dict) else {}
    after_files = after.get("files") if isinstance(after, dict) else {}
    before_files = before_files if isinstance(before_files, dict) else {}
    after_files = after_files if isinstance(after_files, dict) else {}

    new_by_file: dict[str, dict[str, int]] = {}
    delta_new_errors = 0
    before_total = 0
    after_total = 0

    for rel, info in before_files.items():
        if isinstance(info, dict):
            before_total += int(info.get("strict_error_count", info.get("error_count", sum((info.get("error_fingerprints") or {}).values()))))

    for rel, info in after_files.items():
        if not isinstance(info, dict):
            continue
        after_fps = Counter(info.get("error_fingerprints") or {})
        b_info = before_files.get(rel) if isinstance(before_files.get(rel), dict) else {}
        before_fps = Counter(b_info.get("error_fingerprints") or {})
        after_total += int(info.get("strict_error_count", info.get("error_count", sum(after_fps.values()))))
        diff = after_fps - before_fps
        if diff:
            new_by_file[rel] = dict(sorted(diff.items()))
            delta_new_errors += sum(diff.values())

    after_lenient_ok = True
    if after.get("lenient") is True:
        after_lenient_ok = bool(after.get("ok")) and after_total == 0

    return {
        "ok": delta_new_errors == 0 and after_lenient_ok,
        "delta_new_errors": delta_new_errors,
        "new_error_fingerprints": new_by_file,
        "before_total_errors": before_total,
        "after_total_errors": after_total,
    }


def compare_non_fault_netlist(
    before_netlist: dict[str, Any],
    after_netlist: dict[str, Any],
    expected_net_changes: set[str] | list[str] | None = None,
) -> tuple[bool, list[dict[str, Any]]]:
    """非故障网络 100% 逐脚守恒断言：除 expected_net_changes 外，所有网络引脚集合必须完全一致。"""
    allowed = {str(n).strip() for n in (expected_net_changes or []) if str(n).strip()}
    b_nets = before_netlist.get("nets") if isinstance(before_netlist, dict) else {}
    a_nets = after_netlist.get("nets") if isinstance(after_netlist, dict) else {}
    b_nets = b_nets if isinstance(b_nets, dict) else {}
    a_nets = a_nets if isinstance(a_nets, dict) else {}

    def _pin_set(entries: Any) -> set[tuple[str, str]]:
        return {
            (str(e.get("designator", "")).strip(), str(e.get("pin_number", "")).strip())
            for e in (entries or [])
            if isinstance(e, dict)
        }

    diffs: list[dict[str, Any]] = []
    for net in sorted(set(b_nets.keys()) | set(a_nets.keys())):
        if net in allowed:
            continue
        bp = _pin_set(b_nets.get(net))
        ap = _pin_set(a_nets.get(net))
        if bp != ap:
            diffs.append({
                "net": net,
                "removed_pins": sorted(f"{d}-{p}" for d, p in (bp - ap)),
                "added_pins": sorted(f"{d}-{p}" for d, p in (ap - bp)),
            })
    return len(diffs) == 0, diffs


def validate_fix_plan_whitelist(fix_plan: dict[str, Any]) -> None:
    """写前白名单门禁：封闭 5 类 op、精确 9 个 EDA 保留键 + 4 个策略保护键双层硬拦截。"""
    if not isinstance(fix_plan, dict):
        raise LcedaCliError("ERR_RESERVED_KEY_FORBIDDEN", "fix_plan 必须为 JSON 对象")
    actions = fix_plan.get("actions")
    if actions is None:
        return
    if not isinstance(actions, list):
        raise LcedaCliError("ERR_RESERVED_KEY_FORBIDDEN", "fix_plan.actions 必须为数组")

    for act in actions:
        if not isinstance(act, dict):
            raise LcedaCliError("ERR_RESERVED_KEY_FORBIDDEN", "fix_plan.actions 元素必须为对象")
        op = str(act.get("op") or "")
        if op.lower().startswith("pcb_"):
            raise LcedaCliError("ERR_PCB_WRITE_FORBIDDEN", f"禁止在 fix_plan 中下发 PCB 写动作: {op}")
        if op not in ALLOWED_FIX_OPS:
            raise LcedaCliError("ERR_RESERVED_KEY_FORBIDDEN", f"非法白名单动作 op={op!r}，允许集合: {sorted(ALLOWED_FIX_OPS)}")
        params = act.get("params") or {}
        if op == "update_component_property":
            props = params.get("properties") or {}
            _assert_no_forbidden_sch_keys(props, act.get("action_id"))
        elif op == "replace_component":
            fb = params.get("fallback_update_properties")
            if isinstance(fb, dict) and fb:
                _assert_no_forbidden_sch_keys(fb, act.get("action_id"))


def _assert_no_forbidden_sch_keys(props: dict[str, Any], action_id: Any = None) -> None:
    for k in props.keys():
        nk = str(k).strip().lower()
        if nk in _RESERVED_SCH_KEYS_LOWER or nk in _POLICY_PROTECTED_KEYS_LOWER:
            raise LcedaCliError(
                "ERR_RESERVED_KEY_FORBIDDEN",
                f"动作 {action_id or '?'} 企图修改保留/保护键 {k!r}，已强制拦截（改封装须转受控工单）",
                {"key": k, "action_id": action_id},
            )


def find_lceda_exe(explicit_path: str | Path | None = None) -> Path:
    """按优先级定位 lceda-pro.exe：显式传参 > LCEDA_PRO_EXE / LCEDA_PRO_CLI > PATH > 常见默认路径。"""
    if explicit_path:
        p = Path(explicit_path)
        if p.is_file():
            return p.resolve()
        raise LcedaCliError("ERR_CLI_NOT_FOUND", f"指定的 lceda-pro.exe 不存在: {p}")
    candidates = [
        *(Path(os.environ[k].strip()) for k in ("LCEDA_PRO_EXE", "LCEDA_PRO_CLI") if os.environ.get(k, "").strip()),
        *(Path(w) for cmd in ("lceda-pro", "lceda-pro.exe") if (w := shutil.which(cmd))),
        *COMMON_EXE_CANDIDATES,
    ]
    for cand in candidates:
        if cand.is_file():
            return cand.resolve()
    raise LcedaCliError("ERR_CLI_NOT_FOUND", "未找到 lceda-pro.exe，请设置 LCEDA_PRO_EXE 或安装 V4.1.118+")


class LcedaCli:
    """嘉立创EDA专业版 CLI 基础调用封装。"""

    def __init__(self, exe_path: str | Path | None = None) -> None:
        self.exe = find_lceda_exe(exe_path)

    def run(self, args: list[str], *, timeout: int = 60, parse_json: bool = True, file_redirect: bool = False) -> CliResult:
        """统一 subprocess.run(shell=False) 执行命令；大输出支持临时文件重定向防 Win32 管道阻塞。"""
        if file_redirect:
            with tempfile.TemporaryFile(mode="w+b") as out_f, tempfile.TemporaryFile(mode="w+b") as err_f:
                try:
                    proc = subprocess.run([str(self.exe), *args], stdout=out_f, stderr=err_f, timeout=timeout)
                except subprocess.TimeoutExpired as exc:
                    raise LcedaCliError("ERR_CLI_TIMEOUT", f"CLI 命令超时 ({timeout}s): {' '.join(args)}") from exc
                out_f.seek(0)
                err_f.seek(0)
                stdout = out_f.read().decode("utf-8", errors="replace")
                stderr = err_f.read().decode("utf-8", errors="replace")
            rc = proc.returncode
        else:
            try:
                proc = subprocess.run([str(self.exe), *args], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)
            except subprocess.TimeoutExpired as exc:
                raise LcedaCliError("ERR_CLI_TIMEOUT", f"CLI 命令超时 ({timeout}s): {' '.join(args)}") from exc
            stdout, stderr, rc = proc.stdout, proc.stderr, proc.returncode

        data = parse_cli_json(stdout) if parse_json and stdout.strip() else None
        return CliResult(args, rc, stdout, stderr.strip(), data)

    def _run_value(self, args: list[str], err_code: str, *, timeout: int = 30, file_redirect: bool = False) -> Any:
        res = self.run(args, timeout=timeout, file_redirect=file_redirect)
        if not res.data or not res.data.get("ok"):
            raise LcedaCliError(err_code, f"{' '.join(args)} 失败: {res.stderr}", res.data)
        return res.data.get("value")

    def version(self) -> dict[str, Any]:
        """从 `--help` 首行解析 CLI 版本（V4.1.126 无独立 version 子命令）。"""
        first = next((ln.strip() for ln in self.run(["--help"], timeout=20, parse_json=False).stdout.splitlines() if ln.strip()), "")
        m = re.search(r"(\d+)\.(\d+)\.(\d+)(?:\.([0-9a-fA-F]+))?", first)
        if not m:
            raise LcedaCliError("ERR_VERSION_PARSE", f"无法从 --help 解析版本号: {first!r}")
        ver = (int(m.group(1)), int(m.group(2)), int(m.group(3)))
        return {"raw": first, "version": ".".join(map(str, ver)), "tuple": ver, "build": m.group(4) or "", "supported": ver >= MIN_CLI_VERSION}

    def doctor(self) -> dict[str, Any]:
        return self._run_value(["doctor"], "ERR_DOCTOR_FAILED", timeout=20) or {}

    def mode_query(self) -> dict[str, Any]:
        return self._run_value(["mode", "query"], "ERR_MODE_QUERY_FAILED", timeout=30) or {}

    def session_list(self) -> list[dict[str, Any]]:
        return list(self._run_value(["session", "list"], "ERR_SESSION_LIST_FAILED", timeout=20) or [])

    def format_validate(self, file_path: str | Path, *, lenient: bool = False, fail_on_problem: bool = False) -> dict[str, Any]:
        """校验单页源码文件（.esch2/.epcb2/.epan2/.ecfg），严禁传入 .eprj3 索引文件。"""
        p = Path(file_path)
        if p.suffix.lower() not in VALID_FORMAT_SUFFIXES:
            raise LcedaCliError("ERR_UNSUPPORTED_FORMAT", f"format validate 仅支持 {sorted(VALID_FORMAT_SUFFIXES)}，严禁传入 {p.name}")
        if not p.is_file():
            raise LcedaCliError("ERR_FILE_NOT_FOUND", f"待校验文件不存在: {p}")
        args = ["format", "validate", "--file", str(p.resolve())]
        if lenient:
            args.extend(["--lenient", "true"])
        if fail_on_problem:
            args.append("--fail-on-problem")
        res = self.run(args, timeout=60, file_redirect=True)
        payload = res.data or {}
        err_cause = ((payload.get("error") or {}).get("cause") or {})
        inner = payload.get("value") or err_cause.get("result") or {}
        problems = inner.get("problems") or []
        return {
            "ok": bool(payload.get("ok")) and bool(inner.get("ok")),
            "rc": res.returncode,
            "file": str(p.resolve()),
            "summary": inner.get("summary") or {},
            "problems": problems,
            "error_fingerprints": _problem_error_fingerprints(problems),
        }

    def validate_project_sources(self, project_dir: str | Path, *, lenient: bool = True, include_pcb: bool = False) -> dict[str, Any]:
        """批量校验工程目录下全部 .esch2（可选含 .epcb2），严禁传入 .eprj3，返回汇总与错误指纹表。"""
        p = Path(project_dir)
        root = p.parent.resolve() if p.is_file() else p.resolve()
        if not root.is_dir():
            raise LcedaCliError("ERR_PROJECT_NOT_FOUND", f"工程目录不存在: {root}")
        targets = sorted(root.rglob("*.esch2"))
        if include_pcb:
            targets.extend(sorted(root.rglob("*.epcb2")))

        files: dict[str, dict[str, Any]] = {}
        total_errors = 0
        total_warnings = 0
        all_ok = True
        for fp in targets:
            rel = fp.relative_to(root).as_posix()
            res = self.format_validate(fp, lenient=lenient)
            summary = res.get("summary") or {}
            err_n = int(summary.get("error", 0))
            warn_n = int(summary.get("warning", 0))
            info_n = int(summary.get("info", 0))
            file_ok = bool(res.get("ok")) and err_n == 0
            all_ok = all_ok and file_ok
            total_errors += err_n
            total_warnings += warn_n
            files[rel] = {
                "ok": file_ok,
                "lenient": lenient,
                "error_count": err_n,
                "warning_count": warn_n,
                "info_count": info_n,
                "error_fingerprints": res.get("error_fingerprints") or {},
                "summary": summary,
                "problems": res.get("problems") or [],
            }

        return {
            "ok": all_ok,
            "lenient": lenient,
            "file_count": len(files),
            "total_errors": total_errors,
            "total_warnings": total_warnings,
            "files": files,
        }

    def open_sandbox(
        self,
        project_path: str | Path,
        *,
        sandbox_root: str | Path = DEFAULT_SANDBOX_ROOT,
        keep_sandbox: bool = False,
        no_autosandbox: bool = False,
        simulate_user_session: bool = False,
    ) -> "SandboxSession":
        return SandboxSession(
            self,
            project_path,
            sandbox_root=sandbox_root,
            keep_sandbox=keep_sandbox,
            no_autosandbox=no_autosandbox,
            simulate_user_session=simulate_user_session,
        )


def _convert_unit_to_mm(val: Any, unit: str) -> float | None:
    if val is None:
        return None
    try:
        v = float(val)
    except (TypeError, ValueError):
        return None
    u = str(unit or "mm").strip().lower()
    return _r4(v * MIL_TO_MM) if u == "mil" else _r4(v)


def _parse_stackup(stackup_raw: Any, active_copper_count: int) -> dict[str, Any]:
    """规整 pcb_Layer.getStackup() 并识别 4 层板内铜默认 1oz 陷阱（B3）。"""
    if not isinstance(stackup_raw, dict) or not stackup_raw.get("layers"):
        return {
            "unit_raw": None,
            "total_thickness_mil": None,
            "total_thickness_mm": None,
            "stackup_trust_level": "MISSING",
            "inner_copper_default_1oz_suspect": active_copper_count >= 4,
            "layers": [],
        }
    unit = str(stackup_raw.get("unit") or "mil").strip().lower()
    factor_to_mil = MM_TO_MIL if unit == "mm" else 1.0
    total_raw = stackup_raw.get("totalThickness")
    total_mil = _r4(float(total_raw) * factor_to_mil) if total_raw is not None else None

    layers_out: list[dict[str, Any]] = []
    inner_1oz_suspect = False
    for ly in stackup_raw.get("layers") or []:
        if not isinstance(ly, dict):
            continue
        t_raw = float(ly.get("thickness") or 0.0)
        t_mil = _r4(t_raw * factor_to_mil)
        t_mm = _r4(t_mil * MIL_TO_MM)
        kind = str(ly.get("kind") or "other")
        lid = ly.get("layerId")
        oz = round(t_mil / 1.378, 2) if kind == "copper" and t_mil > 0 else None
        if active_copper_count >= 4 and kind == "copper" and lid not in (1, 2) and 1.25 <= t_mil <= 1.50:
            inner_1oz_suspect = True
        layers_out.append({
            "z_index": ly.get("zIndex"),
            "layer_id": lid,
            "kind": kind,
            "name": str(ly.get("layerName") or ly.get("name") or ""),
            "material": ly.get("material"),
            "thickness_mil": t_mil,
            "thickness_mm": t_mm,
            "copper_oz_approx": oz,
            "permittivity": ly.get("permittivity") or None,
            "loss_tangent": ly.get("lossTangent") or None,
        })

    return {
        "unit_raw": unit,
        "total_thickness_mil": total_mil,
        "total_thickness_mm": _mil_to_mm(total_mil),
        "stackup_trust_level": "DEFAULT_SUSPECT" if inner_1oz_suspect else "EXPLICIT",
        "inner_copper_default_1oz_suspect": inner_1oz_suspect,
        "layers": layers_out,
    }


def _parse_eda_rule_config(
    config_name: Any,
    rule_raw: Any,
    active_copper_count: int,
    available_templates: list[str] | None = None,
) -> dict[str, Any]:
    """解析 pcb_Drc.getCurrentRuleConfiguration()（按每块 .unit 换算，支持检测 2L/4L/6L+ 模板层数错配）。"""
    cfg = (rule_raw.get("config") if isinstance(rule_raw, dict) else None) or {}
    name = str(config_name or (rule_raw.get("name") if isinstance(rule_raw, dict) else "") or "")
    name_low = name.lower()
    is_1_2_tpl = any(k in name_low for k in ("two layer", "2 layer", "2-layer", "single layer", "1 layer", "双层", "两层", "单层"))
    is_4_tpl = any(k in name_low for k in ("four layer", "4 layer", "4-layer", "四层", "4层"))
    is_multi_or_6_tpl = any(k in name_low for k in ("six layer", "6 layer", "6-layer", "multi", "六层", "6层", "多层"))
    mismatch = (
        (active_copper_count >= 4 and is_1_2_tpl and not is_4_tpl and not is_multi_or_6_tpl)
        or (active_copper_count >= 6 and is_4_tpl and not is_multi_or_6_tpl)
        or (active_copper_count <= 2 and (is_4_tpl or is_multi_or_6_tpl) and not is_1_2_tpl)
    )

    track_blk = ((cfg.get("Physics") or {}).get("Track") or {}).get("copperThickness1oz") or {}
    track_unit = str(track_blk.get("unit") or "mm")
    min_trace_mm = _convert_unit_to_mm((((track_blk.get("form") or {}).get("data") or {}).get("1") or {}).get("minValue"), track_unit)

    sp_blk = ((cfg.get("Spacing") or {}).get("Safe Spacing") or {}).get("copperThickness1oz") or {}
    sp_unit = str(sp_blk.get("unit") or "mm")
    sp_tbl = (((sp_blk.get("tables") or {}).get("1") or {}).get("content") or [])
    sp_val = sp_tbl[0][0] if sp_tbl and isinstance(sp_tbl[0], list) and sp_tbl[0] else None
    min_clear_mm = _convert_unit_to_mm(sp_val, sp_unit)

    other_sp = ((cfg.get("Spacing") or {}).get("Other Spacing") or {}).get("otherClearance") or {}
    other_unit = str(other_sp.get("unit") or "mm")
    h2h_mm = _convert_unit_to_mm((other_sp.get("form") or {}).get("hole2Hole"), other_unit)

    via_blk = ((cfg.get("Physics") or {}).get("Via Size") or {}).get("viaSize") or {}
    via_unit = str(via_blk.get("unit") or "mm")
    via_form = via_blk.get("form") or {}
    via_hole_mm = _convert_unit_to_mm(via_form.get("viaInnerdiameterMin"), via_unit)
    via_dia_mm = _convert_unit_to_mm(via_form.get("viaOuterdiameterMin"), via_unit)

    def _to_mil(v: float | None) -> float | None:
        return _r2(v * MM_TO_MIL) if v is not None else None

    return {
        "config_name": name,
        "layer_count_mismatch_warning": mismatch,
        "available_templates": [str(t) for t in (available_templates or []) if t],
        "source_units": {"Physics": track_unit, "Spacing": sp_unit, "Via Size": via_unit, "Other Spacing": other_unit},
        "min_trace_width_mm": min_trace_mm,
        "min_trace_width_mil": _to_mil(min_trace_mm),
        "min_clearance_mm": min_clear_mm,
        "min_clearance_mil": _to_mil(min_clear_mm),
        "min_via_hole_mm": via_hole_mm,
        "min_via_hole_mil": _to_mil(via_hole_mm),
        "min_via_diameter_mm": via_dia_mm,
        "min_via_diameter_mil": _to_mil(via_dia_mm),
        "min_hole_to_hole_mm": h2h_mm,
        "min_hole_to_hole_mil": _to_mil(h2h_mm),
    }


def _violation_fingerprint(v: dict[str, Any]) -> tuple[Any, ...]:
    """生成跨次 DRC 复跑稳定的违例语义指纹（不依赖易漂移的 global_index）。"""
    return (
        str(v.get("error_type") or ""),
        str(v.get("rule_name") or ""),
        tuple(sorted(int(x) for x in (v.get("layer_ids") or []))),
        round(float(v["x_mil"]), 1) if v.get("x_mil") is not None else None,
        round(float(v["y_mil"]), 1) if v.get("y_mil") is not None else None,
        str(v.get("obj1") or ""),
        str(v.get("obj1_type") or ""),
        str(v.get("obj2") or ""),
        str(v.get("obj2_type") or ""),
    )


def _diff_pcb_violations(
    original_drc: dict[str, Any],
    recheck_drc: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """按语义指纹多重集比对模板复跑前后的违例变化，返回 (new_violations, resolved_violations)。"""
    orig_list = [v for v in (original_drc.get("violations") or []) if isinstance(v, dict)]
    rec_list = [v for v in (recheck_drc.get("violations") or []) if isinstance(v, dict)]

    orig_rem = Counter(_violation_fingerprint(v) for v in orig_list)
    new_violations: list[dict[str, Any]] = []
    for v in rec_list:
        fp = _violation_fingerprint(v)
        if orig_rem[fp] > 0:
            orig_rem[fp] -= 1
        else:
            new_violations.append(v)

    rec_rem = Counter(_violation_fingerprint(v) for v in rec_list)
    resolved_violations: list[dict[str, Any]] = []
    for v in orig_list:
        fp = _violation_fingerprint(v)
        if rec_rem[fp] > 0:
            rec_rem[fp] -= 1
        else:
            resolved_violations.append(v)

    return new_violations, resolved_violations


def _normalize_pad(raw_pad: dict[str, Any]) -> dict[str, Any]:
    """规整焊盘：保持全局 (x_mil, y_mil) 与局部未旋转 (local_width_mil, local_height_mil) + 归一 rotation_deg。"""
    pad_arr = raw_pad.get("pad_raw")
    shape_type = "UNKNOWN"
    lw_mil = 0.0
    lh_mil = 0.0
    if isinstance(pad_arr, list) and pad_arr:
        shape_type = str(pad_arr[0]).upper()
        if len(pad_arr) >= 3 and isinstance(pad_arr[1], (int, float)) and isinstance(pad_arr[2], (int, float)):
            lw_mil, lh_mil = float(pad_arr[1]), float(pad_arr[2])
        elif len(pad_arr) >= 2 and isinstance(pad_arr[1], (int, float)):
            lw_mil = lh_mil = float(pad_arr[1])

    hole_raw = raw_pad.get("hole_raw")
    hole_obj: dict[str, Any] | None = None
    if isinstance(hole_raw, list) and hole_raw:
        htype = str(hole_raw[0]).upper()
        if htype == "ROUND" and len(hole_raw) >= 2:
            d = float(hole_raw[1])
            hole_obj = {"type": "ROUND", "diameter_mil": _r4(d), "diameter_mm": _mil_to_mm(d), "length_mil": None, "width_mil": None}
        elif len(hole_raw) >= 3:
            l_val, w_val = float(hole_raw[1]), float(hole_raw[2])
            d_min = min(l_val, w_val)
            hole_obj = {
                "type": htype,
                "diameter_mil": _r4(d_min),
                "diameter_mm": _mil_to_mm(d_min),
                "length_mil": _r4(l_val),
                "width_mil": _r4(w_val),
            }

    layer = int(raw_pad.get("layer") or 1)
    x_mil = float(raw_pad.get("x_mil") or 0.0)
    y_mil = float(raw_pad.get("y_mil") or 0.0)
    raw_rot = float(raw_pad.get("raw_rotation_deg", raw_pad.get("rotation_deg") or 0.0))
    return {
        "primitive_id": str(raw_pad.get("primitive_id") or ""),
        "parent_comp_id": raw_pad.get("parent_comp_id"),
        "pad_number": str(raw_pad.get("pad_number") or ""),
        "net": str(raw_pad.get("net") or "").strip(),
        "layer": layer,
        "x_mil": _r4(x_mil),
        "y_mil": _r4(y_mil),
        "x_mm": _mil_to_mm(x_mil),
        "y_mm": _mil_to_mm(y_mil),
        "rotation_deg": _norm_angle(raw_rot),
        "raw_rotation_deg": raw_rot,
        "shape_type": shape_type,
        "local_width_mil": _r4(lw_mil),
        "local_height_mil": _r4(lh_mil),
        "local_width_mm": _mil_to_mm(lw_mil),
        "local_height_mm": _mil_to_mm(lh_mil),
        "pad_raw": pad_arr,
        "hole": hole_obj,
        "is_smd": (hole_obj is None) and (layer in (1, 2)),
        "metallization": bool(raw_pad.get("metallization", True)),
        "solder_mask_expansion_mil": raw_pad.get("solder_mask_expansion_mil"),
    }


def _pad_envelope_bbox(pads: list[dict[str, Any]]) -> dict[str, float] | None:
    if not pads:
        return None
    min_x = min_y = float("inf")
    max_x = max_y = float("-inf")
    for p in pads:
        rad = math.radians(p["rotation_deg"])
        hw = p["local_width_mil"] / 2.0
        hh = p["local_height_mil"] / 2.0
        ex = abs(hw * math.cos(rad)) + abs(hh * math.sin(rad))
        ey = abs(hw * math.sin(rad)) + abs(hh * math.cos(rad))
        min_x = min(min_x, p["x_mil"] - ex)
        max_x = max(max_x, p["x_mil"] + ex)
        min_y = min(min_y, p["y_mil"] - ey)
        max_y = max(max_y, p["y_mil"] + ey)
    return {"min_x_mil": _r4(min_x), "min_y_mil": _r4(min_y), "max_x_mil": _r4(max_x), "max_y_mil": _r4(max_y)}


def _bbox_mil_to_mm(b: dict[str, float] | None) -> dict[str, float] | None:
    if not b:
        return None
    return {
        "min_x_mm": _mil_to_mm(b["min_x_mil"]),
        "min_y_mm": _mil_to_mm(b["min_y_mil"]),
        "max_x_mm": _mil_to_mm(b["max_x_mil"]),
        "max_y_mm": _mil_to_mm(b["max_y_mil"]),
    }


def _parse_pcb_info_text(raw_text: str) -> dict[str, Any]:
    """从 getPcbInfoFile() 中文摘要文本提取板尺寸/层数/元件与焊盘统计作交叉核对。"""
    txt = raw_text or ""
    parsed: dict[str, Any] = {}
    if m := re.search(r"板子尺寸:\s*([\d.]+)\s*mil\s*x\s*([\d.]+)\s*mil", txt):
        parsed["width_mil"], parsed["height_mil"] = float(m.group(1)), float(m.group(2))
    if m := re.search(r"铜箔层\s*(\d+)", txt):
        parsed["copper_layers"] = int(m.group(1))
    if m := re.search(r"元件:\s*总计\s*(\d+)", txt):
        parsed["component_count"] = int(m.group(1))
    if m := re.search(r"顶面表贴\s*(\d+)", txt):
        parsed["top_smd_pads"] = int(m.group(1))
    if m := re.search(r"底面表贴\s*(\d+)", txt):
        parsed["bottom_smd_pads"] = int(m.group(1))
    if m := re.search(r"金属化孔\s*(\d+)", txt):
        parsed["th_pads"] = int(m.group(1))
    if m := re.search(r"过孔:\s*总计\s*(\d+)", txt):
        parsed["via_count"] = int(m.group(1))
    return {"raw_text": txt, "parsed": parsed}


def _build_board_outline(polylines: list[dict[str, Any]], lines: list[dict[str, Any]], arcs: list[dict[str, Any]]) -> dict[str, Any]:
    """合并 Layer 11 折线/直线/圆弧，扣除半线宽得出净板框 bbox 与长宽面积。"""
    norm_polys: list[dict[str, Any]] = []
    min_x = min_y = float("inf")
    max_x = max_y = float("-inf")
    lw_deduct = 0.0

    for pl in polylines:
        lw = float(pl.get("line_width_mil") or 0.0)
        b = pl.get("bbox_raw_mil")
        norm_polys.append({
            "primitive_id": pl.get("primitive_id"),
            "layer": 11,
            "line_width_mil": _r4(lw),
            "line_width_mm": _mil_to_mm(lw),
            "raw_source": pl.get("raw_source"),
            "raw_source_bbox_verified": bool(pl.get("raw_source_bbox_verified", False)),
            "c1_single_get_probed": bool(pl.get("c1_single_get_probed", False)),
            "c1_single_get_fixed": bool(pl.get("c1_single_get_fixed", False)),
            "bbox_raw_mil": b,
        })
        if isinstance(b, dict):
            min_x = min(min_x, float(b["min_x_mil"]))
            min_y = min(min_y, float(b["min_y_mil"]))
            max_x = max(max_x, float(b["max_x_mil"]))
            max_y = max(max_y, float(b["max_y_mil"]))
            lw_deduct = max(lw_deduct, lw)

    for seg in [*lines, *arcs]:
        for xk, yk in (("start_x_mil", "start_y_mil"), ("end_x_mil", "end_y_mil")):
            xv, yv = seg.get(xk), seg.get(yk)
            if xv is not None and yv is not None:
                min_x = min(min_x, float(xv))
                max_x = max(max_x, float(xv))
                min_y = min(min_y, float(yv))
                max_y = max(max_y, float(yv))

    if math.isfinite(min_x) and math.isfinite(max_x):
        half = lw_deduct / 2.0 if norm_polys and not lines and not arcs else 0.0
        bbox_net_mil = {
            "min_x_mil": _r4(min_x + half),
            "min_y_mil": _r4(min_y + half),
            "max_x_mil": _r4(max_x - half),
            "max_y_mil": _r4(max_y - half),
        }
        w_mil = max(0.0, _r4(bbox_net_mil["max_x_mil"] - bbox_net_mil["min_x_mil"]))
        h_mil = max(0.0, _r4(bbox_net_mil["max_y_mil"] - bbox_net_mil["min_y_mil"]))
        w_mm = _mil_to_mm(w_mil) or 0.0
        h_mm = _mil_to_mm(h_mil) or 0.0
        area_cm2 = _r4((w_mm * h_mm) / 100.0)
    else:
        bbox_net_mil = None
        w_mil = h_mil = w_mm = h_mm = area_cm2 = 0.0

    return {
        "polylines": norm_polys,
        "lines": lines,
        "arcs": arcs,
        "bbox_net_mil": bbox_net_mil,
        "bbox_net_mm": _bbox_mil_to_mm(bbox_net_mil),
        "width_mil": w_mil,
        "height_mil": h_mil,
        "width_mm": w_mm,
        "height_mm": h_mm,
        "area_cm2": area_cm2,
    }


class SandboxSession:
    """纯英文沙盒 + 串行锁 + RAII 无头会话管理器（零泄漏、原工程 SHA-256 不变、不碰用户窗口）。"""

    def __init__(
        self,
        cli: LcedaCli,
        project_path: str | Path,
        *,
        sandbox_root: str | Path = DEFAULT_SANDBOX_ROOT,
        keep_sandbox: bool = False,
        no_autosandbox: bool = False,
        simulate_user_session: bool = False,
    ) -> None:
        self.cli = cli
        self.no_autosandbox = no_autosandbox
        self.simulate_user_session = simulate_user_session
        if no_autosandbox:
            # TC-08c: --no-autosandbox 遇中文/空格路径必须在任何 CLI 或拷贝动作前直接拒跑
            check_safe_path(project_path)
        self.source_project = check_project_path(project_path, require_safe_path=no_autosandbox)
        try:
            check_safe_path(self.source_project.name)
        except LcedaCliError as exc:
            raise LcedaCliError(
                "ERR_NON_ASCII_PATH",
                f".eprj3 文件名含中文/非 ASCII 或空格，请先重命名为纯英文无空格文件名: {self.source_project.name}",
            ) from exc
        self.sandbox_root = check_safe_path(sandbox_root).resolve()
        self.keep_sandbox = keep_sandbox
        self.lock_file = self.sandbox_root / ".lceda_sandbox.lock"
        self._lock_acquired = False
        self.run_dir: Path | None = None
        self.sandbox_project: Path | None = None
        self.session_id: str | None = None
        self.sha256_before: dict[str, str] = {}

    def _check_user_conflict(self) -> None:
        if self.simulate_user_session:
            raise LcedaCliError(
                "ERR_EDITOR_CONCURRENT_LOCK",
                f"检测到模拟用户窗口并发锁 (origin:user)，已停手且绝不关闭用户窗口: {self.source_project}",
            )
        target_file = os.path.normcase(str(self.source_project))
        target_dir = os.path.normcase(str(self.source_project.parent))
        for s in self.cli.session_list():
            if s.get("origin") == "user" and s.get("path"):
                sess_path = os.path.normcase(os.path.abspath(s["path"]))
                if sess_path in (target_file, target_dir):
                    raise LcedaCliError("ERR_EDITOR_CONCURRENT_LOCK", f"用户窗口正打开同一工程，已停手: {self.source_project}")

    def _acquire_lock(self) -> None:
        self.sandbox_root.mkdir(parents=True, exist_ok=True)
        try:
            fd = os.open(str(self.lock_file), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError as exc:
            raise LcedaCliError("ERR_SANDBOX_LOCKED", f"沙盒串行锁已被占用: {self.lock_file}") from exc
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps({"pid": os.getpid(), "project": str(self.source_project)}, ensure_ascii=False))
        self._lock_acquired = True

    def __enter__(self) -> "SandboxSession":
        self._check_user_conflict()
        self._acquire_lock()
        try:
            self.sha256_before = compute_dir_sha256(self.source_project.parent)
            self.run_dir = self.sandbox_root / f"run_{uuid.uuid4().hex[:8]}"
            shutil.copytree(self.source_project.parent, self.run_dir / "project")
            self.sandbox_project = check_safe_path(self.run_dir / "project" / self.source_project.name)
            val = self.cli._run_value(["open", "--path", str(self.sandbox_project), "--headless", "true"], "ERR_OPEN_FAILED", timeout=60)
            self.session_id = (val or {}).get("sessionId")
            if not self.session_id:
                raise LcedaCliError("ERR_OPEN_FAILED", "open 未返回 sessionId", val)
            self.invoke_js(_JS_PROJECT_READY, timeout_ms=45000)
            return self
        except Exception:
            self._cleanup()
            raise

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self._cleanup()

    def _close_own_session(self) -> None:
        """仅对本次自建 CLI 会话执行 close --destroy + abort 双步清理，绝不触碰 origin:user。"""
        if not self.session_id:
            return
        sid, self.session_id = self.session_id, None
        for cmd in (["session", "close", "--session", sid, "--destroy"], ["session", "abort", "--session", sid]):
            try:
                self.cli.run(cmd, timeout=30)
            except LcedaCliError:
                pass

    def _cleanup(self) -> None:
        """无条件释放本次自建 CLI 会话（close --destroy + abort）、沙盒副本与串行锁。"""
        try:
            self._close_own_session()
        finally:
            if self.run_dir and not self.keep_sandbox:
                shutil.rmtree(self.run_dir, ignore_errors=True)
            if self._lock_acquired:
                self._lock_acquired = False
                self.lock_file.unlink(missing_ok=True)

    def _invoke_js_on_session(
        self,
        session_id: str,
        js_code: str,
        *,
        timeout_ms: int = 60000,
        file_redirect: bool = False,
        _guard_mode: str = "readonly",
        close_own_on_timeout: bool = True,
    ) -> Any:
        if _guard_mode == "template_recheck":
            assert_js_sandbox_template_recheck_only(js_code)
        else:
            assert_js_pcb_readonly(js_code)
        if not session_id or not self.run_dir:
            raise LcedaCliError("ERR_NO_SESSION", "沙盒会话未打开")
        js_file = self.run_dir / f"inv_{uuid.uuid4().hex[:6]}.js"
        js_file.write_text(js_code, encoding="utf-8")
        try:
            res = self.cli.run(
                ["invoke", "--session", session_id, "--code-file", str(js_file), "--timeout", str(timeout_ms)],
                timeout=max(30, timeout_ms // 1000 + 30),
                file_redirect=file_redirect,
            )
        except LcedaCliError as exc:
            if exc.code == "ERR_CLI_TIMEOUT" and close_own_on_timeout:
                self._close_own_session()
            raise
        finally:
            js_file.unlink(missing_ok=True)
        if res.returncode != 0 or not res.data or not res.data.get("ok"):
            err_obj = (res.data or {}).get("error") or {}
            err_code_raw = str(err_obj.get("code") or "")
            err_msg = err_obj.get("message") or res.stderr or "invoke failed"
            if err_code_raw == "REQUEST_TIMEOUT":
                if close_own_on_timeout:
                    self._close_own_session()
                raise LcedaCliError("ERR_CLI_TIMEOUT", err_msg, res.data)
            for known in ("ERR_RESERVED_KEY_FORBIDDEN", "ERR_WRITE_BARRIER_FAILED", "ERR_POST_VERIFY_REGRESSION", "ERR_PROJECT_NOT_READY"):
                if known in err_msg:
                    raise LcedaCliError(known, err_msg, res.data)
            raise LcedaCliError("ERR_INVOKE_FAILED", err_msg, res.data)
        return res.data.get("value")

    def invoke_js(self, js_code: str, *, timeout_ms: int = 60000, file_redirect: bool = False, _guard_mode: str = "readonly") -> Any:
        """通过临时 --code-file 执行 JS 并返回 value（默认强制经过 PCB 物理只读静态守卫）。"""
        if not self.session_id:
            raise LcedaCliError("ERR_NO_SESSION", "沙盒会话未打开")
        return self._invoke_js_on_session(
            self.session_id,
            js_code,
            timeout_ms=timeout_ms,
            file_redirect=file_redirect,
            _guard_mode=_guard_mode,
            close_own_on_timeout=True,
        )

    def _close_ephemeral_session(self, sid: str | None) -> None:
        if not sid:
            return
        for cmd in (["session", "close", "--session", sid, "--destroy"], ["session", "abort", "--session", sid]):
            try:
                self.cli.run(cmd, timeout=30)
            except LcedaCliError:
                pass

    def invoke_js_template(
        self,
        template_name: str,
        payload: dict[str, Any] | None = None,
        *,
        timeout_ms: int = 120000,
        file_redirect: bool = True,
        _guard_mode: str = "readonly",
    ) -> Any:
        """拼接 _barrier_prelude.js + 指定模板并内联 __PAYLOAD__ 执行（防 32KB 命令行溢出）。"""
        prelude = (JS_DIR / "_barrier_prelude.js").read_text(encoding="utf-8")
        body = (JS_DIR / template_name).read_text(encoding="utf-8")
        injected = f"const __PAYLOAD__ = {json.dumps(payload or {}, ensure_ascii=False)};\n\n{prelude}\n\n{body}"
        return self.invoke_js(injected, timeout_ms=timeout_ms, file_redirect=file_redirect, _guard_mode=_guard_mode)

    @staticmethod
    def _js_open_doc(kind: str, index: int) -> str:
        api = "eda.dmt_Schematic.getAllSchematicPagesInfo()" if kind == "sch" else "eda.dmt_Pcb.getAllPcbsInfo()"
        return (
            f"const docs = await {api};\n"
            f"if (!docs || !docs.length) throw new Error('未找到 {kind} 文档');\n"
            f"const id = (docs[{int(index)}] || docs[0]).uuid;\n"
            "const tab = await eda.dmt_EditorControl.openDocument(id);\n"
            "await eda.dmt_EditorControl.waitForDocumentReady(tab || id, 30000);\n"
        )

    def export_sch_netlist(self, sheet_index: int = 0) -> str:
        """导出原理图 Protel2 网表（eda.sch_ManufactureData.getNetlistFile）。"""
        js = self._js_open_doc("sch", sheet_index) + "const f = await eda.sch_ManufactureData.getNetlistFile('net', 'Protel2');\nif (!f) throw new Error('getNetlistFile 返回空');\nreturn await f.text();"
        return str(self.invoke_js(js, timeout_ms=60000, file_redirect=True))

    def export_pcb_netlist(self, pcb_index: int = 0) -> str:
        """导出 PCB Protel2 网表（eda.pcb_Net.getNetlist）。"""
        js = self._js_open_doc("pcb", pcb_index) + "const nl = await eda.pcb_Net.getNetlist('Protel2');\nif (typeof nl !== 'string' || !nl.trim()) throw new Error('pcb_Net.getNetlist 返回空');\nreturn nl;"
        return str(self.invoke_js(js, timeout_ms=60000, file_redirect=True))

    def export_bom(self, sheet_index: int = 0) -> list[dict[str, str]]:
        """导出默认 CSV BOM 并解码 UTF-16LE BOM + Tab TSV 为 Python 字典列表。"""
        js = self._js_open_doc("sch", sheet_index) + (
            "const f = await eda.sch_ManufactureData.getBomFile('bom', 'csv');\n"
            "if (!f) throw new Error('getBomFile 返回空');\n"
            "const b = new Uint8Array(await f.arrayBuffer());\n"
            "let s = ''; for (let i = 0; i < b.length; i += 8192) s += String.fromCharCode(...b.subarray(i, i + 8192));\n"
            "return { name: f.name, base64: btoa(s) };"
        )
        return parse_bom_tsv(base64.b64decode(self.invoke_js(js, timeout_ms=60000, file_redirect=True)["base64"]))

    def collect_sch_snapshot(self, *, save_artifacts_dir: Path | None = None) -> dict[str, Any]:
        """单次只读采集原理图多图页完整快照，返回符合 Schema 1.0.0 的 sch_snapshot.json 字典。"""
        assert self.sandbox_project is not None and self.run_dir is not None
        raw = self.invoke_js_template(
            "collect_sch_snapshot.js",
            {"sandbox_eprj3": str(self.sandbox_project)},
            timeout_ms=90000,
            file_redirect=True,
        )

        # 用沙盒磁盘实际 .esch2 路径校准 pages[].esch2_relpath
        sb_dir = self.sandbox_project.parent
        disk_esch2 = sorted(fp.relative_to(sb_dir).as_posix() for fp in sb_dir.rglob("*.esch2"))
        pages = list(raw.get("pages") or [])
        for idx, pg in enumerate(pages):
            cand = str(pg.get("esch2_relpath") or "")
            if cand not in disk_esch2:
                matched = next((d for d in disk_esch2 if d.endswith(f"/{pg.get('page_name')}.esch2")), None)
                pg["esch2_relpath"] = matched or (disk_esch2[idx] if idx < len(disk_esch2) else cand)

        netlist_raw = str(raw.get("netlist_raw") or "")
        bom_tsv_raw = str(raw.get("bom_tsv_raw") or "")
        netlist_parsed = parse_protel2_netlist(netlist_raw)
        netlist_parsed["source_api"] = str(raw.get("netlist_source_api") or "sch_ManufactureData.getNetlistFile")
        netlist_parsed["raw_file"] = "sch_netlist.net"

        art_dir = Path(save_artifacts_dir) if save_artifacts_dir else self.run_dir
        art_dir.mkdir(parents=True, exist_ok=True)
        if netlist_raw:
            (art_dir / "sch_netlist.net").write_text(netlist_raw, encoding="utf-8")
        if bom_tsv_raw:
            (art_dir / "sch_bom.tsv").write_text(bom_tsv_raw, encoding="utf-8")

        bom_rows = _normalize_bom_rows(parse_bom_tsv(bom_tsv_raw)) if bom_tsv_raw.strip() else []
        native_drc = normalize_sch_drc(raw.get("native_drc_raw"))

        # 记录基线 format validate（宽松 + 严格指纹）
        lenient_res = self.cli.validate_project_sources(sb_dir, lenient=True)
        strict_res = self.cli.validate_project_sources(sb_dir, lenient=False)
        baseline_files: dict[str, dict[str, Any]] = {}
        for rel in sorted(set(lenient_res["files"].keys()) | set(strict_res["files"].keys())):
            l_info = lenient_res["files"].get(rel) or {}
            s_info = strict_res["files"].get(rel) or {}
            baseline_files[rel] = {
                "lenient_ok": bool(l_info.get("ok", True)),
                "strict_ok": bool(s_info.get("ok", False)),
                "strict_error_count": int(s_info.get("error_count", 0)),
                "strict_warning_count": int(s_info.get("warning_count", 0)),
                "error_fingerprints": s_info.get("error_fingerprints") or {},
            }

        proj_info = raw.get("project_info") or {}
        return {
            "schema_version": "1.0.0",
            "metadata": {
                "project_name": str(proj_info.get("name") or self.source_project.stem),
                "project_id": str(proj_info.get("uuid") or ""),
                "original_eprj3": self.source_project.as_posix(),
                "sandbox_eprj3": self.sandbox_project.as_posix(),
                "eda_version": str(raw.get("eda_version") or ""),
                "sys_lib_uuid": str(raw.get("sys_lib_uuid") or "0819f05c4eef4c71ace90d822a990e87"),
                "is_half_offline_mode": bool(raw.get("is_half_offline_mode", True)),
                "is_offline_mode": bool(raw.get("is_offline_mode", False)),
                "collected_at": _utc_now_iso(),
                "page_count": len(pages),
                "timings": raw.get("timings") or {},
            },
            "pages": pages,
            "components": list(raw.get("components") or []),
            "wires": list(raw.get("wires") or []),
            "net_labels": list(raw.get("net_labels") or []),
            "bom_rows": bom_rows,
            "netlist": netlist_parsed,
            "native_drc": native_drc,
            "format_baseline": {"files": baseline_files},
        }

    def recheck_pcb_with_matching_template(
        self,
        active_copper_count: int,
        original_template_name: str,
        original_drc: dict[str, Any],
        *,
        pcb_index: int = 0,
    ) -> dict[str, Any]:
        """在独立一次性临时沙盒副本中自动切换对应铜层数的嘉立创工艺模板并复跑原生 DRC。

        实测 V4.1.126 .eprj3 双向同步会在 overwriteCurrentRuleConfiguration() 时向当前打开的 .epcb2 追加 RULE 记录，
        因此本方法绝不在主沙盒会话内覆写规则，而是克隆一次性 throwaway 副本（跑完即 close --destroy + abort 并删除），
        确保主沙盒（供后续 fix 交付）与用户原工程的 .epcb2 SHA-256 双双 100% 不变！
        """
        assert self.sandbox_project is not None and self.run_dir is not None
        sb_dir = self.sandbox_project.parent
        epcb_sha_before = {
            fp.relative_to(sb_dir).as_posix(): hashlib.sha256(fp.read_bytes()).hexdigest()
            for fp in sorted(sb_dir.rglob("*.epcb2"))
        }
        orig_total = int((original_drc or {}).get("total_count") or len((original_drc or {}).get("violations") or []))

        scratch_dir = self.run_dir / f"tpl_recheck_{uuid.uuid4().hex[:6]}"
        tmp_sid: str | None = None
        try:
            shutil.copytree(sb_dir, scratch_dir)
            scratch_eprj3 = check_safe_path(scratch_dir / self.source_project.name)
            val = self.cli._run_value(
                ["open", "--path", str(scratch_eprj3), "--headless", "true"],
                "ERR_OPEN_FAILED",
                timeout=60,
            )
            tmp_sid = (val or {}).get("sessionId")
            if not tmp_sid:
                raise LcedaCliError("ERR_OPEN_FAILED", "模板复跑临时会话 open 未返回 sessionId", val)

            prelude = (JS_DIR / "_barrier_prelude.js").read_text(encoding="utf-8")
            body = (JS_DIR / "recheck_pcb_template.js").read_text(encoding="utf-8")
            payload = {
                "sandbox_eprj3": str(scratch_eprj3),
                "pcb_index": pcb_index,
                "active_copper_count": int(active_copper_count),
                "original_template_name": str(original_template_name or ""),
            }
            injected = f"const __PAYLOAD__ = {json.dumps(payload, ensure_ascii=False)};\n\n{prelude}\n\n{body}"
            raw = self._invoke_js_on_session(
                tmp_sid,
                injected,
                timeout_ms=90000,
                file_redirect=True,
                _guard_mode="template_recheck",
                close_own_on_timeout=False,
            )
        except LcedaCliError as exc:
            if exc.code == "ERR_PCB_WRITE_FORBIDDEN":
                raise
            epcb_sha_after = {
                fp.relative_to(sb_dir).as_posix(): hashlib.sha256(fp.read_bytes()).hexdigest()
                for fp in sorted(sb_dir.rglob("*.epcb2"))
            }
            return {
                "triggered": True,
                "original_template_name": str(original_template_name or ""),
                "matched_template_name": None,
                "available_templates": [],
                "recheck_executed": False,
                "recheck_error": exc.message,
                "sandbox_epcb2_unchanged": epcb_sha_after == epcb_sha_before,
                "original_drc_total": orig_total,
                "recheck_drc": None,
                "delta_new_count": 0,
                "delta_resolved_count": 0,
                "new_violations": [],
                "resolved_violations": [],
            }
        finally:
            self._close_ephemeral_session(tmp_sid)
            shutil.rmtree(scratch_dir, ignore_errors=True)

        epcb_sha_after = {
            fp.relative_to(sb_dir).as_posix(): hashlib.sha256(fp.read_bytes()).hexdigest()
            for fp in sorted(sb_dir.rglob("*.epcb2"))
        }
        epcb_unchanged = epcb_sha_after == epcb_sha_before

        raw = raw if isinstance(raw, dict) else {}
        executed = bool(raw.get("recheck_executed"))
        recheck_drc: dict[str, Any] | None = None
        new_viols: list[dict[str, Any]] = []
        resolved_viols: list[dict[str, Any]] = []
        if executed and raw.get("recheck_drc_raw") is not None:
            drc_mode = str(raw.get("recheck_drc_mode") or "")
            drc_source = str(
                raw.get("recheck_drc_source")
                or ("pcb_Drc.check_fallback" if drc_mode == "fallback" else "pcb_Drc.checkDetailed")
            )
            recheck_drc = normalize_pcb_drc(raw.get("recheck_drc_raw"), drc_source)
            new_viols, resolved_viols = _diff_pcb_violations(original_drc or {}, recheck_drc)

        return {
            "triggered": True,
            "original_template_name": str(original_template_name or ""),
            "matched_template_name": raw.get("matched_template_name"),
            "available_templates": [str(t) for t in (raw.get("available_templates") or []) if t],
            "recheck_executed": executed,
            "recheck_error": raw.get("recheck_error"),
            "sandbox_epcb2_unchanged": epcb_unchanged,
            "original_drc_total": orig_total,
            "recheck_drc": recheck_drc,
            "delta_new_count": len(new_viols),
            "delta_resolved_count": len(resolved_viols),
            "new_violations": new_viols,
            "resolved_violations": resolved_viols,
        }

    def collect_pcb_snapshot(
        self,
        *,
        pcb_index: int = 0,
        save_artifacts_dir: Path | None = None,
        auto_recheck_template: bool = True,
    ) -> dict[str, Any]:
        """单次 100% 只读采集 PCB 全量快照（层数模板错配时默认触发沙盒内存复跑），返回 Schema 1.0.0 字典。"""
        assert self.sandbox_project is not None and self.run_dir is not None
        raw = self.invoke_js_template(
            "collect_pcb_snapshot.js",
            {"sandbox_eprj3": str(self.sandbox_project), "pcb_index": pcb_index},
            timeout_ms=120000,
            file_redirect=True,
        )
        proj_info = raw.get("project_info") or {}
        if not raw.get("has_pcb"):
            return {
                "schema_version": "1.0.0",
                "metadata": {
                    "project_name": str(proj_info.get("name") or self.source_project.stem),
                    "pcb_uuid": None,
                    "pcb_name": None,
                    "eda_version": str(raw.get("eda_version") or ""),
                    "collected_at": _utc_now_iso(),
                    "pcb_write_ops_count": 0,
                    "has_pcb": False,
                },
            }

        active_layers = list(raw.get("active_copper_layers") or [])
        active_copper_count = len(active_layers)
        pcb_meta = raw.get("pcb_info_meta") or {}

        # 规整元器件与内嵌焊盘（显式派生 pad_count / smd_pad_count_top / smd_pad_count_bottom / th_pad_count）
        components_out: list[dict[str, Any]] = []
        for c in raw.get("components") or []:
            pads = [_normalize_pad(p) for p in (c.get("pads") or [])]
            smd_top = sum(1 for p in pads if p["is_smd"] and p["layer"] == 1)
            smd_bot = sum(1 for p in pads if p["is_smd"] and p["layer"] == 2)
            th_cnt = sum(1 for p in pads if p["hole"] is not None or p["layer"] == 12)
            bbox_mil = c.get("bbox_mil")
            bbox_src = str(c.get("bbox_source") or "eda_api")
            if bbox_mil is None and pads:
                bbox_mil = _pad_envelope_bbox(pads)
                bbox_src = "pad_envelope"
            layer = int(c.get("layer") or 1)
            x_mil = float(c.get("x_mil") or 0.0)
            y_mil = float(c.get("y_mil") or 0.0)
            raw_rot = float(c.get("raw_rotation_deg", c.get("rotation_deg") or 0.0))
            components_out.append({
                "primitive_id": str(c.get("primitive_id") or ""),
                "designator": str(c.get("designator") or ""),
                "name": str(c.get("name") or ""),
                "layer": layer,
                "side": "BOTTOM" if layer == 2 else "TOP",
                "x_mil": _r4(x_mil),
                "y_mil": _r4(y_mil),
                "x_mm": _mil_to_mm(x_mil),
                "y_mm": _mil_to_mm(y_mil),
                "rotation_deg": _norm_angle(raw_rot),
                "raw_rotation_deg": raw_rot,
                "footprint_name": str(c.get("footprint_name") or ""),
                "supplier_id": c.get("supplier_id"),
                "manufacturer_id": c.get("manufacturer_id"),
                "add_into_bom": bool(c.get("add_into_bom", False)),
                "other_property": c.get("other_property") or {},
                "bbox_source": bbox_src,
                "bbox_mil": bbox_mil,
                "pad_count": len(pads),
                "smd_pad_count_top": smd_top,
                "smd_pad_count_bottom": smd_bot,
                "th_pad_count": th_cnt,
                "pads": pads,
            })

        standalone_pads = [_normalize_pad(p) for p in (raw.get("standalone_pads") or [])]

        copper_lines = [
            {**ln, "line_width_mm": _mil_to_mm(ln.get("line_width_mil"))}
            for ln in (raw.get("copper_lines") or [])
        ]
        copper_arcs = [
            {**arc, "line_width_mm": _mil_to_mm(arc.get("line_width_mil"))}
            for arc in (raw.get("copper_arcs") or [])
        ]
        copper_polylines = [
            {
                "primitive_id": pl.get("primitive_id"),
                "net": pl.get("net") or "",
                "layer": pl.get("layer"),
                "raw_source": pl.get("raw_source"),
                "line_width_mil": pl.get("line_width_mil"),
                "line_width_mm": _mil_to_mm(pl.get("line_width_mil")),
                "bbox_mil": pl.get("bbox_raw_mil"),
            }
            for pl in (raw.get("copper_polylines") or [])
        ]

        vias_out: list[dict[str, Any]] = []
        for v in raw.get("vias") or []:
            x_mil = float(v.get("x_mil") or 0.0)
            y_mil = float(v.get("y_mil") or 0.0)
            hole_mil = float(v.get("hole_diameter_mil") or 0.0)
            dia_mil = float(v.get("diameter_mil") or 0.0)
            ring_mil = _r4((dia_mil - hole_mil) / 2.0)
            vias_out.append({
                "primitive_id": str(v.get("primitive_id") or ""),
                "net": str(v.get("net") or ""),
                "x_mil": _r4(x_mil),
                "y_mil": _r4(y_mil),
                "x_mm": _mil_to_mm(x_mil),
                "y_mm": _mil_to_mm(y_mil),
                "hole_diameter_mil": _r4(hole_mil),
                "hole_diameter_mm": _mil_to_mm(hole_mil),
                "diameter_mil": _r4(dia_mil),
                "diameter_mm": _mil_to_mm(dia_mil),
                "annular_ring_mil": ring_mil,
                "annular_ring_mm": _mil_to_mm(ring_mil),
                "via_type": v.get("via_type"),
                "blind_via_name": v.get("blind_via_name"),
                "solder_mask_expansion_mil": v.get("solder_mask_expansion_mil"),
            })

        # 丝印补双单位
        silk_raw = raw.get("silkscreen") or {}

        def _enrich_silk(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
            res = []
            for it in items:
                b = it.get("bbox_mil")
                res.append({
                    **it,
                    "font_size_mm": _mil_to_mm(it.get("font_size_mil")),
                    "line_width_mm": _mil_to_mm(it.get("line_width_mil")),
                    "bbox_mm": _bbox_mil_to_mm(b),
                })
            return res

        silkscreen_out = {
            "designator_visibility_map": silk_raw.get("designator_visibility_map") or {},
            "attributes_visible": _enrich_silk(silk_raw.get("attributes_visible") or []),
            "strings": _enrich_silk(silk_raw.get("strings") or []),
        }

        # 飞线补双单位
        rat_raw = raw.get("ratlines") or {}
        rat_items_out = [
            {
                **it,
                "start_x_mm": _mil_to_mm(it.get("start_x_mil")),
                "start_y_mm": _mil_to_mm(it.get("start_y_mil")),
                "end_x_mm": _mil_to_mm(it.get("end_x_mil")),
                "end_y_mm": _mil_to_mm(it.get("end_y_mil")),
                "length_mm": _mil_to_mm(it.get("length_mil")),
            }
            for it in (rat_raw.get("items") or [])
        ]

        nets_out = [
            {"net": str(n.get("net") or ""), "length_mil": _r4(float(n.get("length_mil") or 0.0)), "length_mm": _mil_to_mm(n.get("length_mil"))}
            for n in (raw.get("nets") or [])
        ]

        pcb_nl_raw = str(raw.get("netlist_raw") or "")
        pcb_nl_parsed = parse_protel2_netlist(pcb_nl_raw)
        pcb_nl_parsed["source_api"] = "pcb_Net.getNetlist"
        pcb_nl_parsed["raw_file"] = "pcb_netlist.net"

        art_dir = Path(save_artifacts_dir) if save_artifacts_dir else self.run_dir
        art_dir.mkdir(parents=True, exist_ok=True)
        if pcb_nl_raw:
            (art_dir / "pcb_netlist.net").write_text(pcb_nl_raw, encoding="utf-8")

        eda_rule_cfg = _parse_eda_rule_config(
            raw.get("rule_config_name"),
            raw.get("rule_config_raw"),
            active_copper_count,
            available_templates=raw.get("available_templates"),
        )
        native_drc = normalize_pcb_drc(raw.get("native_drc_raw"), str(raw.get("native_drc_source") or "pcb_Drc.checkDetailed"))

        if eda_rule_cfg["layer_count_mismatch_warning"] and auto_recheck_template:
            template_recheck = self.recheck_pcb_with_matching_template(
                active_copper_count,
                eda_rule_cfg["config_name"],
                native_drc,
                pcb_index=pcb_index,
            )
            if template_recheck.get("available_templates") and not eda_rule_cfg["available_templates"]:
                eda_rule_cfg["available_templates"] = list(template_recheck["available_templates"])
        else:
            template_recheck = {
                "triggered": False,
                "original_template_name": eda_rule_cfg["config_name"],
                "matched_template_name": None,
                "available_templates": list(eda_rule_cfg["available_templates"]),
                "recheck_executed": False,
                "recheck_error": None,
                "sandbox_epcb2_unchanged": True,
                "original_drc_total": native_drc["total_count"],
                "recheck_drc": None,
                "delta_new_count": 0,
                "delta_resolved_count": 0,
                "new_violations": [],
                "resolved_violations": [],
            }

        return {
            "schema_version": "1.0.0",
            "metadata": {
                "project_name": str(proj_info.get("name") or self.source_project.stem),
                "pcb_uuid": str(pcb_meta.get("uuid") or ""),
                "pcb_name": str(pcb_meta.get("name") or "PCB1"),
                "eda_version": str(raw.get("eda_version") or ""),
                "collected_at": _utc_now_iso(),
                "pcb_write_ops_count": 0,
                "timings": raw.get("timings") or {},
            },
            "layers": {
                "all_layer_count": int(raw.get("all_layer_count") or 0),
                "active_copper_count": active_copper_count,
                "active_copper_ids": [ly["id"] for ly in active_layers],
                "active_copper_layers": active_layers,
            },
            "stackup": _parse_stackup(raw.get("stackup_raw"), active_copper_count),
            "eda_rule_config": eda_rule_cfg,
            "high_speed_features": raw.get("high_speed_features") or {"differential_pairs": [], "equal_length_groups": [], "net_classes": [], "net_rules_count": 0},
            "board_outline": _build_board_outline(raw.get("outline_polylines") or [], raw.get("outline_lines") or [], raw.get("outline_arcs") or []),
            "components": components_out,
            "standalone_pads": standalone_pads,
            "copper_lines": copper_lines,
            "copper_arcs": copper_arcs,
            "copper_polylines": copper_polylines,
            "vias": vias_out,
            "pours": list(raw.get("pours") or []),
            "poured_regions": list(raw.get("poured_regions") or []),
            "regions": list(raw.get("regions") or []),
            "fills": list(raw.get("fills") or []),
            "silkscreen": silkscreen_out,
            "ratlines": {"total": int(rat_raw.get("total") or len(rat_items_out)), "truncated": bool(rat_raw.get("truncated", False)), "items": rat_items_out},
            "nets": nets_out,
            "netlist": pcb_nl_parsed,
            "pcb_info": _parse_pcb_info_text(str(raw.get("pcb_info_raw") or "")),
            "native_drc": native_drc,
            "template_recheck": template_recheck,
        }

    def apply_sch_fix_plan(
        self,
        fix_plan: dict[str, Any],
        *,
        baseline_format: dict[str, Any],
        baseline_sch_drc: dict[str, Any],
        baseline_netlist: dict[str, Any],
        output_dir: Path | None = None,
    ) -> dict[str, Any]:
        """原理图两阶段白名单安全回写 + 三重后置验证门禁 + 非故障网表守恒 + 失败零污染自动回滚。"""
        assert self.sandbox_project is not None and self.run_dir is not None
        validate_fix_plan_whitelist(fix_plan)

        actions = list(fix_plan.get("actions") or [])
        rejected_work_orders = list(fix_plan.get("rejected_work_orders") or [])
        if not actions:
            return {
                "applied_actions": [],
                "rejected_work_orders": rejected_work_orders,
                "rolled_back": False,
                "rollback_reason": None,
                "output_project_dir": None,
                "diff_files": [],
                "post_verify": {
                    "persist_ready_ok": True,
                    "docs_consistent_ok": True,
                    "docs_consistent_ms": 0,
                    "format_validate_lenient_ok": True,
                    "format_validate_delta_new_errors": 0,
                    "sch_drc_delta_new_errors": 0,
                    "sch_drc_delta_new_warns": 0,
                    "non_fault_nets_unchanged_ok": True,
                    "unexpected_net_diffs": [],
                },
            }

        sb_proj_dir = self.sandbox_project.parent
        backup_dir = self.run_dir / "backup_pre_fix"
        if backup_dir.exists():
            shutil.rmtree(backup_dir)
        shutil.copytree(sb_proj_dir, backup_dir)

        epcb_sha_before = {fp.relative_to(sb_proj_dir).as_posix(): hashlib.sha256(fp.read_bytes()).hexdigest() for fp in sorted(sb_proj_dir.rglob("*.epcb2"))}

        def _rollback(reason: str, err_code: str, post_verify: dict[str, Any] | None = None) -> None:
            self._close_own_session()
            shutil.rmtree(sb_proj_dir, ignore_errors=True)
            shutil.copytree(backup_dir, sb_proj_dir)
            summary = {
                "applied_actions": [],
                "rejected_work_orders": rejected_work_orders,
                "rolled_back": True,
                "rollback_reason": reason,
                "output_project_dir": None,
                "diff_files": [],
                "post_verify": post_verify or {},
            }
            raise LcedaCliError(err_code, f"原理图写回已自动零污染回滚: {reason}", summary)

        try:
            js_res = self.invoke_js_template(
                "apply_sch_fix.js",
                {"sandbox_eprj3": str(self.sandbox_project), "fix_plan": fix_plan},
                timeout_ms=150000,
                file_redirect=True,
            )
        except LcedaCliError as exc:
            err_code = exc.code if exc.code in ("ERR_RESERVED_KEY_FORBIDDEN", "ERR_PCB_WRITE_FORBIDDEN", "ERR_WRITE_BARRIER_FAILED", "ERR_CLI_TIMEOUT") else "ERR_WRITE_BARRIER_FAILED"
            _rollback(exc.message, err_code)

        if not (js_res.get("persist_ready_ok") and js_res.get("docs_consistent_ok")):
            _rollback("落盘或一致性屏障未返回 ok=true", "ERR_WRITE_BARRIER_FAILED")

        # 释放会话确保磁盘 .esch2 全部刷盘后再跑离线 format validate
        self._close_own_session()

        # 后置门禁 1 & 2: 宽松格式零错 + 严格指纹基线差值 == 0
        after_lenient = self.cli.validate_project_sources(sb_proj_dir, lenient=True)
        after_strict = self.cli.validate_project_sources(sb_proj_dir, lenient=False)
        fmt_delta = compare_format_delta(baseline_format, after_strict)

        # 后置门禁 3: 原生 SCH_Drc 错误数不增（含降级白名单告警计数核验）
        drc_after = normalize_sch_drc(js_res.get("native_drc_after_raw"))
        b_counts = baseline_sch_drc.get("counts") if isinstance(baseline_sch_drc, dict) and "counts" in baseline_sch_drc else (baseline_sch_drc or {})
        b_fatal = int(b_counts.get("fatal_error", 0))
        b_err = int(b_counts.get("error", 0))
        b_warn = int(b_counts.get("warn", 0))
        a_counts = drc_after["counts"]
        delta_new_drc_errors = max(0, a_counts["fatal_error"] - b_fatal) + max(0, a_counts["error"] - b_err)
        delta_new_drc_warns = max(0, a_counts["warn"] - b_warn)

        # 后置门禁 4: 非故障网络 100% 逐脚恒等
        expected_nets: set[str] = set()
        for act in actions:
            for en in act.get("expected_net_changes") or []:
                if en:
                    expected_nets.add(str(en).strip())
        nl_after = parse_protel2_netlist(str(js_res.get("netlist_after_raw") or ""))
        nets_ok, net_diffs = compare_non_fault_netlist(baseline_netlist, nl_after, expected_nets)

        # 后置门禁 5: PCB 物理零写入核验（.epcb2 字节级恒等）
        epcb_sha_after = {fp.relative_to(sb_proj_dir).as_posix(): hashlib.sha256(fp.read_bytes()).hexdigest() for fp in sorted(sb_proj_dir.rglob("*.epcb2"))}
        pcb_unchanged = epcb_sha_after == epcb_sha_before

        post_verify = {
            "persist_ready_ok": bool(js_res.get("persist_ready_ok")),
            "docs_consistent_ok": bool(js_res.get("docs_consistent_ok")),
            "docs_consistent_ms": int(js_res.get("docs_consistent_ms") or 0),
            "format_validate_lenient_ok": bool(after_lenient["ok"]),
            "format_validate_delta_new_errors": int(fmt_delta["delta_new_errors"]),
            "sch_drc_delta_new_errors": delta_new_drc_errors,
            "sch_drc_delta_new_warns": delta_new_drc_warns,
            "non_fault_nets_unchanged_ok": nets_ok,
            "unexpected_net_diffs": net_diffs,
            "pcb_epcb2_unchanged_ok": pcb_unchanged,
        }

        if not pcb_unchanged:
            _rollback("检测到 .epcb2 发生非预期变更（违反 PCB 只读铁律）", "ERR_PCB_WRITE_FORBIDDEN", post_verify)
        if not after_lenient["ok"] or fmt_delta["delta_new_errors"] > 0:
            _rollback(f"写后 format validate 回归: lenient_ok={after_lenient['ok']}, delta_new_errors={fmt_delta['delta_new_errors']}", "ERR_POST_VERIFY_REGRESSION", post_verify)
        if delta_new_drc_errors > 0:
            _rollback(f"写后原生 SCH_Drc 新增 {delta_new_drc_errors} 条 error/fatalError", "ERR_POST_VERIFY_REGRESSION", post_verify)
        if not nets_ok:
            _rollback(f"写后非故障网络发生非预期变更: {net_diffs[:5]}", "ERR_POST_VERIFY_REGRESSION", post_verify)

        # 生成可读 Unified Diff 并交付至隔离输出目录（绝不原地覆写原工程！）
        diff_lines: list[str] = []
        for fp in sorted(sb_proj_dir.rglob("*.esch2")):
            rel = fp.relative_to(sb_proj_dir).as_posix()
            old_fp = backup_dir / rel
            old_txt = old_fp.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True) if old_fp.is_file() else []
            new_txt = fp.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)
            diff_lines.extend(difflib.unified_diff(old_txt, new_txt, fromfile=f"a/{rel}", tofile=f"b/{rel}", n=2))

        deliver_root = Path(output_dir).resolve() if output_dir else self.run_dir
        deliver_root.mkdir(parents=True, exist_ok=True)
        diff_path = deliver_root / "sch_patch.diff"
        diff_path.write_text("".join(diff_lines), encoding="utf-8")

        fixed_dir = deliver_root / "fixed_project"
        staging_dir = deliver_root / f".staging_{uuid.uuid4().hex[:6]}"
        shutil.copytree(sb_proj_dir, staging_dir)
        if fixed_dir.exists():
            shutil.rmtree(fixed_dir)
        staging_dir.rename(fixed_dir)

        return {
            "applied_actions": list(js_res.get("applied_actions") or []),
            "rejected_work_orders": rejected_work_orders,
            "rolled_back": False,
            "rollback_reason": None,
            "output_project_dir": fixed_dir.as_posix(),
            "diff_files": [diff_path.as_posix()],
            "post_verify": post_verify,
        }
