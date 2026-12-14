// 原理图白名单两阶段事务写回脚本（严格对齐 V4.1.126 T3 实测与 01 §4.2）
// 1. 精确拦截 9 个 EDA 系统保留键 + 4 个策略保护键；
// 2. 改阻值/同封装换料优先 SCH_SourcePrimitiveComponent.replace 消除 ATTRMATCHCODE 警告；
// 3. 混含 SCH_Source* 与 WIRE_NET (sch_PrimitiveWire.modify) 时强制拆两阶段三段屏障防画布竞态；
// 4. 物理隔离 PCB：绝不打开 PCB 文档、零 pcb_* 调用。

const RESERVED_SCH_KEYS = new Set([
  "symbol", "symbolname", "device", "devicename", "devices",
  "footprint", "footprintname", "footprints", "unique id",
]);
const POLICY_PROTECTED_KEYS = new Set([
  "designator", "add into bom", "convert to pcb", "add into pcb",
]);

function __normKey(k) {
  return String(k || "").trim().toLowerCase();
}

function __assertNoForbiddenKeys(props) {
  for (const k of Object.keys(props || {})) {
    const nk = __normKey(k);
    if (RESERVED_SCH_KEYS.has(nk) || POLICY_PROTECTED_KEYS.has(nk)) {
      throw new Error(`ERR_RESERVED_KEY_FORBIDDEN: 禁止通过 update.properties 写入保留/保护键 "${k}"`);
    }
  }
}

function __assertSourceOk(label, res) {
  if (!res || res.ok !== true) {
    const code = res?.error?.code || "SOURCE_API_ERROR";
    const msg = res?.error?.message || JSON.stringify(res);
    throw new Error(`${label} 失败 [${code}]: ${msg}`);
  }
  return res.value;
}

const readyRes = await __ensureProjectReady(__PAYLOAD__.sandbox_eprj3, 35000);
const projInfo = readyRes.projInfo;
const projectId = String(__PAYLOAD__.fix_plan?.project_id || projInfo.uuid);
const sysLibDefault = String(__PAYLOAD__.sys_lib_uuid || (await eda.lib_LibrariesList?.getSystemLibraryUuid?.()) || "0819f05c4eef4c71ace90d822a990e87");
const actions = Array.isArray(__PAYLOAD__.fix_plan?.actions) ? __PAYLOAD__.fix_plan.actions : [];

// 预先打开首个原理图页确保 sch_Document API 激活（waitForAllDocsConsistent 需要原理图编辑器激活）
const allPages = (await eda.dmt_Schematic.getAllSchematicPagesInfo?.()) || [];
const pageUuidByName = {};
for (const pg of allPages) {
  if (pg && pg.uuid) {
    pageUuidByName[String(pg.name || "P1")] = String(pg.uuid);
  }
}
if (allPages.length > 0 && allPages[0].uuid) {
  await __openAndWaitDoc(allPages[0].uuid, 30000);
}

async function __runThreeStageBarrier() {
  const saveOk = await eda.sch_Document.save();
  if (saveOk === false) {
    throw new Error("ERR_WRITE_BARRIER_FAILED: sch_Document.save() 返回 false");
  }
  const persistRes = await eda.sch_SourceDocument.waitForPersistReady({ projectId, timeoutMs: 30000 });
  if (!persistRes || persistRes.ok !== true) {
    throw new Error("ERR_WRITE_BARRIER_FAILED: waitForPersistReady 失败: " + JSON.stringify(persistRes));
  }
  const tStart = Date.now();
  const consRes = await eda.sch_Document.waitForAllDocsConsistent(45000);
  const consMs = Date.now() - tStart;
  if (!consRes || consRes.ok !== true || consRes.timeout === true) {
    throw new Error("ERR_WRITE_BARRIER_FAILED: waitForAllDocsConsistent 失败/超时: " + JSON.stringify(consRes));
  }
  return { persist_ready_ok: true, docs_consistent_ok: true, docs_consistent_ms: consMs };
}

async function __applyUpdateProps(idCtx, primitiveId, updateProps) {
  __assertNoForbiddenKeys(updateProps);
  const cur = __assertSourceOk(
    "SCH_SourcePrimitiveComponent.get",
    await eda.sch_SourcePrimitiveComponent.get({ ...idCtx, primitiveId })
  );
  const origProps = (cur && cur.properties) || {};
  const nextProps = {};
  for (const [k, v] of Object.entries(origProps)) {
    if (!RESERVED_SCH_KEYS.has(__normKey(k)) && v !== undefined && v !== null) {
      nextProps[k] = String(v);
    }
  }
  for (const [k, v] of Object.entries(updateProps)) {
    nextProps[k] = String(v);
  }
  return __assertSourceOk(
    "SCH_SourcePrimitiveComponent.update",
    await eda.sch_SourcePrimitiveComponent.update({ ...idCtx, primitiveId, properties: nextProps })
  );
}

async function __applyReplaceComponent(act) {
  const t = act.target || {};
  const p = act.params || {};
  const idCtx = { projectId, schematicName: t.schematic_name, pageName: t.page_name };
  const pid = t.primitive_id;
  const libUuid = String(p.library_uuid || sysLibDefault);
  const pre = p.precheck || {};

  // 前置读取原元件校验封装与引脚数
  const cur = __assertSourceOk(
    "SCH_SourcePrimitiveComponent.get",
    await eda.sch_SourcePrimitiveComponent.get({ ...idCtx, primitiveId: pid })
  );
  if (pre.expected_pin_count && Array.isArray(cur.pins) && cur.pins.length !== Number(pre.expected_pin_count)) {
    throw new Error(`ERR_POST_VERIFY_REGRESSION: ${t.designator} 引脚数不匹配 (${cur.pins.length} != ${pre.expected_pin_count})`);
  }

  let deviceName = p.target_device_name ? String(p.target_device_name) : "";
  if (p.target_lcsc_id && (!deviceName || pre.require_same_footprint)) {
    try {
      const foundRaw = await eda.lib_Device.getByLcscIds([String(p.target_lcsc_id)], libUuid);
      const foundArr = Array.isArray(foundRaw) ? foundRaw : (foundRaw ? [foundRaw] : []);
      const hit = foundArr[0];
      if (hit) {
        if (!deviceName && hit.name) deviceName = String(hit.name);
        if (pre.require_same_footprint && p.expected_footprint && hit.footprintName) {
          const gotFp = String(hit.footprintName).toUpperCase();
          const expFp = String(p.expected_footprint).toUpperCase();
          if (!gotFp.includes(expFp) && !expFp.includes(gotFp)) {
            throw new Error(`ERR_RESERVED_KEY_FORBIDDEN: 候选料 ${p.target_lcsc_id} 封装 ${hit.footprintName} 与预期 ${p.expected_footprint} 不符`);
          }
        }
      }
    } catch (e) {
      if (String(e).includes("ERR_RESERVED_KEY_FORBIDDEN")) throw e;
    }
  }

  let replaceErr = null;
  if (deviceName) {
    try {
      const rRes = await eda.sch_SourcePrimitiveComponent.replace({
        ...idCtx,
        primitiveId: pid,
        libraryUuid: libUuid,
        name: deviceName,
      });
      if (rRes && rRes.ok === true) {
        return {
          action_id: act.action_id,
          op: act.op,
          designator: t.designator || null,
          method_used: "replace",
          ok: true,
          expected_drc_warn_delta: [],
        };
      }
      replaceErr = rRes;
    } catch (e) {
      replaceErr = String(e);
    }
  }

  // 离线/系统库找不到时仅在显式配置 fallback_update_properties 时受控降级
  if (p.fallback_update_properties && Object.keys(p.fallback_update_properties).length > 0) {
    await __applyUpdateProps(idCtx, pid, p.fallback_update_properties);
    return {
      action_id: act.action_id,
      op: act.op,
      designator: t.designator || null,
      method_used: "update_fallback_attrmatch_warn",
      ok: true,
      expected_drc_warn_delta: Array.isArray(p.fallback_expected_drc_warn_delta) ? p.fallback_expected_drc_warn_delta : ["ATTRMATCHCODE"],
      replace_fallback_reason: String(replaceErr || "missing_device_name"),
    };
  }
  throw new Error(`replace_component 失败 (${t.designator}): ${JSON.stringify(replaceErr)}`);
}

async function __renameCarrier(idCtx, pageUuid, carrierType, primitiveIds, newNet) {
  const ids = Array.isArray(primitiveIds) ? primitiveIds : [];
  if (carrierType === "NETLABEL") {
    for (const pid of ids) {
      __assertSourceOk(
        "SCH_SourcePrimitiveAttribute.updateNetLabel",
        await eda.sch_SourcePrimitiveAttribute.updateNetLabel({ ...idCtx, primitiveId: pid, net: String(newNet) })
      );
    }
  } else if (carrierType === "WIRE_NET") {
    if (pageUuid) await __openAndWaitDoc(pageUuid, 30000);
    for (const wid of ids) {
      const ok = await eda.sch_PrimitiveWire.modify(wid, { net: String(newNet) });
      if (ok === false) {
        throw new Error(`sch_PrimitiveWire.modify 失败: wireId=${wid}, net=${newNet}`);
      }
    }
  } else {
    throw new Error(`未知网络载体类型: ${carrierType}`);
  }
}

// 区分 Phase 1（纯 SCH_Source*）与 Phase 2（含文档层 WIRE_NET 载体）
const phase1Actions = [];
const phase2Actions = [];
for (const act of actions) {
  if (act.op === "rename_net" && act.target?.net_carrier_type === "WIRE_NET") {
    phase2Actions.push(act);
  } else if (
    act.op === "swap_net_pair" &&
    (act.params?.island_a?.net_carrier_type === "WIRE_NET" || act.params?.island_b?.net_carrier_type === "WIRE_NET")
  ) {
    phase2Actions.push(act);
  } else {
    phase1Actions.push(act);
  }
}

const appliedActions = [];
let totalConsistentMs = 0;

// === Phase 1: SCH_Source* 批次 ===
if (phase1Actions.length > 0) {
  for (const act of phase1Actions) {
    const t = act.target || {};
    const p = act.params || {};
    const idCtx = { projectId, schematicName: t.schematic_name, pageName: t.page_name };
    if (act.op === "replace_component") {
      appliedActions.push(await __applyReplaceComponent(act));
    } else if (act.op === "update_component_property") {
      await __applyUpdateProps(idCtx, t.primitive_id, p.properties || {});
      appliedActions.push({
        action_id: act.action_id,
        op: act.op,
        designator: t.designator || null,
        method_used: "update",
        ok: true,
        expected_drc_warn_delta: Array.isArray(p.expected_drc_warn_delta) ? p.expected_drc_warn_delta : [],
      });
    } else if (act.op === "rename_net") {
      await __renameCarrier(idCtx, null, "NETLABEL", t.primitive_ids, p.new_net);
      appliedActions.push({ action_id: act.action_id, op: act.op, designator: null, method_used: "updateNetLabel", ok: true, expected_drc_warn_delta: [] });
    } else if (act.op === "swap_net_pair") {
      const tmpNet = `__LCEDA_SWAP_TMP_${act.action_id || "0"}__`;
      await __renameCarrier(idCtx, null, "NETLABEL", p.island_a.primitive_ids, tmpNet);
      await __renameCarrier(idCtx, null, "NETLABEL", p.island_b.primitive_ids, p.island_a.net);
      await __renameCarrier(idCtx, null, "NETLABEL", p.island_a.primitive_ids, p.island_b.net);
      appliedActions.push({ action_id: act.action_id, op: act.op, designator: null, method_used: "swap_netlabel_3step", ok: true, expected_drc_warn_delta: [] });
    } else if (act.op === "set_no_connect") {
      const ncPayload = { ...idCtx, ...(p || {}) };
      if (t.primitive_id && !ncPayload.primitiveId) ncPayload.primitiveId = t.primitive_id;
      __assertSourceOk("SCH_SourcePin.setNoConnect", await eda.sch_SourcePin.setNoConnect(ncPayload));
      appliedActions.push({ action_id: act.action_id, op: act.op, designator: t.designator || null, method_used: "setNoConnect", ok: true, expected_drc_warn_delta: [] });
    } else {
      throw new Error(`非法白名单动作 op: ${act.op}`);
    }
  }
  const b1 = await __runThreeStageBarrier();
  totalConsistentMs += b1.docs_consistent_ms;
}

// === Phase 2: 文档层 WIRE_NET 批次（独立二次三段屏障，防与 Source 层竞态覆写） ===
if (phase2Actions.length > 0) {
  for (const act of phase2Actions) {
    const t = act.target || {};
    const p = act.params || {};
    const idCtx = { projectId, schematicName: t.schematic_name, pageName: t.page_name };
    const pageUuid = t.page_uuid || pageUuidByName[String(t.page_name || "")] || (allPages[0] && allPages[0].uuid) || null;
    if (act.op === "rename_net") {
      await __renameCarrier(idCtx, pageUuid, "WIRE_NET", t.primitive_ids, p.new_net);
      appliedActions.push({ action_id: act.action_id, op: act.op, designator: null, method_used: "wire_modify", ok: true, expected_drc_warn_delta: [] });
    } else if (act.op === "swap_net_pair") {
      const tmpNet = `__LCEDA_SWAP_TMP_${act.action_id || "0"}__`;
      await __renameCarrier(idCtx, pageUuid, p.island_a.net_carrier_type, p.island_a.primitive_ids, tmpNet);
      await __renameCarrier(idCtx, pageUuid, p.island_b.net_carrier_type, p.island_b.primitive_ids, p.island_a.net);
      await __renameCarrier(idCtx, pageUuid, p.island_a.net_carrier_type, p.island_a.primitive_ids, p.island_b.net);
      appliedActions.push({ action_id: act.action_id, op: act.op, designator: null, method_used: "swap_wire_3step", ok: true, expected_drc_warn_delta: [] });
    }
  }
  const b2 = await __runThreeStageBarrier();
  totalConsistentMs += b2.docs_consistent_ms;
}

// 复验采集：同会话收敛态下重导 Protel2 网表与原生 SCH_Drc
let netlistAfterRaw = "";
try {
  const nf = await eda.sch_ManufactureData.getNetlistFile("sch_net_after", "Protel2");
  netlistAfterRaw = nf ? await nf.text() : String(await eda.sch_Netlist.getNetlist("Protel2"));
} catch (_e) {
  netlistAfterRaw = String(await eda.sch_Netlist.getNetlist("Protel2"));
}
const nativeDrcAfterRaw = (await eda.sch_Drc.check(true, false, true)) || [];

return {
  applied_actions: appliedActions,
  phase1_count: phase1Actions.length,
  phase2_count: phase2Actions.length,
  persist_ready_ok: true,
  docs_consistent_ok: true,
  docs_consistent_ms: totalConsistentMs,
  netlist_after_raw: netlistAfterRaw,
  native_drc_after_raw: nativeDrcAfterRaw,
};
