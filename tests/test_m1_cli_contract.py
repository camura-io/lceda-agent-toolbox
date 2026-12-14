"""模块一 CLI 底座与数据契约测试：离线单测 + V4.1.126 官方 4 层板实机集成测试 (`live_eda`)。"""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import time
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import lceda_cli  # noqa: E402
from lceda_cli import (  # noqa: E402
    ALLOWED_FIX_OPS,
    EXIT_CODES,
    JS_DIR,
    POLICY_PROTECTED_SCH_KEYS,
    RESERVED_SCH_KEYS,
    CliResult,
    LcedaCli,
    LcedaCliError,
    SandboxSession,
    assert_js_pcb_readonly,
    assert_js_sandbox_template_recheck_only,
    compare_format_delta,
    compare_non_fault_netlist,
    compute_dir_sha256,
    find_lceda_exe,
    normalize_pcb_drc,
    normalize_sch_drc,
    parse_protel2_netlist,
    validate_fix_plan_whitelist,
)

DEFAULT_LIVE_PROJECT = Path(r"C:\lceda_work\day0_probe\work_readonly\prompt-badge-4layer.eprj3")


# ==============================================================================
# 一、离线单元测试（零 EDA 启动）
# ==============================================================================


def test_exit_codes_and_reserved_keys_match_final_contract() -> None:
    """校验退出码表、精确 9 个 EDA 保留键与封闭 5 类白名单动作完全对齐终审定案。"""
    assert EXIT_CODES["PASS"] == 0
    assert EXIT_CODES["DOUBT"] == 0
    assert EXIT_CODES["FAIL"] == 1
    assert EXIT_CODES["INCOMPLETE_RESULT"] == 2
    assert EXIT_CODES["RULE_FLOOR_CLAMPED"] == 12
    assert EXIT_CODES["ERR_CONFIG_SCHEMA_INVALID"] == 13
    assert EXIT_CODES["ERR_CLI_NOT_FOUND"] == 20
    assert EXIT_CODES["ERR_CLI_VERSION_TOO_OLD"] == 21
    assert EXIT_CODES["ERR_PROJECT_NOT_FOUND"] == 22
    assert EXIT_CODES["ERR_NON_ASCII_PATH"] == 23
    assert EXIT_CODES["ERR_EDITOR_CONCURRENT_LOCK"] == 24
    assert EXIT_CODES["ERR_CLI_TIMEOUT"] == 26
    assert EXIT_CODES["ERR_FORMAT_CORRUPTED"] == 30
    assert EXIT_CODES["ERR_PCB_WRITE_FORBIDDEN"] == 40
    assert EXIT_CODES["ERR_RESERVED_KEY_FORBIDDEN"] == 41
    assert EXIT_CODES["ERR_WRITE_BARRIER_FAILED"] == 42
    assert EXIT_CODES["ERR_POST_VERIFY_REGRESSION"] == 43

    assert RESERVED_SCH_KEYS == frozenset({
        "Symbol", "SymbolName", "Device", "DeviceName", "Devices",
        "Footprint", "FootprintName", "Footprints", "Unique ID",
    })
    assert len(RESERVED_SCH_KEYS) == 9
    assert RESERVED_SCH_KEYS.isdisjoint(POLICY_PROTECTED_SCH_KEYS)
    assert ALLOWED_FIX_OPS == frozenset({
        "replace_component", "update_component_property", "rename_net", "swap_net_pair", "set_no_connect",
    })


def test_pcb_readonly_guard_and_js_templates_static_audit() -> None:
    """校验 PCB 物理只读静态守卫拦截全部写模式，且 4 个真实 JS 模板零禁调 API。"""
    for js_name in ("_barrier_prelude.js", "collect_sch_snapshot.js", "collect_pcb_snapshot.js", "apply_sch_fix.js"):
        src = (JS_DIR / js_name).read_text(encoding="utf-8")
        assert_js_pcb_readonly(src)
        stripped = re.sub(r"/\*[\s\S]*?\*/|(?<!:)//[^\r\n]*", "", src)
        for banned in ("sch_Net.getNetlist", "pcb_PrimitiveTrack", "PCB_Dfm", ".discretize(", "getPrimitiveBoardLine"):
            assert banned not in stripped, f"{js_name} 含违禁 API: {banned}"

    # 注释中的禁词不应误报
    assert_js_pcb_readonly("// 禁止调用 pcb_Document.save() 与 pcb_SourcePrimitiveComponent\nreturn 1;")

    for bad_js in (
        "await eda.pcb_PrimitiveLine.create({});",
        "await eda.pcb_PrimitiveVia.modify('id', {});",
        "await eda.pcb_Document.save();",
        "await eda.pcb_Document.importChanges('u', true);",
        "await eda.pcb_Document.beginCommandGroup();",
        "await eda.pcb_Drc.overwriteRuleConfiguration({});",
        "await eda.pcb_SourcePrimitiveComponent.update({});",
    ):
        with pytest.raises(LcedaCliError) as exc:
            assert_js_pcb_readonly(bad_js)
        assert exc.value.code == "ERR_PCB_WRITE_FORBIDDEN"
        assert exc.value.exit_code == 40


def test_no_autosandbox_and_simulate_user_session_guards(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """验证 TC-08c 两大防呆开关：--no-autosandbox 拦中文空格路径（23），--simulate-user-session 拦并发锁（24）。"""
    fake_exe = tmp_path / "lceda-pro.exe"
    fake_exe.write_bytes(b"fake")
    cli = LcedaCli(fake_exe)

    def fail_if_called(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("预检拦截时不应调用任何 CLI 命令")

    monkeypatch.setattr(cli, "run", fail_if_called)

    # 中文空格路径 + no_autosandbox=True -> 立即 ERR_NON_ASCII_PATH (退码 23)
    cn_proj_dir = tmp_path / "中文 工程"
    cn_proj_dir.mkdir()
    cn_eprj3 = cn_proj_dir / "board.eprj3"
    cn_eprj3.write_text('{"name":"cn"}', encoding="utf-8")
    before_sha = compute_dir_sha256(cn_proj_dir)

    with pytest.raises(LcedaCliError) as exc_cn:
        cli.open_sandbox(cn_proj_dir, sandbox_root=tmp_path / "sb", no_autosandbox=True)
    assert exc_cn.value.code == "ERR_NON_ASCII_PATH"
    assert exc_cn.value.exit_code == 23
    assert compute_dir_sha256(cn_proj_dir) == before_sha

    # 纯英文工程 + simulate_user_session=True -> 立即 ERR_EDITOR_CONCURRENT_LOCK (退码 24)
    en_dir = tmp_path / "en_proj"
    en_dir.mkdir()
    en_eprj3 = en_dir / "board.eprj3"
    en_eprj3.write_text('{"name":"en"}', encoding="utf-8")
    with pytest.raises(LcedaCliError) as exc_lock:
        with cli.open_sandbox(en_eprj3, sandbox_root=tmp_path / "sb", simulate_user_session=True):
            pass
    assert exc_lock.value.code == "ERR_EDITOR_CONCURRENT_LOCK"
    assert exc_lock.value.exit_code == 24


def test_file_redirect_captures_large_stdout_losslessly(tmp_path: Path) -> None:
    """验证 LcedaCli.run(file_redirect=True) 对 >2MB JSON 与前导 \\n 的无损捕获。"""
    cli = LcedaCli(Path(sys.executable))
    py_code = 'import json; print("\\n" + json.dumps({"ok": True, "value": {"blob": "X" * 2_200_000}}))'
    res = cli.run(["-c", py_code], timeout=30, file_redirect=True)
    assert res.returncode == 0
    assert res.data is not None and res.data["ok"] is True
    assert len(res.data["value"]["blob"]) == 2_200_000


def test_validate_project_sources_and_format_delta_strikeout_compat(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """验证多文件 format validate 与基线差值门禁：兼容旧 4.1 7 条 strikeout，拦截任何 1 条新增错。"""
    fake_exe = tmp_path / "lceda-pro.exe"
    fake_exe.write_bytes(b"fake")
    cli = LcedaCli(fake_exe)

    proj = tmp_path / "demo"
    (proj / "sch" / "Schematic1").mkdir(parents=True)
    p1 = proj / "sch" / "Schematic1" / "P1.esch2"
    p1.write_text("DOCHEAD|{}\n", encoding="utf-8")
    (proj / "demo.eprj3").write_text("{}", encoding="utf-8")

    strikeout_probs = [
        {"severity": "error", "code": "SCHEMA_REQUIRED", "docType": "SCH_PAGE", "type": "TEXT", "field": "strikeout"}
        for _ in range(7)
    ]

    def fake_run(args: list[str], **kwargs: Any) -> CliResult:
        if "--lenient" in args:
            data = {"ok": True, "value": {"ok": True, "summary": {"error": 0, "warning": 8}, "problems": []}}
        else:
            data = {"ok": True, "value": {"ok": False, "summary": {"error": 7, "warning": 1}, "problems": strikeout_probs}}
        return CliResult(args, 0, "\n" + json.dumps(data), "", data)

    monkeypatch.setattr(cli, "run", fake_run)
    lenient_res = cli.validate_project_sources(proj, lenient=True)
    assert lenient_res["ok"] is True
    assert lenient_res["total_errors"] == 0

    before_strict = cli.validate_project_sources(proj, lenient=False)
    assert before_strict["total_errors"] == 7

    # 同样 7 条旧 strikeout -> 差值 0，门禁通过
    delta_same = compare_format_delta(before_strict, before_strict)
    assert delta_same["ok"] is True
    assert delta_same["delta_new_errors"] == 0

    # 新增 1 条 DATA_NOT_JSON -> 差值 1，门禁拦截
    after_broken = {
        "ok": False,
        "lenient": False,
        "files": {
            "sch/Schematic1/P1.esch2": {
                "ok": False,
                "error_count": 8,
                "error_fingerprints": {
                    "SCHEMA_REQUIRED|SCH_PAGE|TEXT|strikeout": 7,
                    "DATA_NOT_JSON|SCH_PAGE|WIRE|": 1,
                },
            }
        },
    }
    delta_bad = compare_format_delta(before_strict, after_broken)
    assert delta_bad["ok"] is False
    assert delta_bad["delta_new_errors"] == 1
    assert "DATA_NOT_JSON|SCH_PAGE|WIRE|" in delta_bad["new_error_fingerprints"]["sch/Schematic1/P1.esch2"]


def test_protel2_netlist_and_non_fault_net_conservation() -> None:
    """验证 Protel2 解析（去网名尾空格）与非故障网络 100% 逐脚守恒断言。"""
    nl_before = parse_protel2_netlist(
        "PROTEL NETLIST 2.0\n[\nDESIGNATOR\nR1\nFOOTPRINT\nR0402\nValue\n10kΩ\n]\n"
        "[\nDESIGNATOR\nJ1\nFOOTPRINT\nUSB-C\n]\n"
        "(\nCC1  \nJ1-A5 TYPE-C 16PIN-A5 Passive\nR1-1 0402WGF1002TCE-1 Input\n)\n"
        "(\nUART1_TX\nU1-9\nU2-2\n)\n(\nUART1_RX\nU1-10\nU2-3\n)\n(\nGND\nR1-2 0402WGF1002TCE-2 Input\n)\n"
    )
    assert "CC1" in nl_before["nets"]
    assert nl_before["nets"]["CC1"] == [
        {"designator": "J1", "pin_number": "A5"},
        {"designator": "R1", "pin_number": "1"},
    ]
    assert nl_before["components"]["R1"]["footprint"] == "R0402"

    # 仅改 expected_net_changes 中的 UART1_TX/RX，且 R1 换料导致 Protel2 尾列器件型号名变化 -> 守恒仍通过
    nl_after_ok = parse_protel2_netlist(
        "PROTEL NETLIST 2.0\n[\nDESIGNATOR\nR1\nFOOTPRINT\nR0402\nValue\n5.1kΩ\n]\n"
        "(\nCC1\nJ1-A5 TYPE-C 16PIN-A5 Passive\nR1-1 0402WGF5101TCE-1 Input\n)\n"
        "(\nUART1_TX\nU1-9\nU2-3\n)\n(\nUART1_RX\nU1-10\nU2-2\n)\n(\nGND\nR1-2 0402WGF5101TCE-2 Input\n)\n"
    )
    ok, diffs = compare_non_fault_netlist(nl_before, nl_after_ok, {"UART1_TX", "UART1_RX"})
    assert ok is True and diffs == []

    # 误改了非故障网 GND -> 守恒拦截
    nl_after_bad = parse_protel2_netlist(
        "PROTEL NETLIST 2.0\n(\nCC1\nJ1-A5\nR1-1\n)\n(\nUART1_TX\nU1-9\nU2-3\n)\n(\nUART1_RX\nU1-10\nU2-2\n)\n(\nGND\n)\n"
    )
    ok2, diffs2 = compare_non_fault_netlist(nl_before, nl_after_bad, {"UART1_TX", "UART1_RX"})
    assert ok2 is False and diffs2[0]["net"] == "GND"


def test_normalize_sch_and_pcb_drc_dual_shapes() -> None:
    """验证 SCH_Drc 扁平/树双形态计数（按图元数防漏增）与 PCB checkDetailed 熔断/树形兜底。"""
    sch_flat = normalize_sch_drc([
        {"type": "warn", "rule": "ATTRMATCHCODE", "primitives": [{"primitiveId": "p1"}, {"primitiveId": "p2"}]},
        {"type": "error", "rule": "SHORTNET", "primitives": [{"primitiveId": "p3"}]},
    ])
    assert sch_flat["raw_shape"] == "flat_array"
    assert sch_flat["counts"] == {"fatal_error": 0, "error": 1, "warn": 2}
    assert sch_flat["by_rule"]["ATTRMATCHCODE"] == 2

    sch_tree = normalize_sch_drc([
        {"name": "Fatal", "type": "fatalError", "list": [{"rule": "PWR_SHORT", "type": "fatalError", "primitives": [{"primitiveId": "x1"}]}]}
    ])
    assert sch_tree["raw_shape"] == "nested_tree"
    assert sch_tree["counts"]["fatal_error"] == 1

    pcb_inc = normalize_pcb_drc({
        "state": "failed",
        "totalCount": 3,
        "failedItems": 1,
        "groups": [{"name": "Connection Error", "count": 1}, {"name": "Netlist Error", "count": 1}],
        "violations": [{"ruleName": "Common", "errorType": "No Connection", "layerIds": [2], "position": {"x": 1000.0, "y": -500.0}}],
    })
    assert pcb_inc["incomplete_result"] is True
    assert pcb_inc["groups_sum_differs_from_total"] is True
    assert pcb_inc["violations"][0]["x_mm"] == 25.4
    assert pcb_inc["violations"][0]["y_mm"] == -12.7

    pcb_fb = normalize_pcb_drc([
        {"name": "Netlist Error", "count": 1, "list": [{"name": "Netlist Error", "count": 1, "list": [{"ruleName": "Import Changes", "errorType": "Netlist Error", "obj1": {"typeName": "Schematic"}, "explanation": {"str": "mismatch"}}]}]}
    ], source_api="pcb_Drc.check_fallback")
    assert pcb_fb["source_api"] == "pcb_Drc.check_fallback"
    assert pcb_fb["total_count"] == 1


def test_fix_plan_whitelist_and_rollback_transaction(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """验证白名单 9 保留键硬拦截，以及写后非故障网回归时自动零污染回滚（退码 43）。"""
    # 1. 9 保留键逐一拦截
    for key in RESERVED_SCH_KEYS | POLICY_PROTECTED_SCH_KEYS:
        bad_plan = {"actions": [{"action_id": "A1", "op": "update_component_property", "params": {"properties": {key: "X"}}}]}
        with pytest.raises(LcedaCliError) as exc:
            validate_fix_plan_whitelist(bad_plan)
        assert exc.value.code == "ERR_RESERVED_KEY_FORBIDDEN"

    # 2. 模拟沙盒事务成功与失败回滚
    src_dir = tmp_path / "src_proj"
    (src_dir / "sch" / "Schematic1").mkdir(parents=True)
    (src_dir / "pcb").mkdir(parents=True)
    eprj3 = src_dir / "board.eprj3"
    eprj3.write_text('{"name":"demo"}', encoding="utf-8")
    (src_dir / "sch" / "Schematic1" / "P1.esch2").write_text("OLD_LINE\n", encoding="utf-8")
    (src_dir / "pcb" / "PCB1.epcb2").write_text("PCB_BYTES\n", encoding="utf-8")
    before_sha = compute_dir_sha256(src_dir)

    fake_exe = tmp_path / "lceda-pro.exe"
    fake_exe.write_bytes(b"fake")
    cli = LcedaCli(fake_exe)

    nl_base = parse_protel2_netlist("PROTEL NETLIST 2.0\n(\nCC1\nJ1-A5\nR1-1\n)\n(\nGND\nR1-2\n)\n")
    fmt_base = {"ok": True, "lenient": False, "files": {"sch/Schematic1/P1.esch2": {"ok": True, "error_count": 0, "error_fingerprints": {}}}}
    drc_base = {"counts": {"fatal_error": 0, "error": 0, "warn": 0}}
    good_plan = {
        "schema_version": "1.0.0",
        "project_id": "p1",
        "actions": [{
            "action_id": "ACT-01",
            "finding_id": "F-SCH-001",
            "op": "replace_component",
            "target": {"schematic_name": "Schematic1", "page_name": "P1", "primitive_id": "c1", "designator": "R1"},
            "params": {"target_lcsc_id": "C25905", "target_device_name": "0402WGF5101TCE", "expected_footprint": "R0402", "precheck": {"require_same_footprint": True}},
            "expected_net_changes": [],
        }],
        "rejected_work_orders": [{"work_order_id": "WO-01", "designators": ["R5"], "refusal_code": "ERR_RESERVED_KEY_FORBIDDEN", "reason": "0805过载"}],
    }

    regress_net = {"flag": False}

    def fake_run(args: list[str], **kwargs: Any) -> CliResult:
        if args[:2] == ["session", "list"]:
            return CliResult(args, 0, "", "", {"ok": True, "value": []})
        if args[0] == "open":
            return CliResult(args, 0, "", "", {"ok": True, "value": {"sessionId": "sid-tx"}})
        if args[0] == "invoke":
            code = Path(args[args.index("--code-file") + 1]).read_text(encoding="utf-8")
            if "apply_sch_fix" in code or "__runThreeStageBarrier" in code:
                # 模拟修改了沙盒 .esch2
                sb_eprj = Path(json.loads(code.splitlines()[0].split("=", 1)[1].rstrip(";"))["sandbox_eprj3"])
                (sb_eprj.parent / "sch" / "Schematic1" / "P1.esch2").write_text("NEW_LINE\n", encoding="utf-8")
                nl_out = "PROTEL NETLIST 2.0\n(\nCC1\nJ1-A5\nR1-1\n)\n(\nGND\n)\n" if regress_net["flag"] else "PROTEL NETLIST 2.0\n(\nCC1\nJ1-A5\nR1-1\n)\n(\nGND\nR1-2\n)\n"
                return CliResult(args, 0, "", "", {"ok": True, "value": {
                    "applied_actions": [{"action_id": "ACT-01", "op": "replace_component", "designator": "R1", "method_used": "replace", "ok": True}],
                    "persist_ready_ok": True,
                    "docs_consistent_ok": True,
                    "docs_consistent_ms": 1200,
                    "netlist_after_raw": nl_out,
                    "native_drc_after_raw": [],
                }})
            return CliResult(args, 0, "", "", {"ok": True, "value": {"ready": True}})
        if args[:2] == ["format", "validate"]:
            return CliResult(args, 0, "", "", {"ok": True, "value": {"ok": True, "summary": {"error": 0, "warning": 0}, "problems": []}})
        return CliResult(args, 0, "", "", {"ok": True, "value": None})

    monkeypatch.setattr(cli, "run", fake_run)

    # 2a. 成功路径
    out_dir = tmp_path / "deliver_ok"
    with cli.open_sandbox(eprj3, sandbox_root=tmp_path / "sb1") as sess:
        res = sess.apply_sch_fix_plan(good_plan, baseline_format=fmt_base, baseline_sch_drc=drc_base, baseline_netlist=nl_base, output_dir=out_dir)
    assert res["rolled_back"] is False
    assert res["post_verify"]["non_fault_nets_unchanged_ok"] is True
    assert res["post_verify"]["pcb_epcb2_unchanged_ok"] is True
    assert (out_dir / "fixed_project" / "sch" / "Schematic1" / "P1.esch2").read_text(encoding="utf-8") == "NEW_LINE\n"
    assert (out_dir / "sch_patch.diff").is_file()
    assert compute_dir_sha256(src_dir) == before_sha

    # 2b. 非故障网络回归 -> 触发 ERR_POST_VERIFY_REGRESSION 并自动回滚
    regress_net["flag"] = True
    out_bad = tmp_path / "deliver_bad"
    with pytest.raises(LcedaCliError) as exc_reg:
        with cli.open_sandbox(eprj3, sandbox_root=tmp_path / "sb2") as sess:
            sess.apply_sch_fix_plan(good_plan, baseline_format=fmt_base, baseline_sch_drc=drc_base, baseline_netlist=nl_base, output_dir=out_bad)
    assert exc_reg.value.code == "ERR_POST_VERIFY_REGRESSION"
    assert exc_reg.value.exit_code == 43
    assert exc_reg.value.details["rolled_back"] is True
    assert not out_bad.exists()
    assert compute_dir_sha256(src_dir) == before_sha


def test_template_recheck_guard_strict_isolation() -> None:
    """校验常规只读守卫仍拦截 recheck_pcb_template.js，而专用守卫仅放行白名单规则复跑且严禁 save/图元写。"""
    tpl_src = (JS_DIR / "recheck_pcb_template.js").read_text(encoding="utf-8")
    # 常规只读守卫绝不松动：必须拦截含 overwriteCurrentRuleConfiguration 的模板复跑脚本
    with pytest.raises(LcedaCliError) as exc_ro:
        assert_js_pcb_readonly(tpl_src)
    assert exc_ro.value.code == "ERR_PCB_WRITE_FORBIDDEN"

    # 专用模板复跑守卫应放行 recheck_pcb_template.js 且零违禁 API
    assert_js_sandbox_template_recheck_only(tpl_src)
    stripped = re.sub(r"/\*[\s\S]*?\*/|(?<!:)//[^\r\n]*", "", tpl_src)
    for banned in (".save(", "pcb_PrimitiveTrack", "PCB_Dfm", ".discretize(", "getPrimitiveBoardLine"):
        assert banned not in stripped, f"recheck_pcb_template.js 含违禁调用: {banned}"

    # 专用守卫仍必须拦截 save / 图元写 / Source / 非白名单 pcb_Drc 写 / 文件系统写
    for bad_js in (
        "await eda.pcb_Document.save();",
        "await eda.sch_Document.save();",
        "await eda.pcb_PrimitiveLine.create({});",
        "await eda.pcb_PrimitiveVia.modify('v1', {});",
        "await eda.pcb_Layer.setLayerVisible(1, true);",
        "await eda.pcb_SourcePrimitiveComponent.update({});",
        "await eda.pcb_Drc.overwriteRuleConfiguration('foo', {});",
        "await eda.pcb_Drc.deleteRuleConfiguration('foo');",
        "await eda.sys_FileSystem.saveFileToFileSystem('a', 'b');",
    ):
        with pytest.raises(LcedaCliError) as exc:
            assert_js_sandbox_template_recheck_only(bad_js)
        assert exc.value.code == "ERR_PCB_WRITE_FORBIDDEN"
        assert exc.value.exit_code == 40


def test_sandbox_template_recheck_mock_diff_and_opt_out(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """校验 collect_pcb_snapshot(auto_recheck_template=True/False) 的自动触发、违例增减差值与 .epcb2 零变动核验。"""
    src_dir = tmp_path / "proj4l"
    (src_dir / "pcb").mkdir(parents=True)
    eprj3 = src_dir / "board.eprj3"
    eprj3.write_text('{"name":"board4l"}', encoding="utf-8")
    (src_dir / "pcb" / "PCB1.epcb2").write_text("PCB_IMMUTABLE_BYTES\n", encoding="utf-8")
    before_sha = compute_dir_sha256(src_dir)

    fake_exe = tmp_path / "lceda-pro.exe"
    fake_exe.write_bytes(b"fake")
    cli = LcedaCli(fake_exe)

    recheck_calls = {"n": 0}
    recheck_violations = [
        {"ruleName": "Import Changes", "errorType": "Netlist Error", "layerIds": [], "position": {"x": 0, "y": 0}, "obj1": "", "obj1Type": "Schematic Netlist", "obj2Type": "PCB Netlist", "explanation": "mismatch", "globalIndex": "err0"},
        {"ruleName": "Clearance", "errorType": "Track to Pad", "layerIds": [1], "position": {"x": 500.0, "y": -200.0}, "obj1": "t1", "obj1Type": "Track", "obj2": "p1", "obj2Type": "SMD Pad", "explanation": "4L clearance", "globalIndex": "err1"},
    ]

    def fake_run(args: list[str], **kwargs: Any) -> CliResult:
        if args[:2] == ["session", "list"]:
            return CliResult(args, 0, "", "", {"ok": True, "value": []})
        if args[0] == "open":
            return CliResult(args, 0, "", "", {"ok": True, "value": {"sessionId": "sid-tpl"}})
        if args[0] == "invoke":
            code = Path(args[args.index("--code-file") + 1]).read_text(encoding="utf-8")
            if "__scoreTemplate" in code:
                recheck_calls["n"] += 1
                return CliResult(args, 0, "", "", {"ok": True, "value": {
                    "matched_template_name": "JLCPCB Capability(Multiple Layers Board)",
                    "available_templates": ["JLCPCB Capability(Two Layers Board)", "JLCPCB Capability(Multiple Layers Board)"],
                    "recheck_executed": True,
                    "recheck_error": None,
                    "recheck_drc_mode": "detailed",
                    "recheck_drc_raw": {
                        "state": "failed",
                        "totalCount": len(recheck_violations),
                        "failedItems": 0,
                        "groups": [{"name": "Netlist Error", "count": 1}, {"name": "Clearance Error", "count": 1}],
                        "violations": recheck_violations,
                    },
                }})
            if "collect_pcb_snapshot" in code or "getAllRuleConfigurations" in code:
                return CliResult(args, 0, "", "", {"ok": True, "value": {
                    "has_pcb": True,
                    "eda_version": "4.1.126",
                    "project_info": {"uuid": "p4", "name": "board4l"},
                    "pcb_info_meta": {"uuid": "pcb1", "name": "PCB1"},
                    "all_layer_count": 262,
                    "active_copper_layers": [
                        {"id": 1, "name": "Top Layer", "type": "SIGNAL", "layer_status": 1},
                        {"id": 15, "name": "Inner1", "type": "PLANE", "layer_status": 1},
                        {"id": 16, "name": "Inner2", "type": "PLANE", "layer_status": 1},
                        {"id": 2, "name": "Bottom Layer", "type": "SIGNAL", "layer_status": 1},
                    ],
                    "rule_config_name": "JLCPCB Capability(Two Layers Board)",
                    "rule_config_raw": {"name": "JLCPCB Capability(Two Layers Board)", "config": {}},
                    "available_templates": ["JLCPCB Capability(Two Layers Board)", "JLCPCB Capability(Multiple Layers Board)"],
                    "native_drc_source": "pcb_Drc.checkDetailed",
                    "native_drc_raw": {
                        "state": "failed",
                        "totalCount": 2,
                        "failedItems": 0,
                        "groups": [{"name": "Netlist Error", "count": 1}, {"name": "Physical Error", "count": 1}],
                        "violations": [
                            {"ruleName": "Import Changes", "errorType": "Netlist Error", "layerIds": [], "position": {"x": 0, "y": 0}, "obj1": "", "obj1Type": "Schematic Netlist", "obj2Type": "PCB Netlist", "explanation": "mismatch", "globalIndex": "err0"},
                            {"ruleName": "Via Size", "errorType": "Via Hole Too Small", "layerIds": [], "position": {"x": 100.0, "y": -100.0}, "obj1": "v1", "obj1Type": "Via", "explanation": "2L min 0.3mm", "globalIndex": "err9"},
                        ],
                    },
                }})
            return CliResult(args, 0, "", "", {"ok": True, "value": {"ready": True}})
        return CliResult(args, 0, "", "", {"ok": True, "value": None})

    monkeypatch.setattr(cli, "run", fake_run)

    # 1. 默认 auto_recheck_template=True -> 自动触发复跑并精确算出 +1 新增 / -1 消除
    with cli.open_sandbox(eprj3, sandbox_root=tmp_path / "sb_recheck1") as sess:
        snap = sess.collect_pcb_snapshot(auto_recheck_template=True)
    assert recheck_calls["n"] == 1
    assert snap["eda_rule_config"]["available_templates"] == [
        "JLCPCB Capability(Two Layers Board)",
        "JLCPCB Capability(Multiple Layers Board)",
    ]
    tr = snap["template_recheck"]
    assert tr["triggered"] is True
    assert tr["original_template_name"] == "JLCPCB Capability(Two Layers Board)"
    assert tr["matched_template_name"] == "JLCPCB Capability(Multiple Layers Board)"
    assert tr["recheck_executed"] is True
    assert tr["recheck_error"] is None
    assert tr["sandbox_epcb2_unchanged"] is True
    assert tr["original_drc_total"] == 2
    assert tr["recheck_drc"]["total_count"] == 2
    assert tr["delta_new_count"] == 1
    assert tr["delta_resolved_count"] == 1
    assert tr["new_violations"][0]["error_type"] == "Track to Pad"
    assert tr["resolved_violations"][0]["error_type"] == "Via Hole Too Small"
    assert compute_dir_sha256(src_dir) == before_sha

    # 2. auto_recheck_template=False -> 不触发复跑
    with cli.open_sandbox(eprj3, sandbox_root=tmp_path / "sb_recheck2") as sess:
        snap_off = sess.collect_pcb_snapshot(auto_recheck_template=False)
    assert recheck_calls["n"] == 1
    assert snap_off["template_recheck"]["triggered"] is False
    assert snap_off["template_recheck"]["recheck_executed"] is False
    assert snap_off["template_recheck"]["sandbox_epcb2_unchanged"] is True


# ==============================================================================
# 二、V4.1.126 实机集成测试（官方 4 层板，原目录 SHA-256 零变动，零会话泄漏）
# ==============================================================================


def _resolve_live_project(request: pytest.FixtureRequest) -> Path:
    opt = request.config.getoption("--project") or os.environ.get("LCEDA_TEST_PROJECT")
    candidate = Path(opt) if opt else DEFAULT_LIVE_PROJECT
    try:
        find_lceda_exe()
    except LcedaCliError as exc:
        pytest.skip(f"跳过实机测试：本机未找到 lceda-pro.exe（{exc.message}）")
    if not candidate.is_file():
        pytest.skip(f"跳过实机测试：未找到示例工程 {candidate}")
    return candidate.resolve()


@pytest.mark.live_eda
def test_live_eda_m1_snapshots_c1_probe_and_zero_leak(request: pytest.FixtureRequest, tmp_path: Path) -> None:
    """实机核验 Schema 1.0.0 原理图/PCB 双端只读快照、C1 板框 get(id) 实测、原工程 SHA-256 零变动与 session list == []。"""
    project_path = _resolve_live_project(request)
    cli = LcedaCli()

    ver = cli.version()
    assert ver["supported"] is True, f"CLI 版本过低: {ver}"

    pre_sessions = cli.session_list()
    before_sha = compute_dir_sha256(project_path.parent)
    live_sandbox = Path(r"C:\lceda_work\pytest_live_m1")

    try:
        t0 = time.perf_counter()
        with cli.open_sandbox(project_path, sandbox_root=live_sandbox) as sess:
            t_sch0 = time.perf_counter()
            sch_snap = sess.collect_sch_snapshot(save_artifacts_dir=tmp_path / "sch_art")
            t_sch = time.perf_counter() - t_sch0

            t_pcb0 = time.perf_counter()
            pcb_snap = sess.collect_pcb_snapshot(save_artifacts_dir=tmp_path / "pcb_art")
            t_pcb = time.perf_counter() - t_pcb0
        t_total = time.perf_counter() - t0

        # 1. 原理图快照 Schema 1.0.0 全字段校验
        assert sch_snap["schema_version"] == "1.0.0"
        assert sch_snap["metadata"]["sys_lib_uuid"]
        assert sch_snap["metadata"]["page_count"] >= 1
        assert sch_snap["pages"][0]["esch2_relpath"].endswith(".esch2")
        assert len(sch_snap["components"]) >= 290
        assert len(sch_snap["wires"]) >= 100
        assert "line_10mil" in sch_snap["wires"][0]
        assert len(sch_snap["bom_rows"]) >= 10
        assert sch_snap["netlist"]["format"] == "Protel2"
        assert sch_snap["netlist"]["line_count"] > 1000
        assert sch_snap["native_drc"]["counts"]["fatal_error"] == 0
        assert sch_snap["native_drc"]["counts"]["error"] == 0
        fmt_files = sch_snap["format_baseline"]["files"]
        assert fmt_files and all(v["lenient_ok"] is True for v in fmt_files.values())

        # 2. PCB 快照 Schema 1.0.0 全字段校验 + C1 实测结果验证
        assert pcb_snap["schema_version"] == "1.0.0"
        assert pcb_snap["metadata"]["pcb_write_ops_count"] == 0
        assert pcb_snap["layers"]["active_copper_count"] == 4
        assert pcb_snap["stackup"]["inner_copper_default_1oz_suspect"] is True
        assert pcb_snap["eda_rule_config"]["layer_count_mismatch_warning"] is True
        assert pcb_snap["eda_rule_config"]["min_via_hole_mm"] == pytest.approx(0.30, abs=0.01)

        outline = pcb_snap["board_outline"]
        assert outline["width_mil"] == pytest.approx(3800.0, abs=1.0)
        assert outline["height_mil"] == pytest.approx(1950.0, abs=1.0)
        assert outline["width_mm"] == pytest.approx(96.52, abs=0.05)
        assert len(outline["polylines"]) >= 1
        ol0 = outline["polylines"][0]
        assert ol0["bbox_raw_mil"] is not None
        assert isinstance(ol0["raw_source_bbox_verified"], bool)

        # 验证负旋转角归一化、U6 底面 0 焊盘免疫、380 过孔环宽、可见丝印与原生 DRC
        assert len(pcb_snap["components"]) == 295
        u6 = next(c for c in pcb_snap["components"] if c["designator"] == "U6")
        assert u6["layer"] == 2 and u6["pad_count"] == 0 and u6["smd_pad_count_bottom"] == 0
        assert all(0.0 <= c["rotation_deg"] < 360.0 for c in pcb_snap["components"])
        assert len(pcb_snap["vias"]) == 380
        assert pcb_snap["vias"][0]["annular_ring_mm"] == pytest.approx(0.1092, abs=0.002)
        assert len(pcb_snap["silkscreen"]["attributes_visible"]) >= 30
        assert pcb_snap["silkscreen"]["attributes_visible"][0]["bbox_mil"] is not None
        assert pcb_snap["netlist"]["line_count"] > 1000
        assert pcb_snap["native_drc"]["source_api"] == "pcb_Drc.checkDetailed"
        assert pcb_snap["native_drc"]["failed_items"] == 0

        # 2.5 校验沙盒自动切换 4 层嘉立创模板复跑原生 DRC（升级 1 实机验收）
        avail_tpls = pcb_snap["eda_rule_config"]["available_templates"]
        assert isinstance(avail_tpls, list) and len(avail_tpls) >= 2
        tr = pcb_snap["template_recheck"]
        assert tr["triggered"] is True
        assert tr["original_template_name"] == pcb_snap["eda_rule_config"]["config_name"]
        assert tr["recheck_executed"] is True, f"模板复跑失败: {tr}"
        assert tr["matched_template_name"] and tr["matched_template_name"] != tr["original_template_name"]
        assert tr["sandbox_epcb2_unchanged"] is True, "模板复跑修改了沙盒 .epcb2！"
        assert tr["recheck_drc"] is not None
        assert tr["recheck_drc"]["failed_items"] == 0

        # 输出实测指标便于审查记录
        print(
            f"\n[LIVE_M1] total={t_total:.2f}s sch={t_sch:.2f}s pcb={t_pcb:.2f}s "
            f"C1_probe=(verified={ol0['raw_source_bbox_verified']}, "
            f"single_get_probed={ol0['c1_single_get_probed']}, "
            f"single_get_fixed={ol0['c1_single_get_fixed']}, "
            f"raw_src_head={str(ol0['raw_source'])[:60]})"
        )
        print(
            f"[LIVE_M1_TEMPLATE_RECHECK] avail={avail_tpls} "
            f"orig={tr['original_template_name']!r} -> matched={tr['matched_template_name']!r} "
            f"orig_total={tr['original_drc_total']} recheck_total={tr['recheck_drc']['total_count']} "
            f"delta_new={tr['delta_new_count']} delta_resolved={tr['delta_resolved_count']} "
            f"sandbox_epcb2_unchanged={tr['sandbox_epcb2_unchanged']}"
        )

        # 3. 强验原工程 SHA-256 100% 零变动 + 零会话泄漏 + 锁已释放
        assert compute_dir_sha256(project_path.parent) == before_sha, "原工程 SHA-256 发生变化！"
        assert not (live_sandbox / ".lceda_sandbox.lock").exists()
        post_sessions = cli.session_list()
        assert post_sessions == pre_sessions, f"会话泄漏: before={pre_sessions}, after={post_sessions}"
        assert [s for s in post_sessions if s.get("origin") != "user"] == []
    finally:
        shutil.rmtree(live_sandbox, ignore_errors=True)


@pytest.mark.live_eda
def test_live_eda_m1_sch_autofix_replace_and_verify(request: pytest.FixtureRequest, tmp_path: Path) -> None:
    """实机核验 apply_sch_fix_plan 完整闭环：R2 同封装 replace -> 三段屏障 -> format 差值 0 / SCH_Drc 0 新增 / 非故障网 100% 恒等 / PCB 零改动 / 原工程 SHA-256 不变。"""
    project_path = _resolve_live_project(request)
    cli = LcedaCli()
    pre_sessions = cli.session_list()
    before_sha = compute_dir_sha256(project_path.parent)
    live_sandbox = Path(r"C:\lceda_work\pytest_live_m1_fix")
    out_dir = tmp_path / "live_fix_out"

    try:
        t0 = time.perf_counter()
        with cli.open_sandbox(project_path, sandbox_root=live_sandbox) as sess:
            sch_snap = sess.collect_sch_snapshot()
            r2 = next(c for c in sch_snap["components"] if c["designator"] == "R2")
            fix_plan = {
                "schema_version": "1.0.0",
                "project_id": sch_snap["metadata"]["project_id"],
                "actions": [{
                    "action_id": "ACT-LIVE-01",
                    "finding_id": "F-LIVE-01",
                    "op": "replace_component",
                    "target": {
                        "schematic_name": r2["schematic_name"],
                        "page_name": r2["page_name"],
                        "primitive_id": r2["primitive_id"],
                        "designator": "R2",
                    },
                    "params": {
                        "library_uuid": sch_snap["metadata"]["sys_lib_uuid"],
                        "target_lcsc_id": "C25744",
                        "target_device_name": "0402WGF1002TCE",
                        "expected_footprint": "0402",
                        "precheck": {"require_same_footprint": True, "require_pin_to_pin": True, "expected_pin_count": 2},
                    },
                    "expected_net_changes": [],
                }],
                "rejected_work_orders": [],
            }
            res = sess.apply_sch_fix_plan(
                fix_plan,
                baseline_format=sch_snap["format_baseline"],
                baseline_sch_drc=sch_snap["native_drc"],
                baseline_netlist=sch_snap["netlist"],
                output_dir=out_dir,
            )
        dt = time.perf_counter() - t0

        assert res["rolled_back"] is False
        assert res["applied_actions"][0]["method_used"] == "replace"
        pv = res["post_verify"]
        assert pv["persist_ready_ok"] is True
        assert pv["docs_consistent_ok"] is True
        assert pv["format_validate_lenient_ok"] is True
        assert pv["format_validate_delta_new_errors"] == 0
        assert pv["sch_drc_delta_new_errors"] == 0
        assert pv["sch_drc_delta_new_warns"] == 0
        assert pv["non_fault_nets_unchanged_ok"] is True
        assert pv["pcb_epcb2_unchanged_ok"] is True
        assert (out_dir / "fixed_project").is_dir()
        assert (out_dir / "sch_patch.diff").is_file()
        assert (out_dir / "sch_patch.diff").stat().st_size > 0
        print(f"\n[LIVE_M1_FIX] total={dt:.2f}s consistent_ms={pv['docs_consistent_ms']} method={res['applied_actions'][0]['method_used']}")

        assert compute_dir_sha256(project_path.parent) == before_sha, "原工程 SHA-256 发生变化！"
        post_sessions = cli.session_list()
        assert post_sessions == pre_sessions
        assert [s for s in post_sessions if s.get("origin") != "user"] == []
    finally:
        shutil.rmtree(live_sandbox, ignore_errors=True)
