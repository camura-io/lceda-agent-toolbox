// 原理图多图页 100% 只读快照采集协议（严格对齐 V4.1.126 T1-T4 / B2 实测）
// 严禁调用已证伪的 eda.sch_Net.getNetlist()；默认无参导出 BOM 规避 0 行/单行塌缩坑。

const __t0 = Date.now();
const timings = {};
const _mark = (k, s) => { timings[k] = Date.now() - s; };

const readyRes = await __ensureProjectReady(__PAYLOAD__.sandbox_eprj3, 35000);
const projInfo = readyRes.projInfo;
timings.project_ready_ms = readyRes.waited_ms;

const edaVersion = await eda.sys_Environment.getEditorCurrentVersion();
let sysLibUuid = "0819f05c4eef4c71ace90d822a990e87";
try {
  const u = await eda.lib_LibrariesList?.getSystemLibraryUuid?.();
  if (u) sysLibUuid = String(u);
} catch (_e) {}

const isHalfOfflineMode = Boolean(await eda.sys_Environment?.isHalfOfflineMode?.());
const isOfflineMode = Boolean(await eda.sys_Environment?.isOfflineMode?.());

const schInfos = (await eda.dmt_Schematic.getAllSchematicsInfo?.()) || [];
const schNameByUuid = {};
for (const s of schInfos) {
  if (s && s.uuid) schNameByUuid[s.uuid] = s.name || "Schematic1";
}
const allPagesRaw = (await eda.dmt_Schematic.getAllSchematicPagesInfo?.()) || [];

const pages = [];
const components = [];
const wires = [];
const netLabels = [];

let sPages = Date.now();
for (const pg of allPagesRaw) {
  if (!pg || !pg.uuid) continue;
  await __openAndWaitDoc(pg.uuid, 30000);
  const tb = pg.titleBlockData || {};
  const schematicName =
    schNameByUuid[pg.parentSchematicUuid] ||
    (tb["@Schematic Name"] && tb["@Schematic Name"].value) ||
    (schInfos[0] && schInfos[0].name) ||
    "Schematic1";
  const pageName = pg.name || (tb["@Page Name"] && tb["@Page Name"].value) || "P1";

  pages.push({
    project_id: projInfo.uuid,
    schematic_uuid: pg.parentSchematicUuid || null,
    schematic_name: String(schematicName),
    page_uuid: String(pg.uuid),
    page_name: String(pageName),
    esch2_relpath: `sch/${schematicName}/${pageName}.esch2`,
  });

  // 1. 元件与引脚（补齐 BOM 缺失的耐压/功率/精度/基础库/引脚表）
  const pageComps = (await eda.sch_PrimitiveComponent.getAll?.()) || [];
  for (const c of pageComps) {
    const pid = c.getState_PrimitiveId?.();
    if (!pid) continue;
    const other = c.getState_OtherProperty?.() || {};
    let pinsRaw = [];
    try {
      pinsRaw = (await eda.sch_PrimitiveComponent.getAllPinsByPrimitiveId(pid)) || [];
    } catch (_e) {
      pinsRaw = [];
    }
    const fpObj = c.getState_Footprint?.();
    const fpName =
      (fpObj && typeof fpObj === "object" ? fpObj.name : fpObj) ||
      other["Supplier Footprint"] ||
      other["Footprint"] ||
      null;

    components.push({
      primitive_id: String(pid),
      unique_id: c.getState_UniqueId?.() ?? other["Unique ID"] ?? null,
      designator: c.getState_Designator?.() ?? other["Designator"] ?? null,
      name: c.getState_Name?.() ?? null,
      component_type: c.getState_ComponentType?.() ?? null,
      schematic_name: String(schematicName),
      page_name: String(pageName),
      page_uuid: String(pg.uuid),
      x_10mil: c.getState_X?.() ?? null,
      y_10mil: c.getState_Y?.() ?? null,
      rotation_deg: __normAngle(c.getState_Rotation?.() ?? 0),
      add_into_bom: Boolean(c.getState_AddIntoBom?.() ?? (String(other["Add into BOM"] || "").toLowerCase() === "yes")),
      add_into_pcb: Boolean(c.getState_AddIntoPcb?.() ?? (String(other["Convert to PCB"] || "").toLowerCase() === "yes")),
      footprint_name: fpName ? String(fpName) : null,
      supplier_id: c.getState_SupplierId?.() ?? other["Supplier Part"] ?? null,
      manufacturer_id: c.getState_ManufacturerId?.() ?? other["Manufacturer Part"] ?? null,
      manufacturer: c.getState_Manufacturer?.() ?? other["Manufacturer"] ?? null,
      supplier: c.getState_Supplier?.() ?? other["Supplier"] ?? null,
      value_raw: other["Value"] ?? c.getState_Name?.() ?? null,
      other_property: other,
      pins: pinsRaw.map(p => ({
        primitive_id: p.getState_PrimitiveId?.() ?? null,
        pin_number: String(p.getState_PinNumber?.() ?? ""),
        pin_name: String(p.getState_PinName?.() ?? ""),
        pin_type: p.getState_PinType?.() ?? null,
        no_connected: Boolean(p.getState_NoConnected?.() ?? false),
        x_10mil: p.getState_X?.() ?? null,
        y_10mil: p.getState_Y?.() ?? null,
      })),
    });
  }

  // 2. 全量导线（含导线级 NET 与无名导线，支持 Python 建导线岛）
  const pageWires = (await eda.sch_PrimitiveWire?.getAll?.()) || [];
  for (const w of pageWires) {
    const pid = w.getState_PrimitiveId?.();
    if (!pid) continue;
    const net = w.getState_Net?.() ?? null;
    wires.push({
      primitive_id: String(pid),
      schematic_name: String(schematicName),
      page_name: String(pageName),
      page_uuid: String(pg.uuid),
      net: net ? String(net).trim() : null,
      line_10mil: w.getState_Line?.() ?? null,
    });
  }

  // 3. 独立网络标签（同步过滤避免对 15k 普通属性做多余处理）
  const pageAttrs = (await eda.sch_PrimitiveAttribute?.getAll?.()) || [];
  for (const a of pageAttrs) {
    const key = a.getState_Key?.();
    const ptype = String(a.getState_PrimitiveType?.() || "").toLowerCase();
    if (key === "NET" || key === "NetLabel" || ptype.includes("netlabel")) {
      const val = a.getState_Value?.() ?? a.getState_Net?.() ?? null;
      if (val) {
        netLabels.push({
          primitive_id: String(a.getState_PrimitiveId?.() || ""),
          parent_primitive_id: a.getState_ParentPrimitiveId?.() ?? null,
          schematic_name: String(schematicName),
          page_name: String(pageName),
          page_uuid: String(pg.uuid),
          net: String(val).trim(),
          label_type: "NETLABEL",
          x_10mil: a.getState_X?.() ?? null,
          y_10mil: a.getState_Y?.() ?? null,
        });
      }
    }
  }
}
_mark("pages_traverse_ms", sPages);

// 4. 在有效原理图页导出 Protel2 网表（首选 getNetlistFile，兜底 sch_Netlist.getNetlist）
let netlistRaw = "";
let netlistSourceApi = "";
let bomTsvRaw = "";
let nativeDrcRaw = [];

if (pages.length > 0) {
  let sNet = Date.now();
  try {
    const nf = await eda.sch_ManufactureData.getNetlistFile("sch_net", "Protel2");
    if (!nf) throw new Error("getNetlistFile returned null");
    netlistRaw = await nf.text();
    netlistSourceApi = "sch_ManufactureData.getNetlistFile";
  } catch (_e) {
    netlistRaw = String(await eda.sch_Netlist.getNetlist("Protel2"));
    netlistSourceApi = "sch_Netlist.getNetlist";
  }
  _mark("netlist_ms", sNet);

  // 5. 默认无参导出 BOM（JS File.text() 自动解 UTF-16LE FF FE BOM）
  let sBom = Date.now();
  try {
    const bf = await eda.sch_ManufactureData.getBomFile("sch_bom", "csv");
    if (bf) bomTsvRaw = await bf.text();
  } catch (_e) {
    bomTsvRaw = "";
  }
  _mark("bom_ms", sBom);

  // 6. 原生原理图 DRC（强制 includeVerboseError=true，绝不用布尔返值）
  let sDrc = Date.now();
  try {
    nativeDrcRaw = (await eda.sch_Drc.check(true, false, true)) || [];
  } catch (_e) {
    nativeDrcRaw = [];
  }
  _mark("sch_drc_ms", sDrc);
}

timings.total_ms = Date.now() - __t0;

return {
  eda_version: String(edaVersion || ""),
  sys_lib_uuid: sysLibUuid,
  is_half_offline_mode: isHalfOfflineMode,
  is_offline_mode: isOfflineMode,
  project_info: {
    uuid: String(projInfo.uuid || ""),
    name: String(projInfo.friendlyName || projInfo.name || ""),
  },
  pages,
  components,
  wires,
  net_labels: netLabels,
  netlist_source_api: netlistSourceApi,
  netlist_raw: netlistRaw,
  bom_tsv_raw: bomTsvRaw,
  native_drc_raw: nativeDrcRaw,
  timings,
};
