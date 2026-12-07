---
name: lceda-mcu-pin-sync
description: 模块②：跨芯片、多软件免编译软硬引脚对齐子 Skill。零外部编译器依赖读取 C/C++ 头文件、STM32CubeMX .ioc、ESP-IDF sdkconfig、Zephyr .overlay/.dts 与通用 CSV/YAML 引脚表，与原理图网表双向核查冲突、错接与特殊引脚陷阱。
---

# 模块 ②：跨芯片、多软件免编译软硬引脚对齐

本子 Skill 通过统一中间层 `pin_map.json` 和轻量纯 Python 标准库适配器，在不安装 Keil、GCC、CubeMX、ESP-IDF 或 Zephyr `dtc` 编译器的前提下，完成软件引脚定义与嘉立创EDA原理图连线的双向核对。

---

## 一、四类零外部依赖固件适配器（`adapters/`）

根据用户提供的固件配置文件自动选择适配器，全部解析为统一的 `pin_map.json`（含 `raw_pin`、`canonical_pin`、`signal`、`user_label`、`direction`、`pull`、`peripheral_group`、`source_line`、`confidence` 与 `warnings`）：

| 适配器文件 | 适用生态与文件类型 | 解析要点 | 典型 `DOUBT` 兜底 |
| :--- | :--- | :--- | :--- |
| `adapters/c_header.py` | Arduino / PlatformIO / ESP32 / STM32 HAL `main.h` / CH32 / GD32 / RP2040 / nRF52 等 C/C++ 头文件 | 剥离注释保留行号；解析 `#define`、`constexpr`/`static const`、STM32/GD32/CH32 `XXX_Pin + XXX_GPIO_Port` 配对宏与 `// @pin` 注释 | 宏位于 `#ifdef`/`#if` 条件分支内，或右值为复合宏无法静态一步展开 → 标 **`DOUBT`** 并附精确文件与行号 |
| `adapters/stm32_ioc.py` | STM32 全系列 CubeMX `.ioc`（含 Pin-to-Pin 迁移工程） | 逐行切分键值；读 `Mcu.UserName`/`Mcu.Package` 与 `Signal`/`GPIO_Label`/`Mode`/`GPIO_PuPdGPIO`；复合名剥离前缀（如 `PC13-TAMPER-RTC` → `PC13`） | 保留 `RCC_OSC*`/`SYS_SWD*` 用于系统脚校验；无 `GPIO_Label` 时回退用 `Signal` 参与对齐 |
| `adapters/espidf_sdkconfig.py` + `adapters/zephyr_dts.py` | ESP-IDF `sdkconfig` + Zephyr `.overlay`/`.dts` | `sdkconfig` 提取 `CONFIG_IDF_TARGET` 与 `CONFIG_*_(GPIO\|PIN\|TX\|RX\|SDA\|SCL\|...)`；Zephyr 用大括号节点栈匹配 `gpios`、`STM32_PINMUX`、`NRF_PSEL` 与总线引脚 | Zephyr `.overlay` 仅覆盖增量引脚未展开外部 `.dtsi` 默认项时，输出 **`DOUBT`** 提示覆盖范围 |
| `adapters/table_csv_yaml.py` | 万能兜底（任意国产 MCU / FPGA 约束表 / 评审表） | 读取标准 5 列 `pin, signal, label, direction, pull`（支持中英文表头别名），支持双向导出标准 CSV | 字段缺失时按缺项字段标 **`DOUBT`** |

---

## 二、原理图侧数据抓取与跨芯片引脚归一化

1. **CLI 只读采集**（在纯英文沙盒副本中执行）：
   - `eda.sch_PrimitiveComponent.getAll()` 定位主控 MCU（结合位号 `U*`、引脚数及 `mcu_hint`）；
   - `eda.sch_PrimitiveComponent.getAllPinsByPrimitiveId(mcuId)` 读取全部 `pinNumber`、`pinName` 与 `noConnected`；
   - `eda.sch_Net.getNetlist('Protel2')` 建立精确的 `(Designator, PinNumber) -> NetName` 映射。
2. **跨芯片引脚名归一化（`scripts/mcu_pin_sync.py`）**：
   - 将原理图斜杠复用名按 `/`、`,`、空格拆分后统一归一化：
     - STM32 / GD32 / CH32 / AT32：`^P([A-K])(\d{1,2})\b` → `P{port}{num}`（如 `PA2`）
     - ESP32 系列：`^(?:GPIO|IO)(?:_NUM_)?(\d{1,2})\b` → `GPIO{num}`（如 `GPIO21`）
     - RP2040 / Pico：`^(?:GP|GPIO)(\d{1,2})\b` → `GP{num}`（如 `GP14`）
     - Nordic nRF：`^P([01])[._](\d{1,2})\b` → `P{port}.{num}`（如 `P0.20`）
     - 物理引脚号回退：`PIN_<n>` 直接匹配原理图 `pinNumber`。

---

## 三、六大核心双向核查规则（严格三态输出）

1. **悬空或错短接电源地（`FAIL`）**：软件已配置为有效 GPIO/外设，但原理图该脚为 `NC`、无网络或直接短接到 `GND`/`VCC`。
2. **引脚冲突与重复映射（`FAIL`）**：同一 `canonical_pin` 在软件侧被多个外设重复占用，或原理图网络语义与软件外设明显矛盾（如软件为 `UART1_TX`，原理图连到 `I2C1_SCL`）。
3. **总线方向与配套件核查（`FAIL` / `DOUBT`）**：
   - UART：`MCU_TX` 与目标外设 `TX` 同网短接未交叉 → **`FAIL`**；
   - I2C：`SDA`/`SCL` 网络上未挂上拉电阻到电源轨 → **`FAIL`**（或存在外置模块自带上拉无法确认时标 **`DOUBT`**）。
4. **有效电平极性核查（`FAIL` / `DOUBT`）**：对比 LED/使能脚驱动电路（灌电流低有效 vs 推挽高有效）与软件初始电平/宏定义是否冲突。
5. **芯片专属高危引脚陷阱（`FAIL` / `DOUBT`）**：
   - **ESP32 系列**：仅输入脚（如 `GPIO34~39`）误配为输出或启用内部上下拉 → **`FAIL`**；Strapping 启动配置脚被外设强拉偏 → **`FAIL` / `DOUBT` 强预警**；
   - **STM32 系列**：误占用 `PA13/PA14`（SWD 调试口）或 `BOOT0` 缺少可靠下拉 → **`FAIL` / `DOUBT`**。
6. **存疑必报（`DOUBT`）**：
   - 固件存在 `#ifdef` / `#if` 条件编译分支或无法静态展开的复合宏 → 逐条附文件与行号列入 **`DOUBT`**；
   - 原理图网络为匿名自动网名（如 `NET$42`、`U1_14`）导致无法语义判别 → 列入 **`DOUBT`** 并给出两端完整对照表请工程师确认。

---

## 四、反推生成与受控同步修复

- **无固件配置反推（`--gen-pins`）**：若用户只有原理图尚未建软件配置，根据原理图 MCU 引脚与网络名一键生成规范的 `board_pins.h` 头文件与 CSV 引脚表草稿。
- **受控同步模式（`--mode sync-fix`）**：
  - 固件侧仅向沙盒输出目录写出修好的 `.ioc` 副本或 `board_pins.h`，**绝不直接覆写用户原固件源码**；
  - 原理图侧如需修改错标网络名或既有上拉电阻阻值，严格走模块 ① 的白名单写入规则 + `.esch2` `format validate` + 原生 `SCH_Drc` 复验 + 超限回滚流程。
