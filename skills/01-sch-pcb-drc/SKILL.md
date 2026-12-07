---
name: lceda-sch-pcb-drc
description: 模块①：嘉立创EDA 原理图 + PCB 双端增强检查子 Skill。涵盖原理图烧板坑确定性算账与白名单安全自修、PCB 100% 只读 8 项增强审查报坐标、自定义规则嘉立创底线硬钳位、常规/精密/严苛 3 档自动分级与待确认清单输出。
---

# 模块 ①：原理图 + PCB 双端增强智能 DRC

本子 Skill 负责在嘉立创EDA专业版（V4.1.118+）官方 ERC/DRC 基础上，用确定性 Python 脚本补齐“软件报 0 错但打板会翻车”的高危工程检查。遵循总路由 `SKILL.md` 的三态输出（`PASS` / `FAIL` / `DOUBT`）与沙盒零破坏铁律。

---

## 一、前置自检与沙盒隔离

执行检查前必须完成以下准备：
1. 调用 `scripts/eda_cli_helper.py` 自检 `lceda-pro` 版本（需 **V4.1.118+**）、运行模式（建议 `HALF_OFFLINE`）与当前 `session list`。
2. 校验工程未损坏（若 `.esch2` 解析异常，立即返回 `ERR_FORMAT_CORRUPTED`，零写入）。
3. 将工程复制到纯英文短路径沙盒 `C:\lceda_work\<run_id>\`，记录原工程 SHA-256，获取串行锁；若检测到用户窗口锁冲突，返回 `ERR_EDITOR_CONCURRENT_LOCK` 并停手。
4. 完整文档屏障顺序：`open` → `DMT_Project.waitForReady()` → `DMT_EditorControl.openDocument(docUuid)` → `waitForDocumentReady()`。

---

## 二、加载规则与嘉立创硬底线钳位

默认加载 `rules/drc_rules.default.yaml`；若用户提供自定义 `drc_rules.yaml`（或口头要求调整参数），按 **三层合并 + 硬底线保护（Hard-Floor Guard）** 处理：

1. **不可突破的硬底线（Hard Floor）**：
   - 包含按有效铜层数（1~2 层 / 4 层 / 6 层+）对应的最小线宽线距、最小过孔内径/外径/单边环宽/孔间距、板边距离（CNC ≥0.20mm / V-CUT ≥0.40mm）、丝印硬底线（<5mil 直接 FAIL）、IPC 温升上限（≤30°C）、电容耐压降额（≥1.5×轨压）及 ≥48V 强电安全爬电。
   - **只许比底线更严，绝不允许放宽跌破底线**。一旦用户配置比硬底线宽松：
     - 普通模式：记录 **`RULE_FLOOR_CLAMPED`** 高亮告警到报告顶部，并自动钳回硬底线再执行检查；
     - `--strict-config` 模式：直接拒绝运行并打印违规字段与允许范围。
2. **显式工艺档位切换（Explicit Trade-off）**：
   - 用户主动配置 `smt_line: standard`（双面/精密 SMT）或 `target_process: jlc_standard`（超 10×10cm）时放行对应免费/经济型门限，但报告顶部必须注明 **「当前按标准付费工艺口径审查，非免费打样/经济型 SMT 门槛」**。
3. **合规豁免留痕（Exemptions）**：
   - 边缘接插件（`edge_connectors`）与允许无丝印器件（`allow_no_silkscreen`）必须显式列出在报告尾部 `Exempted Items` 中，不得静默忽略。

---

## 三、原理图端：烧板坑确定性算账 + 白名单安全自修

### 1. 确定性检查项（`scripts/sch_precheck_calc.py`）
通过 CLI 导出 `Protel2` 网表与 CSV BOM，确定性核算 5 类高频烧板/不工作硬伤：
1. **Type-C 接口**：`CC1` / `CC2` 是否各自独立通过 `5.1kΩ` 下拉到 GND（禁止共用一颗电阻或错配阻值）。
2. **串口与常见接口**：UART `TX-RX` 是否交叉、`CH340` 等 USB 转串口芯片在 3.3V/5V 供电下 `V3` 引脚接法是否合规。
3. **I2C 总线**：`SDA` / `SCL` 是否具备合理上拉电阻，多从机地址是否存在冲突隐患。
4. **功率、耐压与电压域**：电阻实际功耗与封装额定功率比对（如 0805 125mW 过载核算）、DC-DC 反馈分压输出电压反算、电容额定耐压 ≥1.5× 轨压、3.3V 与 5V 跨电压域逻辑器件误选（大模型结合引脚规格/手册甄别如 STM32 `FT` 5V 容忍合法例外）。
5. **MCU 最小系统**：`VDD`/`VSS`/`VDDA`/`VBAT` 去耦与供电、`BOOT0`/`NRST` 上下拉、SWD 调试口配置。

### 2. 严格白名单自修 vs 拒改出单
- **仅允许白名单安全改图（`--mode fix`）**：
  - 修改既有元件的确定性安全属性（阻值、耐压、同封装 Pin-to-Pin 兼容料号，**严禁写入 `Footprint` 等保留键**）；
  - 修正明确错标的网络标签（如 `TX-TX` 交叉改标、`BOOT_0` → `BOOT0`）；
  - 补齐明确的 `NO_CONNECT` 标记。
- **坚决拒改并输出改版工单**：
  - 需要更换更大封装（如 `0805` 过载需换 `1206` 或拆双电阻并联）、需要新增/删除物理器件、或需改变电路拓扑的缺陷，**绝对禁止脚本擅自改图**，输出清晰的结构化整改清单（包含位号、当前计算值、建议方案）。
- **改后强制双门禁复验**：
  1. `SCH_Document.save()` + `waitForAllDocsConsistent()`；
  2. 离线执行 `lceda-pro format validate --file <*.esch2>`（只传 `.esch2` 源码文件，不传 `.eprj3`，确认 `ok === true` 且内层 `value.ok === true`）；
  3. 调用原生 `eda.sch_Drc.check(true, false, true)`（解析层同时兼容分组树与展平数组）确认无新增违规，且非故障网络拓扑 100% 不变；
  4. 任一门禁失败允许有限次（≤3 次）纠错，超限立即自动回滚至沙盒修改前快照。

---

## 四、PCB 端：100% 只读采集 + 8 项增强审查 + 三档自动分级

### 1. API 真实性红线（所有坐标/尺寸单位统一为 `mil`，`1 mil = 0.0254 mm`）
- **严禁调用**：不存在的 `pcb_PrimitiveTrack`、私有化限定的 `PCB_Dfm`、高于目标基线的 `v4.2+` 接口（`getRealTimeDrcStatus` / `getCurrentPhysicalStackingConfiguration`）以及任何 `@alpha` PCB 写入 API。
- **必须使用的已核验只读接口**：
  - 原生 DRC 首选：`eda.pcb_Drc.checkDetailed({ includeGroups: true })`（V4.1.93+）；**若 `failedItems > 0` 必须标 `DOUBT/ERROR`，严禁当通过**；`pcb_Drc.check(true, false, true)` 仅作树形兜底；
  - 元件与封装内焊盘：`pcb_PrimitiveComponent.getAll()` + **`getAllPinsByPrimitiveId(compId)`**（`pcb_PrimitivePad.getAll()` 仅补充游离焊盘）；
  - 铜走线：`pcb_PrimitiveLine` + `pcb_PrimitiveArc` + `pcb_PrimitivePolyline`（严格过滤铜层 `1, 2, 15..44`）；
  - 板框轮廓：联合拉取 Layer 11 的 `Polyline` + `Line` + `Arc` 并调用 `pcb_MathPolygon.discretize()`；
  - 过孔与铜皮/禁布：`pcb_PrimitiveVia`、`pcb_PrimitivePour/Poured/Region/Fill`；
  - 丝印与位号：`pcb_PrimitiveAttribute.getAll(layer=3/4)`（过滤 `valueVisible === true`）+ `pcb_PrimitiveString` + `getPrimitivesBBox()`；
  - 图层与叠层：`pcb_Layer.getAllLayers()`（有效铜层必须过滤 `(type === 'SIGNAL' || type === 'PLANE') && layerStatus !== 0`）、`pcb_Layer.getStackup()`、`pcb_Drc.getAllDifferentialPairs()`、`pcb_Document.getRatlines()`、双端 `Protel2` 网表。

### 2. 8 项确定性纯 Python PCB 增强检查（`scripts/pcb_enhanced_drc.py`）
每条问题均输出精确 **`(x, y)` 坐标（同时列 `mm` 与 `mil`）**、位号/网络、实测值与阈值：
1. **单双面经济型 SMT 合规**：检查顶/底面 SMD 分布与最小引脚距，拦截经济型单面下的底面贴片、0201、≤0.35mm 细间距 IC、≤0.40mm BGA。
2. **电源网 IPC-2221 载流线宽瓶颈**：按有效铜厚（默认外 1oz / 内 0.5oz）核算最小线宽，指出最细瓶颈线段坐标；电源网未声明额定电流且非铺铜时标 **`DOUBT`**。
3. **过孔工艺审查**：按 2 层 vs ≥4 层核查孔径、外径、单边环宽 `(D - d)/2` 与孔边到孔边间距。
4. **板框免费尺寸 & 板边安全距离**：查外接尺寸是否 ≤100×100mm，算焊盘/铜线/器件到板框距离（CNC ≥0.20mm / V-CUT ≥0.40mm）；边缘接插件支持豁免或标 **`DOUBT`** 防误杀。
5. **去耦电容物理距离**：算多引脚 IC 电源焊盘到最近同网去耦电容的距离（常规 5mm / 精密 3mm / 严苛 2mm），精密/严苛档额外提示电容异面过孔转层。
6. **晶振敏区与禁布区**：查晶振外扩 1.5mm 敏区是否有非地/非晶振信号线穿过、负载电容对称性及禁布区设置。
7. **丝印叠焊盘与可读性**：查可见位号/文字与焊盘重叠、线宽 <5mil（FAIL）/ <6mil（提醒）、字高 <32mil 及 BOM 器件位号缺失。
8. **双端网表一致性 & 残留飞线**：比对原理图与 PCB 的 `Protel2` 网表抓漏同步改动，调 `getRatlines()` 查未布通飞线。

### 3. 自动 3 档精密分级（`profile.tier: auto`）
根据 6 项只读指标（有效铜层数、最小引脚距、布局密度与单双面、电源域与大电流/混压、差分对/高速/模拟特征、是否触碰工艺近极限）自动落位至 **常规档（`standard`） / 精密档（`precision`） / 严苛档（`strict`）**，阈值详见 `rules/drc_rules.default.yaml`。

---

## 五、报告结构与必报 `DOUBT` 项

报告必须包含以下分区：
1. **摘要栏**：工程名、生效档位（含自动分级依据）、工艺口径提示、原文件 SHA-256 未变校验、PCB 写入次数（恒为 `0`）。
2. **规则底线审计告警**：如有 `RULE_FLOOR_CLAMPED`，置顶高亮原值与钳位后生效值。
3. **`FAIL` 必改清单**：原理图白名单自动修前后对照 / 拒改工单 + PCB 坐标级整改表（`mm` & `mil`）。
4. **`DOUBT` 待人工确认清单**（绝不省略）：未声明电流电源网、缺容值/封装器件、临界 5V 容忍、无完整叠层的差分对受控阻抗、3D 高矮件干涉、晶振缺禁布区、丝印擦边、原生 DRC `failedItems > 0` 等。
5. **`PASS` 通过项摘要**与 **已生效豁免列表（`Exempted Items`）**。
