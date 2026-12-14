// PCB 100% 只读全量快照采集协议（严格对齐 V4.1.126 B1-B6 + C1 实测）
// 物理只读：严禁出现任何写 API、严禁调用报错的 discretize() 与返 undefined 的 getPrimitiveBoardLine()。

const __t0 = Date.now();
const timings = {};
const _mark = (k, s) => { timings[k] = Date.now() - s; };

function __extractSourceBBox(src) {
  if (!Array.isArray(src) || src.length === 0) return null;
  let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
  const addPt = (x, y) => {
    if (Number.isFinite(x) && Number.isFinite(y)) {
      if (x < minX) minX = x;
      if (x > maxX) maxX = x;
      if (y < minY) minY = y;
      if (y > maxY) maxY = y;
    }
  };
  const walkRing = (ring) => {
    if (!Array.isArray(ring) || ring.length < 2) return;
    if (Array.isArray(ring[0])) {
      for (const sub of ring) walkRing(sub);
      return;
    }
    const head = ring[0];
    if (head === "R" && ring.length >= 5) {
      const x = Number(ring[1]), y = Number(ring[2]), w = Number(ring[3]), h = Number(ring[4]);
      addPt(x, y);
      addPt(x + w, y - h);
    } else if (head === "CIR" && ring.length >= 4) {
      const cx = Number(ring[1]), cy = Number(ring[2]), r = Math.abs(Number(ring[3]));
      addPt(cx - r, cy - r);
      addPt(cx + r, cy + r);
    } else {
      let i = 0;
      while (i < ring.length) {
        const tok = ring[i];
        if (typeof tok === "number" && typeof ring[i + 1] === "number") {
          addPt(tok, ring[i + 1]);
          i += 2;
        } else if (tok === "L" || tok === "M") {
          i += 1;
        } else if (tok === "ARC" || tok === "CARC") {
          if (typeof ring[i + 2] === "number" && typeof ring[i + 3] === "number") {
            addPt(ring[i + 2], ring[i + 3]);
            i += 4;
          } else {
            i += 1;
          }
        } else {
          i += 1;
        }
      }
    }
  };
  walkRing(src);
  if (!Number.isFinite(minX)) return null;
  return { min_x_mil: minX, min_y_mil: minY, max_x_mil: maxX, max_y_mil: maxY };
}

function __verifySourceAgainstBBox(src, bboxMil, lineWidthMil) {
  if (!bboxMil) return false;
  const sb = __extractSourceBBox(src);
  if (!sb) return false;
  const tol = Math.max(5.0, (Number(lineWidthMil) || 0) + 2.0);
  return (
    Math.abs(sb.min_x_mil - bboxMil.min_x_mil) <= tol &&
    Math.abs(sb.min_y_mil - bboxMil.min_y_mil) <= tol &&
    Math.abs(sb.max_x_mil - bboxMil.max_x_mil) <= tol &&
    Math.abs(sb.max_y_mil - bboxMil.max_y_mil) <= tol
  );
}

const readyRes = await __ensureProjectReady(__PAYLOAD__.sandbox_eprj3, 35000);
const projInfo = readyRes.projInfo;
timings.project_ready_ms = readyRes.waited_ms;

const edaVersion = await eda.sys_Environment.getEditorCurrentVersion();
const pcbs = (await eda.dmt_Pcb.getAllPcbsInfo?.()) || [];
if (!pcbs.length) {
  return {
    has_pcb: false,
    eda_version: String(edaVersion || ""),
    project_info: { uuid: String(projInfo.uuid || ""), name: String(projInfo.friendlyName || projInfo.name || "") },
    timings,
  };
}

const pcbIndex = Number(__PAYLOAD__.pcb_index || 0);
const targetPcb = pcbs[pcbIndex] || pcbs[0];
let sOpen = Date.now();
await __openAndWaitDoc(targetPcb.uuid, 30000);
_mark("open_pcb_ms", sOpen);

// 1. 有效铜层与叠层
let sLayers = Date.now();
const allLayers = (await eda.pcb_Layer.getAllLayers?.()) || [];
const activeCopperLayers = allLayers
  .filter(l => (l.type === "SIGNAL" || l.type === "PLANE") && l.layerStatus !== 0)
  .map(l => ({ id: Number(l.id), name: String(l.name || ""), type: String(l.type || ""), layer_status: Number(l.layerStatus) }));
const activeCopperSet = new Set(activeCopperLayers.map(l => l.id));
let stackupRaw = null;
try { stackupRaw = await eda.pcb_Layer.getStackup?.(); } catch (_e) { stackupRaw = null; }
_mark("layers_stackup_ms", sLayers);

// 2. 原生详细 DRC（首选 checkDetailed，仅失败时降级 check）
let sDrc = Date.now();
let nativeDrcSource = "pcb_Drc.checkDetailed";
let nativeDrcRaw = null;
try {
  nativeDrcRaw = await eda.pcb_Drc.checkDetailed({ includeGroups: true });
} catch (_e) {
  nativeDrcSource = "pcb_Drc.check_fallback";
  try {
    nativeDrcRaw = await eda.pcb_Drc.check(true, false, true);
  } catch (_e2) {
    nativeDrcRaw = { error: String(_e2) };
  }
}
_mark("pcb_drc_ms", sDrc);

// 3. 规则配置与高速特征
let sRules = Date.now();
let ruleConfigName = null;
let ruleConfigRaw = null;
let availableTemplates = [];
let diffPairs = [];
let eqLenGroups = [];
let netClasses = [];
let netRulesCount = 0;
try { ruleConfigName = await eda.pcb_Drc.getCurrentRuleConfigurationName?.(); } catch (_e) {}
try { ruleConfigRaw = await eda.pcb_Drc.getCurrentRuleConfiguration?.(); } catch (_e) {}
try {
  const allCfgs = (await eda.pcb_Drc.getAllRuleConfigurations?.(true)) || [];
  availableTemplates = allCfgs
    .map(c => (c && typeof c === "object" ? String(c.name || "") : String(c || "")))
    .filter(Boolean);
} catch (_e) {}
try { diffPairs = (await eda.pcb_Drc.getAllDifferentialPairs?.()) || []; } catch (_e) {}
try { eqLenGroups = (await eda.pcb_Drc.getAllEqualLengthNetGroups?.()) || []; } catch (_e) {}
try { netClasses = (await eda.pcb_Drc.getAllNetClasses?.()) || []; } catch (_e) {}
try {
  const nr = await eda.pcb_Drc.getNetRules?.();
  netRulesCount = Array.isArray(nr) ? nr.length : Object.keys(nr || {}).length;
} catch (_e) {}
_mark("rules_hs_ms", sRules);

// 4. 元器件与内嵌焊盘（B4: getAllPinsByPrimitiveId + 负旋转角 + 局部焊盘宽高 + 免疫 0 焊盘 U6）
let sComps = Date.now();
const rawComps = (await eda.pcb_PrimitiveComponent.getAll?.()) || [];
const componentPadIdSet = new Set();
const components = [];
const fetchAllCompBBox = rawComps.length <= 600;
const keyDesRe = /^(Y|X|J|USB|CON|SW|U)/i;

for (const c of rawComps) {
  const cid = c.getState_PrimitiveId?.();
  if (!cid) continue;
  const des = String(c.getState_Designator?.() || "");
  const layer = Number(c.getState_Layer?.() ?? 1);
  const rawRot = Number(c.getState_Rotation?.() ?? 0);
  const fpObj = c.getState_Footprint?.();
  const fpName = fpObj && typeof fpObj === "object" ? String(fpObj.name || "") : String(fpObj || "");
  const other = c.getState_OtherProperty?.() || {};

  let padsRaw = [];
  try {
    padsRaw = (await eda.pcb_PrimitiveComponent.getAllPinsByPrimitiveId(cid)) || [];
  } catch (_e) {
    padsRaw = [];
  }

  const pads = [];
  for (const p of padsRaw) {
    const pid = p.getState_PrimitiveId?.();
    if (pid) componentPadIdSet.add(String(pid));
    const pRawRot = Number(p.getState_Rotation?.() ?? 0);
    pads.push({
      primitive_id: String(pid || ""),
      parent_comp_id: String(cid),
      pad_number: String(p.getState_PadNumber?.() ?? ""),
      net: String(p.getState_Net?.() ?? "").trim(),
      layer: Number(p.getState_Layer?.() ?? layer),
      x_mil: Number(p.getState_X?.() ?? 0),
      y_mil: Number(p.getState_Y?.() ?? 0),
      rotation_deg: __normAngle(pRawRot),
      raw_rotation_deg: pRawRot,
      pad_raw: p.getState_Pad?.() ?? null,
      hole_raw: p.getState_Hole?.() ?? null,
      metallization: p.getState_Metallization?.() ?? true,
      pad_type: p.getState_PadType?.() ?? null,
      solder_mask_expansion_mil: p.getState_SolderMaskExpansion?.() ?? null,
    });
  }

  let bboxMil = null;
  let bboxSource = "pad_envelope";
  if (fetchAllCompBBox || pads.length >= 6 || keyDesRe.test(des)) {
    try {
      bboxMil = __toBBoxMil(await eda.pcb_Primitive.getPrimitivesBBox([cid]));
      if (bboxMil) bboxSource = "eda_api";
    } catch (_e) {}
  }

  components.push({
    primitive_id: String(cid),
    designator: des,
    name: String(c.getState_Name?.() || ""),
    layer,
    x_mil: Number(c.getState_X?.() ?? 0),
    y_mil: Number(c.getState_Y?.() ?? 0),
    rotation_deg: __normAngle(rawRot),
    raw_rotation_deg: rawRot,
    footprint_name: fpName,
    supplier_id: c.getState_SupplierId?.() ?? other["Supplier Part"] ?? null,
    manufacturer_id: c.getState_ManufacturerId?.() ?? other["Manufacturer Part"] ?? null,
    add_into_bom: Boolean(c.getState_AddIntoBom?.() ?? false),
    other_property: other,
    bbox_source: bboxSource,
    bbox_mil: bboxMil,
    pads,
  });
}
_mark("comps_pads_ms", sComps);

// 5. 游离独立焊盘（对 componentPadIdSet 做差集去重，破解 B4 无父器件 getter 坑）
let sStand = Date.now();
const standalonePads = [];
const allFreePads = (await eda.pcb_PrimitivePad.getAll?.()) || [];
for (const p of allFreePads) {
  const pid = String(p.getState_PrimitiveId?.() || "");
  if (!pid || componentPadIdSet.has(pid)) continue;
  const pRawRot = Number(p.getState_Rotation?.() ?? 0);
  standalonePads.push({
    primitive_id: pid,
    parent_comp_id: null,
    pad_number: String(p.getState_PadNumber?.() ?? ""),
    net: String(p.getState_Net?.() ?? "").trim(),
    layer: Number(p.getState_Layer?.() ?? 1),
    x_mil: Number(p.getState_X?.() ?? 0),
    y_mil: Number(p.getState_Y?.() ?? 0),
    rotation_deg: __normAngle(pRawRot),
    raw_rotation_deg: pRawRot,
    pad_raw: p.getState_Pad?.() ?? null,
    hole_raw: p.getState_Hole?.() ?? null,
    metallization: p.getState_Metallization?.() ?? true,
    pad_type: p.getState_PadType?.() ?? null,
    solder_mask_expansion_mil: p.getState_SolderMaskExpansion?.() ?? null,
  });
}
_mark("standalone_pads_ms", sStand);

// 6. 走线、圆弧与折线/板框（严禁调 discretize()！并落地 C1 get(id) 试探与 BBox 校验）
let sPrims = Date.now();
const copperLines = [];
const outlineLines = [];
for (const ln of (await eda.pcb_PrimitiveLine.getAll?.()) || []) {
  const layer = Number(ln.getState_Layer?.() ?? 0);
  const item = {
    primitive_id: String(ln.getState_PrimitiveId?.() || ""),
    net: String(ln.getState_Net?.() ?? "").trim(),
    layer,
    start_x_mil: Number(ln.getState_StartX?.() ?? 0),
    start_y_mil: Number(ln.getState_StartY?.() ?? 0),
    end_x_mil: Number(ln.getState_EndX?.() ?? 0),
    end_y_mil: Number(ln.getState_EndY?.() ?? 0),
    line_width_mil: Number(ln.getState_LineWidth?.() ?? 0),
  };
  if (layer === 11) outlineLines.push(item);
  else if (activeCopperSet.has(layer)) copperLines.push(item);
}

const copperArcs = [];
const outlineArcs = [];
for (const arc of (await eda.pcb_PrimitiveArc.getAll?.()) || []) {
  const layer = Number(arc.getState_Layer?.() ?? 0);
  const item = {
    primitive_id: String(arc.getState_PrimitiveId?.() || ""),
    net: String(arc.getState_Net?.() ?? "").trim(),
    layer,
    start_x_mil: Number(arc.getState_StartX?.() ?? 0),
    start_y_mil: Number(arc.getState_StartY?.() ?? 0),
    end_x_mil: Number(arc.getState_EndX?.() ?? 0),
    end_y_mil: Number(arc.getState_EndY?.() ?? 0),
    arc_angle_deg: Number(arc.getState_ArcAngle?.() ?? 0),
    line_width_mil: Number(arc.getState_LineWidth?.() ?? 0),
  };
  if (layer === 11) outlineArcs.push(item);
  else if (activeCopperSet.has(layer)) copperArcs.push(item);
}

const outlinePolylines = [];
const copperPolylines = [];
for (const pl of (await eda.pcb_PrimitivePolyline.getAll?.()) || []) {
  const layer = Number(pl.getState_Layer?.() ?? 0);
  if (layer !== 11 && !activeCopperSet.has(layer)) continue;
  const pid = String(pl.getState_PrimitiveId?.() || "");
  const lw = Number(pl.getState_LineWidth?.() ?? 0);
  let rawSource = null;
  try { rawSource = pl.getState_Polygon?.()?.getSource?.() ?? null; } catch (_e) {}
  let bboxRawMil = null;
  try { bboxRawMil = __toBBoxMil(await eda.pcb_Primitive.getPrimitivesBBox([pid])); } catch (_e) {}

  let verified = __verifySourceAgainstBBox(rawSource, bboxRawMil, lw);
  let c1Probed = false;
  let c1Fixed = false;
  if (layer === 11 && !verified && typeof eda.pcb_PrimitivePolyline.get === "function") {
    c1Probed = true;
    try {
      const single = await eda.pcb_PrimitivePolyline.get(pid);
      const singleSrc = single?.getState_Polygon?.()?.getSource?.() ?? null;
      if (__verifySourceAgainstBBox(singleSrc, bboxRawMil, lw)) {
        rawSource = singleSrc;
        verified = true;
        c1Fixed = true;
      }
    } catch (_e) {}
  }

  const entry = {
    primitive_id: pid,
    net: String(pl.getState_Net?.() ?? "").trim(),
    layer,
    line_width_mil: lw,
    raw_source: rawSource,
    raw_source_bbox_verified: verified,
    c1_single_get_probed: c1Probed,
    c1_single_get_fixed: c1Fixed,
    bbox_raw_mil: bboxRawMil,
  };
  if (layer === 11) outlinePolylines.push(entry);
  else copperPolylines.push(entry);
}

// 7. 过孔
const vias = ((await eda.pcb_PrimitiveVia.getAll?.()) || []).map(v => ({
  primitive_id: String(v.getState_PrimitiveId?.() || ""),
  net: String(v.getState_Net?.() ?? "").trim(),
  x_mil: Number(v.getState_X?.() ?? 0),
  y_mil: Number(v.getState_Y?.() ?? 0),
  hole_diameter_mil: Number(v.getState_HoleDiameter?.() ?? 0),
  diameter_mil: Number(v.getState_Diameter?.() ?? 0),
  via_type: v.getState_ViaType?.() ?? null,
  blind_via_name: v.getState_DesignRuleBlindViaName?.() ?? null,
  solder_mask_expansion_mil: v.getState_SolderMaskExpansion?.() ?? null,
}));

// 8. 覆铜、实铜、禁布区与挖槽（不调 discretize()）
const pours = [];
for (const pr of (await eda.pcb_PrimitivePour.getAll?.()) || []) {
  const pid = String(pr.getState_PrimitiveId?.() || "");
  let rawSrc = null;
  try { rawSrc = pr.getState_ComplexPolygon?.()?.getSource?.() ?? null; } catch (_e) {}
  let bbox = null;
  try { bbox = __toBBoxMil(await eda.pcb_Primitive.getPrimitivesBBox([pid])); } catch (_e) {}
  pours.push({
    primitive_id: pid,
    net: String(pr.getState_Net?.() ?? "").trim(),
    layer: Number(pr.getState_Layer?.() ?? 0),
    preserve_silos: Boolean(pr.getState_PreserveSilos?.() ?? false),
    raw_source: rawSrc,
    bbox_mil: bbox,
  });
}

const pouredRegions = [];
for (const pd of (await eda.pcb_PrimitivePoured.getAll?.()) || []) {
  const pid = String(pd.getState_PrimitiveId?.() || "");
  let bbox = null;
  try { bbox = __toBBoxMil(await eda.pcb_Primitive.getPrimitivesBBox([pid])); } catch (_e) {}
  pouredRegions.push({
    primitive_id: pid,
    net: String(pd.getState_Net?.() ?? "").trim(),
    layer: Number(pd.getState_Layer?.() ?? 0),
    bbox_mil: bbox,
  });
}

const regions = [];
for (const rg of (await eda.pcb_PrimitiveRegion.getAll?.()) || []) {
  const pid = String(rg.getState_PrimitiveId?.() || "");
  let rawSrc = null;
  try { rawSrc = rg.getState_ComplexPolygon?.()?.getSource?.() ?? null; } catch (_e) {}
  let bbox = null;
  try { bbox = __toBBoxMil(await eda.pcb_Primitive.getPrimitivesBBox([pid])); } catch (_e) {}
  regions.push({
    primitive_id: pid,
    layer: Number(rg.getState_Layer?.() ?? 0),
    rule_types: rg.getState_RuleType?.() ?? [],
    region_name: rg.getState_RegionName?.() ?? null,
    raw_source: rawSrc,
    bbox_mil: bbox,
  });
}

const fills = [];
for (const fl of (await eda.pcb_PrimitiveFill.getAll?.()) || []) {
  const pid = String(fl.getState_PrimitiveId?.() || "");
  const layer = Number(fl.getState_Layer?.() ?? 0);
  let rawSrc = null;
  try { rawSrc = fl.getState_ComplexPolygon?.()?.getSource?.() ?? null; } catch (_e) {}
  let bbox = null;
  try { bbox = __toBBoxMil(await eda.pcb_Primitive.getPrimitivesBBox([pid])); } catch (_e) {}
  fills.push({
    primitive_id: pid,
    net: String(fl.getState_Net?.() ?? "").trim(),
    layer,
    is_board_cutout: layer === 12,
    raw_source: rawSrc,
    bbox_mil: bbox,
  });
}
_mark("prims_ms", sPrims);

// 9. 丝印（仅对可见 Attribute + Layer 3/4 String 调 getPrimitivesBBox，禁调 getPrimitiveBoardLine）
let sSilk = Date.now();
const designatorVisibilityMap = {};
const attributesVisible = [];
for (const silkLayer of [3, 4]) {
  const attrs = (await eda.pcb_PrimitiveAttribute.getAll?.(undefined, silkLayer)) || [];
  for (const a of attrs) {
    const pid = String(a.getState_PrimitiveId?.() || "");
    const parentId = a.getState_ParentPrimitiveId?.() ? String(a.getState_ParentPrimitiveId()) : null;
    const key = String(a.getState_Key?.() || "");
    const vis = Boolean(a.getState_ValueVisible?.() ?? false);
    if (parentId && key === "Designator") {
      designatorVisibilityMap[parentId] = Boolean(designatorVisibilityMap[parentId] || vis);
    }
    if (!vis) continue;
    let bbox = null;
    try { bbox = __toBBoxMil(await eda.pcb_Primitive.getPrimitivesBBox([pid])); } catch (_e) {}
    attributesVisible.push({
      primitive_id: pid,
      parent_comp_id: parentId,
      layer: silkLayer,
      side: silkLayer === 3 ? "TOP" : "BOTTOM",
      key,
      text: String(a.getState_Value?.() ?? ""),
      font_size_mil: Number(a.getState_FontSize?.() ?? 0),
      line_width_mil: Number(a.getState_LineWidth?.() ?? 0),
      rotation_deg: __normAngle(a.getState_Rotation?.() ?? 0),
      bbox_mil: bbox,
    });
  }
}

const silkStrings = [];
for (const st of (await eda.pcb_PrimitiveString.getAll?.()) || []) {
  const layer = Number(st.getState_Layer?.() ?? 0);
  if (layer !== 3 && layer !== 4) continue;
  const pid = String(st.getState_PrimitiveId?.() || "");
  let bbox = null;
  try { bbox = __toBBoxMil(await eda.pcb_Primitive.getPrimitivesBBox([pid])); } catch (_e) {}
  silkStrings.push({
    primitive_id: pid,
    parent_comp_id: null,
    layer,
    side: layer === 3 ? "TOP" : "BOTTOM",
    text: String(st.getState_Text?.() ?? ""),
    font_size_mil: Number(st.getState_FontSize?.() ?? 0),
    line_width_mil: Number(st.getState_LineWidth?.() ?? 0),
    rotation_deg: __normAngle(st.getState_Rotation?.() ?? 0),
    bbox_mil: bbox,
  });
}
_mark("silk_ms", sSilk);

// 10. 飞线（分页拉全，防截断且防重复死循环）
let sRat = Date.now();
const ratItems = [];
const seenRatIds = new Set();
let ratTotal = 0;
let ratTruncated = false;
try {
  let offset = 0;
  const limit = 200;
  for (let page = 0; page < 50; page++) {
    const r = await eda.pcb_Document.getRatlines({ offset, limit });
    if (!r || !Array.isArray(r.items)) break;
    ratTotal = Number(r.total ?? ratItems.length + r.items.length);
    let added = 0;
    for (const it of r.items) {
      const rid = String(it.primitiveId || `${it.startId}_${it.endId}_${offset}`);
      if (seenRatIds.has(rid)) continue;
      seenRatIds.add(rid);
      added++;
      ratItems.push({
        primitive_id: rid,
        net: String(it.net || "").trim(),
        start_id: String(it.startId || ""),
        end_id: String(it.endId || ""),
        start_x_mil: Number(it.start?.x ?? 0),
        start_y_mil: Number(it.start?.y ?? 0),
        end_x_mil: Number(it.end?.x ?? 0),
        end_y_mil: Number(it.end?.y ?? 0),
        length_mil: Number(it.length ?? 0),
        locked: Boolean(it.locked ?? false),
      });
    }
    if (!r.hasMore || added === 0) break;
    offset += r.items.length;
    if (page === 49) ratTruncated = true;
  }
} catch (_e) {}
_mark("ratlines_ms", sRat);

// 11. PCB 网络、Protel2 网表与 PCB_INFO 摘要
let sNet = Date.now();
const pcbNets = ((await eda.pcb_Net.getAllNets?.()) || []).map(n => ({
  net: String(n.net || "").trim(),
  length_mil: Number(n.length ?? 0),
}));
let pcbNetlistRaw = "";
try { pcbNetlistRaw = String(await eda.pcb_Net.getNetlist("Protel2")); } catch (_e) {}
let pcbInfoRaw = "";
try {
  const pf = await eda.pcb_ManufactureData.getPcbInfoFile?.();
  if (pf) pcbInfoRaw = await pf.text();
} catch (_e) {}
_mark("nets_netlist_ms", sNet);

timings.total_ms = Date.now() - __t0;

return {
  has_pcb: true,
  eda_version: String(edaVersion || ""),
  project_info: { uuid: String(projInfo.uuid || ""), name: String(projInfo.friendlyName || projInfo.name || "") },
  pcb_info_meta: { uuid: String(targetPcb.uuid || ""), name: String(targetPcb.name || "PCB1") },
  all_layer_count: allLayers.length,
  active_copper_layers: activeCopperLayers,
  stackup_raw: stackupRaw,
  rule_config_name: ruleConfigName,
  rule_config_raw: ruleConfigRaw,
  available_templates: availableTemplates,
  high_speed_features: {
    differential_pairs: diffPairs,
    equal_length_groups: eqLenGroups,
    net_classes: netClasses,
    net_rules_count: netRulesCount,
  },
  outline_polylines: outlinePolylines,
  outline_lines: outlineLines,
  outline_arcs: outlineArcs,
  components,
  standalone_pads: standalonePads,
  copper_lines: copperLines,
  copper_arcs: copperArcs,
  copper_polylines: copperPolylines,
  vias,
  pours,
  poured_regions: pouredRegions,
  regions,
  fills,
  silkscreen: {
    designator_visibility_map: designatorVisibilityMap,
    attributes_visible: attributesVisible,
    strings: silkStrings,
  },
  ratlines: { total: ratTotal, truncated: ratTruncated, items: ratItems },
  nets: pcbNets,
  netlist_raw: pcbNetlistRaw,
  pcb_info_raw: pcbInfoRaw,
  native_drc_source: nativeDrcSource,
  native_drc_raw: nativeDrcRaw,
  timings,
};
