"""pytest 公共配置：注册 live_eda 标记与可选 --project 命令行参数。"""

from __future__ import annotations

import pytest


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--project",
        action="store",
        default=None,
        help="实机集成测试使用的 .eprj3 工程路径（默认自动检测 C:\\lceda_work\\day0_probe 示例板）",
    )


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers",
        "live_eda: 需要本机安装嘉立创EDA专业版 V4.1.118+ 及 .eprj3 工程的实机集成测试",
    )
