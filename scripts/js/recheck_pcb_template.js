// 沙盒内存中自动切换匹配层数的嘉立创工艺模板复跑原生 DRC（严格受控，仅允许规则复跑）
// 安全铁律：
// 1. 严禁调用 save()、严禁调用任何图元/图层/网络写 API、严禁调用 Source API；
// 2. 仅在一次性隔离沙盒内存中调用 overwriteCurrentRuleConfiguration + checkDetailed/check 复跑 DRC；
// 3. 兼容 V4.1.126 实测发现的系统模板 V1 扁平格式 -> 当前 PCB 规则 V2 分层格式（保留 4 个 * Analysis 块）。

const __t0 = Date.now();
const timings = {};
const _mark = (k, s) => { timings[k] = Date.now() - s; };

function __scoreTemplate(name, copperCount, originalName) {
  const low = String(name || "").trim().toLowerCase();
  if (!low) return -10000;

  let layerMatched = false;
  let score = 0;

  const is1Layer = /\b(single|one|1)\s*[- ]?\s*layers?\b|单层|1层/i.test(low);
  const is2Layer = /\b(two|2)\s*[- ]?\s*layers?\b|双层|两层|1\s*[-~]\s*2\s*层/i.test(low);
  const is4Layer = /\b(four|4)\s*[- ]?\s*layers?\b|四层|4层/i.test(low);
  const is6Layer = /\b(six|6|eight|8)\s*[- ]?\s*layers?\b|六层|6层|八层|8层/i.test(low);
  const isMulti = /\b(?:multi|multiple)[-\s]*layers?\b|多层|4\s*[~\/-]\s*\d+\s*层|4\s*or\s*more|4层及以上|6层及以上/i.test(low);

  if (copperCount <= 1) {
    if (is1Layer) { layerMatched = true; score += 120; }
    else if (is2Layer) { layerMatched = true; score += 90; }
  } else if (copperCount === 2) {
    if (is2Layer && !is4Layer && !isMulti) { layerMatched = true; score += 120; }
  } else if (copperCount === 4) {
    if (is4Layer) { layerMatched = true; score += 120; }
    else if (isMulti && !is2Layer) { layerMatched = true; score += 110; }
  } else {
    if (is6Layer) { layerMatched = true; score += 120; }
    else if (isMulti && !is2Layer) { layerMatched = true; score += 110; }
    else if (is4Layer) { layerMatched = true; score += 70; }
  }

  if (!layerMatched) return -10000;

  if (/jlcpcb|jlc|嘉立创/i.test(low)) score += 60;
  if (/capability|工艺|标准|default|常规/i.test(low)) score += 15;
  if (/2oz|3oz|hdi|fpc|flex|rigid|aluminum|copper substrate|substrate|high frequency|铝基|铜基|高频|rogers/i.test(low)) score -= 30;
  if (originalName && String(name).trim() === String(originalName).trim()) score -= 200;

  return score;
}

function __adaptTemplateToCurrentSchema(curCfg, tplCfg) {
  if (!curCfg || typeof curCfg !== "object") return JSON.parse(JSON.stringify(tplCfg || {}));
  const next = JSON.parse(JSON.stringify(curCfg));

  // 1. 直接兼容的规则子块
  for (const [sec, subs] of [
    ["Spacing", ["Other Spacing", "Creepage Distance"]],
    ["Physics", ["Blind/Buried Via", "Net Length Range", "Net Length Tolerance", "Via Size", "Height"]],
    ["Expansion", ["Paste Mask Expansion", "Solder Mask Expansion"]],
  ]) {
    if (!tplCfg?.[sec]) continue;
    next[sec] = next[sec] || {};
    for (const sub of subs) {
      if (tplCfg[sec][sub] !== undefined) {
        next[sec][sub] = JSON.parse(JSON.stringify(tplCfg[sec][sub]));
      }
    }
  }

  // 2. Spacing -> Safe Spacing（V1 扁平 table -> V2 tables["1"].content）
  if (tplCfg?.Spacing?.["Safe Spacing"]) {
    next.Spacing = next.Spacing || {};
    const curSS = next.Spacing["Safe Spacing"] || {};
    for (const [k, blk] of Object.entries(tplCfg.Spacing["Safe Spacing"])) {
      if (!blk || typeof blk !== "object") continue;
      if (blk.tables) {
        curSS[k] = JSON.parse(JSON.stringify(blk));
      } else if (Array.isArray(blk.table)) {
        const baseBlk = curSS[k] || {};
        curSS[k] = {
          editName: blk.editName || k,
          unit: blk.unit || baseBlk.unit || "mm",
          isSetDefault: Boolean(blk.isSetDefault),
          column: blk.column || baseBlk.column || [],
          row: blk.row || baseBlk.row || [],
          status: baseBlk.status ?? 0,
          tables: { "1": { status: 1, content: JSON.parse(JSON.stringify(blk.table)) } },
        };
      }
    }
    next.Spacing["Safe Spacing"] = curSS;
  }

  // 3. Physics -> Track（V1 strokeWidthMin -> V2 form.data["1"]）
  if (tplCfg?.Physics?.Track) {
    next.Physics = next.Physics || {};
    const curTr = next.Physics.Track || {};
    for (const [k, blk] of Object.entries(tplCfg.Physics.Track)) {
      if (!blk || typeof blk !== "object") continue;
      if (blk.form && blk.form.data) {
        curTr[k] = JSON.parse(JSON.stringify(blk));
      } else if (blk.form && blk.form.strokeWidthMin !== undefined) {
        curTr[k] = {
          editName: blk.editName || k,
          unit: blk.unit || "mm",
          isSetDefault: Boolean(blk.isSetDefault),
          form: {
            status: 1,
            data: {
              "1": {
                minValue: blk.form.strokeWidthMin,
                defaultValue: blk.form.strokeWidthDefault ?? blk.form.strokeWidthMin,
                maxValue: blk.form.strokeWidthMax ?? 2.54,
              },
            },
          },
        };
      }
    }
    next.Physics.Track = curTr;
  }

  // 4. Physics -> Differential Pair（兼容 V4.1.126 实测拼写 differentailPairSpacingMin）
  const tplDp = tplCfg?.Physics?.["Differential Pair"]?.differentialPair;
  if (tplDp && typeof tplDp === "object") {
    if (tplDp.form?.strokeWidthTables) {
      next.Physics["Differential Pair"] = JSON.parse(JSON.stringify(tplCfg.Physics["Differential Pair"]));
    } else if (tplDp.form && next.Physics?.["Differential Pair"]?.differentialPair?.form) {
      const dst = next.Physics["Differential Pair"].differentialPair.form;
      const f = tplDp.form;
      if (dst.strokeWidthTables?.data?.["1"] && f.strokeWidthMin !== undefined) {
        dst.strokeWidthTables.data["1"].minValue = f.strokeWidthMin;
        if (f.strokeWidthDefault !== undefined) dst.strokeWidthTables.data["1"].defaultValue = f.strokeWidthDefault;
        if (f.strokeWidthMax !== undefined) dst.strokeWidthTables.data["1"].maxValue = f.strokeWidthMax;
      }
      const spMin = f.differentailPairSpacingMin ?? f.diffPairSpacingMin;
      const spDef = f.differentailPairSpacingDefault ?? f.diffPairSpacingDefault;
      if (dst.diffPairSpacingTables?.data?.["1"] && spMin !== undefined) {
        dst.diffPairSpacingTables.data["1"].minValue = spMin;
        if (spDef !== undefined) dst.diffPairSpacingTables.data["1"].defaultValue = spDef;
      }
      if (f.differentailPairLenTolerMax !== undefined) {
        dst.differentailPairLenTolerMax = f.differentailPairLenTolerMax;
      }
    }
  }

  // 5. Plane -> Copper Zone & Plane Zone（V1 -> V2）
  const tplCz = tplCfg?.Plane?.["Copper Zone"]?.copperRegion?.form;
  if (tplCz && next.Plane?.["Copper Zone"]?.copperRegion?.form) {
    const df = next.Plane["Copper Zone"].copperRegion.form;
    if (df.singleLayerPadModel?.data?.["1"] && tplCz.padConnectionMode !== undefined) {
      df.singleLayerPadModel.data["1"] = {
        connectMode: Number(tplCz.padConnectionMode),
        lineClearance: Number(tplCz.padDivergenceSpacing ?? 0.254),
        lineWidth: Number(tplCz.padDivergenceStrokeWidth ?? 0.254),
        lineAngle: Number(tplCz.padSpokeAngle ?? 90),
      };
    }
    if (df.multiLayerPadModel?.data?.["1"] && tplCz.multiLayerPadConnectionMode !== undefined) {
      df.multiLayerPadModel.data["1"] = {
        connectMode: Number(tplCz.multiLayerPadConnectionMode),
        lineClearance: Number(tplCz.multiLayerPadDivergenceSpacing ?? 0.254),
        lineWidth: Number(tplCz.multiLayerPadDivergenceStrokeWidth ?? 0.254),
        lineAngle: Number(tplCz.multiLayerPadSpokeAngle ?? 90),
      };
    }
    if (df.trackConnectModel?.data?.["1"] && tplCz.trackConnectionMode !== undefined) {
      df.trackConnectModel.data["1"] = { trackConnectMode: Number(tplCz.trackConnectionMode) };
    }
  }
  const tplPz = tplCfg?.Plane?.["Plane Zone"]?.innerPlane?.form;
  if (tplPz && next.Plane?.["Plane Zone"]?.innerPlane?.form?.data?.["1"] && tplPz.multiLayerPadConnectionMode !== undefined) {
    next.Plane["Plane Zone"].innerPlane.form.data["1"] = {
      connectMode: Number(tplPz.multiLayerPadConnectionMode),
      lineClearance: Number(tplPz.multiLayerPadDivergenceSpacing ?? 0.254),
      lineWidth: Number(tplPz.multiLayerPadDivergenceStrokeWidth ?? 0.254),
      lineAngle: Number(tplPz.multiLayerPadSpokeAngle ?? 90),
    };
  }

  return next;
}

const readyRes = await __ensureProjectReady(__PAYLOAD__.sandbox_eprj3, 35000);
timings.project_ready_ms = readyRes.waited_ms;

const pcbs = (await eda.dmt_Pcb.getAllPcbsInfo?.()) || [];
if (!pcbs.length) {
  return {
    matched_template_name: null,
    available_templates: [],
    recheck_executed: false,
    recheck_error: "工程中不存在 PCB 文档",
    timings,
  };
}

const pcbIndex = Number(__PAYLOAD__.pcb_index || 0);
const targetPcb = pcbs[pcbIndex] || pcbs[0];
let sOpen = Date.now();
await __openAndWaitDoc(targetPcb.uuid, 30000);
_mark("open_pcb_ms", sOpen);

const activeCopperCount = Number(__PAYLOAD__.active_copper_count || 2);
const originalTemplateName = String(__PAYLOAD__.original_template_name || "");

let sList = Date.now();
const curRuleObj = (await eda.pcb_Drc.getCurrentRuleConfiguration()) || {};
const allCfgs = (await eda.pcb_Drc.getAllRuleConfigurations(true)) || [];
const availableTemplates = [];
let bestCfg = null;
let bestName = null;
let bestScore = -9999;

for (const item of allCfgs) {
  const name = item && typeof item === "object" ? String(item.name || "") : String(item || "");
  if (!name) continue;
  availableTemplates.push(name);
  const sc = __scoreTemplate(name, activeCopperCount, originalTemplateName);
  if (sc > bestScore) {
    bestScore = sc;
    bestName = name;
    bestCfg = item;
  }
}
_mark("list_templates_ms", sList);

if (!bestName || bestScore < 0) {
  timings.total_ms = Date.now() - __t0;
  return {
    matched_template_name: null,
    available_templates: availableTemplates,
    recheck_executed: false,
    recheck_error: `未找到与 ${activeCopperCount} 层铜箔匹配的嘉立创工艺模板`,
    timings,
  };
}

let sApply = Date.now();
let fetched = null;
try {
  fetched = await eda.pcb_Drc.getRuleConfiguration(bestName);
} catch (_e) {
  fetched = null;
}
const targetObj = fetched || bestCfg;
const rawTplCfg =
  targetObj && typeof targetObj === "object" && targetObj.config && typeof targetObj.config === "object"
    ? targetObj.config
    : targetObj;

if (!rawTplCfg || typeof rawTplCfg !== "object") {
  timings.total_ms = Date.now() - __t0;
  return {
    matched_template_name: bestName,
    available_templates: availableTemplates,
    recheck_executed: false,
    recheck_error: `无法读取模板 ${bestName} 的规则配置对象`,
    timings,
  };
}

const adaptedCfg = __adaptTemplateToCurrentSchema(curRuleObj.config, rawTplCfg);
let applied = false;
let applyErr = null;
try {
  applied = Boolean(await eda.pcb_Drc.overwriteCurrentRuleConfiguration(adaptedCfg));
  if (!applied) {
    applied = Boolean(await eda.pcb_Drc.overwriteCurrentRuleConfiguration(rawTplCfg));
  }
} catch (e) {
  applyErr = String(e);
}
_mark("overwrite_rule_ms", sApply);

if (!applied) {
  timings.total_ms = Date.now() - __t0;
  return {
    matched_template_name: bestName,
    available_templates: availableTemplates,
    recheck_executed: false,
    recheck_error: applyErr || `overwriteCurrentRuleConfiguration(${bestName}) 返回 false`,
    timings,
  };
}

// 立即在沙盒内存中复跑原生 DRC（绝对不调 save()！）
let sDrc = Date.now();
let recheckDrcMode = "detailed";
let recheckDrcRaw = null;
try {
  recheckDrcRaw = await eda.pcb_Drc.checkDetailed({ includeGroups: true });
} catch (_e) {
  recheckDrcMode = "fallback";
  recheckDrcRaw = await eda.pcb_Drc.check(true, false, true);
}
_mark("recheck_drc_ms", sDrc);

let activeAfter = null;
try { activeAfter = await eda.pcb_Drc.getCurrentRuleConfigurationName(); } catch (_e) {}

timings.total_ms = Date.now() - __t0;

return {
  matched_template_name: bestName,
  active_template_after: activeAfter,
  available_templates: availableTemplates,
  recheck_executed: true,
  recheck_error: null,
  recheck_drc_mode: recheckDrcMode,
  recheck_drc_raw: recheckDrcRaw,
  timings,
};
