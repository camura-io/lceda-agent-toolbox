# 开发路线图与阶段打卡清单 (`ROADMAP.md`)

> 周期：**2026-12-07 ~ 2027-02-12**（目标 **2027-02-08 前**完成正式提交，预留 4 天复核缓冲）  
> 原则：每周小步连续 Commit，每完成一项实测再勾选，绝不提前虚标完成状态。

---

## W1（2026-12-07 – 2026-12-11）：Day 0 启动、探针摸底与仓库骨架 (`v0.1.0-init`)

- [x] 官方立项审核通过（项目名：`立创EDA实用Agent工具箱`，AI Agent 赛道）
- [x] 初始化纯英文短路径公开仓库本地骨架 `lceda-agent-toolbox`（`.gitignore`、`LICENSE`、`requirements.txt`、`README.md`、`docs/ROADMAP.md`）
- [x] 完成四合一总路由 `SKILL.md`、4 个子 Skill 骨架与 `rules/drc_rules.default.yaml` 嘉立创底线规则
- [x] 完成本机嘉立创EDA专业版 V4.1.118+ CLI 16 项实机探针（基础命令、Windows Python stdout 捕获、原生 MCP、原理图读写、PCB 只读与详细 DRC），归档脱敏报告 `docs/cli_probe_report.md` 并添加 `.gitattributes` 行尾锁定
- [ ] 推送公开 GitHub 仓库（`https://github.com/camura-io/lceda-agent-toolbox`）并核对仓库 URL 符合官方正则要求

## W2（2026-12-12 – 2026-12-18）：CLI 通用底座与沙盒防呆 (`v0.2.0-cli`)

- [x] 实现 `scripts/lceda_cli.py` 与 `scripts/env_doctor.py`：环境自检、纯英文短路径沙盒复制、串行文件锁、用户会话并发保护与自动清理会话（通过离线单测与 V4.1.126 实机测试）
- [x] 打通双端 Protel2 网表导出、UTF-16LE TSV BOM 解码与 `format validate` 防呆校验（验证原工程 SHA-256 零变化与零会话泄漏）
- [ ] 补齐 PCB 只读 JSON 快照采集与原生 `SCH_Drc` / `PCB_Drc.checkDetailed` 兼容解析
- [ ] 打通原理图白名单受控回写、`.esch2` `format validate` 校验与失败自动回滚机制
- [ ] 准备首组脱敏公开示范 `.eprj3` 工程基线

## W3（2026-12-19 – 2026-12-25）：模块 ① 原理图 + PCB 双端增强检查 (`v0.3.0-drc`)

- [ ] 实现 `scripts/sch_precheck_calc.py`：供电功率/分压/电容耐压/总线/MCU 最小系统确定性核算与白名单门禁
- [ ] 实现 `scripts/pcb_enhanced_drc.py`：8 项 100% 只读 PCB 增强检查、自定义规则硬底线钳位（`RULE_FLOOR_CLAMPED`）、常规/精密/严苛三档自动分级与 `PASS / FAIL / DOUBT` 坐标整改报告
- [ ] 构造并跑通双端正常与异常示范案例（含超范围拒改与放宽规则拦截回归测试）

## W4（2026-12-26 – 2027-01-01）：模块 ② 跨芯片多软件免编译引脚对齐 (`v0.4.0-mcu`)

- [ ] 定义统一中间层 `pin_map.json` 与跨芯片引脚归一化逻辑（`scripts/mcu_pin_sync.py`）
- [ ] 落地 `adapters/` 下零外部依赖纯文本适配器：`c_header.py`、`stm32_ioc.py`、`espidf_sdkconfig.py`、`zephyr_dts.py`、`table_csv_yaml.py`
- [ ] 跑通多平台（STM32 / ESP32 等）正常对齐、失配纠偏、特殊脚误用检测与条件宏/匿名网络 `DOUBT` 案例

## W5（2027-01-02 – 2027-01-08）：模块 ③ SMT 省钱换料与平替核查 (`v0.5.0-smt`)

- [ ] 合入公开基础库静态快照（`data/`）并标注口径与更新日期，集成可选在线原生 `attributes` 补查
- [ ] 实现 `scripts/smt_swap_checker.py`：阻容基础库不降级硬判、敏感网 `DOUBT` 保护、参考省钱账单（声明以下单为准）与芯片平替前置硬筛
- [ ] 跑通正常省钱换料、低耐压诱饵拦截与双手册芯片平替四档结论案例

## W6（2027-01-09 – 2027-01-15）：模块 ④ 查芯片手册定位双页码 + 公开内测 (`v0.6.0-mvp`)

- [ ] 实现 `scripts/pdf_datasheet_locate.py`：三层零反爬获取 + `pypdfium2` 极速定位 + `pdfplumber` 抽表 + 物理/印刷双页码与原文核验
- [ ] 完善异常 PDF（假文件/加密/纯扫描件）、损坏工程、非英文路径与并发锁全量防呆拦截
- [ ] 集成统一测试入口 `scripts/run_case.py` 并发布 `v0.6.0-mvp` 邀请社区真实试跑反馈

## W7（2027-01-16 – 2027-01-22）：社区反馈修复与报告打磨 (`v0.7.0-polish`)

- [ ] 吸纳真实试跑反馈，修补边界情况并补充对应回归用例
- [ ] 优化中文 Markdown/HTML 报告可读性（首页高亮 `FAIL` 坐标清单与 `DOUBT` 待人工确认清单）

## W8（2027-01-23 – 2027-01-29）：Google Gemini (Antigravity) 全量实测归档 (`v0.8.0-bench`)

- [ ] 冻结主线评测 Git Commit SHA
- [ ] 基于 **Google (Gemini)**（Antigravity 环境）跑通全部公开正常与异常案例，产出 `benchmarks/model_eval_report.md`（含模型版本、命令、日志、结果对照及裸问对比）
- [ ] （可选）主线 100% 达标后视时间与预算追加其他全球厂商横评（严守单厂商去重规则）

## W9（2027-01-30 – 2027-02-05）：洁净环境复现压测与演示视频 (`v1.0.0-rc1`)

- [ ] 在全新虚拟环境按 `README.md` 从零复跑全部测试与 `pytest` 套件，更新顶部目标验收表为实测结果与证据路径
- [ ] 录制并公开发布实操演示视频（覆盖场景痛点、正常与异常实操、限制说明与 `#嘉立创EDA AI生态热身赛` 话题）

## W10（2027-02-06 – 2027-02-12）：最终复核与提前提交 (`v1.0.0`)

- [ ] **2027-02-08 前**完成 OSHWHub 作品提交（核对公开仓库、视频链接、验收表、模型记录与必填话题 `#嘉立创EDA AI生态热身赛`）
- [ ] 预留 4 天应对复核问题，确保截止日（2027-02-12）前零疏漏
