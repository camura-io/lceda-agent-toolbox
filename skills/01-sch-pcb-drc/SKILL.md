---
name: lceda-sch-pcb-drc
description: 模块①：嘉立创EDA专业版（V4.1.118+，实测基线 V4.1.126）原理图 + PCB 双端增强智能 DRC 子 Skill。涵盖原理图 17 类烧板坑确定性算账与白名单两阶段安全自修、PCB 100% 只读 8 项几何/工艺增强审查报双单位坐标、自定义规则嘉立创硬底线钳位（RULE_FLOOR_CLAMPED）、6 维 3 档精密自动分级与三态中文 MD/HTML 报告。
triggers:
  - 查原理图
  - 查PCB
  - 增强DRC
  - 烧板排查
  - 嘉立创打样检查
  - 自定义DRC规则
  - drc_rules.yaml
  - 自动修原理图
---

# 模块 ①：原理图 + PCB 双端增强智能 DRC

本子 Skill 在嘉立创EDA专业版（**V4.1.118+**）官方原生 `SCH_Drc` / `PCB_Drc.checkDetailed` 基础上，通过纯 Python 确定性引擎补齐“官方报 0 错但打板会烧毁/拒单”的高危工程检查。全程严守总路由 `SKILL.md` 的三态输出（`PASS` / `FAIL` / `DOUBT`）、纯英文沙盒零破坏与 **PCB 100% 物理只读** 铁律。

---

## 一、绝对红线（脚本 vs LLM 职责边界）

| 职责域 | **确定性 Python 脚本 100% 垄断（严禁 LLM 心算或篡改）** | **LLM 专属职责（严格受限在安全护栏内）** |
| :--- | :--- | :--- |
| **规则解析与钳位** | `scripts/drc_rules_engine.py` 加载 `rules/drc_rules.default.yaml` 与用户 YAML、执行 5 向硬底线钳位（`RULE_FLOOR_CLAMPED`）、`--strict-config` 退码 `12` 拒跑 | 将用户大白话转译为 `drc_rules.draft.yaml`，调 `--validate` 干跑预检；遇钳位时用中文劝阻并解释嘉立创/电气硬底线 |
| **精密分级** | `classify_board_tier()` 基于 `pcb_snapshot.json` 6 维只读客观指标定档（`standard`/`precision`/`strict`） | 结合 `tier_evidence[]` 向工程师解释为什么进入精密/严苛档 |
| **算账与几何** | `scripts/sch_precheck_calc.py`（功率 $P=V^2/R$、DC-DC $V_{out}$、耐压倍率）与 `scripts/geom2d.py` + `scripts/pcb_enhanced_drc.py`（IPC-2221、OBB/SAT、坐标） | **严禁心算任何数值或坐标**！只准原样引用 `drc_report.json` 输出的精确数值与 `mm/mil` 坐标 |
| **合法例外与 `DOUBT`** | 初筛跨压候选（`candidate_exemption.tag = "CROSS_VOLTAGE_CANDIDATE"` / `"UNKNOWN_DCDC_VREF"`），一切证据不足项强标 `DOUBT` | 仅对脚本标记的 `candidate_exemption`，结合用户显式白名单或模块 ④（`scripts/pdf_datasheet_locate.py`）查得的手册页码原文研判合法例外（如 STM32 `FT` 5V 容忍脚）并留痕；**严禁将任何硬 `FAIL` 或无证 `DOUBT` 静默改为 `PASS`！** |
| **原理图回写与 PCB 只读** | `scripts/lceda_cli.py` + `scripts/js/apply_sch_fix.js` 执行 5 类封闭白名单 `op`、拦截精确 9 保留键、两阶段三段屏障与复验回滚；`assert_js_pcb_readonly()` 物理锁死 PCB 写入 `== 0` | 为被安全拒改项（`rejected_work_orders[]`，如 `0805` 过载）给出清晰中文改版步骤与整改优先级排序 |

---

## 二、标准 CLI 执行命令模板

所有审查与修复统一经由 **`scripts/run_case.py`**（内部串联 `scripts/lceda_cli.py`、`scripts/drc_rules_engine.py`、`scripts/sch_precheck_calc.py`、`scripts/pcb_enhanced_drc.py`、`scripts/report_renderer.py`）调用：

```bash
# 1. 大白话生成规则草案后的毫秒级离线预检（不启动 lceda-pro）
python scripts/drc_rules_engine.py --validate <drc_rules.yaml> --layers <2|4|6> [--strict-config] [--json]

# 2. 双端只读全量审计（TC-01a / TC-01b）：全量短英文沙盒隔离，默认启用沙盒内存切模板复跑与叠层阻抗估算，原工程 SHA-256 零变动
python scripts/run_case.py --skill drc --project "<proj_dir_or_eprj3>" --mode audit [--rules "<rules.yaml>"] [--no-template-recheck] --out-dir "<report_dir>"

# 3. 仅 PCB 只读增强审计（TC-03）：PCB 写入恒为 0，支持规则钳位与 --strict-config 拒跑（退码 12）
python scripts/run_case.py --skill drc --project "<proj_dir_or_eprj3>" --mode pcb-audit --rules "<rules.yaml>" [--strict-config] [--no-template-recheck] --out-dir "<report_dir>"

# 4. 仅原理图只读审计
python scripts/run_case.py --skill drc --project "<proj_dir_or_eprj3>" --mode sch-audit [--rules "<rules.yaml>"] --out-dir "<report_dir>"

# 5. 原理图白名单安全自修（TC-02）：仅修白名单原理图项 + 双门禁复验；PCB 依然 100% 只读
python scripts/run_case.py --skill drc --project "<proj_dir_or_eprj3>" --mode fix [--rules "<rules.yaml>"] --out-dir "<report_dir>" [--output-project-dir "<fixed_copy_dir>"]
```

### 标准退出码速查
- **`0`**：`PASS` 或常规 `DOUBT`（0 个未豁免 `FAIL`）｜ **`1`**：检出未豁免 `FAIL` ｜ **`2`**：`INCOMPLETE_RESULT`（原生 DRC `failedItems > 0`）或 `--fail-on-doubt`
- **`12`**：`RULE_FLOOR_CLAMPED` + `--strict-config`（S3 门禁拒跑，`drc_checks_executed=false`, 写操作=0）｜ **`13`**：`ERR_CONFIG_SCHEMA_INVALID`
- **`20–28`**：CLI 环境/版本(`<4.1.118`)/假路径(`22`)/中文路径禁沙盒(`23`)/并发锁(`24`)/超时 ｜ **`30–31`**：`ERR_FORMAT_CORRUPTED`(30) / `ERR_ORIGINAL_TAMPERED`(31)
- **`40–43`**：`ERR_PCB_WRITE_FORBIDDEN`(40) / `ERR_RESERVED_KEY_FORBIDDEN`(41) / `ERR_WRITE_BARRIER_FAILED`(42) / `ERR_POST_VERIFY_REGRESSION`(43)

---

## 三、V4.1.126 实测底座防呆与禁用 API 红线

### 1. 沙盒、屏障与格式校验铁律（`scripts/lceda_cli.py` + `scripts/js/*.js`）
- **全模式沙盒隔离**：V4.1.126 实测即使只读 `open` 也会将 `.eprj3` 的 CRLF 改写为 LF 破坏原文件 SHA-256；因此 `audit` / `pcb-audit` / `fix` **全部先整目录拷贝至纯英文短路径沙盒再打开**，退出前后双哈希核验 `integrity.original_unchanged == true`。
- **异步等待屏障（`_barrier_prelude.js`）**：规避 `open` 后初始 `getReadyState() === "notLoaded"` 坑，先轮询跨过 `notLoaded → loading → waitForReady() → ready`，再 `openDocument(docUuid)` + `waitForDocumentReady(tabId || docUuid)`（必传第一参数）。
- **零泄漏会话清理**：`open` 前检 `session list`，命中同工程 `origin == "user"` 立即返回 `ERR_EDITOR_CONCURRENT_LOCK`（`24`），**绝不关闭用户窗口**；自建无头会话退出时顺序执行 `session close --destroy` → `session abort`。
- **`format validate` 双门禁**：仅校 `.esch2`/`.epcb2` 源码流，**严禁传 `.eprj3`**；打开前跑 `--lenient true` 拦截损坏文件（`ERR_FORMAT_CORRUPTED` `30`），写后走“严格模式错误指纹基线差值 `== 0`”门禁（兼容旧 4.1 工程缺 `strikeout` 字段）。

### 2. 严禁调用的已证伪 / 不可用 API
- ❌ **`eda.sch_Net.getNetlist`**：V4.1.126 不存在（抛 `TypeError`）→ 必须用 `eda.sch_ManufactureData.getNetlistFile('sch_net', 'Protel2')`（`sch_Netlist.getNetlist` 仅兜底）；BOM 导出为 **UTF-16LE + `\t` TSV**，必须无参导出并配合 `sch_PrimitiveComponent.getAll()`。
- ❌ **`eda.pcb_MathPolygon.discretize()`**：V4.1.126 抛 `Error: Not implemented` → 改由纯 Python `scripts/geom2d.py` 直解 `poly.getSource()` 并对 C1 跨图元错位坑执行强制 BBox 自校验（偏差 `> 5 mil` 降级 `bbox_net_mil` 并报 `PCB-04.4` `DOUBT`）。
- ❌ **`eda.pcb_Primitive.getPrimitiveBoardLine`**：对元件实测返 `undefined` → 丝印审查走 `pcb_PrimitiveAttribute(layer=3/4, valueVisible=true)` + `pcb_PrimitiveString` + `getPrimitivesBBox()`。
- ❌ **`eda.pcb_PrimitiveTrack`**（不存在）、**`PCB_Dfm`**（仅私有化构建）、**`v4.2+` 接口**（`getRealTimeDrcStatus`/`getCurrentPhysicalStackingConfiguration`）及任何 **`@alpha` PCB Source 写 API**。

---

## 四、规则治理、双端检查域与自修门禁

### 1. 自定义规则与硬底线钳位（`rules/drc_rules.default.yaml` & `rules/drc_rules.example.yaml`）
- 用户可通过大白话让 Agent 生成 `drc_rules.yaml`（支持 `profile`、`power_nets`、`overrides` 23 项标量 + `dcdc_vref_overrides` 字典、`schematic_autofix`、`exemptions` 及向后兼容别名），但强制受 **5 向硬底线保护**：`FLOOR`（如 2L 过孔 `>=0.30mm`、4L `>=0.20mm`、CNC 板边 `>=0.20mm`、V-CUT `>=0.40mm`、电容耐压 `>=1.5×`、I2C 上拉 `>=500Ω`）、`CEILING`（温升 `<=30°C`、电阻负载 `<=0.80`、去耦 `<=8mm`、Type-C CC `<=10%`、DC-DC `<=10%`）、`LOCK_TRUE`（`forbid_pcb_write=true`）、`LOCK_SUPERSET`（精确 9 个 EDA 保留键）与 `CROSS_FIELD`（过孔外径 `>= 孔径 + 2×环宽`）。
- 引擎内部 13 项档位策略由 `drc_rules_engine.py` 注入只读 `effective_rules.tier_behavior`，不开放给用户 `overrides.*`。
- **6 维自动精密分级（`D1~D6`）**：已按官方 4 层板（256 颗 LED 双指标密度防误跳 L3、底面 0 焊盘二维码 `U6` 免疫、380 过孔 `0.1092mm` 稳过 L2 `0.10mm` 环宽门限、`BOOT0/SWDIO` 排除开关节点）与 TC-03（`0.22mm` 过孔落入 D6 精密区间）完成校准。

### 2. 原理图端：17 类 `SCH-*` 烧板规则 + 封闭 5 类白名单自修
- **规则集**：Type-C CC1/CC2（`SCH-TYPEC-*`）、UART 交叉与 CH340 V3（`SCH-UART-*`/`SCH-CH340-*`）、I2C 上拉与地址冲突（`SCH-I2C-*`）、电阻功率/DC-DC 分压/电容耐压/跨压与 `FT` 两阶段例外（`SCH-RES-POWER`/`SCH-DCDC-VOUT`/`SCH-CAP-VOLTAGE`/`SCH-VOLT-*`）、MCU 最小系统（`SCH-MCU-*`）+ 原生对称融合（`NATIVE-SCH-*`）。
- **白名单门禁**：仅允许 `replace_component`（首选，走 `SCH_SourcePrimitiveComponent.replace` 避免 `ATTRMATCHCODE`）、`update_component_property`（严禁写精确 9 保留键：`Symbol`, `SymbolName`, `Device`, `DeviceName`, `Devices`, `Footprint`, `FootprintName`, `Footprints`, `Unique ID`）、`rename_net`、`swap_net_pair`（按 `NETLABEL` 与 `WIRE_NET` 双载体分流，混写拆 Phase1 Source + Phase2 `sch_PrimitiveWire.modify` 两阶段三段屏障）、`set_no_connect`；需换大封装或增删元件项坚决拒改并输出 `rejected_work_orders[]`，写后过 `format validate` 差值 `== 0` + `SCH_Drc` 0 新增 + 非故障网表 100% 守恒校验，失败自动零污染回滚。

### 3. PCB 端：100% 只读 `PCB-01..08` + 原生融合 + 4 大诚实边界
- **8 项增强规则（`scripts/pcb_enhanced_drc.py` + `scripts/geom2d.py`）**：`PCB-01` 经济型单双面 SMT（按 `smd_pad_count > 0` 免疫 `U6`）、`PCB-02` 电源网 IPC-2221 载流（4L 内铜 `auto` 按 `0.5oz` 保守核算并标 `PCB-02.3` `DOUBT`）、`PCB-03` 过孔孔径/外径/环宽/孔距、`PCB-04` 100×100mm 免费板框 & 板边安全距（含 C1 降级 `PCB-04.4` 与边缘接插件豁免/DOUBT）、`PCB-05` 去耦距离、`PCB-06` 晶振敏区/禁布/电容对称、`PCB-07` 丝印 SAT 叠焊盘/线宽字高/阻焊桥（2L `0.20mm` / 4L+ `0.15mm`）、`PCB-08` 双端网表一致性 & `getRatlines()` 未布通飞线。
- **原生融合与诚实边界**：`NATIVE-PCB-<ERRTYPE>` 去重透传、`NATIVE-PCB-INCOMPLETE`（`failedItems > 0` 一票熔断报 `DOUBT` 退码 `2`），以及 `PCB-BOUNDARY-{RULE-TEMPLATE, IMPEDANCE, 3D, THERMAL}` 4 类诚实边界。
- **沙盒自动切模板复跑（默认启用，可用 `--no-template-recheck` 关闭）**：当检测到工程规则模板与实际有效铜层数错配时，受控脚本 `scripts/js/recheck_pcb_template.js`（受 `assert_js_sandbox_template_recheck_only` 守卫，严禁 `save()` 与任何图元写操作）仅在一次性临时沙盒内存中切换对应层数嘉立创工艺模板并复跑 `pcb_Drc.checkDetailed()`；复跑前后核验沙盒 `.epcb2` 与原工程双双 SHA-256 100% 未变（原工程零写入），0 新增违例转 `PASS`，新增违例直接输出带坐标 `FAIL`。
- **嘉立创标准叠层受控阻抗自动估算（`data/jlc_stackups.json` + `scripts/impedance_calc.py`）**：纯 Python 全自动测量高速/差分网实测线宽 $W$、平行净距 $S$、等长差 $\Delta L$ 与相邻参考地状态，基于嘉立创公开标准叠层（`JLC04161H-7628`/`3313`/`2116`、`JLC06161H-*` 等）通过 Hammerstad-Jensen 解析模型自动输出估算阻抗与反向推荐线宽（记入 `pcb_automation.impedance_estimates` 并在 MD/HTML 报告独立渲染，仍诚实保留 ±5%~8% 解析估算注脚与 `DOUBT` 提示，不宣称替代厂内 2D 场解算）。

---

## 五、标准执行流与三态报告交付

1. 若用户口头提出规则需求，先生成 `drc_rules.draft.yaml` 并跑 `scripts/drc_rules_engine.py --validate` 干跑预检；遇 `RULE_FLOOR_CLAMPED` 当场中文劝阻，确认后再落盘。
2. 调用 `scripts/run_case.py --skill drc --project "<path>" --mode <audit|pcb-audit|sch-audit|fix> --out-dir "<dir>"` 执行确定性审查并产出 `drc_report.json`、`drc_report.md`、`drc_report.html`。
3. 读取 `drc_report.json`：
   - 若存在 `config_audit.floor_clamps`，在回复首段置顶红框警示；
   - 若存在 `candidate_exemption`（如 STM32 `FT` 脚或未知 DC-DC `Vref`），按需联动模块 ④ 查 PDF 手册并给出带页码证据的中文研判意见（绝不删改脚本原始 `FAIL`/`DOUBT`）；
   - 按「烧板/起火 > 制板失败 > 电气良率 > 可维护性」总结整改顺序，给出报告文件路径与原工程 SHA-256 零变动凭证（确认 `DOUBT` 清单独立完整呈现，绝不折叠隐藏）。
