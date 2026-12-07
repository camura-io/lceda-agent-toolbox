"""立创EDA实用Agent工具箱 — 一键环境自检脚本 (`env_doctor.py`)。

用法：python scripts/env_doctor.py [--project <path.eprj3>] [--sandbox <dir>] [--json]
按统一三态「通过 (PASS) / 报错 (FAIL) / 待确认 (DOUBT)」输出中文诊断表格与修复命令。
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import sys
from pathlib import Path
from typing import Any

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

from lceda_cli import DEFAULT_SANDBOX_ROOT, LcedaCli, LcedaCliError, check_project_path, check_safe_path  # noqa: E402

STATUS_LABELS = {"PASS": "通过", "FAIL": "报错", "DOUBT": "待确认"}
REQUIRED_PACKAGES = (("pdfplumber", "pdfplumber"), ("yaml", "pyyaml"), ("requests", "requests"), ("pytest", "pytest"))


def _item(name: str, status: str, detail: str, fix: str = "-") -> dict[str, str]:
    return {"name": name, "status": status, "label": STATUS_LABELS[status], "detail": detail, "fix": fix}


def check_python_and_deps() -> dict[str, str]:
    """① 检查 Python >= 3.10 与核心依赖包。"""
    py_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    if sys.version_info < (3, 10):
        return _item("Python 与依赖包", "FAIL", f"Python {py_ver} 过低（需 >= 3.10）", "升级 Python 3.10+ 并重建 .venv")
    missing = [pkg for mod, pkg in REQUIRED_PACKAGES if importlib.util.find_spec(mod) is None]
    if missing:
        return _item("Python 与依赖包", "FAIL", f"Python {py_ver}，缺少依赖: {', '.join(missing)}", "pip install -r requirements.txt")
    return _item("Python 与依赖包", "PASS", f"Python {py_ver}，pdfplumber/pyyaml/requests/pytest 均已就绪")


def check_cli_and_runtime(exe_path: str | None) -> tuple[list[dict[str, str]], list[dict[str, Any]]]:
    """②③⑤ 检查 lceda-pro.exe 版本、doctor / mode query 与孤儿 CLI 会话。"""
    sessions: list[dict[str, Any]] = []
    try:
        cli = LcedaCli(exe_path)
        ver = cli.version()
    except LcedaCliError as exc:
        return [
            _item("CLI 与版本", "FAIL", exc.message, "设置 LCEDA_PRO_EXE 或安装嘉立创EDA专业版 V4.1.118+"),
            _item("Doctor 与运行模式", "FAIL", "CLI 不可用，跳过检测", "先修复 lceda-pro.exe 路径"),
            _item("孤儿 CLI 会话", "DOUBT", "CLI 不可用，无法查询会话列表", "修复 CLI 后重试"),
        ], sessions

    c_ver = _item("CLI 与版本", "PASS", f"{ver['raw']} ({cli.exe})") if ver["supported"] else _item("CLI 与版本", "FAIL", f"版本 {ver['version']} 低于 4.1.118", "升级嘉立创EDA专业版至 V4.1.118+")
    try:
        mode = str(cli.mode_query().get("mode") or "UNKNOWN").upper()
        doc = cli.doctor()
        if doc.get("versionMatch") is False:
            c_doc = _item("Doctor 与运行模式", "FAIL", f"CLI 与后台桥接版本不一致 (mode={mode})", "执行 lceda-pro stop 后重启")
        elif mode == "OFFLINE":
            c_doc = _item("Doctor 与运行模式", "DOUBT", f"mode=OFFLINE（纯离线，无法在线核料/换料）；connected={doc.get('connected')}", "lceda-pro mode switch --target half_offline")
        else:
            note = "（.eprj3 会话内半离线运行，支持在线查库）" if mode == "ONLINE" else "（半离线模式，推荐）"
            c_doc = _item("Doctor 与运行模式", "PASS", f"mode={mode}{note}；connected={doc.get('connected')}")
    except LcedaCliError as exc:
        c_doc = _item("Doctor 与运行模式", "FAIL", exc.message, "运行 lceda-pro doctor 排查桥接进程")

    try:
        sessions = cli.session_list()
        orphans = [s for s in sessions if s.get("origin") != "user"]
        user_n = sum(1 for s in sessions if s.get("origin") == "user")
        if orphans:
            sids = [str(s.get("sessionId") or s.get("id") or "?") for s in orphans]
            c_sess = _item("孤儿 CLI 会话", "DOUBT", f"存在 {len(orphans)} 个残留 CLI 会话: {', '.join(sids)}", f"lceda-pro session close --session {sids[0]} --destroy; lceda-pro session abort --session {sids[0]}")
        else:
            c_sess = _item("孤儿 CLI 会话", "PASS", f"无残留 CLI 会话{f'（另有 {user_n} 个用户 GUI 窗口，不触碰）' if user_n else ''}")
    except LcedaCliError as exc:
        c_sess = _item("孤儿 CLI 会话", "DOUBT", exc.message, "运行 lceda-pro session list 检查")
    return [c_ver, c_doc, c_sess], sessions


def check_paths_and_locks(sandbox_root: str | Path, project: str | None, sessions: list[dict[str, Any]]) -> dict[str, str]:
    """④ 检查沙盒路径、可选工程路径的纯英文无空格规范与并发锁状态。"""
    try:
        sb = check_safe_path(sandbox_root).resolve()
    except LcedaCliError as exc:
        return _item("路径规范与并发锁", "FAIL", exc.message, r"将沙盒目录设为纯英文无空格路径（如 C:\lceda_work）")
    lock_file = sb / ".lceda_sandbox.lock"
    if lock_file.exists():
        return _item("路径规范与并发锁", "FAIL", f"检测到残留沙盒锁文件: {lock_file}", f"确认无并发任务后删除 {lock_file}")
    if not project:
        return _item("路径规范与并发锁", "PASS", f"沙盒路径合规且无锁: {sb}")
    try:
        proj = check_project_path(project)
    except LcedaCliError as exc:
        return _item("路径规范与并发锁", "FAIL", exc.message, "传入真实存在的 .eprj3 工程路径")
    norm_proj = os.path.normcase(str(proj))
    if any(s.get("origin") == "user" and s.get("path") and os.path.normcase(os.path.abspath(s["path"])) == norm_proj for s in sessions):
        return _item("路径规范与并发锁", "FAIL", f"用户编辑器正打开该工程（并发锁冲突）: {proj}", "先在图形界面关闭该工程")
    try:
        check_safe_path(proj.name)
    except LcedaCliError:
        return _item("路径规范与并发锁", "FAIL", f".eprj3 文件名含中文/非 ASCII 或空格，无法直接打开: {proj.name}", "请先将 .eprj3 重命名为纯英文无空格文件名")
    try:
        check_safe_path(proj)
    except LcedaCliError:
        return _item("路径规范与并发锁", "DOUBT", f"工程父目录含非 ASCII 或空格: {proj.parent}（运行时将自动复制进 {sb}）", "建议将工程目录迁至纯英文无空格短路径")
    return _item("路径规范与并发锁", "PASS", f"沙盒({sb})与工程({proj})均合规且无锁")


def run_doctor(*, project: str | None = None, sandbox: str | Path = DEFAULT_SANDBOX_ROOT, exe: str | None = None) -> dict[str, Any]:
    """执行全部 5 项环境自检并返回结构化结果。"""
    cli_checks, sessions = check_cli_and_runtime(exe)
    checks = [check_python_and_deps(), cli_checks[0], cli_checks[1], check_paths_and_locks(sandbox, project, sessions), cli_checks[2]]
    statuses = {c["status"] for c in checks}
    overall = "FAIL" if "FAIL" in statuses else ("DOUBT" if "DOUBT" in statuses else "PASS")
    return {"overall": overall, "overall_label": STATUS_LABELS[overall], "checks": checks}


def format_table(report: dict[str, Any]) -> str:
    """渲染清晰的中文诊断表格。"""
    lines = ["| 检查项 | 状态 | 详情 | 修复建议 |", "| :--- | :-: | :--- | :--- |"]
    lines.extend(f"| {c['name']} | {c['label']} ({c['status']}) | {c['detail']} | {c['fix']} |" for c in report["checks"])
    return "\n".join(lines) + f"\n\n总体结论：{report['overall_label']} ({report['overall']})"


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="立创EDA实用Agent工具箱环境自检")
    parser.add_argument("--project", help="可选：待检 .eprj3 工程路径")
    parser.add_argument("--sandbox", default=str(DEFAULT_SANDBOX_ROOT), help=r"沙盒根目录（默认 C:\lceda_work）")
    parser.add_argument("--exe", help="可选：显式指定 lceda-pro.exe 路径")
    parser.add_argument("--json", action="store_true", dest="as_json", help="输出结构化 JSON")
    args = parser.parse_args(argv)
    report = run_doctor(project=args.project, sandbox=args.sandbox, exe=args.exe)
    print(json.dumps(report, ensure_ascii=False, indent=2) if args.as_json else format_table(report))
    return 1 if report["overall"] == "FAIL" else 0


if __name__ == "__main__":
    raise SystemExit(main())
