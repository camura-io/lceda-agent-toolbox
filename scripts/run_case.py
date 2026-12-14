"""模块一统一 CLI 调度器与 S0–S8 状态机（对齐 00_review_and_synthesis.md 与 #21 跨模块契约）。

用法示例：
  python scripts/run_case.py --skill drc --project C:/lceda_work/tc01a --mode audit --out-dir out/tc01a
  python scripts/run_case.py --skill drc --project C:/lceda_work/tc03 --rules drc_rules_bad.yaml --mode pcb-audit --strict-config
  python scripts/run_case.py --skill drc --project C:/lceda_work/tc02 --mode fix --out-dir out/tc02
"""

from __future__ import annotations

import argparse
import hashlib
import inspect
import json
import shutil
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# 同时支持 `python scripts/run_case.py` 与 `from scripts import run_case`
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from scripts import drc_rules_engine, report_renderer  # noqa: E402
from scripts.drc_rules_engine import RulesConfigError  # noqa: E402

TOOL_VERSION = "0.3.0"

# 权威退出码镜像表（运行时优先同步 lceda_cli.EXIT_CODES，对齐 01 §3.7）
DEFAULT_EXIT_CODES: dict[str, int] = {
    "PASS": 0,
    "DOUBT": 0,
    "FAIL": 1,
    "INCOMPLETE_RESULT": 2,
    "DOUBT_STRICT": 2,
    "RULE_FLOOR_CLAMPED": 12,
    "ERR_CONFIG_SCHEMA_INVALID": 13,
    "ERR_CLI_NOT_FOUND": 20,
    "ERR_CLI_VERSION_TOO_OLD": 21,
    "ERR_PROJECT_NOT_FOUND": 22,
    "ERR_INVALID_PROJECT": 22,
    "ERR_NON_ASCII_PATH": 23,
    "ERR_EDITOR_CONCURRENT_LOCK": 24,
    "ERR_BRIDGE_LOCK_TIMEOUT": 25,
    "ERR_SANDBOX_LOCKED": 25,
    "ERR_CLI_TIMEOUT": 26,
    "ERR_PROJECT_NOT_READY": 27,
    "ERR_CLI_EXECUTION": 28,
    "ERR_INVOKE_FAILED": 28,
    "ERR_OPEN_FAILED": 28,
    "ERR_FORMAT_CORRUPTED": 30,
    "ERR_ORIGINAL_TAMPERED": 31,
    "ERR_PCB_WRITE_FORBIDDEN": 40,
    "ERR_RESERVED_KEY_FORBIDDEN": 41,
    "ERR_WRITE_BARRIER_FAILED": 42,
    "ERR_POST_VERIFY_REGRESSION": 43,
}


def _load_cli_module() -> Any:
    from scripts import lceda_cli
    return lceda_cli


def _load_sch_module() -> Any:
    from scripts import sch_precheck_calc
    return sch_precheck_calc


def _load_pcb_module() -> Any:
    from scripts import pcb_enhanced_drc
    return pcb_enhanced_drc


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _compute_dir_sha256_safe(root: Path) -> dict[str, str]:
    if not root.is_dir():
        return {}
    base = root.resolve()
    return {
        fp.relative_to(base).as_posix(): hashlib.sha256(fp.read_bytes()).hexdigest()
        for fp in sorted(p for p in base.rglob("*") if p.is_file())
    }


def _is_ascii_no_space(raw: str) -> bool:
    return raw.isascii() and not any(ch.isspace() for ch in raw)


def _resolve_eprj3(project_arg: str) -> tuple[Path, Path]:
    """解析工程输入路径（支持 .eprj3 文件或其所在目录），返回 (eprj3_path, project_dir)。"""
    p = Path(project_arg)
    if p.is_dir():
        found = sorted(p.glob("*.eprj3"))
        if not found:
            raise FileNotFoundError(f"目录下未找到 .eprj3 工程文件: {p}")
        eprj3 = found[0].resolve()
    elif p.is_file():
        if p.suffix.lower() != ".eprj3":
            raise FileNotFoundError(f"仅支持 .eprj3 工程文件或包含它的目录: {p}")
        eprj3 = p.resolve()
    else:
        raise FileNotFoundError(f"工程路径不存在: {p}")

    # 校验 .eprj3 为合法 JSON 索引
    try:
        idx = json.loads(eprj3.read_text(encoding="utf-8"))
        if not isinstance(idx, dict):
            raise ValueError("top-level not object")
    except Exception as exc:
        raise FileNotFoundError(f".eprj3 索引文件损坏或非合法 JSON: {eprj3} ({exc})") from exc
    return eprj3, eprj3.parent


def _exit_code_for(code: str, cli_mod: Any | None = None) -> int:
    if cli_mod is not None and hasattr(cli_mod, "EXIT_CODES"):
        mapping = getattr(cli_mod, "EXIT_CODES")
        if code in mapping:
            return int(mapping[code])
    return int(DEFAULT_EXIT_CODES.get(code, 28))


def _new_base_report(run_id: str, mode: str, project_arg: str, rules_arg: str | None, strict_config: bool) -> dict[str, Any]:
    return {
        "schema_version": "1.0.0",
        "run_meta": {
            "run_id": run_id,
            "mode": mode,
            "started_at": _utc_now(),
            "finished_at": None,
            "duration_ms": 0,
            "eda_version": None,
            "tool_version": TOOL_VERSION,
            "git_sha": None,
            "project_path": str(project_arg),
            "sandbox_path": None,
        },
        "overall_status": "ERROR",
        "exit_code": 28,
        "errors": [],
        "integrity": {
            "eda_invoked": False,
            "drc_checks_executed": False,
            "original_unchanged": True,
            "original_file_count": 0,
            "original_sha256_before": {},
            "original_sha256_after": {},
            "pcb_write_ops_count": 0,
            "sch_write_ops_count": 0,
            "sandbox_template_recheck_performed": False,
            "sandbox_epcb2_unchanged": True,
            "format_validate_before": None,
            "format_validate_after": None,
            "format_delta_new_errors": 0,
        },
        "config_audit": {
            "rules_file": str(rules_arg) if rules_arg else None,
            "strict_config": bool(strict_config),
            "tier_mode": "auto",
            "effective_tier": "standard",
            "clamped_count": 0,
            "tier_evidence": [],
            "floor_clamps": [],
            "tradeoff_notices": [],
            "unknown_keys": [],
        },
        "summary": {
            "total_findings": 0,
            "fail_count": 0,
            "doubt_count": 0,
            "pass_count": 0,
            "exempted_count": 0,
            "native_sch_drc_counts": {"fatal_error": 0, "error": 0, "warn": 0},
            "native_pcb_drc_counts": {"total_count": 0, "failed_items": 0, "state": "not_run"},
            "unresolved_high_risk_before": 0,
            "unresolved_high_risk_after": 0,
        },
        "findings": [],
        "doubt_checklist": [],
        "exempted_items": [],
        "autofix_summary": None,
        "pcb_automation": {
            "template_recheck": None,
            "impedance_estimates": [],
        },
    }


def _finalize_integrity(report: dict[str, Any], project_dir: Path | None, t0: float, cli_mod: Any | None) -> None:
    integ = report["integrity"]
    if project_dir is not None and project_dir.is_dir():
        sha_fn = getattr(cli_mod, "compute_dir_sha256", None) if cli_mod else None
        after = sha_fn(project_dir) if callable(sha_fn) else _compute_dir_sha256_safe(project_dir)
        integ["original_sha256_after"] = after
        if integ["original_sha256_before"]:
            unchanged = (integ["original_sha256_before"] == after)
            integ["original_unchanged"] = unchanged
            if not unchanged:
                report["errors"].append({"code": "ERR_ORIGINAL_TAMPERED", "message": "原工程目录 SHA-256 前后不一致，触发最高级完整性熔断！"})
                report["overall_status"] = "ERROR"
                report["exit_code"] = _exit_code_for("ERR_ORIGINAL_TAMPERED", cli_mod)
    report["run_meta"]["finished_at"] = _utc_now()
    report["run_meta"]["duration_ms"] = int((time.perf_counter() - t0) * 1000)


def _format_is_lenient_ok(fmt_res: dict[str, Any]) -> bool:
    if "lenient_all_ok" in fmt_res:
        return bool(fmt_res["lenient_all_ok"])
    if fmt_res.get("ok") is False:
        return False
    files = fmt_res.get("files") or {}
    if isinstance(files, dict) and files:
        return all(bool(v.get("ok", v.get("lenient_ok", True))) for v in files.values())
    return bool(fmt_res.get("ok", True))


class _PipelineAbort(Exception):
    """内部控制流异常：确保先退出 SandboxSession 完成会话清理，再执行最终完整性核验与落盘。"""

    def __init__(self, code: str, message: str, details: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details


def run_drc_pipeline(
    *,
    project: str,
    mode: str = "audit",
    rules: str | None = None,
    strict_config: bool = False,
    fail_on_doubt: bool = False,
    no_autosandbox: bool = False,
    simulate_user_session: bool = False,
    auto_recheck_template: bool = True,
    out_dir: str | None = None,
    output_project_dir: str | None = None,
    cli_exe: str | None = None,
    sandbox_root: str | None = None,
) -> tuple[int, dict[str, Any]]:
    """执行模块一 S0–S8 完整管线，返回 (exit_code, drc_report_dict)。"""
    t0 = time.perf_counter()
    run_id = f"{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
    report = _new_base_report(run_id, mode, project, rules, strict_config)
    rules_path = Path(rules) if rules else None
    project_dir: Path | None = None
    cli_mod: Any | None = None

    def _abort(code: str, msg: str, details: Any = None) -> tuple[int, dict[str, Any]]:
        err_item: dict[str, Any] = {"code": code, "message": msg}
        if details is not None:
            err_item["details"] = details
        report["errors"].append(err_item)
        report["overall_status"] = "ERROR"
        report["exit_code"] = _exit_code_for(code, cli_mod)
        _finalize_integrity(report, project_dir, t0, cli_mod)
        if out_dir:
            report_renderer.write_reports(report, Path(out_dir))
        return int(report["exit_code"]), report

    # ---------------- S0：静态路径与规则语法预检（零 CLI 调用） ----------------
    if no_autosandbox and not _is_ascii_no_space(str(project)):
        if Path(project).is_dir():
            project_dir = Path(project)
            sha0 = _compute_dir_sha256_safe(project_dir)
            report["integrity"]["original_sha256_before"] = sha0
            report["integrity"]["original_file_count"] = len(sha0)
        return _abort("ERR_NON_ASCII_PATH", f"路径含中文/非 ASCII 或空格且已禁用自动沙盒 (--no-autosandbox): {project}")

    try:
        eprj3_path, project_dir = _resolve_eprj3(project)
    except FileNotFoundError as exc:
        return _abort("ERR_PROJECT_NOT_FOUND", str(exc))

    report["run_meta"]["project_path"] = str(eprj3_path)
    sha_before = _compute_dir_sha256_safe(project_dir)
    report["integrity"]["original_sha256_before"] = sha_before
    report["integrity"]["original_file_count"] = len(sha_before)

    # S0 规则文件语法/类型早检（避免语法错误还白启 EDA）
    if rules_path is not None:
        try:
            drc_rules_engine.resolve_effective_rules(rules_path, pcb_snapshot=None, strict_config=False)
        except RulesConfigError as exc:
            return _abort(exc.code, exc.message, exc.details)

    # 加载 CLI 底座并执行版本 + 预检格式验证
    try:
        cli_mod = _load_cli_module()
        cli = cli_mod.LcedaCli(cli_exe)
        ver = cli.version()
        report["run_meta"]["eda_version"] = f"{ver.get('version', '')}.{ver.get('build', '')}".strip(".")
        if not ver.get("supported", False):
            return _abort("ERR_CLI_VERSION_TOO_OLD", f"客户端版本过低 ({ver.get('raw')})，要求 >= V4.1.118")

        fmt_before = cli.validate_project_sources(project_dir, lenient=True)
        report["integrity"]["format_validate_before"] = fmt_before
        if not _format_is_lenient_ok(fmt_before):
            return _abort("ERR_FORMAT_CORRUPTED", "预检 format validate --lenient 失败，工程源码文件已损坏，零写入中止", fmt_before)
        fmt_before_strict = cli.validate_project_sources(project_dir, lenient=False) if mode == "fix" else fmt_before
    except Exception as exc:
        code = getattr(exc, "code", "ERR_CLI_EXECUTION")
        msg = getattr(exc, "message", str(exc))
        return _abort(code, msg, getattr(exc, "details", None))

    # ---------------- S1 & S2：沙盒隔离与只读快照采集 ----------------
    sch_snapshot: dict[str, Any] | None = None
    pcb_snapshot: dict[str, Any] | None = None
    findings: list[dict[str, Any]] = []
    fix_plan: dict[str, Any] | None = None
    incomplete_result = False
    native_sch_counts: dict[str, Any] = {"fatal_error": 0, "error": 0, "warn": 0}
    native_pcb_counts: dict[str, Any] = {"total_count": 0, "failed_items": 0, "state": "not_run"}

    sbx_kwargs: dict[str, Any] = {
        "no_autosandbox": no_autosandbox,
        "simulate_user_session": simulate_user_session,
    }
    if sandbox_root:
        sbx_kwargs["sandbox_root"] = Path(sandbox_root)

    try:
        with cli_mod.SandboxSession(cli, eprj3_path, **sbx_kwargs) as sess:
            report["integrity"]["eda_invoked"] = True
            report["run_meta"]["sandbox_path"] = str(getattr(sess, "sandbox_project", "") or "")

            if mode in ("audit", "sch-audit", "fix"):
                sch_snapshot = sess.collect_sch_snapshot()
            if mode in ("audit", "pcb-audit"):
                pcb_sig = inspect.signature(sess.collect_pcb_snapshot)
                has_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in pcb_sig.parameters.values())
                if "auto_recheck_template" in pcb_sig.parameters or has_kw:
                    pcb_snapshot = sess.collect_pcb_snapshot(auto_recheck_template=auto_recheck_template)
                else:
                    pcb_snapshot = sess.collect_pcb_snapshot()
                pcb_writes = int(((pcb_snapshot or {}).get("metadata") or {}).get("pcb_write_ops_count") or 0)
                report["integrity"]["pcb_write_ops_count"] = pcb_writes
                if pcb_writes != 0:
                    raise _PipelineAbort("ERR_PCB_WRITE_FORBIDDEN", f"PCB 快照报告非零写操作数 ({pcb_writes})，触发物理只读熔断！")
                raw_recheck = (pcb_snapshot or {}).get("template_recheck")
                if isinstance(raw_recheck, dict):
                    recheck_performed = bool(raw_recheck.get("recheck_executed", False))
                    epcb2_unchanged = bool(raw_recheck.get("sandbox_epcb2_unchanged", True))
                    report["integrity"]["sandbox_template_recheck_performed"] = recheck_performed
                    report["integrity"]["sandbox_epcb2_unchanged"] = epcb2_unchanged
                    if recheck_performed and not epcb2_unchanged:
                        raise _PipelineAbort("ERR_PCB_WRITE_FORBIDDEN", "沙盒模板复跑后检测到 .epcb2 SHA-256 发生变化，触发 PCB 只读熔断！")

            # ---------------- S3：6 维分级 + 硬底线钳位门禁 ----------------
            try:
                rules_res = drc_rules_engine.resolve_effective_rules(
                    rules_path,
                    pcb_snapshot=pcb_snapshot,
                    strict_config=strict_config,
                )
            except RulesConfigError as exc:
                raise _PipelineAbort(exc.code, exc.message, exc.details) from exc

            effective_rules = rules_res["effective_rules"]
            report["config_audit"] = rules_res["config_audit"]
            report["disclaimer"] = effective_rules.get("disclaimer", "")

            if rules_res["strict_rejected"]:
                n_clamps = rules_res["config_audit"]["clamped_count"]
                raise _PipelineAbort(
                    "RULE_FLOOR_CLAMPED",
                    f"--strict-config 模式下检测到 {n_clamps} 项硬底线越界放宽，已于 S3 门禁拒跑（未执行 DRC 检查，写操作=0）。",
                    rules_res["config_audit"]["floor_clamps"],
                )

            # ---------------- S4：确定性规则引擎执行 ----------------
            report["integrity"]["drc_checks_executed"] = True

            # 未知 YAML 键转 DOUBT 防止静默失效
            for idx, ukey in enumerate(rules_res["config_audit"].get("unknown_keys") or [], start=1):
                findings.append({
                    "finding_id": f"F-CFG-UNK-{idx:03d}",
                    "domain": "CONFIG",
                    "source": "rule_guard",
                    "rule_id": "CFG-UNKNOWN-KEY",
                    "status": "DOUBT",
                    "severity": "WARN",
                    "title": f"drc_rules.yaml 含未识别配置键 {ukey}",
                    "message": f"键 {ukey} 不在合法 Schema v1.0 或向后兼容别名表中，已被忽略（可能为拼写错误）。",
                    "designators": [],
                    "nets": [],
                    "location": None,
                    "measured": {},
                    "threshold": {},
                    "formula_evidence": None,
                    "doubt_reason": f"配置键 {ukey} 无法识别，请确认是否拼写错误以免误以为规则已生效。",
                    "candidate_exemption": None,
                    "autofix_eligible": False,
                    "autofix_action_id": None,
                    "autofix_refusal_code": None,
                    "suggestion": "参照 rules/drc_rules.example.yaml 核对键名并修正。",
                    "exempted": False,
                    "exemption_reason": None,
                })

            if sch_snapshot is not None:
                sch_mod = _load_sch_module()
                sch_res = sch_mod.run_sch_precheck(sch_snapshot, effective_rules)
                findings.extend(list(sch_res.get("findings") or []))
                fix_plan = sch_res.get("fix_plan")
                native_sch_counts = dict(sch_res.get("native_sch_drc_counts") or native_sch_counts)

            if pcb_snapshot is not None:
                pcb_mod = _load_pcb_module()
                pcb_res = pcb_mod.run_pcb_enhanced_drc(pcb_snapshot, effective_rules, sch_snapshot=sch_snapshot)
                findings.extend(list(pcb_res.get("findings") or []))
                native_pcb_counts = dict(pcb_res.get("native_pcb_drc_counts") or native_pcb_counts)
                incomplete_result = bool(pcb_res.get("incomplete_result"))
                tpl_summary = pcb_res.get("template_recheck_summary")
                if tpl_summary is None:
                    tpl_summary = (pcb_snapshot or {}).get("template_recheck")
                imp_estimates = list(pcb_res.get("impedance_estimates") or [])
                report["pcb_automation"] = {
                    "template_recheck": tpl_summary,
                    "impedance_estimates": imp_estimates,
                }
                if isinstance(tpl_summary, dict):
                    recheck_performed = bool(tpl_summary.get("recheck_executed", report["integrity"]["sandbox_template_recheck_performed"]))
                    epcb2_unchanged = bool(tpl_summary.get("sandbox_epcb2_unchanged", report["integrity"]["sandbox_epcb2_unchanged"]))
                    report["integrity"]["sandbox_template_recheck_performed"] = recheck_performed
                    report["integrity"]["sandbox_epcb2_unchanged"] = epcb2_unchanged
                    if recheck_performed and not epcb2_unchanged:
                        raise _PipelineAbort("ERR_PCB_WRITE_FORBIDDEN", "沙盒模板复跑后检测到 .epcb2 SHA-256 发生变化，触发 PCB 只读熔断！")

            unexempted_fails = [f for f in findings if f.get("status") == "FAIL" and not f.get("exempted")]
            unresolved_before = len(unexempted_fails)
            unresolved_after = unresolved_before

            # ---------------- S6：原理图白名单安全自修（仅 mode == "fix"，PCB 恒只读） ----------------
            if mode == "fix":
                fp = fix_plan or {"schema_version": "1.0.0", "actions": [], "rejected_work_orders": []}
                actions = list(fp.get("actions") or [])
                wos = list(fp.get("rejected_work_orders") or [])

                if actions and effective_rules["schematic_autofix"].get("enabled", True):
                    apply_kwargs: dict[str, Any] = {
                        "baseline_format": fmt_before_strict,
                        "baseline_sch_drc": (sch_snapshot or {}).get("native_drc") or {},
                        "baseline_netlist": (sch_snapshot or {}).get("netlist") or {},
                    }
                    deliver_target = output_project_dir or out_dir
                    if deliver_target:
                        cand_dir = Path(deliver_target).resolve()
                        if cand_dir != project_dir.resolve() and (cand_dir / "fixed_project").resolve() != project_dir.resolve():
                            sig = inspect.signature(sess.apply_sch_fix_plan)
                            if "output_dir" in sig.parameters:
                                apply_kwargs["output_dir"] = cand_dir
                    fix_res = sess.apply_sch_fix_plan(fp, **apply_kwargs)
                    report["autofix_summary"] = fix_res
                    applied = list(fix_res.get("applied_actions") or [])
                    wos_out = list(fix_res.get("rejected_work_orders") if fix_res.get("rejected_work_orders") is not None else wos)
                    report["autofix_summary"].setdefault("rejected_work_orders", wos_out)
                    report["integrity"]["sch_write_ops_count"] = len(applied)

                    pv = fix_res.get("post_verify") or {}
                    report["integrity"]["format_delta_new_errors"] = int(pv.get("format_validate_delta_new_errors", 0))
                    if fix_res.get("format_validate_after") is not None:
                        report["integrity"]["format_validate_after"] = fix_res["format_validate_after"]

                    if fix_res.get("rolled_back", False):
                        raise _PipelineAbort(
                            "ERR_POST_VERIFY_REGRESSION",
                            str(fix_res.get("rollback_reason") or "写后复验失败，已触发自动零污染回滚"),
                            pv,
                        )
                    act_to_finding = {
                        a.get("action_id"): a.get("finding_id")
                        for a in actions
                        if a.get("action_id") and a.get("finding_id")
                    }
                    applied_action_ids = {a.get("action_id") for a in applied if a.get("ok", True) and a.get("action_id")}
                    handled_ids = {
                        (a.get("finding_id") or act_to_finding.get(a.get("action_id")))
                        for a in applied
                        if a.get("ok", True)
                    } - {None}
                    handled_ids |= {w.get("finding_id") for w in wos_out if w.get("finding_id")}
                    unresolved_after = sum(
                        1
                        for f in unexempted_fails
                        if f.get("finding_id") not in handled_ids and f.get("autofix_action_id") not in applied_action_ids
                    )
                    # 若调用方未通过 output_dir 交付而显式指定了 output_project_dir，补充复制沙盒副本（绝不覆盖原目录）
                    sbx_proj = getattr(sess, "sandbox_project", None)
                    if output_project_dir and not report["autofix_summary"].get("output_project_dir") and sbx_proj and Path(sbx_proj).parent.is_dir():
                        dest_proj = Path(output_project_dir).resolve()
                        if dest_proj != project_dir.resolve():
                            if dest_proj.exists():
                                shutil.rmtree(dest_proj)
                            shutil.copytree(Path(sbx_proj).parent, dest_proj)
                            report["autofix_summary"]["output_project_dir"] = str(dest_proj)
                else:
                    report["autofix_summary"] = {
                        "applied_actions": [],
                        "rejected_work_orders": wos,
                        "rolled_back": False,
                        "rollback_reason": None,
                        "output_project_dir": None,
                        "diff_files": [],
                        "post_verify": {
                            "persist_ready_ok": True,
                            "docs_consistent_ok": True,
                            "format_validate_lenient_ok": True,
                            "format_validate_delta_new_errors": 0,
                            "sch_drc_delta_new_errors": 0,
                            "sch_drc_delta_new_warns": 0,
                            "non_fault_nets_unchanged_ok": True,
                            "unexpected_net_diffs": [],
                        },
                    }
                    handled_ids = {w.get("finding_id") for w in wos if w.get("finding_id")}
                    unresolved_after = sum(1 for f in unexempted_fails if f.get("finding_id") not in handled_ids)

    except _PipelineAbort as exc:
        return _abort(exc.code, exc.message, exc.details)
    except Exception as exc:
        code = getattr(exc, "code", "ERR_CLI_EXECUTION")
        msg = getattr(exc, "message", str(exc))
        details = getattr(exc, "details", None)
        if mode == "fix" and code in (
            "ERR_WRITE_BARRIER_FAILED",
            "ERR_POST_VERIFY_REGRESSION",
            "ERR_RESERVED_KEY_FORBIDDEN",
            "ERR_PCB_WRITE_FORBIDDEN",
        ):
            if isinstance(details, dict) and "rolled_back" in details and "post_verify" in details:
                report["autofix_summary"] = details
                pv = details.get("post_verify") or {}
                report["integrity"]["format_delta_new_errors"] = int(pv.get("format_validate_delta_new_errors", 0))
            else:
                report["autofix_summary"] = {
                    "applied_actions": [],
                    "rejected_work_orders": list((fix_plan or {}).get("rejected_work_orders") or []),
                    "rolled_back": True,
                    "rollback_reason": msg,
                    "output_project_dir": None,
                    "diff_files": [],
                    "post_verify": details if isinstance(details, dict) else {},
                }
        return _abort(code, msg, details)

    # ---------------- S8：汇总、完整性复核、渲染报告与退出码 ----------------
    doubt_items = [f for f in findings if f.get("status") == "DOUBT" and not f.get("exempted")]
    exempted_items = [f for f in findings if f.get("exempted")]
    fail_items = [f for f in findings if f.get("status") == "FAIL" and not f.get("exempted")]
    pass_items = [f for f in findings if f.get("status") == "PASS" and not f.get("exempted")]

    report["findings"] = findings
    report["doubt_checklist"] = doubt_items
    report["exempted_items"] = exempted_items
    report["summary"] = {
        "total_findings": len(findings),
        "fail_count": len(fail_items),
        "doubt_count": len(doubt_items),
        "pass_count": len(pass_items),
        "exempted_count": len(exempted_items),
        "native_sch_drc_counts": native_sch_counts,
        "native_pcb_drc_counts": native_pcb_counts,
        "unresolved_high_risk_before": unresolved_before,
        "unresolved_high_risk_after": unresolved_after,
    }

    # 判定最终 overall_status 与 exit_code（对齐 01 §3.7）
    remaining_fails = unresolved_after if mode == "fix" else len(fail_items)
    if remaining_fails > 0:
        report["overall_status"] = "FAIL"
        report["exit_code"] = _exit_code_for("FAIL", cli_mod)
    elif incomplete_result:
        report["overall_status"] = "DOUBT"
        report["exit_code"] = _exit_code_for("INCOMPLETE_RESULT", cli_mod)
    elif fail_on_doubt and len(doubt_items) > 0:
        report["overall_status"] = "DOUBT"
        report["exit_code"] = _exit_code_for("DOUBT_STRICT", cli_mod)
    elif len(doubt_items) > 0:
        report["overall_status"] = "DOUBT"
        report["exit_code"] = _exit_code_for("DOUBT", cli_mod)
    else:
        report["overall_status"] = "PASS"
        report["exit_code"] = _exit_code_for("PASS", cli_mod)

    _finalize_integrity(report, project_dir, t0, cli_mod)

    if out_dir:
        report_renderer.write_reports(report, Path(out_dir))

    return int(report["exit_code"]), report


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="嘉立创EDA实用Agent工具箱 — 统一案例与审查执行入口")
    p.add_argument("--skill", default="drc", choices=("drc",), help="目标子模块（模块一为 drc）")
    p.add_argument("--project", required=True, help="目标 .eprj3 工程文件或其所在目录路径")
    p.add_argument("--rules", default=None, help="可选自定义 drc_rules.yaml 路径")
    p.add_argument("--mode", default="audit", choices=("audit", "pcb-audit", "sch-audit", "fix"), help="审查/修复模式")
    p.add_argument("--strict-config", action="store_true", help="存在任意 RULE_FLOOR_CLAMPED 时立即以退出码 12 拒跑")
    p.add_argument("--fail-on-doubt", action="store_true", help="存在 DOUBT 存疑项时返回退出码 2")
    p.add_argument("--no-autosandbox", action="store_true", help="禁用中文/空格路径自动沙盒，直接返回 ERR_NON_ASCII_PATH (23)")
    p.add_argument("--simulate-user-session", action="store_true", help="模拟用户窗口并发锁冲突（TC-08c，返回 24）")
    p.add_argument("--no-template-recheck", action="store_true", help="禁用沙盒内存中自动切换嘉立创对应层数工艺模板复跑原生 PCB DRC")
    p.add_argument("--out-dir", default=None, help="报告输出目录（生成 drc_report.json/.md/.html）")
    p.add_argument("--output-project-dir", default=None, help="仅 --mode fix：修复后工程副本输出目录（不覆盖原目录）")
    p.add_argument("--cli-exe", default=None, help="显式指定 lceda-pro.exe 路径")
    p.add_argument("--sandbox-root", default=None, help="显式指定纯英文沙盒根目录")
    p.add_argument("--json-stdout", action="store_true", help="将完整 drc_report.json 输出到标准输出")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    rc, report = run_drc_pipeline(
        project=args.project,
        mode=args.mode,
        rules=args.rules,
        strict_config=args.strict_config,
        fail_on_doubt=args.fail_on_doubt,
        no_autosandbox=args.no_autosandbox,
        simulate_user_session=args.simulate_user_session,
        auto_recheck_template=not args.no_template_recheck,
        out_dir=args.out_dir,
        output_project_dir=args.output_project_dir,
        cli_exe=args.cli_exe,
        sandbox_root=args.sandbox_root,
    )
    if args.json_stdout:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        s = report["summary"]
        ca = report["config_audit"]
        integ = report["integrity"]
        print(
            f"[drc/{args.mode}] status={report['overall_status']} rc={rc} "
            f"tier={ca['effective_tier']} clamps={ca['clamped_count']} "
            f"FAIL={s['fail_count']} DOUBT={s['doubt_count']} PASS={s['pass_count']} "
            f"pcb_writes={integ['pcb_write_ops_count']} sha256_ok={integ['original_unchanged']}"
        )
        for err in report["errors"]:
            print(f"  ERROR [{err['code']}] {err['message']}")
        if args.out_dir:
            print(f"  Reports written to: {Path(args.out_dir).resolve()}")
    return rc


if __name__ == "__main__":
    sys.exit(main())
