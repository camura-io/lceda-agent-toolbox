// 公共就绪屏障前缀（由 lceda_cli.py 自动拼接到各业务 JS 模板顶部）
// 破解 V4.1.126 P5 两大竞态暗坑：
// 1. open 返回后初始 getReadyState() === "notLoaded"，直接调 waitForReady() 会 0ms 返 false；
// 2. waitForDocumentReady() 必须传入非空第一参数 (tabId || docUuid)，否则抛 SYS_ApiError。

function __normAngle(deg) {
  const n = Number(deg);
  if (!Number.isFinite(n)) return 0;
  const r = ((n % 360) + 360) % 360;
  return Math.abs(r - 360) < 1e-9 ? 0 : Number(r.toFixed(4));
}

function __toBBoxMil(b) {
  if (!b || typeof b !== "object") return null;
  const minX = Number(b.minX ?? b.min_x ?? b.x1);
  const minY = Number(b.minY ?? b.min_y ?? b.y1);
  const maxX = Number(b.maxX ?? b.max_x ?? b.x2);
  const maxY = Number(b.maxY ?? b.max_y ?? b.y2);
  if (![minX, minY, maxX, maxY].every(Number.isFinite)) return null;
  return {
    min_x_mil: Number(minX.toFixed(4)),
    min_y_mil: Number(minY.toFixed(4)),
    max_x_mil: Number(maxX.toFixed(4)),
    max_y_mil: Number(maxY.toFixed(4)),
  };
}

async function __ensureProjectReady(sandboxEprj3, timeoutMs = 30000) {
  const started = Date.now();
  const deadline = started + timeoutMs;
  const states = [];
  let retriedOpen = false;

  while (Date.now() < deadline) {
    const st = await eda.dmt_Project.getReadyState();
    if (!states.length || states[states.length - 1] !== st) states.push(st);
    if (st === "ready") {
      await eda.dmt_Project.waitForReady(undefined, 15000);
      const info = await eda.dmt_Project.getCurrentProjectInfo();
      if (info && info.uuid) {
        return { projInfo: info, states, waited_ms: Date.now() - started };
      }
    } else if (st === "loading") {
      const rem = Math.max(1000, deadline - Date.now());
      const ok = await eda.dmt_Project.waitForReady(undefined, rem);
      const st2 = await eda.dmt_Project.getReadyState();
      if (states[states.length - 1] !== st2) states.push(st2);
      if (ok && st2 === "ready") {
        const info = await eda.dmt_Project.getCurrentProjectInfo();
        if (info && info.uuid) {
          return { projInfo: info, states, waited_ms: Date.now() - started };
        }
      }
    } else if (st === "failed") {
      throw new Error("ERR_PROJECT_NOT_READY: readyState=failed");
    } else if (st === "notLoaded" && !retriedOpen && sandboxEprj3 && Date.now() - started > 6000) {
      retriedOpen = true;
      try {
        if (eda.dmt_Project.openProject) {
          await eda.dmt_Project.openProject(sandboxEprj3);
        }
      } catch (_e) {
        // 兜底重试失败仍继续轮询直至超时
      }
    }
    await new Promise(r => setTimeout(r, 200));
  }
  throw new Error("ERR_PROJECT_NOT_READY: timeout waiting ready, states=" + JSON.stringify(states));
}

async function __openAndWaitDoc(docUuid, timeoutMs = 30000) {
  if (!docUuid || typeof docUuid !== "string") {
    throw new Error("ERR_DOC_OPEN_INVALID_UUID: " + String(docUuid));
  }
  const tabId = await eda.dmt_EditorControl.openDocument(docUuid);
  const docKey = (typeof tabId === "string" && tabId.length > 0) ? tabId : docUuid;
  const ok = await eda.dmt_EditorControl.waitForDocumentReady(docKey, timeoutMs);
  if (ok === false) {
    throw new Error("ERR_DOC_NOT_READY: docKey=" + docKey);
  }
  return docKey;
}
