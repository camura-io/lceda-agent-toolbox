"""嘉立创EDA专业版 CLI (V4.1.118+) 核心沙盒封装底座（仅用 Python 标准库）。

固化 Day 0 V4.1.126 实机探针避坑策略：
1. 统一 subprocess.run(shell=False) 捕获 UTF-8 stdout，.strip() 去前导换行后解析 JSON；
2. open 前强校验 .eprj3 存在，堵死不存在路径建幽灵无头会话的坑；
3. 即使只读操作也强制复制工程到纯英文短路径沙盒 + 串行锁，确保原工程 SHA-256 不变；
4. 执行 notLoaded->loading->waitForReady 与 waitForDocumentReady(tabId||docUuid) 屏障；
5. 退出时仅对自建会话执行 session close --destroy + session abort 零泄漏，绝不碰 origin:user；
6. 封装双端 Protel2 网表、UTF-16LE TSV BOM 解码、format validate 防呆及环境查询。
"""

from __future__ import annotations

import base64, csv, hashlib, io, json, os, re, shutil, subprocess, uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

MIN_CLI_VERSION = (4, 1, 118)
DEFAULT_SANDBOX_ROOT = Path(r"C:\lceda_work")
VALID_FORMAT_SUFFIXES = {".esch2", ".epcb2", ".epan2", ".ecfg"}
COMMON_EXE_CANDIDATES = (
    Path(r"D:\LCEDA_Pro\lceda-pro\lceda-pro.exe"),
    Path(r"C:\LCEDA_Pro\lceda-pro\lceda-pro.exe"),
    Path(r"C:\Program Files\LCEDA-Pro\lceda-pro\lceda-pro.exe"),
    Path(r"D:\Program Files\LCEDA-Pro\lceda-pro\lceda-pro.exe"),
)

# 工程就绪屏障：规避 open 返回后初始 notLoaded 导致 waitForReady() 秒返 false
_JS_PROJECT_READY = """
const deadline = Date.now() + 30000, states = [];
while (Date.now() < deadline) {
  const st = await eda.dmt_Project.getReadyState();
  if (!states.length || states[states.length - 1] !== st) states.push(st);
  if (st === 'ready') return { ready: Boolean(await eda.dmt_Project.waitForReady(undefined, 15000)), states };
  if (st === 'loading') {
    const ok = await eda.dmt_Project.waitForReady(undefined, Math.max(1000, deadline - Date.now()));
    if (ok && (await eda.dmt_Project.getReadyState()) === 'ready') return { ready: true, states };
  }
  if (st === 'failed') throw new Error('工程加载失败: readyState=failed');
  await new Promise(r => setTimeout(r, 200));
}
throw new Error('等待工程加载超时: states=' + JSON.stringify(states));
""".strip()


class LcedaCliError(RuntimeError):
    """立创EDA CLI 底座统一异常，携带机器可读错误码。"""

    def __init__(self, code: str, message: str, details: Any = None) -> None:
        super().__init__(f"[{code}] {message}")
        self.code, self.message, self.details = code, message, details


@dataclass
class CliResult:
    args: list[str]
    returncode: int
    stdout: str
    stderr: str
    data: dict[str, Any] | None = None


def parse_cli_json(stdout: str) -> dict[str, Any]:
    """去除 V4.1.126 输出的前导换行并解析 JSON 对象。"""
    text = (stdout or "").strip()
    if not text:
        raise LcedaCliError("ERR_EMPTY_STDOUT", "CLI 未返回任何输出")
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        raise LcedaCliError("ERR_INVALID_JSON", f"CLI 输出非合法 JSON: {exc}", text[:300]) from exc
    if not isinstance(parsed, dict):
        raise LcedaCliError("ERR_INVALID_JSON", "CLI JSON 顶层不是对象", parsed)
    return parsed


def check_safe_path(path: str | Path) -> Path:
    """校验工作路径必须为纯 ASCII 且不含空格。"""
    p = Path(path)
    raw = str(p)
    if not raw.isascii() or any(ch.isspace() for ch in raw):
        raise LcedaCliError("ERR_NON_ASCII_PATH", f"路径含中文/非 ASCII 或空格，禁止直接打开: {raw}")
    return p


def check_project_path(project_path: str | Path, *, require_safe_path: bool = False) -> Path:
    """强校验 .eprj3 工程存在，堵死 open 对不存在路径建幽灵会话的坑。"""
    p = Path(project_path)
    if not p.is_file():
        raise LcedaCliError("ERR_PROJECT_NOT_FOUND", f"工程文件不存在: {p}")
    if p.suffix.lower() != ".eprj3":
        raise LcedaCliError("ERR_INVALID_PROJECT", f"仅支持 .eprj3 工程文件，当前为: {p.name}")
    if require_safe_path:
        check_safe_path(p)
    return p.resolve()


def compute_dir_sha256(root: str | Path) -> dict[str, str]:
    """计算目录下全部文件的 SHA-256 指纹表，核验原工程零变化。"""
    base = Path(root).resolve()
    return {fp.relative_to(base).as_posix(): hashlib.sha256(fp.read_bytes()).hexdigest() for fp in sorted(p for p in base.rglob("*") if p.is_file())}


def parse_bom_tsv(raw: bytes | str) -> list[dict[str, str]]:
    """解码嘉立创EDA导出的 CSV BOM（UTF-16LE BOM + Tab TSV）为字典列表。"""
    if isinstance(raw, (bytes, bytearray)):
        text = raw.decode("utf-16") if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else raw.decode("utf-8-sig")
    else:
        text = raw.lstrip("\ufeff")
    rows = []
    for row in csv.DictReader(io.StringIO(text, newline=""), delimiter="\t"):
        cleaned = {k.strip(): (v.strip() if isinstance(v, str) else "") for k, v in row.items() if k is not None}
        if any(cleaned.values()):
            rows.append(cleaned)
    return rows


def find_lceda_exe(explicit_path: str | Path | None = None) -> Path:
    """按优先级定位 lceda-pro.exe：显式传参 > LCEDA_PRO_EXE > PATH > 常见默认路径。"""
    if explicit_path:
        p = Path(explicit_path)
        if p.is_file():
            return p.resolve()
        raise LcedaCliError("ERR_CLI_NOT_FOUND", f"指定的 lceda-pro.exe 不存在: {p}")
    candidates = [
        *(Path(os.environ[k].strip()) for k in ("LCEDA_PRO_EXE", "LCEDA_PRO_CLI") if os.environ.get(k, "").strip()),
        *(Path(w) for cmd in ("lceda-pro", "lceda-pro.exe") if (w := shutil.which(cmd))),
        *COMMON_EXE_CANDIDATES,
    ]
    for cand in candidates:
        if cand.is_file():
            return cand.resolve()
    raise LcedaCliError("ERR_CLI_NOT_FOUND", "未找到 lceda-pro.exe，请设置 LCEDA_PRO_EXE 或安装 V4.1.118+")


class LcedaCli:
    """嘉立创EDA专业版 CLI 基础调用封装。"""

    def __init__(self, exe_path: str | Path | None = None) -> None:
        self.exe = find_lceda_exe(exe_path)

    def run(self, args: list[str], *, timeout: int = 60, parse_json: bool = True) -> CliResult:
        """统一 subprocess.run(shell=False) 执行命令并解析 UTF-8 输出。"""
        try:
            proc = subprocess.run([str(self.exe), *args], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            raise LcedaCliError("ERR_CLI_TIMEOUT", f"CLI 命令超时 ({timeout}s): {' '.join(args)}") from exc
        data = parse_cli_json(proc.stdout) if parse_json and proc.stdout.strip() else None
        return CliResult(args, proc.returncode, proc.stdout, proc.stderr.strip(), data)

    def _run_value(self, args: list[str], err_code: str, *, timeout: int = 30) -> Any:
        res = self.run(args, timeout=timeout)
        if not res.data or not res.data.get("ok"):
            raise LcedaCliError(err_code, f"{' '.join(args)} 失败: {res.stderr}", res.data)
        return res.data.get("value")

    def version(self) -> dict[str, Any]:
        """从 `--help` 首行解析 CLI 版本（V4.1.126 无独立 version 子命令）。"""
        first = next((ln.strip() for ln in self.run(["--help"], timeout=20, parse_json=False).stdout.splitlines() if ln.strip()), "")
        m = re.search(r"(\d+)\.(\d+)\.(\d+)(?:\.([0-9a-fA-F]+))?", first)
        if not m:
            raise LcedaCliError("ERR_VERSION_PARSE", f"无法从 --help 解析版本号: {first!r}")
        ver = (int(m.group(1)), int(m.group(2)), int(m.group(3)))
        return {"raw": first, "version": ".".join(map(str, ver)), "tuple": ver, "build": m.group(4) or "", "supported": ver >= MIN_CLI_VERSION}

    def doctor(self) -> dict[str, Any]:
        return self._run_value(["doctor"], "ERR_DOCTOR_FAILED", timeout=20) or {}

    def mode_query(self) -> dict[str, Any]:
        return self._run_value(["mode", "query"], "ERR_MODE_QUERY_FAILED", timeout=30) or {}

    def session_list(self) -> list[dict[str, Any]]:
        return list(self._run_value(["session", "list"], "ERR_SESSION_LIST_FAILED", timeout=20) or [])

    def format_validate(self, file_path: str | Path, *, lenient: bool = False, fail_on_problem: bool = False) -> dict[str, Any]:
        """校验单页源码文件（.esch2/.epcb2/.epan2/.ecfg），严禁传入 .eprj3 索引文件。"""
        p = Path(file_path)
        if p.suffix.lower() not in VALID_FORMAT_SUFFIXES:
            raise LcedaCliError("ERR_UNSUPPORTED_FORMAT", f"format validate 仅支持 {sorted(VALID_FORMAT_SUFFIXES)}，严禁传入 {p.name}")
        if not p.is_file():
            raise LcedaCliError("ERR_FILE_NOT_FOUND", f"待校验文件不存在: {p}")
        args = ["format", "validate", "--file", str(p.resolve())]
        if lenient:
            args.extend(["--lenient", "true"])
        if fail_on_problem:
            args.append("--fail-on-problem")
        res = self.run(args, timeout=60)
        payload = res.data or {}
        err_cause = ((payload.get("error") or {}).get("cause") or {})
        inner = payload.get("value") or err_cause.get("result") or {}
        return {"ok": bool(payload.get("ok")) and bool(inner.get("ok")), "rc": res.returncode, "file": str(p.resolve()), "summary": inner.get("summary") or {}, "problems": inner.get("problems") or []}

    def open_sandbox(self, project_path: str | Path, *, sandbox_root: str | Path = DEFAULT_SANDBOX_ROOT, keep_sandbox: bool = False) -> "SandboxSession":
        return SandboxSession(self, project_path, sandbox_root=sandbox_root, keep_sandbox=keep_sandbox)


class SandboxSession:
    """纯英文沙盒 + 串行锁 + RAII 无头会话管理器（零泄漏、原工程 SHA-256 不变、不碰用户窗口）。"""

    def __init__(self, cli: LcedaCli, project_path: str | Path, *, sandbox_root: str | Path = DEFAULT_SANDBOX_ROOT, keep_sandbox: bool = False) -> None:
        self.cli = cli
        self.source_project = check_project_path(project_path)
        try:
            check_safe_path(self.source_project.name)
        except LcedaCliError as exc:
            raise LcedaCliError(
                "ERR_NON_ASCII_PATH",
                f".eprj3 文件名含中文/非 ASCII 或空格，请先重命名为纯英文无空格文件名: {self.source_project.name}",
            ) from exc
        self.sandbox_root = check_safe_path(sandbox_root).resolve()
        self.keep_sandbox = keep_sandbox
        self.lock_file = self.sandbox_root / ".lceda_sandbox.lock"
        self._lock_acquired = False
        self.run_dir: Path | None = None
        self.sandbox_project: Path | None = None
        self.session_id: str | None = None

    def _check_user_conflict(self) -> None:
        target = os.path.normcase(str(self.source_project))
        for s in self.cli.session_list():
            if s.get("origin") == "user" and s.get("path") and os.path.normcase(os.path.abspath(s["path"])) == target:
                raise LcedaCliError("ERR_EDITOR_CONCURRENT_LOCK", f"用户窗口正打开同一工程，已停手: {self.source_project}")

    def _acquire_lock(self) -> None:
        self.sandbox_root.mkdir(parents=True, exist_ok=True)
        try:
            fd = os.open(str(self.lock_file), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError as exc:
            raise LcedaCliError("ERR_SANDBOX_LOCKED", f"沙盒串行锁已被占用: {self.lock_file}") from exc
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps({"pid": os.getpid(), "project": str(self.source_project)}, ensure_ascii=False))
        self._lock_acquired = True

    def __enter__(self) -> "SandboxSession":
        self._check_user_conflict()
        self._acquire_lock()
        try:
            self.run_dir = self.sandbox_root / f"run_{uuid.uuid4().hex[:8]}"
            shutil.copytree(self.source_project.parent, self.run_dir / "project")
            self.sandbox_project = check_safe_path(self.run_dir / "project" / self.source_project.name)
            val = self.cli._run_value(["open", "--path", str(self.sandbox_project), "--headless", "true"], "ERR_OPEN_FAILED", timeout=60)
            self.session_id = (val or {}).get("sessionId")
            if not self.session_id:
                raise LcedaCliError("ERR_OPEN_FAILED", "open 未返回 sessionId", val)
            self.invoke_js(_JS_PROJECT_READY, timeout_ms=45000)
            return self
        except Exception:
            self._cleanup()
            raise

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self._cleanup()

    def _cleanup(self) -> None:
        """无条件释放本次自建 CLI 会话（close --destroy + abort）、沙盒副本与串行锁。"""
        try:
            if self.session_id:
                sid, self.session_id = self.session_id, None
                for cmd in (["session", "close", "--session", sid, "--destroy"], ["session", "abort", "--session", sid]):
                    try:
                        self.cli.run(cmd, timeout=30)
                    except LcedaCliError:
                        pass
        finally:
            if self.run_dir and not self.keep_sandbox:
                shutil.rmtree(self.run_dir, ignore_errors=True)
            if self._lock_acquired:
                self._lock_acquired = False
                self.lock_file.unlink(missing_ok=True)

    def invoke_js(self, js_code: str, *, timeout_ms: int = 60000) -> Any:
        """通过临时 --code-file 执行短 JS 并返回 value（规避 Windows 命令行长度与转义坑）。"""
        if not self.session_id or not self.run_dir:
            raise LcedaCliError("ERR_NO_SESSION", "沙盒会话未打开")
        js_file = self.run_dir / f"inv_{uuid.uuid4().hex[:6]}.js"
        js_file.write_text(js_code, encoding="utf-8")
        try:
            res = self.cli.run(["invoke", "--session", self.session_id, "--code-file", str(js_file), "--timeout", str(timeout_ms)], timeout=max(30, timeout_ms // 1000 + 30))
        finally:
            js_file.unlink(missing_ok=True)
        if res.returncode != 0 or not res.data or not res.data.get("ok"):
            err_msg = ((res.data or {}).get("error") or {}).get("message") or res.stderr or "invoke failed"
            raise LcedaCliError("ERR_INVOKE_FAILED", err_msg, res.data)
        return res.data.get("value")

    @staticmethod
    def _js_open_doc(kind: str, index: int) -> str:
        api = "eda.dmt_Schematic.getAllSchematicPagesInfo()" if kind == "sch" else "eda.dmt_Pcb.getAllPcbsInfo()"
        return (
            f"const docs = await {api};\n"
            f"if (!docs || !docs.length) throw new Error('未找到 {kind} 文档');\n"
            f"const id = (docs[{int(index)}] || docs[0]).uuid;\n"
            "const tab = await eda.dmt_EditorControl.openDocument(id);\n"
            "await eda.dmt_EditorControl.waitForDocumentReady(tab || id, 30000);\n"
        )

    def export_sch_netlist(self, sheet_index: int = 0) -> str:
        """导出原理图 Protel2 网表（eda.sch_ManufactureData.getNetlistFile）。"""
        js = self._js_open_doc("sch", sheet_index) + "const f = await eda.sch_ManufactureData.getNetlistFile('net', 'Protel2');\nif (!f) throw new Error('getNetlistFile 返回空');\nreturn await f.text();"
        return str(self.invoke_js(js, timeout_ms=60000))

    def export_pcb_netlist(self, pcb_index: int = 0) -> str:
        """导出 PCB Protel2 网表（eda.pcb_Net.getNetlist）。"""
        js = self._js_open_doc("pcb", pcb_index) + "const nl = await eda.pcb_Net.getNetlist('Protel2');\nif (typeof nl !== 'string' || !nl.trim()) throw new Error('pcb_Net.getNetlist 返回空');\nreturn nl;"
        return str(self.invoke_js(js, timeout_ms=60000))

    def export_bom(self, sheet_index: int = 0) -> list[dict[str, str]]:
        """导出默认 CSV BOM 并解码 UTF-16LE BOM + Tab TSV 为 Python 字典列表。"""
        js = self._js_open_doc("sch", sheet_index) + (
            "const f = await eda.sch_ManufactureData.getBomFile('bom', 'csv');\n"
            "if (!f) throw new Error('getBomFile 返回空');\n"
            "const b = new Uint8Array(await f.arrayBuffer());\n"
            "let s = ''; for (let i = 0; i < b.length; i += 8192) s += String.fromCharCode(...b.subarray(i, i + 8192));\n"
            "return { name: f.name, base64: btoa(s) };"
        )
        return parse_bom_tsv(base64.b64decode(self.invoke_js(js, timeout_ms=60000)["base64"]))
