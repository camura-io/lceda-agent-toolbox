"""模块一三态中文审查报告渲染器（纯 Python 标准库，零前端/模板依赖）。

输出：
- drc_report.md：中文 Markdown 报告（置顶 RULE_FLOOR_CLAMPED 红框、执行摘要与完整性凭证、分级证据表、
  沙盒自动切换工艺模板复跑对比、嘉立创标准叠层受控阻抗自动估算表、FAIL 双单位坐标、常驻展开 DOUBT 清单、
  自修与工单、豁免留痕、折叠 PASS）。
- drc_report.html：离线单文件自包含 HTML（内联极简 CSS + 零依赖纯 JS 筛选栏、三态徽章、DOUBT 琥珀色常驻展开、
  模板复跑卡片、阻抗估算表、坐标一键复制）。
"""

from __future__ import annotations

import html
import json
from pathlib import Path
from typing import Any

_TIER_ZH = {"standard": "L1 常规打样档", "precision": "L2 精密板档", "strict": "L3 严苛/高密/混压档"}
_SEV_RANK = {"FATAL": 0, "ERROR": 1, "WARN": 2, "INFO": 3}
_DEFAULT_DISCLAIMER = "内置硬底线参考嘉立创/JLCPCB 常规公开工艺能力表，最终可制造性以嘉立创下单系统 DFM 实时审核为准。"
_DEFAULT_IMP_DISCLAIMER = "解析估算基于 Hammerstad-Jensen 微带线/边缘耦合差分模型（误差约 ±5%~8%），最终受控阻抗认证以嘉立创下单叠层 2D 场解算结果为准。"


def _md_cell(text: Any) -> str:
    return str(text if text is not None else "—").replace("|", r"\|").replace("\n", "<br>")


def _fmt_target(f: dict[str, Any]) -> str:
    parts = []
    des = [str(x) for x in (f.get("designators") or []) if x]
    nets = [str(x) for x in (f.get("nets") or []) if x]
    if des:
        parts.append(", ".join(des))
    if nets:
        parts.append("网: " + ", ".join(nets))
    return " / ".join(parts) if parts else "—"


def _fmt_location(loc: dict[str, Any] | None) -> tuple[str, str]:
    """返回 (展示文本, 纯坐标复制串)。"""
    if not loc:
        return "—", ""
    parts = []
    if loc.get("sheet"):
        parts.append(f"页:{loc['sheet']}")
    if loc.get("layer") is not None:
        parts.append(f"层:{loc['layer']}")
    copy_str = ""
    if loc.get("x_mm") is not None and loc.get("y_mm") is not None:
        mm_s = f"({float(loc['x_mm']):.2f}, {float(loc['y_mm']):.2f}) mm"
        copy_str = f"{float(loc['x_mm']):.2f},{float(loc['y_mm']):.2f}"
        if loc.get("x_mil") is not None and loc.get("y_mil") is not None:
            mil_s = f"({float(loc['x_mil']):.1f}, {float(loc['y_mil']):.1f}) mil"
            parts.append(f"{mm_s} / {mil_s}")
        else:
            parts.append(mm_s)
    elif loc.get("x_mil") is not None and loc.get("y_mil") is not None:
        parts.append(f"({float(loc['x_mil']):.1f}, {float(loc['y_mil']):.1f}) mil")
    return (" ".join(parts) if parts else "—"), copy_str


def _fmt_kv(obj: dict[str, Any] | None) -> str:
    if not obj:
        return "—"
    return ", ".join(f"{k}={v}" for k, v in obj.items() if v is not None)


def _fmt_mil_mm(mil_val: Any, mm_val: Any) -> str:
    has_mil = mil_val is not None
    has_mm = mm_val is not None
    if has_mil and has_mm:
        return f"{float(mil_val):.2f} mil ({float(mm_val):.3f} mm)"
    if has_mil:
        return f"{float(mil_val):.2f} mil"
    if has_mm:
        return f"{float(mm_val):.3f} mm"
    return "—"


def _fmt_length_skew(length_mm: Any, skew_mm: Any) -> str:
    parts: list[str] = []
    if isinstance(length_mm, dict):
        vals = [f"{k}:{float(v):.2f}" for k, v in length_mm.items() if v is not None]
        if vals:
            parts.append(" / ".join(vals) + " mm")
    elif length_mm is not None:
        parts.append(f"{float(length_mm):.2f} mm")
    if skew_mm is not None:
        parts.append(f"ΔL={float(skew_mm):.3f} mm")
    return " ｜ ".join(parts) if parts else "—"


def _fmt_ref_plane(ref: Any) -> str:
    if ref is None:
        return "—"
    if isinstance(ref, dict):
        return str(ref.get("summary_zh") or ref.get("status") or _fmt_kv(ref))
    return str(ref)


def _fmt_violation_row(v: dict[str, Any]) -> tuple[str, str, str, str, str]:
    rule = str(v.get("rule_name") or v.get("rule") or "—")
    etype = str(v.get("error_type") or v.get("type") or "—")
    objs = [str(v[k]) for k in ("obj1", "obj2") if v.get(k)]
    obj_s = " ↔ ".join(objs) if objs else "—"
    loc_txt, _ = _fmt_location({
        "layer": (v.get("layer_ids") or [None])[0] if isinstance(v.get("layer_ids"), list) else v.get("layer"),
        "x_mm": v.get("x_mm"),
        "y_mm": v.get("y_mm"),
        "x_mil": v.get("x_mil"),
        "y_mil": v.get("y_mil"),
    })
    expl = str(v.get("explanation") or v.get("message") or "—")
    return rule, etype, obj_s, loc_txt, expl


def _extract_pcb_automation(report: dict[str, Any]) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    auto = report.get("pcb_automation")
    if not isinstance(auto, dict):
        return None, []
    tr = auto.get("template_recheck")
    tr_valid = (
        tr
        if isinstance(tr, dict) and (tr.get("triggered") or tr.get("recheck_executed") or tr.get("matched_template_name"))
        else None
    )
    imps = [x for x in (auto.get("impedance_estimates") or []) if isinstance(x, dict)]
    return tr_valid, imps


def _recheck_counts(tr: dict[str, Any]) -> tuple[int, int, int, int, str, int]:
    orig_total = int(tr.get("original_drc_total") or 0)
    rd = tr.get("recheck_drc") if isinstance(tr.get("recheck_drc"), dict) else {}
    recheck_total = int(rd.get("total_count") if rd.get("total_count") is not None else (tr.get("recheck_drc_total") or 0))
    delta_new = int(tr.get("delta_new_count") if tr.get("delta_new_count") is not None else len(tr.get("new_violations") or []))
    delta_res = int(tr.get("delta_resolved_count") if tr.get("delta_resolved_count") is not None else len(tr.get("resolved_violations") or []))
    state = str(rd.get("state") or ("executed" if tr.get("recheck_executed") else "skipped"))
    failed_items = int(rd.get("failed_items") or 0)
    return orig_total, recheck_total, delta_new, delta_res, state, failed_items


def _split_findings(report: dict[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    findings = list(report.get("findings") or [])
    fails = sorted([f for f in findings if f.get("status") == "FAIL" and not f.get("exempted")], key=lambda x: (_SEV_RANK.get(str(x.get("severity")), 9), str(x.get("rule_id"))))
    doubts = list(report.get("doubt_checklist") or [f for f in findings if f.get("status") == "DOUBT" and not f.get("exempted")])
    passes = [f for f in findings if f.get("status") == "PASS" and not f.get("exempted")]
    exempted = list(report.get("exempted_items") or [f for f in findings if f.get("exempted")])
    return fails, doubts, passes, exempted


def _render_md_template_recheck(tr: dict[str, Any], integ: dict[str, Any]) -> list[str]:
    orig_total, recheck_total, delta_new, delta_res, state, failed_items = _recheck_counts(tr)
    executed = bool(tr.get("recheck_executed", False))
    epcb_ok = bool(tr.get("sandbox_epcb2_unchanged", integ.get("sandbox_epcb2_unchanged", True)))
    orig_ok = integ.get("original_unchanged", True)
    lines = [
        "## 🔄 沙盒自动切换工艺模板复跑对比",
        "",
        "| 核验项 | 实测结果 |",
        "| :--- | :--- |",
        f"| **原工程配置模板 → 自动匹配模板** | `{_md_cell(tr.get('original_template_name'))}` → **`{_md_cell(tr.get('matched_template_name') or '未匹配')}`** |",
        f"| **沙盒复跑执行状态** | {'✅ 已在临时沙盒内存中完成复跑（零 save）' if executed else '⚠️ 未执行复跑'}" + (f"（原因：`{_md_cell(tr.get('recheck_error'))}`）" if tr.get("recheck_error") else "") + " |",
        f"| **原生 DRC 违例数变化** | `{orig_total}` → **`{recheck_total}`**（新增 **`+{delta_new}`** / 消除 **`-{delta_res}`**，`state={state}`, `failedItems={failed_items}`） |",
        f"| **零写入安全凭证** | 沙盒 `.epcb2` SHA-256：{'✅ 100% 未变' if epcb_ok else '❌ 异常变化'} ｜ 原工程目录：{'✅ 零改动' if orig_ok else '❌ 异常'} |",
        "",
    ]
    new_v = list(tr.get("new_violations") or [])
    if new_v:
        lines.extend([
            f"### 匹配模板新增违例明细（共 {len(new_v)} 项）",
            "",
            "| 规则名 | 违例类型 | 涉及对象 | 精确坐标 (`mm` / `mil`) | 说明 |",
            "| :--- | :--- | :--- | :--- | :--- |",
        ])
        for v in new_v[:30]:
            rule, etype, obj_s, loc_txt, expl = _fmt_violation_row(v)
            lines.append(f"| `{_md_cell(rule)}` | `{_md_cell(etype)}` | {_md_cell(obj_s)} | {_md_cell(loc_txt)} | {_md_cell(expl)} |")
        lines.append("")
    res_v = list(tr.get("resolved_violations") or [])
    if res_v:
        lines.append(f"> ℹ️ 切换至匹配模板后消除违例 **{len(res_v)}** 项（首条示例：`{_md_cell((res_v[0].get('rule_name') or res_v[0].get('error_type') or '—'))}`）。")
        lines.append("")
    return lines


def _render_md_impedance(imps: list[dict[str, Any]]) -> list[str]:
    lines = [
        f"## ⚡ 嘉立创标准叠层受控阻抗自动估算表（共 {len(imps)} 组高速/差分网络）",
        "",
        "| 网络 / 差分对 | 类型与目标 | 所在层 | 实测线宽 $W$ | 实测平行净距 $S$ | 长度与等长差 $\\Delta L$ | 参考地平面 | 推荐叠层 |",
        "| :--- | :-: | :-: | :--- | :--- | :--- | :--- | :-: |",
    ]
    disclaimers: list[str] = []
    for item in imps:
        kind_zh = "差分" if str(item.get("kind") or "").lower() == "differential" else "单端"
        tgt = item.get("target_ohm")
        tol = item.get("tolerance_pct")
        tgt_s = f"{kind_zh} {float(tgt):.0f}Ω" + (f" ±{float(tol):.0f}%" if tol is not None else "") if tgt is not None else kind_zh
        w_s = _fmt_mil_mm(item.get("measured_width_mil"), item.get("measured_width_mm"))
        s_s = _fmt_mil_mm(item.get("measured_spacing_mil"), item.get("measured_spacing_mm"))
        l_s = _fmt_length_skew(item.get("length_mm"), item.get("length_skew_mm"))
        ref_s = _fmt_ref_plane(item.get("ref_plane_status"))
        rec_st = str(item.get("recommended_stackup") or "—")
        lines.append(f"| **`{_md_cell(item.get('pair_or_net'))}`** | {_md_cell(tgt_s)} | `L{_md_cell(item.get('layer_id'))}` | {_md_cell(w_s)} | {_md_cell(s_s)} | {_md_cell(l_s)} | {_md_cell(ref_s)} | **`{_md_cell(rec_st)}`** |")
        if item.get("disclaimer_zh") and str(item["disclaimer_zh"]) not in disclaimers:
            disclaimers.append(str(item["disclaimer_zh"]))

    lines.extend([
        "",
        "### 各嘉立创标准叠层估算对比与推荐线宽",
        "",
        "| 网络 / 差分对 | 嘉立创标准叠层 | 介质厚 $H$ / $\\varepsilon_r$ | 估算阻抗 $Z_{\\text{est}}$ | 偏差 | 容差判定 | 推荐目标线宽 $W_{\\text{rec}}$ |",
        "| :--- | :--- | :-: | :-: | :-: | :-: | :--- |",
    ])
    for item in imps:
        net_s = str(item.get("pair_or_net") or "—")
        rec_st = str(item.get("recommended_stackup") or "")
        for sr in item.get("stackup_results") or []:
            sid = str(sr.get("stackup_id") or "—")
            sid_disp = f"**`{sid}`** ⭐" if (rec_st and sid == rec_st) else f"`{sid}`"
            h_er = (
                f"{float(sr['dielectric_h_mm']):.4f} mm / εr={float(sr['er']):.2f}"
                if (sr.get("dielectric_h_mm") is not None and sr.get("er") is not None)
                else "—"
            )
            z_s = f"{float(sr['estimated_ohm']):.1f} Ω" if sr.get("estimated_ohm") is not None else "—"
            d_s = f"{float(sr['delta_pct']):+.1f}%" if sr.get("delta_pct") is not None else "—"
            ok_s = "✅ 达标" if sr.get("within_tolerance") else "⚠️ 偏离"
            rw_s = _fmt_mil_mm(sr.get("recommended_width_mil"), sr.get("recommended_width_mm"))
            lines.append(f"| `{_md_cell(net_s)}` | {sid_disp} | {_md_cell(h_er)} | {_md_cell(z_s)} | {_md_cell(d_s)} | {ok_s} | {_md_cell(rw_s)} |")
    lines.append("")
    lines.append(f"> *阻抗估算注脚：{disclaimers[0] if disclaimers else _DEFAULT_IMP_DISCLAIMER}*")
    lines.append("")
    return lines


def render_markdown(report: dict[str, Any]) -> str:
    """将 drc_report.json (Schema 1.0.0) 渲染为中文 Markdown 报告。"""
    meta = report.get("run_meta") or {}
    integ = report.get("integrity") or {}
    ca = report.get("config_audit") or {}
    summ = report.get("summary") or {}
    errors = list(report.get("errors") or [])
    clamps = list(ca.get("floor_clamps") or [])
    notices = list(ca.get("tradeoff_notices") or [])
    fails, doubts, passes, exempted = _split_findings(report)
    af = report.get("autofix_summary")
    tr, imps = _extract_pcb_automation(report)

    tier = str(ca.get("effective_tier") or "standard")
    tier_zh = _TIER_ZH.get(tier, tier)
    lines: list[str] = [
        "# 嘉立创EDA 双端增强智能 DRC 审查报告",
        "",
        f"> **工程路径**：`{meta.get('project_path', '—')}` ｜ **运行模式**：`{meta.get('mode', 'audit')}` ｜ **CLI 版本**：`JLCEDA Pro {meta.get('eda_version', '—')}`  ",
        f"> **审查时间**：`{meta.get('finished_at') or meta.get('started_at') or '—'}` ｜ **规则文件**：`{ca.get('rules_file') or '默认基线'}` ｜ **生效分级**：**`{tier_zh} ({tier})`** ｜ **总状态**：**`{report.get('overall_status', '—')}`**（退出码 `{report.get('exit_code', 0)}`）",
        "",
    ]

    # 强制置顶红框：RULE_FLOOR_CLAMPED
    if clamps:
        lines.append(f"> [!CAUTION]\n> **🚨 规则硬底线钳位告警（`RULE_FLOOR_CLAMPED`，共 {len(clamps)} 项）**：检测到自定义规则试图放宽嘉立创制程或电气安全硬底线，引擎已强制钳回安全值（`strict_config={ca.get('strict_config', False)}`）！")
        lines.append("")
        lines.append("| 配置路径 | 请求值 | 强制钳回值 | 条款依据 | 原因说明 |")
        lines.append("| :--- | :-: | :-: | :--- | :--- |")
        for c in clamps:
            u = c.get("unit") or ""
            lines.append(f"| `{_md_cell(c.get('param_path'))}` | `{_md_cell(c.get('requested_value'))} {u}` | **`{_md_cell(c.get('clamped_value'))} {u}`** | `{_md_cell(c.get('clause_id'))}` | {_md_cell(c.get('reason_zh'))} |")
        lines.append("")

    # 错误阻断区
    if errors:
        lines.append("> [!WARNING]\n> **⛔ 执行阻断 / 异常错误列表**：")
        for err in errors:
            lines.append(f"> - **`{err.get('code', 'ERROR')}`**：{err.get('message', '')}")
        lines.append("")

    # 工艺口径 / 降档提醒
    if notices:
        lines.append("> [!NOTE]\n> **工艺口径与规则提示**：")
        for n in notices:
            lines.append(f"> - `{n.get('code', 'NOTE')}`：{n.get('message_zh') or n.get('message') or ''}")
        lines.append("")

    # 一、执行摘要与安全完整性凭证
    sha_ok = integ.get("original_unchanged")
    sha_txt = "✅ 100% 未变更（原目录零改动）" if sha_ok is True else ("❌ 检测到变动" if sha_ok is False else "—")
    ns = summ.get("native_sch_drc_counts") or {}
    np_ = summ.get("native_pcb_drc_counts") or {}
    recheck_note = ""
    if integ.get("sandbox_template_recheck_performed"):
        ep_ok = integ.get("sandbox_epcb2_unchanged", True)
        recheck_note = f"；沙盒模板复跑已完成（`.epcb2` {'✅ 未变' if ep_ok else '❌ 异常'}）"
    lines.extend([
        "## 一、执行摘要与安全完整性凭证",
        "",
        "| 结论统计 | 数值 | 安全与完整性凭证 | 核验状态 |",
        "| :--- | :-: | :--- | :--- |",
        f"| 🔴 **FAIL（确认违规）** | **{summ.get('fail_count', len(fails))}** | **原工程 SHA-256 完整性** | {sha_txt}（文件数 `{integ.get('original_file_count', 0)}`） |",
        f"| 🟡 **DOUBT（待人工确认）** | **{summ.get('doubt_count', len(doubts))}** | **PCB 写入操作次数** | **`{integ.get('pcb_write_ops_count', 0)}`（100% 只读保证{recheck_note}）** |",
        f"| 🟢 **PASS（确认通过）** | **{summ.get('pass_count', len(passes))}** | **原生 SCH_Drc 状态** | `fatal={ns.get('fatal_error', 0)}, error={ns.get('error', 0)}, warn={ns.get('warn', 0)}` |",
        f"| 📋 **豁免 / 放行项** | **{summ.get('exempted_count', len(exempted))}** | **原生 PCB_Drc.checkDetailed** | `state={np_.get('state', '—')}, total={np_.get('total_count', 0)}, failedItems={np_.get('failed_items', 0)}` |",
        f"| 🔧 **高危处置前 → 后** | **`{summ.get('unresolved_high_risk_before', len(fails))} → {summ.get('unresolved_high_risk_after', len(fails))}`** | **`format validate` 新增 ERROR** | **`{integ.get('format_delta_new_errors', 0)}`**（`drc_checks_executed={integ.get('drc_checks_executed', False)}`） |",
        "",
        f"> *免责提示：{report.get('disclaimer') or _DEFAULT_DISCLAIMER}*",
        "",
    ])

    # 二、精密板自动分级命中证据表
    lines.extend([
        f"## 二、精密板自动分级命中证据表（生效：**{tier_zh} `{tier}`**，模式：`{ca.get('tier_mode', 'auto')}`）",
        "",
        "| 维度 | 指标 | 实测值 | 命中档位 | 触发证据说明 |",
        "| :-: | :--- | :--- | :-: | :--- |",
    ])
    for ev in ca.get("tier_evidence") or []:
        lines.append(f"| `{_md_cell(ev.get('dimension_id'))}` | `{_md_cell(ev.get('indicator'))}` | {_md_cell(ev.get('measured'))} | **{_md_cell(ev.get('triggered_tier'))}** | {_md_cell(ev.get('evidence_zh'))} |")
    if not (ca.get("tier_evidence") or []):
        lines.append("| — | — | 无 PCB 维度数据 | — | 纯原理图或早停模式 |")
    lines.append("")

    # 新增自动增强卡片：沙盒切模板复跑对比 & 嘉立创标准叠层受控阻抗估算
    if tr is not None:
        lines.extend(_render_md_template_recheck(tr, integ))
    if imps:
        lines.extend(_render_md_impedance(imps))

    # 三、FAIL 确认违规清单
    lines.extend([f"## 三、🔴 `FAIL` 确认违规与精确坐标整改清单（共 {len(fails)} 项）", ""])
    if fails:
        lines.append("| 级别 | 规则 ID | 域 | 位号 / 网络 | 精确坐标 (`mm` / `mil`) | 诊断与算式依据 | 整改建议 |")
        lines.append("| :-: | :--- | :-: | :--- | :--- | :--- | :--- |")
        for f in fails:
            loc_txt, _ = _fmt_location(f.get("location"))
            title_s = str(f.get("title") or "").strip()
            msg_s = str(f.get("message") or "").strip()
            diag = f"**{title_s}**：{msg_s}" if (title_s and msg_s and title_s != msg_s) else (msg_s or title_s)
            if f.get("formula_evidence"):
                diag = f"{diag}<br>`{f['formula_evidence']}`"
            lines.append(f"| `{_md_cell(f.get('severity'))}` | `{_md_cell(f.get('rule_id'))}` | `{_md_cell(f.get('domain'))}` | {_md_cell(_fmt_target(f))} | {_md_cell(loc_txt)} | {_md_cell(diag)} | {_md_cell(f.get('suggestion'))} |")
    else:
        lines.append("✅ 未检出确认硬违规（`FAIL == 0`）。")
    lines.append("")

    # 四、DOUBT 疑问待人工确认清单（独立高亮，绝不折叠隐藏！）
    lines.extend([f"## 四、🟡 `DOUBT` 疑问待人工确认清单（共 {len(doubts)} 项 — 独立常驻展示，绝不静默放行！）", ""])
    if doubts:
        lines.append("| 规则 ID | 域 | 存疑对象 | 精确坐标 | 存疑原因（为何无法 100% 机器断定） | 工程师 5 秒确认动作 |")
        lines.append("| :--- | :-: | :--- | :--- | :--- | :--- |")
        for d in doubts:
            loc_txt, _ = _fmt_location(d.get("location"))
            reason = d.get("doubt_reason") or d.get("message") or d.get("title") or ""
            ce = d.get("candidate_exemption")
            if isinstance(ce, dict) and ce.get("tag"):
                reason += f"<br>*(语义复核线索 `{ce['tag']}`: {ce.get('query_hint', '')})*"
            lines.append(f"| `{_md_cell(d.get('rule_id'))}` | `{_md_cell(d.get('domain'))}` | {_md_cell(_fmt_target(d))} | {_md_cell(loc_txt)} | {_md_cell(reason)} | {_md_cell(d.get('suggestion'))} |")
    else:
        lines.append("本次检查无待人工确认存疑项（`DOUBT == 0`）。")
    lines.append("")

    # 五、原理图白名单自修与受控改版工单
    if af is not None:
        applied = list(af.get("applied_actions") or [])
        wos = list(af.get("rejected_work_orders") or [])
        pv = af.get("post_verify") or {}
        lines.extend([
            "## 五、🔧 原理图白名单自修 Diff 与受控改版工单",
            "",
            f"- **回滚状态**：`rolled_back={af.get('rolled_back', False)}`" + (f"（原因：{af.get('rollback_reason')}）" if af.get("rollback_reason") else ""),
            f"- **写后复验**：`format_delta_new_errors={pv.get('format_validate_delta_new_errors', 0)}`, `sch_drc_delta_new_errors={pv.get('sch_drc_delta_new_errors', 0)}`, `non_fault_nets_unchanged_ok={pv.get('non_fault_nets_unchanged_ok', True)}`",
            "",
            f"### 5.1 已自动安全修复项（共 {len(applied)} 项）",
            "",
        ])
        if applied:
            lines.append("| 动作 ID | 动作类型 (`op`) | 目标位号/网 | 执行方式 | 状态 |")
            lines.append("| :--- | :--- | :--- | :--- | :-: |")
            for a in applied:
                lines.append(f"| `{_md_cell(a.get('action_id'))}` | `{_md_cell(a.get('op'))}` | {_md_cell(a.get('designator') or a.get('target'))} | `{_md_cell(a.get('method_used', a.get('op')))}` | {'✅' if a.get('ok', True) else '❌'} |")
        else:
            lines.append("无自动修复动作。")
        lines.extend(["", f"### 5.2 安全拒改项 —— 受控改版工单（共 {len(wos)} 项）", ""])
        if wos:
            lines.append("| 工单 ID | 涉及位号 | 拒改红线码 | 拒改原因 | 推荐手工改版步骤 |")
            lines.append("| :--- | :--- | :--- | :--- | :--- |")
            for w in wos:
                des_s = ", ".join(w.get("designators") or []) or "—"
                steps = "<br>".join(w.get("recommended_manual_steps") or []) or "—"
                lines.append(f"| `{_md_cell(w.get('work_order_id'))}` | {_md_cell(des_s)} | `{_md_cell(w.get('refusal_code'))}` | {_md_cell(w.get('reason'))} | {_md_cell(steps)} |")
        else:
            lines.append("无拒改工单。")
        lines.append("")

    # 六、合法例外与白名单豁免留痕
    lines.extend([f"## 六、📋 合法例外放行与白名单豁免留痕（共 {len(exempted)} 项）", ""])
    if exempted:
        for ex in exempted:
            lines.append(f"- `{ex.get('rule_id', 'EXEMPT')}` **{_fmt_target(ex)}**：{ex.get('exemption_reason') or ex.get('reason') or ex.get('message') or ''}")
    else:
        lines.append("本次审查未触发豁免放行项。")
    lines.append("")

    # 七、PASS 通过项汇总（可折叠）
    lines.extend([
        f"## 七、🟢 `PASS` 通过项汇总（共 {len(passes)} 项）",
        "",
        "<details><summary>点击展开全部通过规则明细</summary>",
        "",
    ])
    if passes:
        lines.append("| 规则 ID | 域 | 标题 | 实测值 |")
        lines.append("| :--- | :-: | :--- | :--- |")
        for p in passes:
            lines.append(f"| `{_md_cell(p.get('rule_id'))}` | `{_md_cell(p.get('domain'))}` | {_md_cell(p.get('title'))} | {_md_cell(_fmt_kv(p.get('measured')))} |")
    else:
        lines.append("无显式 PASS 发现条目。")
    lines.extend(["", "</details>", ""])
    return "\n".join(lines)


def _e(val: Any) -> str:
    return html.escape(str(val if val is not None else "—"), quote=True)


def _render_html_template_recheck(tr: dict[str, Any], integ: dict[str, Any]) -> str:
    orig_total, recheck_total, delta_new, delta_res, state, failed_items = _recheck_counts(tr)
    executed = bool(tr.get("recheck_executed", False))
    epcb_ok = bool(tr.get("sandbox_epcb2_unchanged", integ.get("sandbox_epcb2_unchanged", True)))
    orig_ok = integ.get("original_unchanged", True)
    status_badge = (
        "<span class='badge badge-pass'>✅ 沙盒内存复跑完成</span>"
        if executed
        else "<span class='badge badge-warn'>⚠️ 未执行复跑</span>"
    )
    err_note = f"<p><strong>复跑说明：</strong><code>{_e(tr.get('recheck_error'))}</code></p>" if tr.get("recheck_error") else ""
    delta_badge = (
        f"<span class='badge badge-fail'>新增 +{delta_new}</span>"
        if delta_new > 0
        else "<span class='badge badge-pass'>新增 0</span>"
    )

    new_v = list(tr.get("new_violations") or [])
    new_html = ""
    if new_v:
        rows = ""
        for v in new_v[:30]:
            rule, etype, obj_s, loc_txt, expl = _fmt_violation_row(v)
            rows += (
                f"<tr><td><code>{_e(rule)}</code></td><td><code>{_e(etype)}</code></td>"
                f"<td>{_e(obj_s)}</td><td>{_e(loc_txt)}</td><td>{_e(expl)}</td></tr>"
            )
        new_html = (
            f"<h3>匹配模板新增违例明细（{len(new_v)}）</h3>"
            f"<table><thead><tr><th>规则名</th><th>违例类型</th><th>涉及对象</th><th>精确坐标 (mm/mil)</th><th>说明</th></tr></thead><tbody>{rows}</tbody></table>"
        )

    res_v = list(tr.get("resolved_violations") or [])
    res_html = ""
    if res_v:
        items = "".join(
            f"<li><code>{_e(v.get('rule_name') or v.get('error_type') or '—')}</code>：{_e(v.get('explanation') or v.get('message') or '—')}</li>"
            for v in res_v[:10]
        )
        res_html = f"<h3>切换后消除违例（{len(res_v)}）</h3><ul>{items}</ul>"

    return (
        "<section class='card card-auto' id='template-recheck-section'>"
        f"<h2>🔄 沙盒自动切换工艺模板复跑对比 {status_badge}</h2>"
        f"{err_note}"
        "<table><thead><tr><th>原工程模板</th><th>自动匹配嘉立创模板</th><th>原生 DRC 违例变化</th><th>新增 / 消除</th><th>零写入安全凭证</th></tr></thead><tbody>"
        f"<tr><td><code>{_e(tr.get('original_template_name'))}</code></td>"
        f"<td><strong><code>{_e(tr.get('matched_template_name') or '未匹配')}</code></strong></td>"
        f"<td><code>{orig_total}</code> → <strong><code>{recheck_total}</code></strong> <small>(state={_e(state)}, failedItems={failed_items})</small></td>"
        f"<td>{delta_badge} / 消除 -{delta_res}</td>"
        f"<td>沙盒 <code>.epcb2</code>：{'✅ SHA-256 100% 未变' if epcb_ok else '❌ 变动'}<br>原工程：{'✅ 零改动' if orig_ok else '❌ 异常'}</td></tr>"
        "</tbody></table>"
        f"{new_html}{res_html}"
        "</section>"
    )


def _render_html_impedance(imps: list[dict[str, Any]]) -> str:
    overview_rows = ""
    detail_rows = ""
    disclaimers: list[str] = []
    for item in imps:
        is_diff = str(item.get("kind") or "").lower() == "differential"
        kind_badge = "<span class='badge badge-tier'>差分</span>" if is_diff else "<span class='badge badge-neutral'>单端</span>"
        tgt = item.get("target_ohm")
        tol = item.get("tolerance_pct")
        tgt_s = f"{float(tgt):.0f}Ω" + (f" ±{float(tol):.0f}%" if tol is not None else "") if tgt is not None else "—"
        w_s = _fmt_mil_mm(item.get("measured_width_mil"), item.get("measured_width_mm"))
        s_s = _fmt_mil_mm(item.get("measured_spacing_mil"), item.get("measured_spacing_mm"))
        l_s = _fmt_length_skew(item.get("length_mm"), item.get("length_skew_mm"))
        ref_s = _fmt_ref_plane(item.get("ref_plane_status"))
        rec_st = str(item.get("recommended_stackup") or "")
        net_s = str(item.get("pair_or_net") or "—")
        overview_rows += (
            f"<tr><td><strong><code>{_e(net_s)}</code></strong></td>"
            f"<td>{kind_badge} {_e(tgt_s)}</td><td><code>L{_e(item.get('layer_id'))}</code></td>"
            f"<td>{_e(w_s)}</td><td>{_e(s_s)}</td><td>{_e(l_s)}</td>"
            f"<td>{_e(ref_s)}</td><td><strong><code>{_e(rec_st or '—')}</code></strong></td></tr>"
        )
        if item.get("disclaimer_zh") and str(item["disclaimer_zh"]) not in disclaimers:
            disclaimers.append(str(item["disclaimer_zh"]))

        for sr in item.get("stackup_results") or []:
            sid = str(sr.get("stackup_id") or "—")
            is_rec = bool(rec_st and sid == rec_st)
            rec_tag = " <span class='badge badge-pass'>⭐ 推荐</span>" if is_rec else ""
            h_er = (
                f"{float(sr['dielectric_h_mm']):.4f} mm / εr={float(sr['er']):.2f}"
                if (sr.get("dielectric_h_mm") is not None and sr.get("er") is not None)
                else "—"
            )
            z_s = f"{float(sr['estimated_ohm']):.1f} Ω" if sr.get("estimated_ohm") is not None else "—"
            d_s = f"{float(sr['delta_pct']):+.1f}%" if sr.get("delta_pct") is not None else "—"
            ok_badge = "<span class='badge badge-pass'>✅ 达标</span>" if sr.get("within_tolerance") else "<span class='badge badge-warn'>⚠️ 偏离</span>"
            rw_s = _fmt_mil_mm(sr.get("recommended_width_mil"), sr.get("recommended_width_mm"))
            row_cls = " class='rec-row'" if is_rec else ""
            detail_rows += (
                f"<tr{row_cls}><td><code>{_e(net_s)}</code></td><td><code>{_e(sid)}</code>{rec_tag}</td>"
                f"<td>{_e(h_er)}</td><td><strong>{_e(z_s)}</strong></td><td>{_e(d_s)}</td>"
                f"<td>{ok_badge}</td><td>{_e(rw_s)}</td></tr>"
            )

    disc_txt = disclaimers[0] if disclaimers else _DEFAULT_IMP_DISCLAIMER
    return (
        "<section class='card card-auto' id='impedance-section'>"
        f"<h2>⚡ 嘉立创标准叠层受控阻抗自动估算表（{len(imps)} 组高速/差分网络）</h2>"
        "<table><thead><tr><th>网络 / 差分对</th><th>类型与目标</th><th>层</th><th>实测线宽 W</th><th>实测平行净距 S</th><th>长度 / 等长差 ΔL</th><th>参考地平面</th><th>推荐叠层</th></tr></thead>"
        f"<tbody>{overview_rows}</tbody></table>"
        "<h3>各嘉立创标准叠层估算对比与推荐线宽</h3>"
        "<table><thead><tr><th>网络 / 差分对</th><th>嘉立创叠层</th><th>介质厚 H / εr</th><th>估算阻抗 Z_est</th><th>偏差</th><th>容差判定</th><th>推荐目标线宽 W_rec</th></tr></thead>"
        f"<tbody>{detail_rows or '<tr><td colspan=7>无叠层估算明细</td></tr>'}</tbody></table>"
        f"<p class='disclaimer'>{_e(disc_txt)}</p>"
        "</section>"
    )


def render_html(report: dict[str, Any]) -> str:
    """渲染零外部依赖单文件 HTML 报告（DOUBT 琥珀色常驻展开，严禁折叠；含纯内联 JS 筛选栏）。"""
    meta = report.get("run_meta") or {}
    integ = report.get("integrity") or {}
    ca = report.get("config_audit") or {}
    summ = report.get("summary") or {}
    errors = list(report.get("errors") or [])
    clamps = list(ca.get("floor_clamps") or [])
    notices = list(ca.get("tradeoff_notices") or [])
    fails, doubts, passes, exempted = _split_findings(report)
    af = report.get("autofix_summary")
    tr, imps = _extract_pcb_automation(report)
    tier = str(ca.get("effective_tier") or "standard")
    tier_zh = _TIER_ZH.get(tier, tier)

    clamp_html = ""
    if clamps:
        rows = "".join(
            f"<tr><td><code>{_e(c.get('param_path'))}</code></td><td>{_e(c.get('requested_value'))} {_e(c.get('unit') or '')}</td>"
            f"<td><strong>{_e(c.get('clamped_value'))} {_e(c.get('unit') or '')}</strong></td><td><code>{_e(c.get('clause_id'))}</code></td><td>{_e(c.get('reason_zh'))}</td></tr>"
            for c in clamps
        )
        clamp_html = (
            f"<section class='banner-danger'><h2>🚨 规则硬底线钳位告警（RULE_FLOOR_CLAMPED，共 {len(clamps)} 项）</h2>"
            "<p>检测到自定义配置企图放宽嘉立创制程或电气安全硬底线，引擎已强制钳回安全值防止刷假 PASS。</p>"
            f"<table><thead><tr><th>配置项</th><th>请求值</th><th>钳回值</th><th>条款</th><th>说明</th></tr></thead><tbody>{rows}</tbody></table></section>"
        )

    err_html = ""
    if errors:
        items = "".join(f"<li><code>{_e(er.get('code'))}</code>: {_e(er.get('message'))}</li>" for er in errors)
        err_html = f"<section class='banner-danger'><h2>⛔ 执行异常与阻断事件</h2><ul>{items}</ul></section>"

    notice_html = ""
    if notices:
        items = "".join(f"<li><code>{_e(n.get('code'))}</code>: {_e(n.get('message_zh') or n.get('message'))}</li>" for n in notices)
        notice_html = f"<section class='banner-info'><h3>ℹ️ 工艺口径与规则留痕</h3><ul>{items}</ul></section>"

    tier_rows = "".join(
        f"<tr><td><code>{_e(ev.get('dimension_id'))}</code></td><td><code>{_e(ev.get('indicator'))}</code></td>"
        f"<td>{_e(ev.get('measured'))}</td><td><span class='badge badge-tier'>{_e(ev.get('triggered_tier'))}</span></td><td>{_e(ev.get('evidence_zh'))}</td></tr>"
        for ev in (ca.get("tier_evidence") or [])
    )

    recheck_html = _render_html_template_recheck(tr, integ) if tr is not None else ""
    impedance_html = _render_html_impedance(imps) if imps else ""

    fail_rows = ""
    for f in fails:
        loc_txt, copy_s = _fmt_location(f.get("location"))
        btn = f" <button type='button' class='copy-btn' onclick=\"copyCoord(this, '{_e(copy_s)}')\">复制坐标</button>" if copy_s else ""
        fe = f"<br><code class='formula'>{_e(f['formula_evidence'])}</code>" if f.get("formula_evidence") else ""
        title_s = str(f.get("title") or "").strip()
        msg_s = str(f.get("message") or "").strip()
        if title_s and msg_s and title_s != msg_s:
            diag_html = f"<strong>{_e(title_s)}</strong>：{_e(msg_s)}"
        else:
            diag_html = _e(msg_s or title_s)
        fail_rows += (
            f"<tr><td><span class='badge badge-fail'>{_e(f.get('severity'))}</span></td><td><code>{_e(f.get('rule_id'))}</code></td>"
            f"<td>{_e(f.get('domain'))}</td><td>{_e(_fmt_target(f))}</td><td>{_e(loc_txt)}{btn}</td>"
            f"<td>{diag_html}{fe}</td><td>{_e(f.get('suggestion'))}</td></tr>"
        )

    doubt_rows = ""
    for d in doubts:
        loc_txt, _ = _fmt_location(d.get("location"))
        title_s = str(d.get("title") or "").strip()
        reason = str(d.get("doubt_reason") or d.get("message") or "").strip()
        reason_html = f"<strong>{_e(title_s)}</strong>：{_e(reason)}" if (title_s and reason and title_s != reason) else _e(reason or title_s)
        ce = d.get("candidate_exemption")
        if isinstance(ce, dict) and ce.get("tag"):
            reason_html += f"<br><small>语义复核线索 <code>{_e(ce['tag'])}</code>: {_e(ce.get('query_hint', ''))}</small>"
        doubt_rows += (
            f"<tr><td><code>{_e(d.get('rule_id'))}</code></td><td>{_e(d.get('domain'))}</td><td>{_e(_fmt_target(d))}</td>"
            f"<td>{_e(loc_txt)}</td><td>{reason_html}</td><td>{_e(d.get('suggestion'))}</td></tr>"
        )

    af_html = ""
    if af is not None:
        a_rows = "".join(
            f"<tr><td><code>{_e(a.get('action_id'))}</code></td><td><code>{_e(a.get('op'))}</code></td><td>{_e(a.get('designator') or a.get('target'))}</td><td>{'✅' if a.get('ok', True) else '❌'}</td></tr>"
            for a in (af.get("applied_actions") or [])
        )
        w_rows = "".join(
            f"<tr><td><code>{_e(w.get('work_order_id'))}</code></td><td>{_e(', '.join(w.get('designators') or []))}</td>"
            f"<td><code>{_e(w.get('refusal_code'))}</code></td><td>{_e(w.get('reason'))}</td><td>{_e('; '.join(w.get('recommended_manual_steps') or []))}</td></tr>"
            for w in (af.get("rejected_work_orders") or [])
        )
        af_html = (
            "<section class='card'><h2>🔧 原理图白名单自修与受控改版工单</h2>"
            f"<p>回滚状态：<code>rolled_back={_e(af.get('rolled_back', False))}</code></p>"
            f"<h3>已自动修复（{len(af.get('applied_actions') or [])}）</h3><table><thead><tr><th>ID</th><th>操作</th><th>目标</th><th>结果</th></tr></thead><tbody>{a_rows or '<tr><td colspan=4>无</td></tr>'}</tbody></table>"
            f"<h3>安全拒改受控工单（{len(af.get('rejected_work_orders') or [])}）</h3><table><thead><tr><th>工单</th><th>位号</th><th>拒绝码</th><th>原因</th><th>手工建议</th></tr></thead><tbody>{w_rows or '<tr><td colspan=5>无</td></tr>'}</tbody></table></section>"
        )

    ex_items = "".join(f"<li><code>{_e(x.get('rule_id', 'EXEMPT'))}</code> <strong>{_e(_fmt_target(x))}</strong>: {_e(x.get('exemption_reason') or x.get('reason'))}</li>" for x in exempted)
    pass_rows = "".join(f"<tr><td><code>{_e(p.get('rule_id'))}</code></td><td>{_e(p.get('domain'))}</td><td>{_e(p.get('title'))}</td><td>{_e(_fmt_kv(p.get('measured')))}</td></tr>" for p in passes)
    sha_badge = "✅ SHA-256 100% 未变" if integ.get("original_unchanged") is True else "⚠️ SHA-256 异常/未校验"
    recheck_kpi = ""
    if integ.get("sandbox_template_recheck_performed"):
        ep_txt = "✅ .epcb2 零改动" if integ.get("sandbox_epcb2_unchanged", True) else "❌ .epcb2 变动"
        recheck_kpi = f"<br><small>模板复跑：{ep_txt}</small>"
    total_filter_n = len(fails) + len(doubts) + len(passes)

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<title>嘉立创EDA 双端增强 DRC 审查报告</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "Microsoft YaHei", sans-serif; margin: 0; padding: 24px; background: #f8fafc; color: #0f172a; line-height: 1.55; }}
  .wrap {{ max-width: 1240px; margin: 0 auto; }}
  h1 {{ margin: 0 0 8px; font-size: 24px; }}
  h3 {{ margin: 14px 0 6px; font-size: 15px; color: #334155; }}
  .meta {{ color: #475569; font-size: 13px; margin-bottom: 18px; }}
  .kpi-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(190px, 1fr)); gap: 12px; margin-bottom: 16px; }}
  .kpi {{ background: #fff; border-radius: 10px; padding: 14px 16px; border-left: 5px solid #94a3b8; box-shadow: 0 1px 3px rgba(0,0,0,.06); }}
  .kpi.fail {{ border-left-color: #dc2626; }} .kpi.doubt {{ border-left-color: #d97706; }} .kpi.pass {{ border-left-color: #16a34a; }} .kpi.safe {{ border-left-color: #2563eb; }}
  .kpi .num {{ font-size: 24px; font-weight: 700; }} .kpi .lbl {{ font-size: 12px; color: #64748b; }}
  .filter-bar {{ display: flex; flex-wrap: wrap; align-items: center; gap: 8px; background: #fff; border-radius: 10px; padding: 10px 14px; margin-bottom: 16px; box-shadow: 0 1px 3px rgba(0,0,0,.06); }}
  .filter-lbl {{ font-size: 13px; font-weight: 600; color: #475569; margin-right: 4px; }}
  .filter-btn {{ font-size: 13px; padding: 5px 12px; border: 1px solid #cbd5e1; border-radius: 99px; background: #f8fafc; color: #0f172a; cursor: pointer; transition: all .15s; }}
  .filter-btn:hover {{ background: #e2e8f0; }}
  .filter-btn.active {{ background: #0f172a; color: #fff; border-color: #0f172a; font-weight: 600; }}
  .hidden {{ display: none !important; }}
  .card {{ background: #fff; border-radius: 10px; padding: 16px 20px; margin-bottom: 16px; box-shadow: 0 1px 3px rgba(0,0,0,.06); }}
  .card-auto {{ border-top: 3px solid #2563eb; }}
  .banner-danger {{ background: #fef2f2; border: 2px solid #dc2626; border-radius: 10px; padding: 14px 18px; margin-bottom: 16px; }}
  .banner-danger h2 {{ color: #b91c1c; margin-top: 0; font-size: 17px; }}
  .banner-doubt {{ background: #fffbeb; border: 2px solid #d97706; border-radius: 10px; padding: 16px 20px; margin-bottom: 16px; }}
  .banner-doubt h2 {{ color: #b45309; margin-top: 0; }}
  .banner-info {{ background: #eff6ff; border: 1px solid #60a5fa; border-radius: 10px; padding: 12px 16px; margin-bottom: 16px; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 13px; margin-top: 8px; }}
  th, td {{ border: 1px solid #e2e8f0; padding: 8px 10px; text-align: left; vertical-align: top; }}
  th {{ background: #f1f5f9; font-weight: 600; }}
  tr.rec-row {{ background: #f0fdf4; }}
  code {{ background: #f1f5f9; padding: 1px 5px; border-radius: 4px; font-size: 12px; }}
  .badge {{ display: inline-block; padding: 2px 8px; border-radius: 99px; font-size: 11px; font-weight: 700; color: #fff; }}
  .badge-fail {{ background: #dc2626; }} .badge-tier {{ background: #2563eb; }} .badge-pass {{ background: #16a34a; }} .badge-warn {{ background: #d97706; }} .badge-neutral {{ background: #475569; }}
  .copy-btn {{ font-size: 11px; padding: 2px 6px; border: 1px solid #cbd5e1; border-radius: 4px; background: #fff; cursor: pointer; }}
  .disclaimer {{ font-size: 12px; color: #64748b; margin-top: 12px; }}
</style>
</head>
<body>
<div class="wrap">
  <h1>嘉立创EDA 双端增强智能 DRC 审查报告</h1>
  <div class="meta">工程：<code>{_e(meta.get('project_path'))}</code> ｜ 模式：<code>{_e(meta.get('mode'))}</code> ｜ CLI：<code>JLCEDA Pro {_e(meta.get('eda_version'))}</code> ｜ 生效分级：<strong>{_e(tier_zh)} ({_e(tier)})</strong> ｜ 总状态：<strong>{_e(report.get('overall_status'))}</strong>（退出码 {_e(report.get('exit_code', 0))}）</div>
  {clamp_html}
  {err_html}
  {notice_html}
  <div class="kpi-grid">
    <div class="kpi fail"><div class="lbl">🔴 FAIL 确认违规</div><div class="num">{_e(summ.get('fail_count', len(fails)))}</div></div>
    <div class="kpi doubt"><div class="lbl">🟡 DOUBT 待人工确认</div><div class="num">{_e(summ.get('doubt_count', len(doubts)))}</div></div>
    <div class="kpi pass"><div class="lbl">🟢 PASS 确认通过</div><div class="num">{_e(summ.get('pass_count', len(passes)))}</div></div>
    <div class="kpi safe"><div class="lbl">🛡️ 安全完整性凭证</div><div class="num" style="font-size:15px">{_e(sha_badge)}<br>PCB 写入 = {_e(integ.get('pcb_write_ops_count', 0))}{recheck_kpi}</div></div>
  </div>
  <div class="filter-bar" id="finding-filter-bar" role="toolbar" aria-label="结论筛选">
    <span class="filter-lbl">快速筛选：</span>
    <button type="button" class="filter-btn active" data-filter="all" onclick="filterFindings('all')">全部 ({total_filter_n})</button>
    <button type="button" class="filter-btn" data-filter="fail" onclick="filterFindings('fail')">🔴 仅 FAIL ({len(fails)})</button>
    <button type="button" class="filter-btn" data-filter="doubt" onclick="filterFindings('doubt')">🟡 仅 DOUBT ({len(doubts)})</button>
    <button type="button" class="filter-btn" data-filter="pass" onclick="filterFindings('pass')">🟢 仅 PASS ({len(passes)})</button>
  </div>
  <section class="card">
    <h2>二、精密板自动分级命中证据表（{_e(tier_zh)}）</h2>
    <table><thead><tr><th>维度</th><th>指标</th><th>实测值</th><th>命中档位</th><th>证据说明</th></tr></thead><tbody>{tier_rows or '<tr><td colspan=5>无 PCB 分级明细</td></tr>'}</tbody></table>
  </section>
  {recheck_html}
  {impedance_html}
  <section class="card" id="fail-section" data-finding-group="fail">
    <h2>🔴 FAIL 确认违规与精确坐标整改清单（{len(fails)}）</h2>
    <table><thead><tr><th>级别</th><th>规则 ID</th><th>域</th><th>对象</th><th>精确坐标 (mm/mil)</th><th>诊断与算式</th><th>整改建议</th></tr></thead><tbody>{fail_rows or '<tr><td colspan=7>✅ 未检出确认硬违规</td></tr>'}</tbody></table>
  </section>
  <section class="banner-doubt" id="doubt-section" data-finding-group="doubt">
    <h2>🟡 DOUBT 疑问待人工确认清单（{len(doubts)} 项 — 常驻高亮，绝不静默放行）</h2>
    <table><thead><tr><th>规则 ID</th><th>域</th><th>存疑对象</th><th>坐标</th><th>存疑原因</th><th>确认动作</th></tr></thead><tbody>{doubt_rows or '<tr><td colspan=6>无待人工确认存疑项</td></tr>'}</tbody></table>
  </section>
  {af_html}
  <section class="card">
    <h2>📋 合法例外放行与豁免留痕（{len(exempted)}）</h2>
    <ul>{ex_items or '<li>无豁免放行项</li>'}</ul>
  </section>
  <section class="card" id="pass-section" data-finding-group="pass">
    <details><summary><strong>🟢 PASS 通过项汇总（{len(passes)} 项，点击展开）</strong></summary>
      <table><thead><tr><th>规则 ID</th><th>域</th><th>标题</th><th>实测值</th></tr></thead><tbody>{pass_rows or '<tr><td colspan=4>无显式 PASS 条目</td></tr>'}</tbody></table>
    </details>
  </section>
  <p class="disclaimer">{_e(report.get('disclaimer') or _DEFAULT_DISCLAIMER)}</p>
</div>
<script>
function filterFindings(mode) {{
  var btns = document.querySelectorAll('#finding-filter-bar .filter-btn');
  for (var i = 0; i < btns.length; i++) {{
    btns[i].classList.toggle('active', btns[i].getAttribute('data-filter') === mode);
  }}
  var secs = document.querySelectorAll('[data-finding-group]');
  for (var j = 0; j < secs.length; j++) {{
    var grp = secs[j].getAttribute('data-finding-group');
    secs[j].classList.toggle('hidden', mode !== 'all' && grp !== mode);
  }}
  var pd = document.querySelector('#pass-section details');
  if (pd && mode === 'pass') {{ pd.open = true; }}
}}
function copyCoord(btn, text) {{
  if (navigator.clipboard && navigator.clipboard.writeText) {{
    navigator.clipboard.writeText(text).then(function() {{
      var old = btn.textContent; btn.textContent = '已复制';
      setTimeout(function() {{ btn.textContent = old; }}, 1200);
    }});
  }}
}}
</script>
</body>
</html>"""


def write_reports(report: dict[str, Any], out_dir: Path) -> dict[str, Path]:
    """落盘 drc_report.json / drc_report.md / drc_report.html 并返回路径映射。"""
    dest = Path(out_dir)
    dest.mkdir(parents=True, exist_ok=True)
    json_path = dest / "drc_report.json"
    md_path = dest / "drc_report.md"
    html_path = dest / "drc_report.html"
    json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    md_path.write_text(render_markdown(report), encoding="utf-8")
    html_path.write_text(render_html(report), encoding="utf-8")
    return {"json": json_path, "md": md_path, "html": html_path}
