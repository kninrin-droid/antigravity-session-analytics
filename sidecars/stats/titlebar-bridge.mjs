import { createServer } from 'node:http';
import { readFileSync } from 'node:fs';
import { homedir } from 'node:os';
import { join } from 'node:path';

function getDevToolsActivePortPath() {
  const envPath = process.env.ANTIGRAVITY_CDP_PORT_FILE || process.env.AGY_BROWSER_ACTIVE_PORT_FILE;
  if (envPath) return envPath;
  if (process.platform === 'win32') {
    const appData = process.env.APPDATA || join(homedir(), 'AppData', 'Roaming');
    return join(appData, 'Antigravity', 'DevToolsActivePort');
  }
  if (process.platform === 'darwin') {
    return join(homedir(), 'Library', 'Application Support', 'Antigravity', 'DevToolsActivePort');
  }
  return join(homedir(), '.config', 'Antigravity', 'DevToolsActivePort');
}

function readCdpPort() {
  try {
    const raw = readFileSync(getDevToolsActivePortPath(), 'utf8');
    const first = raw.split(/\r?\n/, 1)[0]?.trim() || '';
    const port = Number(first);
    if (!Number.isInteger(port) || port <= 0 || port > 65535) return null;
    return port;
  } catch {
    return null;
  }
}

function cdpEvaluate(wsUrl, expression, timeoutMs = 3000) {
  return new Promise((resolve) => {
    let settled = false;
    let ws = null;
    let timer = null;
    const done = (val) => {
      if (settled) return;
      settled = true;
      if (timer) clearTimeout(timer);
      try { ws?.close(); } catch {}
      resolve(val);
    };
    try {
      ws = new WebSocket(wsUrl);
      timer = setTimeout(() => done({ ok: false, error: 'timeout' }), timeoutMs);
      ws.addEventListener('open', () => {
        try {
          ws.send(JSON.stringify({
            id: 1,
            method: 'Runtime.evaluate',
            params: { expression, returnByValue: true, awaitPromise: false },
          }));
        } catch (err) {
          done({ ok: false, error: String(err) });
        }
      });
      ws.addEventListener('message', (ev) => {
        try {
          const text = typeof ev.data === 'string' ? ev.data : Buffer.from(ev.data).toString('utf8');
          const msg = JSON.parse(text);
          if (msg.id !== 1) return;
          if (msg.error) done({ ok: false, error: msg.error.message || 'cdp-error' });
          else done({ ok: true, value: msg.result?.result?.value });
        } catch (err) {
          done({ ok: false, error: String(err) });
        }
      });
      ws.addEventListener('error', () => done({ ok: false, error: 'ws-error' }));
      ws.addEventListener('close', () => done({ ok: false, error: 'ws-closed' }));
    } catch (err) {
      done({ ok: false, error: String(err) });
    }
  });
}

function titlebarPageEntry(baseUrl) {
  const VERSION = '3';
  const prev = window.__agySessionAnalyticsTitlebar;
  if (prev && typeof prev.dispose === 'function') {
    try { prev.dispose(); } catch {}
  }

  const STYLE_ID = 'agy-sa-tb-style';
  const BTN_ID = 'agy-sa-tb-trigger';
  const POPOVER_ID = 'agy-sa-tb-popover';
  const MODE_KEY = 'agy-sa-tb-mode';
  const UUID_RE = /[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/i;

  let disposed = false;
  let open = false;
  let buttonEl = null;
  let popoverEl = null;
  let lastCid = '';
  let pathTimer = null;
  let rafId = 0;
  let observer = null;
  let onDocClick = null;
  let onDocKey = null;
  let onResize = null;
  let compact = false;
  try { compact = localStorage.getItem(MODE_KEY) === 'compact'; } catch {}

  function getConversationId() {
    try {
      const m = location.pathname.match(UUID_RE);
      if (m) return m[0];
      const m2 = location.href.match(UUID_RE);
      return m2 ? m2[0] : '';
    } catch {
      return '';
    }
  }

  function parseRgb(str) {
    const m = String(str || '').match(/rgba?\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)(?:\s*,\s*([\d.]+))?\s*\)/i);
    if (!m) return null;
    return { r: Number(m[1]), g: Number(m[2]), b: Number(m[3]), a: m[4] === undefined ? 1 : Number(m[4]) };
  }

  function lumOf(c) {
    return (0.2126 * c.r + 0.7152 * c.g + 0.0722 * c.b) / 255;
  }

  function detectTheme() {
    const prevPe = popoverEl ? popoverEl.style.pointerEvents : '';
    try {
      if (popoverEl) popoverEl.style.pointerEvents = 'none';
      // body thường trong suốt: đi ngược từ phần tử giữa màn hình lên tới khi gặp nền đặc
      for (let el = document.elementFromPoint(innerWidth / 2, innerHeight / 2); el; el = el.parentElement) {
        const bg = parseRgb(getComputedStyle(el).backgroundColor);
        if (bg && bg.a > 0.05) return lumOf(bg) < 0.5 ? 'dark' : 'light';
      }
      const fg = parseRgb(getComputedStyle(findAnchor() || document.body).color);
      if (fg && fg.a > 0.05) return lumOf(fg) < 0.5 ? 'light' : 'dark';
    } catch {} finally {
      if (popoverEl) popoverEl.style.pointerEvents = prevPe;
    }
    try {
      const cs = getComputedStyle(document.documentElement).colorScheme;
      if (cs === 'dark' || cs === 'light') return cs;
      const dt = document.documentElement.dataset.theme;
      if (dt === 'dark' || dt === 'light') return dt;
    } catch {}
    return 'dark';
  }

  function buildUrl(cid, theme) {
    return baseUrl + '/?conversationId=' + encodeURIComponent(cid || '') + '&theme=' + encodeURIComponent(theme || 'dark');
  }

  function ensureStyle() {
    if (document.getElementById(STYLE_ID)) return;
    const style = document.createElement('style');
    style.id = STYLE_ID;
    style.textContent = `
      .agy-sa-tb-btn {
        -webkit-app-region: no-drag;
        width: 26px; height: 26px; padding: 0; margin: 0;
        border-radius: 6px; border: 1px solid transparent;
        background: transparent; color: inherit;
        display: inline-flex; align-items: center; justify-content: center;
        cursor: pointer; flex: none;
        opacity: .8;
        transition: background .15s ease, border-color .15s ease, opacity .15s ease;
      }
      .agy-sa-tb-btn:hover { background: rgba(128, 128, 128, .18); border-color: rgba(128, 128, 128, .22); opacity: 1; }
      .agy-sa-tb-btn:active { background: rgba(128, 128, 128, .28); }
      .agy-sa-tb-svg { width: 15px; height: 15px; display: block; }
      #agy-sa-tb-popover {
        -webkit-app-region: no-drag;
        position: fixed; top: 40px; left: 300px; width: 380px; height: 600px;
        z-index: 99999; border-radius: 12px; overflow: hidden;
        display: flex; flex-direction: column;
        background: #18191c; color: #e5e7eb;
        border: 1px solid rgba(255, 255, 255, .14);
        box-shadow: 0 16px 48px rgba(0, 0, 0, .45);
        font: 500 12px/1.4 "Segoe UI Variable", "Segoe UI", -apple-system, BlinkMacSystemFont, Roboto, sans-serif;
      }
      #agy-sa-tb-popover[data-theme="light"] {
        background: #ffffff; color: #111827;
        border-color: rgba(15, 23, 42, .12);
        box-shadow: 0 16px 48px rgba(15, 23, 42, .18);
      }
      .agy-sa-tb-header {
        display: flex; align-items: center; justify-content: space-between;
        gap: 8px; height: 34px; padding: 0 6px 0 12px;
        border-bottom: 1px solid rgba(128, 128, 128, .22); flex: none;
      }
      .agy-sa-tb-title { font-size: 12px; font-weight: 700; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
      .agy-sa-tb-actions { display: flex; align-items: center; gap: 2px; flex: none; }
      .agy-sa-tb-icon-btn {
        -webkit-app-region: no-drag;
        width: 24px; height: 24px; padding: 0; margin: 0;
        border: 0; border-radius: 6px; background: transparent; color: inherit;
        display: inline-flex; align-items: center; justify-content: center;
        cursor: pointer; font-size: 15px; line-height: 1;
        transition: background .15s ease;
      }
      .agy-sa-tb-icon-btn:hover { background: rgba(128, 128, 128, .2); }
      .agy-sa-tb-frame { flex: 1; width: 100%; border: 0; background: transparent; }
    `;
    (document.head || document.documentElement).appendChild(style);
  }

  function findAnchor() {
    return document.querySelector('[data-testid="titlebar-more-actions"]')
      || document.querySelector('[data-testid="toggle-overview-panel"]')
      || document.querySelector('[data-testid="toggle-aux-sidebar"]');
  }

  function createButton() {
    const btn = document.createElement('button');
    btn.id = BTN_ID;
    btn.type = 'button';
    btn.title = 'Phân tích phiên (Session Analytics)';
    btn.setAttribute('data-testid', 'agy-sa-titlebar-trigger');
    btn.setAttribute('aria-label', 'Phân tích phiên');
    btn.setAttribute('aria-expanded', 'false');
    btn.className = 'agy-sa-tb-btn';
    btn.innerHTML = '<svg class="agy-sa-tb-svg" width="15" height="15" viewBox="0 0 16 16" fill="none" aria-hidden="true"><rect x="2" y="9" width="3" height="5" rx="0.8" fill="currentColor" opacity="0.55"/><rect x="6.5" y="5" width="3" height="9" rx="0.8" fill="currentColor" opacity="0.78"/><rect x="11" y="2" width="3" height="12" rx="0.8" fill="currentColor"/></svg>';
    btn.addEventListener('click', (e) => {
      e.preventDefault();
      e.stopPropagation();
      if (open) closePopover(); else openPopover();
    });
    return btn;
  }

  function ensureButton() {
    if (disposed) return;
    ensureStyle();
    const anchor = findAnchor();
    if (!anchor || !anchor.parentNode) return;
    const existing = document.querySelector('[data-testid="agy-sa-titlebar-trigger"]');
    if (existing && existing !== buttonEl) existing.remove();
    if (!buttonEl) buttonEl = createButton();
    if (buttonEl.parentNode !== anchor.parentNode || buttonEl.nextSibling !== anchor) {
      anchor.parentNode.insertBefore(buttonEl, anchor);
    }
    const c = getComputedStyle(anchor).color;
    if (c) buttonEl.style.color = c;
  }

  function buildPopover(cid, theme) {
    const el = document.createElement('div');
    el.id = POPOVER_ID;
    el.className = 'agy-sa-tb-popover';
    el.setAttribute('data-theme', theme);
    el.innerHTML =
      '<div class="agy-sa-tb-header">' +
        '<span class="agy-sa-tb-title">Phân tích phiên</span>' +
        '<div class="agy-sa-tb-actions">' +
          '<button type="button" class="agy-sa-tb-icon-btn" data-act="size"></button>' +
          '<button type="button" class="agy-sa-tb-icon-btn" data-act="refresh" title="Làm mới" aria-label="Làm mới">↻</button>' +
          '<button type="button" class="agy-sa-tb-icon-btn" data-act="close" title="Đóng" aria-label="Đóng">×</button>' +
        '</div>' +
      '</div>' +
      '<iframe class="agy-sa-tb-frame" style="flex:1;width:100%;border:0;" src="' + buildUrl(cid, theme) + '" title="Phân tích phiên"></iframe>';
    el.querySelector('[data-act="refresh"]')?.addEventListener('click', (e) => {
      e.preventDefault();
      e.stopPropagation();
      const iframe = el.querySelector('iframe');
      if (!iframe) return;
      const nextCid = getConversationId();
      lastCid = nextCid;
      iframe.src = buildUrl(nextCid, detectTheme()) + '&_r=' + Date.now();
    });
    const sizeBtn = el.querySelector('[data-act="size"]');
    const syncSizeBtn = () => {
      const t = compact ? 'Phóng to' : 'Thu nhỏ';
      sizeBtn.textContent = compact ? '⤢' : '⤡';
      sizeBtn.title = t;
      sizeBtn.setAttribute('aria-label', t);
    };
    syncSizeBtn();
    sizeBtn.addEventListener('click', (e) => {
      e.preventDefault();
      e.stopPropagation();
      compact = !compact;
      try { localStorage.setItem(MODE_KEY, compact ? 'compact' : 'wide'); } catch {}
      syncSizeBtn();
      layoutPopover();
    });
    el.querySelector('[data-act="close"]')?.addEventListener('click', (e) => {
      e.preventDefault();
      e.stopPropagation();
      closePopover();
    });
    return el;
  }

  // Giả định DOM: cột chat chính là tổ tiên lớn nhất của phần tử ở (45%, 50%) có kích thước hợp lý; không tìm được thì dùng vị trí cố định.
  function layoutPopover() {
    if (!popoverEl) return;
    const W = innerWidth, H = innerHeight;
    let x, y, w, h;
    if (compact) {
      w = Math.min(380, W - 24); x = W - 12 - w; y = 40; h = Math.min(680, H - 56);
    } else {
      let best = null;
      try {
        popoverEl.style.pointerEvents = 'none'; // để elementFromPoint bỏ qua chính popover
        let el = document.elementFromPoint(W * 0.45, H * 0.5);
        popoverEl.style.pointerEvents = '';
        for (; el && el !== document.body && el !== document.documentElement; el = el.parentElement) {
          const r = el.getBoundingClientRect();
          if (r.width < W - 120 && r.width >= 360 && r.height >= H * 0.5 && r.left >= 150) best = r;
        }
      } catch { popoverEl.style.pointerEvents = ''; }
      if (best) {
        x = best.left + 8; y = Math.max(best.top, 44) + 8;
        w = best.width - 16; h = Math.min(best.bottom, H - 110) - 8 - y;
      } else {
        x = 300; y = 44; w = Math.min(1100, W - 312); h = H - 160;
      }
      w = Math.min(Math.max(w, 360), W - 16);
      h = Math.min(Math.max(h, 420), H - y - 8);
      x = Math.max(8, Math.min(x, W - w - 8));
    }
    const s = popoverEl.style;
    s.left = x + 'px'; s.top = y + 'px'; s.width = w + 'px'; s.height = h + 'px';
  }

  function openPopover() {
    if (disposed) return;
    ensureButton();
    closePopover();
    const cid = getConversationId();
    const theme = detectTheme();
    lastCid = cid;
    popoverEl = buildPopover(cid, theme);
    (document.body || document.documentElement).appendChild(popoverEl);
    layoutPopover();
    open = true;
    buttonEl?.setAttribute('aria-expanded', 'true');
    if (pathTimer) clearInterval(pathTimer);
    pathTimer = setInterval(() => {
      if (!open || disposed) return;
      layoutPopover();
      const nextCid = getConversationId();
      if (nextCid && nextCid !== lastCid) {
        lastCid = nextCid;
        const iframe = popoverEl?.querySelector('iframe');
        const nextTheme = detectTheme();
        popoverEl?.setAttribute('data-theme', nextTheme);
        if (iframe) iframe.src = buildUrl(nextCid, nextTheme);
      }
    }, 1000);
  }

  function closePopover() {
    open = false;
    if (pathTimer) { clearInterval(pathTimer); pathTimer = null; }
    if (popoverEl) { try { popoverEl.remove(); } catch {} popoverEl = null; }
    buttonEl?.setAttribute('aria-expanded', 'false');
  }

  onDocClick = (e) => {
    if (!open) return;
    const t = e.target;
    if (popoverEl && t instanceof Node && popoverEl.contains(t)) return;
    if (buttonEl && t instanceof Node && buttonEl.contains(t)) return;
    closePopover();
  };
  onDocKey = (e) => {
    if (open && e.key === 'Escape') closePopover();
  };
  document.addEventListener('mousedown', onDocClick, true);
  document.addEventListener('keydown', onDocKey, true);
  onResize = () => { if (open) layoutPopover(); };
  window.addEventListener('resize', onResize);

  function scheduleEnsure() {
    if (disposed || rafId) return;
    rafId = requestAnimationFrame(() => {
      rafId = 0;
      try { ensureButton(); } catch {}
    });
  }

  try {
    observer = new MutationObserver(scheduleEnsure);
    observer.observe(document.documentElement || document.body, { childList: true, subtree: true });
  } catch {}
  ensureButton();

  function dispose() {
    if (disposed) return;
    disposed = true;
    closePopover();
    if (rafId) { try { cancelAnimationFrame(rafId); } catch {} rafId = 0; }
    if (observer) { try { observer.disconnect(); } catch {} observer = null; }
    if (onDocClick) { document.removeEventListener('mousedown', onDocClick, true); onDocClick = null; }
    if (onDocKey) { document.removeEventListener('keydown', onDocKey, true); onDocKey = null; }
    if (onResize) { window.removeEventListener('resize', onResize); onResize = null; }
    if (buttonEl) { try { buttonEl.remove(); } catch {} buttonEl = null; }
    const btn = document.getElementById(BTN_ID);
    if (btn) { try { btn.remove(); } catch {} }
    const st = document.getElementById(STYLE_ID);
    if (st) { try { st.remove(); } catch {} }
    const pop = document.getElementById(POPOVER_ID);
    if (pop) { try { pop.remove(); } catch {} }
    if (window.__agySessionAnalyticsTitlebar === api) {
      try { delete window.__agySessionAnalyticsTitlebar; } catch {}
    }
  }

  const api = { version: VERSION, baseUrl, dispose };
  window.__agySessionAnalyticsTitlebar = api;
  return api;
}

export function buildTitlebarScript(baseUrl) {
  return `(${titlebarPageEntry.toString()})(${JSON.stringify(String(baseUrl))});`;
}

function isEligibleTarget(t, localPort) {
  if (!t || t.type !== 'page' || !t.webSocketDebuggerUrl) return false;
  const url = String(t.url || '');
  if (url.startsWith('devtools://') || url.startsWith('about:') || url.startsWith('chrome-extension://')) return false;
  if (localPort && url.startsWith(`http://127.0.0.1:${localPort}`)) return false;
  return true;
}

export function startTitlebarBridge({ getHtml, getSessionReport }) {
  let stopped = false;
  let localPort = null;
  let pollTimer = null;
  let polling = false;
  const injected = new Map(); // targetId -> wsUrl

  const server = createServer(async (req, res) => {
    try {
      const method = req.method || 'GET';
      const url = new URL(req.url || '/', 'http://127.0.0.1');
      if (method !== 'GET' && method !== 'HEAD') {
        res.writeHead(404, { 'Content-Type': 'text/plain; charset=utf-8' });
        res.end('Not Found');
        return;
      }
      if (url.pathname === '/') {
        const html = await getHtml();
        res.writeHead(200, {
          'Content-Type': 'text/html; charset=utf-8',
          'Cache-Control': 'no-store',
        });
        res.end(method === 'HEAD' ? undefined : html);
        return;
      }
      if (url.pathname === '/preload.js') {
        res.writeHead(200, {
          'Content-Type': 'application/javascript; charset=utf-8',
          'Cache-Control': 'no-store',
        });
        res.end(method === 'HEAD' ? undefined : '');
        return;
      }
      if (url.pathname === '/api/session') {
        const conversationId = url.searchParams.get('conversationId') || '';
        try {
          const data = await getSessionReport(conversationId);
          res.writeHead(200, {
            'Content-Type': 'application/json; charset=utf-8',
            'Cache-Control': 'no-store',
          });
          res.end(method === 'HEAD' ? undefined : JSON.stringify(data));
        } catch (err) {
          res.writeHead(500, {
            'Content-Type': 'application/json; charset=utf-8',
            'Cache-Control': 'no-store',
          });
          res.end(method === 'HEAD' ? undefined : JSON.stringify({ error: 'failed', message: err?.message || String(err) }));
        }
        return;
      }
      res.writeHead(404, { 'Content-Type': 'text/plain; charset=utf-8' });
      res.end('Not Found');
    } catch {
      try {
        res.writeHead(500, { 'Content-Type': 'text/plain; charset=utf-8' });
        res.end('Internal Error');
      } catch {}
    }
  });

  server.on('error', () => {});

  const runDispose = () => {
    const targets = [...injected.values()];
    injected.clear();
    if (!targets.length) return;
    const expr = 'window.__agySessionAnalyticsTitlebar?.dispose?.(); true;';
    for (const wsUrl of targets) {
      cdpEvaluate(wsUrl, expr, 1500).catch(() => {});
    }
  };

  const poll = async () => {
    if (stopped || polling) return;
    polling = true;
    try {
      const cdpPort = readCdpPort();
      if (!cdpPort) {
        injected.clear();
        return;
      }
      const res = await fetch(`http://127.0.0.1:${cdpPort}/json/list`, {
        signal: AbortSignal.timeout(2000),
      });
      if (!res.ok) return;
      const list = await res.json();
      if (!Array.isArray(list)) return;
      const baseUrl = `http://127.0.0.1:${localPort}`;
      const script = buildTitlebarScript(baseUrl);
      const checkExpr = `window.__agySessionAnalyticsTitlebar?.version === '3' && window.__agySessionAnalyticsTitlebar?.baseUrl === ${JSON.stringify(baseUrl)}`;
      const evalExpr = `(() => { if (${checkExpr}) return 'ok'; ${script} return 'injected'; })()`;
      const targets = list.filter((t) => isEligibleTarget(t, localPort));
      const activeIds = new Set();
      for (const t of targets) {
        if (stopped) return;
        const id = String(t.id || t.webSocketDebuggerUrl);
        activeIds.add(id);
        const result = await cdpEvaluate(t.webSocketDebuggerUrl, evalExpr, 3000);
        if (result.ok) injected.set(id, t.webSocketDebuggerUrl);
      }
      for (const id of [...injected.keys()]) {
        if (!activeIds.has(id)) injected.delete(id);
      }
    } catch {
      // fail-open
    } finally {
      polling = false;
    }
  };

  server.listen(0, '127.0.0.1', () => {
    if (stopped) {
      try { server.close(); } catch {}
      return;
    }
    localPort = server.address()?.port || null;
    if (localPort) {
      poll();
      pollTimer = setInterval(poll, 5000);
    }
  });

  const getPort = () => localPort || server.address()?.port || null;

  const stop = () => {
    if (stopped) return;
    stopped = true;
    if (pollTimer) {
      clearInterval(pollTimer);
      pollTimer = null;
    }
    try { server.close(); } catch {}
    try { server.closeAllConnections?.(); } catch {}
    runDispose();
  };

  return { stop, getPort };
}
