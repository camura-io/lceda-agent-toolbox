# Day 0 嘉立创EDA专业版 V4.1.126 实机 CLI 探针与环境摸底报告

> **实测日期**：2026-12-07  
> **实测目标二进制**：`<LCEDA_PRO_DIR>\lceda-pro\lceda-pro.exe`（精确版本 **`JLCEDA Pro 4.1.126.e878aa07`**，大小 `222,989,936` 字节）  
> **隔离沙盒路径**：`C:\lceda_work\day0_probe`（纯英文短路径独立沙盒，零触碰原始工程与本地其他目录）  
> **主测样本工程**：官方四层板示范工程 [`easyeda/using-easyeda-cli-to-design-pcb-with-ai`](https://github.com/easyeda/using-easyeda-cli-to-design-pcb-with-ai)（`board/rev3-4layer/prompt-badge-4layer.eprj3`，295 PCB 元件 / 336 原理图元件 / 4 有效铜层 / 380 过孔）  
> **收尾清理核验**：本次实测共创建并追踪 6 个 CLI 无头会话，结束后全部执行 `session close --destroy` + `session abort` 清理完毕，最终 `lceda-pro session list` 返回 `[]`，零 `origin:user` 会话受影响。

---

## 一、总览：16 项 Day 0 探针实测通过率与核心发现

**总通过率：15 / 16 项完全实测通过，1 项（P6）官方 4 层板全过、其余脱敏示范板待后续导出 `.eprj3` 纳入回归；另 T4 在线匿名态已实测、断网/离线态遵安全规范未篡改本机配置。**

| 分组 | 编号 | 探针项 | 状态 | 实测核心结论（一手事实） |
| :--- | :-: | :--- | :-: | :--- |
| **CLI 基础** | **P1** | 本机环境、版本与基础命令 | ✅ 通过 | Python `3.14.7`、Git `2.55.0.windows.3`、`JLCEDA Pro 4.1.126.e878aa07`；`--help`/`doctor`/`mode query`/`session list`/`doc api`/`doc format` 全通（单次 ~600ms）。 |
| **CLI 基础** | **P2** | Windows stdout 捕获对比 | ✅ 通过 | **Python `subprocess.run([EXE, ...], capture_output=True)` 100% 稳定直出完整 stdout/stderr/退出码**（3716/3716 字节）；PowerShell `$x = & lceda-pro` 触发子进程 `EPIPE` 返回空、`> file` 为 0 字节；PowerShell 必须 `\| Out-String` 或 `Start-Process -Wait -RedirectStandardOutput`。 |
| **CLI 基础** | **P3** | 退出码与 `format validate` | ✅ 通过 | 实测退出码 `0/1/2/3`；发现 **3 大暗坑**：`open --path <不存在>` 竟返回 `rc=0, ok=true`；未知参数静默忽略；`format validate` 默认即使有错也返回 `rc=0` 且外层 `ok=true`（传 `--fail-on-problem` 才 `rc=1, ok=false`）；旧版 4.1 工程 `.esch2` 缺新必填字段 `strikeout` 需用 `--lenient true` 或基线差值门禁。 |
| **CLI 会话与板卡** | **P4** | 原生 `--mcp stdio` 握手 | ✅ 通过 | `533ms` 完成 MCP `2025-06-18` 握手；仅暴露 **3 个元工具**（`lceda-pro.help`、`lceda-pro.discover`、`lceda-pro.call`），无领域工具、不支持 `resources/list` 与 `prompts/list`。实测 `lceda-pro.call(doctor)` 通畅。印证自研 Skill + 确定性脚本 + `lceda_cli.py` 适配器的高价值。 |
| **CLI 会话与板卡** | **P5** | `--owner` 与无头会话生命周期 | ✅ 通过 | 首次桥接命令（如 `mode query` `2.67s`）自动静默拉起 `lceda-pro.exe --no-sandbox --owner --userData=...` 无弹窗；**踩中 3 个关键坑**：① `open` 返回后工程尚未开始加载（`getReadyState() === "notLoaded"`，立即调 `waitForReady()` 秒返 `false`！）；② `session close --destroy` 会留下 `status:"closed"` 历史项，再调 `session abort` 才彻底清除列表；③ 即使 100% 只读 `open`，编辑器也会将 `.eprj3` 的 CRLF 改写为 LF（改变 SHA-256）！ |
| **CLI 会话与板卡** | **P6** | 样本板卡基线校验 | ⚠️ 部分 | 官方 4 层板 `prompt-badge-4layer.eprj3` 全套读写/DRC 探针 100% 跑通；其余多平台脱敏样板待导出为 `.eprj3` 后逐步纳入 `fixtures/` 回归测试。 |
| **器件库与原理图** | **T1** | `lib_Device.getByLcscIds`/`get` 键名 | ✅ 通过 | **重大发现**：`otherProperty` 中**实际包含 `JLCPCB Part Class`**（`"Basic Part"` / `"Extended Part"`）、`Datasheet`、`Supplier Part`、`Supplier` 及全套电气参数！**重大坑点**：国内版 `Datasheet` 是 `https://item.szlcsc.com/datasheet/...html` 网页而非直链 PDF；依然无价格/库存；`libraryType` 为 `"3"`；单字符串 vs 数组入参返回类型不同（单对象 vs 数组）。 |
| **器件库与原理图** | **T2** | 原理图网表与 CSV BOM 导出 | ✅ 通过 | **踩中 3 个高危坑**：① `eda.sch_Net.getNetlist` **不存在**（抛 `TypeError`），真实接口是 `eda.sch_Netlist.getNetlist('Protel2')`（已标 `@deprecated`）与推荐的 `eda.sch_ManufactureData.getNetlistFile('net', 'Protel2')`；② `getBomFile(..., 'csv')` 实际输出 **UTF-16LE（BOM `FF FE`）+ 制表符 `\t` 分隔（TSV）**，并非 UTF-8 逗号 CSV！③ 自定义 `filterOptions` 过滤出 0 行、自定义 `property` 导致 294 颗器件塌缩成 1 行，必须用默认参数导 BOM 或直接遍历 `sch_PrimitiveComponent.getAll()`。 |
| **器件库与原理图** | **T3** | `SCH_Source*` 改阻值/换料/改网标闭环 | ✅ 通过 | 全闭环跑通：`update` 传保留键 `Footprint` 被拒（`PARAM_INVALID`）；`update` 单改 `R1` 阻值触发 `ATTRMATCHCODE` 警告；**`replace` 替换 `R2` 为 `0402WGF1002TCE`（`C25744`）仅 `419ms`，0 新增警告，BOM/网表/属性全同步**；`addNetLabel`+`updateNetLabel` 生效并进网表（本板原导线使用导线级 `NET`，可用 `SCH_PrimitiveWire.modify`）；完整屏障 `save` → `waitForPersistReady`（`1.5s`）→ `waitForAllDocsConsistent`（`13.6s`）→ `format validate` 0 新增错误 + `SCH_Drc` 复验通过！ |
| **器件库与原理图** | **T4** | 账号登录态与系统库可达性 | ✅ 通过 | 未登录个人账号（`getUserInfo()` 返回匿名默认 `{username:"LCSC", uuid:"0819f05c...", customerCode:""}`），全局 `mode query` 为 `ONLINE` 而 `.eprj3` 会话内 `isHalfOfflineMode() === true`，**无需个人登录即可直接在线调 `lib_Device.getByLcscIds`/`get` 及 `SCH_SourcePrimitiveComponent.replace(sysLib)`**！（断网/全离线仍保留 `CDFER` CSV 本地兜底）。 |
| **PCB 原生 DRC 与规则** | **B1** | `pcb_Drc.checkDetailed` 结构与单位 | ✅ 通过 | `checkDetailed({ includeGroups: true })`（`7.6s`）返回 `{state, totalCount, failedItems, violations, checkedAt, groups}`；实测制造真实几何违例（`No Connection`），确认 `position.{x,y}` 精确单位为 **`mil`**；发现计数细节：`sum(groups[].count)` 可小于 `totalCount`（单条飞线错误展开为 2 条端点违例）。 |
| **PCB 原生 DRC 与规则** | **B2** | `pcb_Drc.check` 与 `sch_Drc.check` 形态 | ✅ 通过 | 实测固化双形态：`pcb_Drc.check(true,false,true)` 返回 **3 层嵌套分组树**；`sch_Drc.check(true,false,true)` 返回 **按规则聚合的扁平数组**（每项含 `type`/`rule`/`primitives[]`），且 `strict=true` 仅含 `warn` 时布尔版也返回 `false`。 |
| **PCB 原生 DRC 与规则** | **B3** | 规则配置、铜层与物理叠层 | ✅ 通过 | `getCurrentRuleConfiguration()` 内部数值单位全为 **`mm`**（非 `mil`！）；`getAllLayers()` 含 262 层（34 铜层定义，滤 `layerStatus!==0` 得 4 有效铜层）；`getStackup()` 返回 13 物理层且 **`unit: "mil"`**（但默认将 4 层板内层也标为 `1.37795 mil`≈1oz，不可盲信，须按嘉立创常规内 0.5oz 复核/标 `DOUBT`）。 |
| **PCB 图元坐标与飞线** | **B4** | 旋转/底面焊盘坐标与多边形图元 | ✅ 通过 | 实测 `0°/90°/180°/-90°` 与底面翻转（`layer=2`）：① 旋转角可为**负数 `-90`**；② `getAllPinsByPrimitiveId()` 返回的焊盘 `(x,y)` **已是全局 PCB 坐标（`mil`）**，但 `getState_Pad()` 宽高保持**焊盘局部未旋转坐标系**，算包围盒须结合 `pad.getState_Rotation()` 旋转；③ `pcb_PrimitivePad.getAll()` 虽返全量 719 焊盘但**无父器件 getter**；④ 底面 0 焊盘二维码 `U6` 的 `addIntoBom=true`（单面 SMT 判据必须看 `smdPadCount > 0`）；⑤ **`pcb_MathPolygon.discretize()` 抛 `Error: Not implemented`**，须直解 `poly.getSource()`！ |
| **PCB 图元坐标与飞线** | **B5** | 丝印属性、BBox 与 `getPrimitiveBoardLine` | ✅ 通过 | `pcb_PrimitiveAttribute.getAll(undefined, 3)`（1155 条，36 条可见）+ `pcb_PrimitiveString.getAll()`（61 条）+ `getPrimitivesBBox([attrId])` 精确返回 `mil` 包围盒；**坑点**：`pcb_Primitive.getPrimitiveBoardLine(compId, [3])` 对 `J1`/`U1`/`C4` 均返回 `undefined`，丝印检查应走 `getPrimitivesBBox()` + 焊盘旋转矩形。 |
| **PCB 图元坐标与飞线** | **B6** | 飞线、PCB 网表与 `getPcbInfoFile` | ✅ 通过 | 实测空飞线与注入非空飞线 `getRatlines()` 真实字段（`items[].{primitiveId, net, startId, endId, start, end, length, locked}`，单位 `mil`）；`pcb_Net.getNetlist('Protel2')`（`1.28s`，27,189 行）与 `getPcbInfoFile()`（`19ms`，727 字节中文纯文本 `PCB_INFO`）全部通畅。 |

---

## 二、基础环境与 CLI 冒烟实测（P1–P6）

### 2.1 参考测试环境清单（P1）

| 检查项 | 实测结果 | 备注 |
| :--- | :--- | :--- |
| **Python** | `Python 3.14.7` (`<PYTHON_HOME>\python.exe`) | 64-bit Windows |
| **Git / Git Bash** | `git version 2.55.0.windows.3`（`<GIT_HOME>\cmd\git.exe`） | 注意 `where bash` 默认可能先命中 WSL 的 `WindowsApps\bash.exe` |
| **嘉立创EDA CLI** | `<LCEDA_PRO_DIR>\lceda-pro\lceda-pro.exe`（已在 `PATH` 中，版本 **`JLCEDA Pro 4.1.126.e878aa07`**） | 222.99 MB，2026-12-04 构建，内置 Node.js `v24.14.1` |
| **隔离虚拟环境依赖** | 推荐使用仓库 `.venv` 按 `requirements.txt` 安装 `pdfplumber` / `pyyaml` / `requests` / `pytest` | 全 MIT / BSD / Apache-2.0，零污染全局环境 |

#### 基础只读命令实测输出（经 Python `subprocess.run`）

```powershell
# 1. --help（rc=0, 600.8ms, 3716 bytes，首行带前导换行 \n）
JLCEDA Pro 4.1.126.e878aa07
Usage:
  lceda-pro <command> [options]
  lceda-pro [global flags]
...
Invocation notes:
  PowerShell does not capture the stdout of this program. Do not use:
    $x = & lceda-pro --help      -> empty
    & lceda-pro --help > out.txt -> empty file
  Use a pipe (`| Out-String`) or Start-Process -Wait -RedirectStandardOutput instead.

# 2. 冷启动前 doctor（rc=0, 604.9ms）
{"ok":true,"value":{"endpoint":"JLCEDAPro<endpoint_id>","connected":false,"bridgeVersion":null,"versionMatch":null,"resultChannel":null},"logs":[],"durationMs":1}

# 3. mode query（rc=0, 2671.1ms —— 自动在后台拉起 --owner 桥接服务！）
{"ok":true,"value":{"mode":"ONLINE"},"logs":[],"durationMs":0}

# 4. 桥接就绪后 doctor（rc=0, ~600ms）
{"ok":true,"value":{"endpoint":"JLCEDAPro<endpoint_id>","connected":true,"bridgeVersion":"4.1.126.e878aa07","versionMatch":true,"resultChannel":null},"logs":[],"durationMs":3}

# 5. session list（rc=0, 718.5ms）
{"ok":true,"value":[],"logs":[],"durationMs":0}
```

> **重要细节**：`lceda-pro` 所有命令的 `stdout` **开头都带有一个前导 `\n`**（如 `"\n{\"ok\":true,...}\n"`），解析 JSON 前务必 `.strip()`。另外 V4.1.126 没有独立的 `version` 子命令或 `--version` 标志，需从 `--help` 输出首行解析版本号。

### 2.2 Windows stdout 捕获对比实测（P2 —— 最优 Python 调用定案）

对 `lceda-pro --help`（期望 `3716` 字节）与 `lceda-pro doctor`（期望 `~170` 字节）实测 10 种调用方式：

| 编号 | 调用方式 | 目标命令 | 退出码 | 耗时 | 捕获长度 | 结果与根因分析 |
| :-: | :--- | :--- | :-: | :-: | :-: | :--- |
| **A** | **Python `subprocess.run([EXE, ...], capture_output=True, text=True, encoding="utf-8")`** | `--help` | `0` | `1779ms` 冷 / `~600ms` 暖 | **`3716`** | ⭐ **最优推荐！** Python 直接以 Win32 匿名管道作为 `hStdOutput` 并同步 `WaitForSingleObject`，100% 拿回完整 stdout、stderr 与准确退出码，零临时文件、零 Shell 注入风险。 |
| **B** | Python `subprocess.run([EXE, ...], stdout=file, stderr=file2)` | `--help` | `0` | `611ms` | **`3716`** | ✅ 稳定可用（适合极大输出如 MB 级网表/PCB 快照防管道缓冲风险）。 |
| **C** | Python `subprocess.run(["cmd", "/c", EXE, ...], capture_output=True)` | `--help` | `0` | `614ms` | **`3716`** | ✅ 可用，但多一层 `cmd.exe` 且有引号转义坑（见 D）。 |
| **D** | `cmd /c '"EXE" --help > out'`（Python 传列表未用 `shell=True`） | `--help` | `1` | `20ms` | `0` | ❌ 因 `cmd /c` 引号剥离规则报错；改在 PowerShell 调 `cmd /c '"EXE" doctor > file'` 则成功（`173` 字节）。 |
| **E1** | PowerShell `$x = & $EXE --help` | `--help` | `0` | `720ms` | **`0`** | ❌ **彻底失效！** 实测 `doctor` 时子进程 `cli-node.js` 直接爆 **`Error: EPIPE: broken pipe, write`**！ |
| **E2** | PowerShell `& $EXE doctor > file.txt` | `doctor` | `0` | `1739ms` | **`0`** | ❌ **空文件！** PowerShell 对 GUI 子系统进程的文件重定向不等待且不传递有效句柄。 |
| **E3** | PowerShell `(& $EXE doctor \| Out-String)` | `doctor` | `0` | `785ms` | **`170`** | ✅ 有效（管道强迫 PowerShell 建立 stdout 管道并等待）。 |
| **F** | PowerShell `Start-Process -Wait -NoNewWindow -RedirectStandardOutput` | `--help` | `0` | `1203ms` | **`3716`** | ✅ 有效，适合纯 PowerShell 脚本兜底。 |
| **G** | Git Bash `<GIT_HOME>\bin\bash.exe -lc '"..." --help'` | `--help` | `0` | `1197ms` | **`3716`** | ✅ 有效，但慢 ~500ms 且依赖路径转换。 |

**定案结论**：在 `scripts/lceda_cli.py` 中直接使用 **`subprocess.run([exe, *args], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=...)`**（严禁 `shell=True`），所有 `invoke` 脚本均经 `--code-file <tmp.js>` 传入，完全规避 PowerShell 捕获坑与 Windows 32 KB `ENAMETOOLONG` 命令行限制。

### 2.3 错误退出码矩阵与 `format validate` 实测（P3）

| 测试场景 | 实测命令 | 退出码 | 外层 `ok` | 内层 `value.ok` | 真实错误码 / 现象与避坑要点 |
| :--- | :--- | :-: | :-: | :-: | :--- |
| 未知子命令 | `lceda-pro no-such-command` | **`2`** | `false` | — | `UNKNOWN_COMMAND`（stderr 同步打印 `UNKNOWN_COMMAND: ...`） |
| 缺少必填 `--session` | `lceda-pro invoke --code "return 1;"` | **`2`** | `false` | — | `NEED_SESSION` |
| 无效 session ID | `lceda-pro invoke --session invalid-9999 --code "return 1;"` | **`3`** | `false` | — | `SESSION_NOT_FOUND` |
| 关闭无效 session | `lceda-pro session close --session invalid-9999` | **`3`** | `false` | — | `SESSION_NOT_FOUND` |
| 缺少必填 `--file` | `lceda-pro format validate` | **`3`** | `false` | — | `INTERNAL`（stderr: `must have required property 'file'`） |
| 文件不存在 | `lceda-pro format validate --file no_such.esch2` | **`1`** | `false` | — | `FORMAT_VALIDATE_FAILED` (`ENOENT`) |
| 未知 Flag | `lceda-pro doctor --nonexistent-flag` | **`0`** | `true` | — | ⚠️ **暗坑**：未知参数被**静默忽略**，不会报错！ |
| **打开不存在工程** | `lceda-pro open --path does_not_exist.eprj3 --headless true` | **`0`** | **`true`** | — | 🚨 **高危暗坑**：**不报错且直接创建一个带假路径的空无头会话**！适配器必须在调 `open` 前用 Python 强校验 `Path(path).is_file()`！ |
| 校验官方 `P1.esch2`（严格） | `format validate --file work_readonly/sch/Schematic1/P1.esch2` | **`0`** | `true` | **`false`** | ⚠️ **暗坑**：官方旧 4.1 样例含 **7 条 `SCHEMA_REQUIRED`**（`TEXT` 缺新字段 `strikeout`）+ `COMPANION_MISSING`(warn) + `CRLF_DETECTED`(info)！ |
| 校验官方 `P1.esch2`（宽松） | `format validate --file ...P1.esch2 --lenient true` | **`0`** | `true` | **`true`** | ✅ `error: 0, warning: 8, info: 2`（`922ms`）。 |
| 校验官方 `PCB1.epcb2`（严格） | `format validate --file work_readonly/pcb/PCB1.epcb2` | **`0`** | `true` | **`false`** | 5 条 `SCHEMA_REQUIRED`（缺 `preferenceConfig`）+ 14 条 `REF_DANGLING`(warn)。 |
| 误传 `.eprj3` 索引文件 | `format validate --file ...prompt-badge-4layer.eprj3` | **`0`** | `true` | **`false`** | `UNSUPPORTED_FORMAT`（明确提示只校 `.esch2`/`.epcb2`/`.epan2`/`.ecfg`）。 |
| 校验损坏 `.esch2`（默认） | `format validate --file corrupt_test.esch2` | **`0`** | `true` | **`false`** | 2 error（`DATA_NOT_JSON`, `DOCHEAD_DATA_INVALID`），但进程退出码仍为 `0`！ |
| 校验损坏 `.esch2`（`--fail-on-problem`） | `format validate --file corrupt_test.esch2 --fail-on-problem` | **`1`** | **`false`** | — | `error.code === "FORMAT_INVALID"`，完整详单移入 `error.cause.result`！ |

### 2.4 原生 `--mcp stdio` 实测（P4）

通过一次性 Python `Popen` 向 `lceda-pro --mcp stdio` 发送 JSON-RPC 2.0 握手与调用：

- **握手耗时**：`533.1ms`；`protocolVersion: "2025-06-18"`；`serverInfo: {"name": "JLCEDA Pro", "version": "4.1.126.e878aa07"}`。
- **`tools/list` 真实工具清单（仅 3 个通用元工具，`0.2ms`）**：
  1. `lceda-pro.help` — 参数：`{ path?: string }`（查询命令/子命令帮助与 schema）
  2. `lceda-pro.discover` — 参数：`{ query: string (required), limit?: number }`（按关键词检索子命令）
  3. `lceda-pro.call` — 参数：`{ path: string (required), input?: object }`（执行任意 CLI 命令路径）
- **`resources/list` / `prompts/list`**：均返回 JSON-RPC `-32601`（`Unsupported method`）。
- **实测 `tools/call`**：调用 `{"name":"lceda-pro.call","arguments":{"path":"doctor","input":{}}}` 成功返回 `isError: false` 及 `doctor` JSON 文本。
- **架构结论**：原生 MCP 是薄封装 CLI 的“渐进式元路由”，仍需模型裸写 `invoke` JS；这印证了本项目「4 合 1 领域 Skill + 确定性 Python 脚本 + 强类型 `lceda_cli.py` 封装」的工程必要性与差异化优势。

### 2.5 `--owner` 冷启动与无头会话生命周期实测（P5）

1. **自动拉起 `--owner` 后台桥接**：冷启动时 `doctor` 为 `connected: false`；首次执行任意桥接命令（如 `mode query` `2.67s`）后，CLI **自动在后台静默拉起**：
   ```text
   <LCEDA_PRO_DIR>\lceda-pro\lceda-pro.exe --no-sandbox --owner --userData=%LOCALAPPDATA%\LCEDA-Pro\cache.x64.3
   ```
   全程**零可见 GUI 窗口弹出**，后续所有 `open --headless true` 均在 `~1.2s` 内复用该桥接，无需手工预启 `--owner`。
2. **🚨 高危竞态坑：`open` 返回 ≠ 工程已开始加载**：
   - `open --path <proj.eprj3> --headless true` 在创建隐藏渲染器后即返回（`~600–1300ms`）。
   - 紧接 `invoke` 时，`t=0ms` 下 `eda.dmt_Project.getReadyState()` 返回 **`"notLoaded"`**，此时若直接调用 `eda.dmt_Project.waitForReady()` 会**0ms 立即返回 `false`**，导致 `getCurrentProjectInfo()`、`getAllSchematicPagesInfo()` 全为 `undefined`！
   - 约 `1–2s` 后状态进入 `"loading"`，随后 `waitForReady()` 正常阻塞至 `"ready"`（本 295 器件工程实测总耗时 `5.4–9.2s`）。
   - **同时发现**：`eda.dmt_EditorControl.waitForDocumentReady(documentUuidOrTabId, timeoutMs)` **强制要求传第一参数**（不传直接抛 `SYS_ApiError: documentUuidOrTabId 必须为非空字符串`）。
3. **会话清理双步法**：`session close --session <id> --destroy` 会销毁渲染窗口并将状态标为 `"status": "closed"`，但该条目**仍残留在 `session list` 中**；紧跟执行 `session abort --session <id>`（仅针对自己刚 close 的 CLI 会话！）可将其从列表彻底移除，保证 `session list === []`。**严禁对 `origin === "user"` 会话调用 close 或 abort**。
4. **🚨 隐藏写盘坑：只读 `open` 也会改写 `.eprj3` 换行符**：
   - 实测发现，即使全程 100% 只读查询（未调用任何写 API 或 `save`），若原 `.eprj3` 索引文件带 Windows `CRLF`（如 Git 默认检出），`lceda-pro open` 会将其在磁盘上重写为 `LF`（`2633 → 2538` 字节，导致 SHA-256 变化！而 `.esch2` 与 `.epcb2` 字节完全未变）。
   - **铁律**：① `lceda_cli.py` **即使执行只读审计，也必须先把工程目录完整拷贝到纯英文沙盒副本再 `open`**，100% 保证用户原工程 SHA-256 零变动；② 仓库 `.gitattributes` 强制 `*.eprj3 / *.esch2 / *.epcb2 / *.epan2 / *.ecfg text eol=lf`。

---

## 三、原理图读写、器件库与闭环校验实测（T1–T4）

### 3.1 `eda.lib_Device.getByLcscIds` / `get` 真实字段与 T4 登录态（T1 & T4）

在无头会话内实测 `C6186`（AMS1117-3.3）、`C8734`（STM32F103C8T6）、`C4184`（0603 20kΩ 电阻）：

- **T4 匿名直查实测**：`eda.sys_Environment.getUserInfo()` 返回匿名默认账号 `{username:"LCSC", uuid:"0819f05c4eef4c71ace90d822a990e87", customerCode:""}`，全局 `mode query` 返回 `"ONLINE"`，而 `.eprj3` 会话内 `isHalfOfflineMode()` 返回 `true`、`isOnlineMode()` 返回 `false`。**结论：未登录个人账号的情况下，系统库 `sysLib = "0819f05c4eef4c71ace90d822a990e87"` 在线查询与 `replace` 均 100% 可用（耗时 `1998ms` 查 3 颗料含详情）**（离线场景仍须回退本地 `CDFER` CSV）。
- **T1 返回结构与关键键名核实**：
  - **返回值类型差异**：`getByLcscIds('C6186')`（单字符串）返回**单个对象**（非数组），`getByLcscIds(['C6186', ...], sysLib)`（数组）返回**数组**。封装层须统一做 `Array.isArray(res) ? res : (res ? [res] : [])`。
  - **`ILIB_DeviceSearchItem` 顶层键（17 键）**：`uuid, libraryUuid, classification, ordinal, name, symbolName, symbolUuid, symbol, footprintName, footprintUuid, footprint, model3DName, model3DUuid, model3D, imageUuid, description, otherProperty`（顶层无 `supplierId`，须从 `otherProperty['Supplier Part']` 或 `lib_Device.get().property.supplierId` 读取）。
  - **`ILIB_DeviceItem` (`lib_Device.get`) `property` 键（10 键）**：`name, designator, addIntoBom, addIntoPcb, net, manufacturer, manufacturerId, supplier, supplierId, otherProperty`；顶层 `libraryType === "3"`（非基础库标记）。
  - **`otherProperty` 真实包含 `JLCPCB Part Class` 与全套参数**：
    ```json
    "otherProperty": {
      "LCSC Part Name": "3.3V 1A 15V",
      "Supplier Part": "C6186",
      "Manufacturer": "Advanced Monolithic Systems",
      "Manufacturer Part": "AMS1117-3.3",
      "Supplier Footprint": "SOT-223",
      "JLCPCB Part Class": "Basic Part",
      "Datasheet": "https://item.szlcsc.com/datasheet/AMS1117-3.3/6652.html",
      "Supplier": "LCSC",
      "Value": "20kΩ", "Tolerance": "±1%", "Power(Watts)": "100mW", "Voltage-Supply(Max)": "75V"
    }
    ```
    实测 `C6186` 与 `C4184` 为 `"Basic Part"`，`C8734` 为 `"Extended Part"`。
  - **⚠️ 两大限制依然成立**：
    1. **仍无价格、无库存字段**，省钱算账与库存核查仍以 `CDFER` CSV + `jlcsearch` 为主；
    2. **`Datasheet` 链接在国内版为 `https://item.szlcsc.com/datasheet/<MPN>/<id>.html` 网页**（不是直链 PDF），模块 ④ 绝不能直接当作 PDF 下载，必须坚持 `CDFER` 直链 PDF + `%PDF-` 魔数校验的三层架构。

### 3.2 原理图网表与 CSV BOM 导出实测（T2 —— 纠偏 3 大关键坑）

1. **纠偏 1：原理图网表 API 名称修正**
   - ❌ `eda.sch_Net.getNetlist('Protel2')` **在 V4.1.126 抛 `TypeError: eda.sch_Net.getNetlist is not a function`**。
   - ✅ **真实可用接口**：
     - `await eda.sch_Netlist.getNetlist('Protel2')`：`142ms`，返回 `407,554` 字符 / `27,149` 行 `PROTEL NETLIST 2.0` 字符串（已标 `@deprecated`）；
     - **`await eda.sch_ManufactureData.getNetlistFile('net', 'Protel2')`**（**首选**）：`395ms`，返回 `File`（`489,483` 字节，`await f.text()` 同样 `27,149` 行 `PROTEL NETLIST 2.0`）。
2. **纠偏 2：`getBomFile(..., 'csv')` 实为 UTF-16LE + TAB（TSV）！**
   - 实测 `getBomFile('probe_bom_def', 'csv')`（`1219ms`，`6510` 字节）前 16 字节为：
     `[255, 254, 78, 0, 111, 0, 46, 0, 9, 0, 81, 0, 117, 0, 97, 0]` = **`0xFF 0xFE`（UTF-16LE BOM）+ `"No.\tQu..."`**！
   - 表头与样本行（解码后）：
     ```text
     No.	Quantity	Comment	Designator	Footprint	Value	Manufacturer Part	Manufacturer	Supplier Part	Supplier
     1	3	22uF	C1,C3,C15	C0805	22uF	CL21A226MAQNNNE	SAMSUNG(三星)	C45783	LCSC
     ```
   - **必改代码**：Python 侧必须正确识别 UTF-16LE BOM（`encoding="utf-16"`）并用 `csv.DictReader(..., delimiter="\t")` 解析，切忌按 UTF-8 逗号 CSV 读取！
3. **纠偏 3：`getBomFile` 自定义 `filterOptions` / `property` 行为异常**
   - 传 `filterOptions: [{ property: 'Add into BOM', includeValue: 'yes' }]` 时导出 **0 行数据**（仅表头）；
   - 不传 `filterOptions` 仅传自定义 `property` 时，因缺分组模板，**全部 294 颗器件被合并成 1 条超大行**；
   - **最佳实践**：BOM 分组表调无参默认 `getBomFile('bom', 'csv')`；若需逐器件精确的 `Datasheet` / `JLCPCB Part Class` / `Tolerance` / `Power(Watts)` / 引脚列表，直接遍历 `eda.sch_PrimitiveComponent.getAll()`（336 器件仅耗时 **`739ms`**）读 `getState_OtherProperty()`。

### 3.3 独立副本 `SCH_Source*` 写入 + 屏障 + 校验完整闭环实测（T3）

在独立副本沙盒 `C:\lceda_work\day0_probe\work_write_test` 上顺序执行全部 5 步实测（单次 `invoke` 总耗时 `30.7s`）：

| 步骤 | 调用 API | 耗时 | 实测结果与核心洞察 |
| :-: | :--- | :-: | :--- |
| **1. 保留键拦截验证** | `SCH_SourcePrimitiveComponent.update({ ...idCtx, primitiveId: r1Pid, properties: { Footprint: 'R0603', Value: '4.7kΩ' } })` | `0ms` | ✅ 内层返回 `ok: false, error.code: "PARAM_INVALID"`，明确拒绝修改 `Footprint` 等保留键并提示改用 `replace()`。 |
| **2. 改阻值 (`update`)** | `SCH_SourcePrimitiveComponent.update` 改 `R1` `Value: "5.1kΩ" → "4.7kΩ"` | `45ms` | ✅ 写入成功，但原生 `SCH_Drc` 的 `ATTRMATCHCODE` 警告从 `1 → 2`（`Value` 与原料号不匹配）；改阻值/耐压**优先用 `replace()` 换匹配 LCSC 料号**。 |
| **3. 换料 (`replace`)** | `SCH_SourcePrimitiveComponent.replace({ ...idCtx, primitiveId: r2Pid, libraryUuid: sysLib, name: '0402WGF1002TCE' })` | `419ms` | ✅ **原子替换**：保留 `primitiveId`、`Designator="R2"`、封装及坐标；同步更新料号/阻值/描述，**0 新增 `ATTRMATCHCODE` 警告**。注意传器件 `name`（由 `getByLcscIds` 获取）。 |
| **4. 改网络标签** | `SCH_SourcePrimitiveAttribute.addNetLabel` + `updateNetLabel` | `362ms` | ✅ 写入成功并进网表；若原图使用导线级网络名，则分流至 `SCH_PrimitiveWire.modify(wireId, { net })`。 |
| **5. 落盘/一致性屏障 + 双校验** | `sch_Document.save()` → `waitForPersistReady()`（`1.67s`）→ `waitForAllDocsConsistent(30000)`（`13.6s`）→ 关会话后 `format validate` | `~15.3s` | ✅ 落盘队列排空、全图收敛（大图页超时预算务必设 `≥45s`），磁盘 `.esch2` `format validate` **0 新增 ERROR**，`--lenient true` 返回 `ok: true`。 |

---

## 四、PCB 只读采集与详细 DRC 实测（B1–B6）

在只读沙盒副本上运行完整 100% 只读探针（生产中仅调 `checkDetailed` 跳过旧版 `check`，全量采集约 `18s`），并在临时写副本内用 `beginCommandGroup / rollbackCommandGroup`（不落盘）补充捕获真实几何违例、底面翻转焊盘与非空飞线。

### 4.1 原生 `pcb_Drc.checkDetailed` 与双端 `check` 返回形态（B1 & B2）

- **`eda.pcb_Drc.checkDetailed({ includeGroups: true })`（耗时 `7648ms`）**：
  - 返回 `{state, totalCount, failedItems, checkedAt, groups, violations}`；
  - **单位 100% 实证**：`violation.position.{x, y}` 精确单位为 **`mil`**；
  - **计数细节**：`groups` 中 1 条 `Connection Error` 可在 `violations[]` 中拆出 2 条端点记录，导致 `sum(groups[].count) < totalCount`；统计以 `violations` 与 `totalCount` 为准，`failedItems > 0` 必须标 `DOUBT/ERROR`。
- **旧版 `pcb_Drc.check(true, false, true)`（`6809ms`）**：返回 **3 层嵌套分组树**（仅作降级兜底）。
- **原理图 `sch_Drc.check(true, false, true)`（`193ms`）**：V4.1.126 返回 **按规则聚合的扁平数组**（每项含 `type`/`rule`/`primitives[]`）。**陷阱**：仅存在 `warn`（0 error / 0 fatalError）时布尔版仍返回 `false`，必须始终调用 `includeVerboseError=true` 按 `type` 分级统计。

### 4.2 PCB 规则配置、图层与物理叠层实测（B3）

| 接口 | 耗时 | 真实返回结构与重大坑点 |
| :--- | :-: | :--- |
| `pcb_Layer.getAllLayers()` | `81ms` | 返回 **262** 层（34 铜层槽位），滤 `(type==='SIGNAL' \|\| type==='PLANE') && layerStatus!==0` 得 **4 有效铜层**（Top/Bottom/Inner1/Inner2）。 |
| `pcb_Layer.getStackup()` | `60ms` | 返回 `{ layers: [...13项...], totalThickness: 66.6805, unit: "mil" }`。**⚠️ 陷阱**：4 层板默认叠层中内层也填 `1.37795 mil`（1oz），而嘉立创标准 4 层板内层常规为 **0.5oz（`0.689 mil`）**，不可盲信默认 1oz。 |
| `pcb_Drc.getCurrentRuleConfigurationName()` | `12ms` | 4 层板可能仍挂着 `"JLCPCB Capability(Two Layers Board)"`（可作为规则模板错配预警点）。 |
| `pcb_Drc.getCurrentRuleConfiguration()` | `4ms` | **⚠️ 单位陷阱**：内部每块规则均自带 **`"unit": "mm"`**（非 `mil`），解析时必须读取每块的 `.unit` 字段换算。 |
| `getNetRules` / `getAllNetClasses` / `getAllDifferentialPairs` / `getAllEqualLengthNetGroups` | `1–27ms` | 均稳定返回数组。 |

### 4.3 元件、旋转/底面焊盘、走线、板框与过孔实测（B4）

- **旋转与底面焊盘实测**：
  - 元件旋转角实测含**负值 `-90`**，必须先 `(rot % 360 + 360) % 360` 归一化；
  - `pad.getState_X()/Y()` **已是全局 PCB 坐标（`mil`）**；
  - `pad.getState_Pad()` 宽高 `[shape, w, h, ...]` **处于焊盘局部未旋转系**，算轴对齐包围盒必须按 `pad.getState_Rotation()` 旋转 `(w, h)`。
- **4 个实机大坑**：
  1. **`pcb_MathPolygon.discretize(polyObj)` 抛 `Error: Not implemented`**，改由 `polyObj.getSource()` 在 Python 侧解析折线/圆弧；外接尺寸可用 `getPrimitivesBBox([outlineId])` 扣除 `lineWidth/2`。
  2. **`pcb_PrimitivePad.getAll()` 无父器件 getter**，涉及器件归属必须走 `pcb_PrimitiveComponent.getAll()` + `getAllPinsByPrimitiveId(compId)`。
  3. **底面 0 焊盘标识器件防误杀**：底部二维码等可能 `layer=2, padCount=0, addIntoBom=true`，单面 SMT 必须按 `smdPadCount > 0` 判定。
  4. **`pcb_Document.beginCommandGroup()` 返回 `{groupId: "..."}` 对象**，回滚/提交须取 `.groupId` 字段。

### 4.4 丝印、飞线、PCB 网表与 `getPcbInfoFile` 实测（B5 & B6）

- **丝印（B5）**：`pcb_PrimitiveAttribute.getAll(undefined, 3)` 须滤 `valueVisible === true`；`getPrimitivesBBox([attrId])` 精确返回全局 `mil` 包围盒；`getPrimitiveBoardLine(compId, [3])` 实测返回 `undefined`，不予依赖。
- **飞线（B6）**：`pcb_Document.getRatlines()` 返回 `{items: [{primitiveId, net, startId, endId, start, end, length, locked}], hasMore, total}`（单位 `mil`）。
- **PCB 网表与摘要（B6）**：`eda.pcb_Net.getNetlist('Protel2')`（`1.28s`，27,189 行）与原理图 `Protel2` 同源可配对；`eda.pcb_ManufactureData.getPcbInfoFile()`（`19ms`）返回中文纯文本摘要。

---

## 五、Day 0 捕获的 15 个高危实机坑位总表（对照纠偏）

| # | 原先假设 / 风险点 | V4.1.126 实机真实表现 | 必须写入底座代码的硬规避策略 |
| :-: | :--- | :--- | :--- |
| **1** | 担心 Python `subprocess` 管道拿不到 stdout | **Python `subprocess.run(..., capture_output=True)` 100% 稳定**；仅 PowerShell 直接捕获会 `EPIPE` | 统一用 Python `subprocess.run`（`shell=False`），输出 `.strip()` 去前导 `\n` |
| **2** | 以为 `open --path <非法路径>` 会报错 | 返回 **`rc=0, ok=true`** 并建幽灵无头会话！ | `open` 前 Python 强检 `Path.is_file()` + `.eprj3` 合法性 |
| **3** | 以为 `open` 返回即可直接 `waitForReady()` | 初始 `getReadyState() === "notLoaded"`，`waitForReady()` **0ms 秒返 `false`** | 封装轮询屏障：`notLoaded → loading → waitForReady() → ready` |
| **4** | `waitForDocumentReady()` 可无参调用 | 抛 `SYS_ApiError`：**必须传 `documentUuidOrTabId`** | 必传 `openDocument()` 返回的 `tabId` 或目标 `docUuid` |
| **5** | 以为只读 `open` 不修改磁盘文件 | `open` 会把 CRLF `.eprj3` **重写为 LF**（改写原文件 SHA-256！） | **所有模式（含只读审计）一律先复制沙盒副本再 `open`**；`.gitattributes` 锁 `eol=lf` |
| **6** | 以为 `session close --destroy` 会清空列表 | 窗口销毁但列表残留 `status:"closed"` 项 | 自己打开的 CLI 会话收尾顺序：`session close --destroy` → `session abort` |
| **7** | `format validate` 默认非 0 退出码 | 默认即使有错也 **`rc=0, ok=true, value.ok=false`**；旧 4.1 工程缺 `strikeout` 报 7 错 | 同时判 `value.ok` 或传 `--fail-on-problem`；对既有工程做“基线差值 0 新增 + `--lenient`”双门禁 |
| **8** | 误写 `eda.sch_Net.getNetlist('Protel2')` | **抛 `TypeError`**（不存在该方法！） | 原理图改用 **`eda.sch_ManufactureData.getNetlistFile('net', 'Protel2')`** |
| **9** | 以为 `getBomFile(..., 'csv')` 是 UTF-8 逗号 CSV | 实为 **UTF-16LE（`FF FE`）+ `\t`（TSV）**；自定义过滤/列易空表或全合并为 1 行 | 默认无参 `getBomFile` + 正确解码 UTF-16LE & `\t` 解析；逐件属性扫 `sch_PrimitiveComponent.getAll()` |
| **10** | 以为 `lib_Device` 无基础库和手册键 | `otherProperty` **含 `JLCPCB Part Class` 与 `Datasheet`**，但手册是 `item.szlcsc.com/*.html` 网页且无价库 | 基础库可与 `CDFER` 交叉印证；手册下载坚决不碰 HTML 页，守住 `CDFER` PDF 直链 + `%PDF-` 校验 |
| **11** | 以为只改 `Value` 就能干净修阻值 | 仅 `update({Value})` 会触发 `ATTRMATCHCODE` 警告 | 同封装换值/换料**优先用 `SCH_SourcePrimitiveComponent.replace(sysLib, deviceName)`** 原子替换 |
| **12** | 以为 `pcb_MathPolygon.discretize()` 可离散板框 | **抛 `Error: Not implemented`** | Python 侧直接解析 `poly.getSource()` 的顶点/直线/圆弧序列 |
| **13** | 以为 `getCurrentRuleConfiguration()` 单位也是 `mil` | 规则配置每块自带 **`unit: "mm"`**；且 4 层板可能挂 2 层模板、叠层内铜默认写 1oz | 解析规则必读 `.unit`；内层铜厚未声明时按 0.5oz 保守核算并标 `DOUBT` |
| **14** | 忽视负角度 `-90°` 与底面 0 焊盘器件 | 旋转角含 `-90`；焊盘宽高未旋转；底层二维码 `padCount=0` 但 `addIntoBom=true` | 角度归一 `[0,360)`、按 `pad.rot` 旋转 `(w,h)`、单面 SMT 必须按 `smdPadCount > 0` 判定 |
| **15** | `getPrimitiveBoardLine` 与 `beginCommandGroup` | `getPrimitiveBoardLine` 返 `undefined`；`beginCommandGroup()` 返 `{groupId}` 对象 | 丝印压盘用 `getPrimitivesBBox()`；事务回滚取 `grp.groupId` |

---

## 六、固化进 `scripts/lceda_cli.py` 底座的 7 条工程规范

1. **二进制发现与版本门控**：按显式传参 → `LCEDA_PRO_EXE` 环境变量 → `shutil.which("lceda-pro")` → 常见默认安装路径寻址；调用 `--help` 正则解析首行版本号，强制要求 `>= 4.1.118`。
2. **统一 `subprocess.run` 执行器（零 PowerShell 依赖）**：
   ```python
   proc = subprocess.run(
       [str(self.exe), *args],
       capture_output=True, text=True, encoding="utf-8", errors="replace",
       timeout=timeout_sec,
   )
   payload = json.loads(proc.stdout.strip())
   ```
   所有 `invoke` 脚本均经 `--code-file <tmp.js>` 执行，避免命令行转义与 Windows 32 KB 长度限制。
3. **强制纯英文短路径沙盒与 SHA-256 保护（含只读操作）**：调用 `open` 前校验原 `.eprj3` 真实存在，整目录拷贝到 `C:\lceda_work\run_<id>\project\` 并加串行锁文件，确保原工程 SHA-256 100% 不变。
4. **RAII 上下文管理器（零泄漏 + 严禁碰 `origin:user`）**：打开前查 `session list` 避免与用户窗口冲突；`__exit__` 仅针对自己创建的 `sessionId` 执行 `session close --destroy` + `session abort`。
5. **三段式异步等待屏障**：工程加载跨过 `notLoaded → loading → waitForReady → ready`；打开图页/PCB 必传 `tabId || docUuid` 给 `waitForDocumentReady`；写入后执行 `save → waitForPersistReady → waitForAllDocsConsistent(45000)`。
6. **规范化数据抓取**：原理图网表用 `eda.sch_ManufactureData.getNetlistFile('net', 'Protel2')`；PCB 网表用 `eda.pcb_Net.getNetlist('Protel2')`；BOM 用默认 `getBomFile('bom', 'csv')` 并按 UTF-16LE BOM + `\t` TSV 解析。
7. **`format validate` 双层防呆**：拒绝 `.eprj3` 索引文件，只允许 `.esch2`/`.epcb2`/`.epan2`/`.ecfg`，同时校验外层 `ok` 与内层 `value.ok`。

---

## 七、清理核验摘要

- 全部一次性探针脚本与原始 JSON 隔离运行于本地临时沙盒 `C:\lceda_work\day0_probe\`，未污染公开 Git 仓库。
- 最终环境复检：`lceda-pro session list` → `{"ok":true,"value":[],"logs":[],"durationMs":0}`；`lceda-pro doctor` → `connected: true, versionMatch: true`；原始工程文件零改动。
