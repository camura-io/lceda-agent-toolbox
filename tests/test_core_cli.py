"""Milestone 0 核心底座测试：离线单元测试 + V4.1.126 实机集成测试 (`live_eda`)。"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import env_doctor  # noqa: E402
import lceda_cli  # noqa: E402
from lceda_cli import (  # noqa: E402
    CliResult,
    LcedaCli,
    LcedaCliError,
    SandboxSession,
    check_project_path,
    check_safe_path,
    compute_dir_sha256,
    find_lceda_exe,
    parse_bom_tsv,
    parse_cli_json,
)

DEFAULT_LIVE_PROJECT = Path(r"C:\lceda_work\day0_probe\work_readonly\prompt-badge-4layer.eprj3")


# ==============================================================================
# 一、离线单元测试（不启动 EDA，毫秒级运行）
# ==============================================================================


def test_parse_cli_json_strips_leading_newline() -> None:
    """验证 V4.1.126 输出的前导 \\n 能被稳定剥离并解析。"""
    payload = parse_cli_json('\n{"ok":true,"value":{"mode":"HALF_OFFLINE"},"logs":[]}\n')
    assert payload["ok"] is True
    assert payload["value"]["mode"] == "HALF_OFFLINE"

    with pytest.raises(LcedaCliError) as exc_empty:
        parse_cli_json("  \n\t ")
    assert exc_empty.value.code == "ERR_EMPTY_STDOUT"

    with pytest.raises(LcedaCliError) as exc_bad:
        parse_cli_json("\nnot-json")
    assert exc_bad.value.code == "ERR_INVALID_JSON"


def test_path_guards_reject_chinese_space_and_missing(tmp_path: Path) -> None:
    """验证路径防呆：拒绝不存在工程、非 .eprj3、中文路径和含空格路径。"""
    assert check_safe_path(r"C:\lceda_work\demo_board\test.eprj3")

    for bad_path in (r"C:\测试工程\board.eprj3", r"C:\my board\board.eprj3"):
        with pytest.raises(LcedaCliError) as exc:
            check_safe_path(bad_path)
        assert exc.value.code == "ERR_NON_ASCII_PATH"

    with pytest.raises(LcedaCliError) as exc_missing:
        check_project_path(tmp_path / "does_not_exist.eprj3")
    assert exc_missing.value.code == "ERR_PROJECT_NOT_FOUND"

    not_eprj3 = tmp_path / "P1.esch2"
    not_eprj3.write_text("{}", encoding="utf-8")
    with pytest.raises(LcedaCliError) as exc_ext:
        check_project_path(not_eprj3)
    assert exc_ext.value.code == "ERR_INVALID_PROJECT"

    cn_dir = tmp_path / "中文目录"
    cn_dir.mkdir()
    cn_proj = cn_dir / "board.eprj3"
    cn_proj.write_text("{}", encoding="utf-8")
    # 默认允许原工程在中文目录（由 SandboxSession 复制到纯英文沙盒）
    assert check_project_path(cn_proj) == cn_proj.resolve()
    # 要求直接工作路径安全时必须拦截
    with pytest.raises(LcedaCliError) as exc_direct:
        check_project_path(cn_proj, require_safe_path=True)
    assert exc_direct.value.code == "ERR_NON_ASCII_PATH"


def test_parse_bom_tsv_utf16le_and_str() -> None:
    """验证 UTF-16LE BOM + Tab TSV 解码（含中文厂商名与空值列）。"""
    tsv_text = (
        "No.\tQuantity\tComment\tDesignator\tFootprint\tValue\tManufacturer\tSupplier Part\r\n"
        "1\t3\t22uF\tC1,C3,C15\tC0805\t22uF\tSAMSUNG(三星)\tC45783\r\n"
        "2\t1\tASMD1206\tF1\tF1206\t\t国星光电\tC135339\r\n"
        "\r\n"
    )
    raw_utf16le = b"\xff\xfe" + tsv_text.encode("utf-16-le")
    rows = parse_bom_tsv(raw_utf16le)
    assert len(rows) == 2
    assert rows[0]["Designator"] == "C1,C3,C15"
    assert rows[0]["Manufacturer"] == "SAMSUNG(三星)"
    assert rows[0]["Supplier Part"] == "C45783"
    assert rows[1]["Value"] == ""
    assert rows[1]["Manufacturer"] == "国星光电"

    # 同时兼容字符串输入（带 U+FEFF BOM）
    rows_str = parse_bom_tsv("\ufeff" + tsv_text)
    assert rows_str == rows


def test_format_validate_rejects_eprj3_and_checks_inner_ok(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """验证 format_validate 严禁传入 .eprj3，且同时校验外层 ok 与内层 value.ok。"""
    fake_exe = tmp_path / "lceda-pro.exe"
    fake_exe.write_bytes(b"fake")
    cli = LcedaCli(fake_exe)

    proj_file = tmp_path / "demo.eprj3"
    proj_file.write_text("{}", encoding="utf-8")
    with pytest.raises(LcedaCliError) as exc:
        cli.format_validate(proj_file)
    assert exc.value.code == "ERR_UNSUPPORTED_FORMAT"

    esch2 = tmp_path / "P1.esch2"
    esch2.write_text("DOCHEAD|{}", encoding="utf-8")

    # 模拟 V4.1.126 坑位：默认有错时 rc=0, 外层 ok=True, 内层 value.ok=False
    def fake_run_default(args: list[str], **kwargs: Any) -> CliResult:
        data = {"ok": True, "value": {"ok": False, "summary": {"error": 2}, "problems": [{"code": "DATA_NOT_JSON"}]}}
        return CliResult(args, 0, "\n" + json.dumps(data), "", data)

    monkeypatch.setattr(cli, "run", fake_run_default)
    res = cli.format_validate(esch2)
    assert res["rc"] == 0
    assert res["ok"] is False
    assert res["summary"]["error"] == 2

    # 模拟 --fail-on-problem 失败结构（详单在 error.cause.result）
    def fake_run_fail(args: list[str], **kwargs: Any) -> CliResult:
        data = {"ok": False, "error": {"code": "FORMAT_INVALID", "cause": {"result": {"ok": False, "summary": {"error": 1}, "problems": [{"code": "ERR"}]}}}}
        return CliResult(args, 1, "\n" + json.dumps(data), "FORMAT_INVALID", data)

    monkeypatch.setattr(cli, "run", fake_run_fail)
    res2 = cli.format_validate(esch2, fail_on_problem=True)
    assert res2["rc"] == 1
    assert res2["ok"] is False
    assert res2["summary"]["error"] == 1


def test_sandbox_preserves_original_sha256_lock_and_cleanup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """验证 SandboxSession：沙盒内改写 CRLF->LF 不影响原工程 SHA-256，且具备串行锁、用户会话保护与双步清理。"""
    src_dir = tmp_path / "src_proj"
    src_dir.mkdir()
    src_eprj3 = src_dir / "board.eprj3"
    src_eprj3.write_bytes(b'{"name":"demo"}\r\n')
    (src_dir / "P1.esch2").write_bytes(b"DOCHEAD|{}\r\n")
    before_sha = compute_dir_sha256(src_dir)

    sandbox_root = tmp_path / "sb_root"
    fake_exe = tmp_path / "lceda-pro.exe"
    fake_exe.write_bytes(b"fake")
    cli = LcedaCli(fake_exe)

    recorded_cmds: list[list[str]] = []

    def fake_run(args: list[str], **kwargs: Any) -> CliResult:
        recorded_cmds.append(args)
        if args[:2] == ["session", "list"]:
            return CliResult(args, 0, '\n{"ok":true,"value":[]}', "", {"ok": True, "value": []})
        if args[0] == "open":
            # 模拟 V4.1.126 坑位 #5：只读 open 将沙盒副本的 .eprj3 CRLF 改写为 LF
            opened = Path(args[args.index("--path") + 1])
            opened.write_bytes(opened.read_bytes().replace(b"\r\n", b"\n"))
            return CliResult(args, 0, '\n{"ok":true,"value":{"sessionId":"sid-mock-1"}}', "", {"ok": True, "value": {"sessionId": "sid-mock-1"}})
        if args[0] == "invoke":
            return CliResult(args, 0, '\n{"ok":true,"value":{"ready":true}}', "", {"ok": True, "value": {"ready": True}})
        return CliResult(args, 0, '\n{"ok":true,"value":null}', "", {"ok": True, "value": None})

    monkeypatch.setattr(cli, "run", fake_run)

    with cli.open_sandbox(src_eprj3, sandbox_root=sandbox_root) as sess:
        assert sess.session_id == "sid-mock-1"
        assert (sandbox_root / ".lceda_sandbox.lock").is_file()
        assert sess.sandbox_project is not None and sess.sandbox_project != src_eprj3
        # 并发打开同一沙盒必须被串行锁拦截
        with pytest.raises(LcedaCliError) as exc_lock:
            with cli.open_sandbox(src_eprj3, sandbox_root=sandbox_root):
                pass
        assert exc_lock.value.code == "ERR_SANDBOX_LOCKED"

    # 退出后锁与沙盒目录已清理，且执行了 close --destroy + abort 双步清理
    assert not (sandbox_root / ".lceda_sandbox.lock").exists()
    assert ["session", "close", "--session", "sid-mock-1", "--destroy"] in recorded_cmds
    assert ["session", "abort", "--session", "sid-mock-1"] in recorded_cmds
    # 原工程 SHA-256 100% 保持不变（保留原 CRLF）
    assert compute_dir_sha256(src_dir) == before_sha

    # 中文父目录 + 纯英文 .eprj3 文件名：SandboxSession 应可成功复制进纯英文沙盒运行
    cn_parent = tmp_path / "中文父目录"
    cn_parent.mkdir()
    cn_parent_eprj3 = cn_parent / "board.eprj3"
    cn_parent_eprj3.write_bytes(b'{"name":"demo"}\r\n')
    with cli.open_sandbox(cn_parent_eprj3, sandbox_root=sandbox_root) as sess2:
        assert sess2.sandbox_project is not None and str(sess2.sandbox_project).isascii()

    # 中文 .eprj3 文件名本身：必须在 __init__ 快速失败（不建锁、不拷目录）
    cn_file_eprj3 = tmp_path / "基于STM32的温度控制器.eprj3"
    cn_file_eprj3.write_bytes(b'{"name":"cn"}\r\n')
    with pytest.raises(LcedaCliError) as exc_cn_name:
        SandboxSession(cli, cn_file_eprj3, sandbox_root=sandbox_root)
    assert exc_cn_name.value.code == "ERR_NON_ASCII_PATH"
    assert not (sandbox_root / ".lceda_sandbox.lock").exists()

    # 若用户窗口正打开同一工程，必须报错拦截且不调用 open
    def fake_user_conflict(args: list[str], **kwargs: Any) -> CliResult:
        if args[:2] == ["session", "list"]:
            val = [{"origin": "user", "sessionId": "user-1", "path": str(src_eprj3)}]
            return CliResult(args, 0, "", "", {"ok": True, "value": val})
        raise AssertionError(f"用户冲突时不应继续执行命令: {args}")

    monkeypatch.setattr(cli, "run", fake_user_conflict)
    with pytest.raises(LcedaCliError) as exc_user:
        with SandboxSession(cli, src_eprj3, sandbox_root=sandbox_root):
            pass
    assert exc_user.value.code == "ERR_EDITOR_CONCURRENT_LOCK"


def test_env_doctor_json_structure_offline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """验证 env_doctor --json 在离线 Mock 下的三态结构、--target 修复命令与中英文路径分流。"""

    class FakeCli:
        def __init__(self, exe_path: Any = None) -> None:
            self.exe = tmp_path / "lceda-pro.exe"

        def version(self) -> dict[str, Any]:
            return {"raw": "JLCEDA Pro 4.1.126.mock", "version": "4.1.126", "tuple": (4, 1, 126), "build": "mock", "supported": True}

        def mode_query(self) -> dict[str, Any]:
            return {"mode": "OFFLINE"}

        def doctor(self) -> dict[str, Any]:
            return {"connected": True, "versionMatch": True}

        def session_list(self) -> list[dict[str, Any]]:
            return []

    monkeypatch.setattr(env_doctor, "LcedaCli", FakeCli)
    sb = tmp_path / "sb_ok"
    rc = env_doctor.main(["--sandbox", str(sb), "--json"])
    assert rc == 0  # OFFLINE 归为 DOUBT（待确认），非致命 FAIL
    report = json.loads(capsys.readouterr().out)
    assert report["overall"] == "DOUBT"
    assert report["overall_label"] == "待确认"
    assert len(report["checks"]) == 5
    for item in report["checks"]:
        assert set(item.keys()) == {"name", "status", "label", "detail", "fix"}
        assert item["status"] in {"PASS", "FAIL", "DOUBT"}
    doc_check = next(c for c in report["checks"] if c["name"] == "Doctor 与运行模式")
    assert "--target half_offline" in doc_check["fix"]

    # 中文父目录 + 纯英文 .eprj3 -> 路径检查报 DOUBT（可自动沙盒复制）
    cn_dir = tmp_path / "中文目录"
    cn_dir.mkdir()
    cn_dir_proj = cn_dir / "board.eprj3"
    cn_dir_proj.write_text("{}", encoding="utf-8")
    rc_dir = env_doctor.main(["--sandbox", str(sb), "--project", str(cn_dir_proj), "--json"])
    assert rc_dir == 0
    rep_dir = json.loads(capsys.readouterr().out)
    path_dir = next(c for c in rep_dir["checks"] if c["name"] == "路径规范与并发锁")
    assert path_dir["status"] == "DOUBT"

    # 中文 .eprj3 文件名本身 -> 路径检查报 FAIL（退出码 1，要求先重命名）
    cn_file_proj = tmp_path / "基于STM32的温度控制器.eprj3"
    cn_file_proj.write_text("{}", encoding="utf-8")
    rc_file = env_doctor.main(["--sandbox", str(sb), "--project", str(cn_file_proj), "--json"])
    assert rc_file == 1
    rep_file = json.loads(capsys.readouterr().out)
    path_file = next(c for c in rep_file["checks"] if c["name"] == "路径规范与并发锁")
    assert path_file["status"] == "FAIL"


# ==============================================================================
# 二、实机集成测试（需要本机 V4.1.118+ 与 .eprj3 工程）
# ==============================================================================


def _resolve_live_project(request: pytest.FixtureRequest) -> Path:
    opt = request.config.getoption("--project") or os.environ.get("LCEDA_TEST_PROJECT")
    candidate = Path(opt) if opt else DEFAULT_LIVE_PROJECT
    try:
        find_lceda_exe()
    except LcedaCliError as exc:
        pytest.skip(f"跳过实机测试：本机未找到 lceda-pro.exe（{exc.message}）")
    if not candidate.is_file():
        pytest.skip(f"跳过实机测试：未找到示例工程 {candidate}（可通过 pytest --project <path.eprj3> 指定）")
    return candidate.resolve()


@pytest.mark.live_eda
def test_live_eda_end_to_end_sandbox_and_zero_leak(request: pytest.FixtureRequest) -> None:
    """实机跑通：版本/自检、双端 Protel2 网表、UTF-16LE BOM、format validate、原文件 SHA-256 零变化与零会话泄漏。"""
    project_path = _resolve_live_project(request)
    cli = LcedaCli()

    # 1. 基础环境与版本门控
    ver = cli.version()
    assert ver["supported"] is True, f"CLI 版本过低: {ver}"
    mode_info = cli.mode_query()
    assert mode_info.get("mode") in {"ONLINE", "HALF_OFFLINE", "OFFLINE"}
    doc_info = cli.doctor()
    assert doc_info.get("versionMatch") is not False

    # 2. 验证 env_doctor.py 命令行 --json 实机运行
    proc = subprocess.run(
        [sys.executable, str(SCRIPTS_DIR / "env_doctor.py"), "--project", str(project_path), "--json"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    doctor_json = json.loads(proc.stdout)
    assert doctor_json["overall"] in {"PASS", "DOUBT"}
    assert len(doctor_json["checks"]) == 5

    # 3. 记录进入沙盒前的用户会话基线与原工程全目录 SHA-256
    pre_sessions = cli.session_list()
    before_sha = compute_dir_sha256(project_path.parent)

    # 确认 format_validate 拒绝 .eprj3 索引文件
    with pytest.raises(LcedaCliError) as exc_fmt:
        cli.format_validate(project_path)
    assert exc_fmt.value.code == "ERR_UNSUPPORTED_FORMAT"

    # 4. 在独立纯英文沙盒内运行双端网表导出 + BOM 解码 + format validate
    live_sandbox = Path(r"C:\lceda_work\pytest_live_m0")
    try:
        with cli.open_sandbox(project_path, sandbox_root=live_sandbox) as sess:
            sch_net = sess.export_sch_netlist()
            assert "PROTEL NETLIST 2.0" in sch_net
            assert len(sch_net.splitlines()) > 100

            pcb_net = sess.export_pcb_netlist()
            assert "PROTEL NETLIST 2.0" in pcb_net
            assert len(pcb_net.splitlines()) > 100

            bom_rows = sess.export_bom()
            assert len(bom_rows) >= 5
            assert "Designator" in bom_rows[0]
            assert "Supplier Part" in bom_rows[0]

            # 对沙盒副本中的首个 .esch2 执行 format validate（兼容旧版 4.1 样例用 lenient=True）
            assert sess.sandbox_project is not None
            esch2_files = sorted(sess.sandbox_project.parent.rglob("*.esch2"))
            assert esch2_files, "工程目录中未找到 .esch2 文件"
            val_res = cli.format_validate(esch2_files[0], lenient=True)
            assert val_res["ok"] is True
            assert val_res["summary"].get("error", 0) == 0

        # 5. 严格验证：原工程 SHA-256 100% 零变化 + 无残留会话泄漏 + 锁文件已清除
        after_sha = compute_dir_sha256(project_path.parent)
        assert after_sha == before_sha, "原工程目录 SHA-256 发生变化！"
        assert not (live_sandbox / ".lceda_sandbox.lock").exists()
        post_sessions = cli.session_list()
        assert post_sessions == pre_sessions, f"检测到会话泄漏: before={pre_sessions}, after={post_sessions}"
        assert [s for s in post_sessions if s.get("origin") != "user"] == []
    finally:
        shutil.rmtree(live_sandbox, ignore_errors=True)
