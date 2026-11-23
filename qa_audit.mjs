#!/usr/bin/env node
/**
 * Chronicle Vault Visual & DOM QA Audit via Chrome DevTools Protocol (CDP).
 * Tests all 7 tabs in Obsidian Dark & Editorial Ivory Light modes across Desktop (1440x900) and Mobile (390x844).
 * Outputs screenshots to /tmp/chronicle-qa-v2/ and prints a structured JSON audit report to stdout.
 */
import { spawn } from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';

const BASE_URL = 'http://127.0.0.1:8160';
const OUT_DIR = '/tmp/chronicle-qa-v2';
const CHROME_BIN = process.env.CHROME_BIN || 'google-chrome';
const PORT = 9400 + Math.floor(Math.random() * 400);
const REAL_UA = 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36';

const VIEWPORTS = {
  desktop: { width: 1440, height: 900, mobile: false, deviceScaleFactor: 1 },
  mobile: { width: 390, height: 844, mobile: true, deviceScaleFactor: 2 },
};

const TABS = [
  'overview',
  'continuity',
  'patterns',
  'watchlist',
  'conversations',
  'rules',
  'sources',
  'playbook',
];

const DARK_SHOTS = new Set([
  'overview',
  'continuity',
  'patterns',
  'watchlist',
  'conversations',
  'rules',
  'sources',
  'playbook',
]);

const LIGHT_SHOTS = new Set([
  'overview',
  'continuity',
  'patterns',
  'watchlist',
  'conversations',
  'rules',
  'sources',
  'playbook',
]);

fs.mkdirSync(OUT_DIR, { recursive: true });

const chrome = spawn(CHROME_BIN, [
  '--headless=new',
  '--no-sandbox',
  '--disable-dev-shm-usage',
  '--disable-gpu',
  '--no-proxy-server',
  `--remote-debugging-port=${PORT}`,
  '--no-first-run',
  '--no-default-browser-check',
  '--autoplay-policy=no-user-gesture-required',
  '--mute-audio',
  '--renderer-process-limit=2',
  `--user-data-dir=/tmp/chronicle-qa-profile-${PORT}`,
  'about:blank',
], { stdio: 'ignore' });

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
let ws;
let seq = 0;
const pending = new Map();
let consoleErrors = [];

function cleanupChrome() {
  try { ws?.close(); } catch { /* ignore */ }
  try { chrome.kill('SIGKILL'); } catch { /* ignore */ }
  try { fs.rmSync(`/tmp/chronicle-qa-profile-${PORT}`, { recursive: true, force: true }); } catch { /* ignore */ }
}

process.on('SIGINT', () => { cleanupChrome(); process.exit(1); });
process.on('SIGTERM', () => { cleanupChrome(); process.exit(1); });

async function connect() {
  for (let i = 0; i < 60 && !ws; i++) {
    try {
      const list = await (await fetch(`http://127.0.0.1:${PORT}/json`)).json();
      const page = list.find((t) => t.type === 'page');
      if (page) ws = new WebSocket(page.webSocketDebuggerUrl);
    } catch { /* Chrome booting */ }
    if (!ws) await sleep(200);
  }
  if (!ws) throw new Error('Chrome did not expose a CDP page target');
  await new Promise((resolve) => ws.addEventListener('open', resolve));
  ws.addEventListener('message', (e) => {
    const m = JSON.parse(e.data);
    if (m.id && pending.has(m.id)) {
      pending.get(m.id)(m);
      pending.delete(m.id);
    }
    if (m.method === 'Runtime.exceptionThrown') {
      const d = m.params.exceptionDetails;
      consoleErrors.push(d.exception?.description || d.text || 'Runtime.exceptionThrown');
    }
    if (m.method === 'Runtime.consoleAPICalled' && m.params.type === 'error') {
      consoleErrors.push(m.params.args.map((a) => a.value ?? a.description).join(' '));
    }
  });
}

const send = (method, params = {}) => new Promise((resolve) => {
  const id = ++seq;
  pending.set(id, resolve);
  ws.send(JSON.stringify({ id, method, params }));
});

const evaluate = async (expression) => {
  const res = await send('Runtime.evaluate', {
    expression,
    returnByValue: true,
    awaitPromise: true,
  });
  return res?.result?.result?.value;
};

async function shot(filename) {
  const r = await send('Page.captureScreenshot', { format: 'jpeg', quality: 82 });
  if (r?.result?.data) {
    fs.writeFileSync(path.join(OUT_DIR, filename), Buffer.from(r.result.data, 'base64'));
  } else {
    throw new Error(`Screenshot failed for ${filename}: ${r?.error?.message || 'no data'}`);
  }
}

async function clickTab(view) {
  const clicked = await evaluate(`(() => {
    const btn = document.querySelector('.nav-item[data-view="${view}"]');
    if (!btn) return false;
    btn.click();
    window.scrollTo(0, 0);
    return true;
  })()`);
  if (!clicked) throw new Error(`Tab button not found: ${view}`);
  await sleep(1100);
}

async function collectMetrics(expectedTheme, view, viewportName) {
  return evaluate(`(() => {
    const docEl = document.documentElement;
    const activeView = document.querySelector('.view.active');
    const vw = docEl.clientWidth;
    const sw = docEl.scrollWidth;

    const offenders = [];
    if (activeView) {
      for (const el of document.querySelectorAll('header *, .rail *, .view.active *, footer *')) {
        const rect = el.getBoundingClientRect();
        if (rect.width > 0 && rect.height > 0 && rect.right > vw + 1) {
          offenders.push({
            tag: el.tagName.toLowerCase(),
            cls: (el.className || '').toString().slice(0, 60),
            right: Math.round(rect.right),
            vw,
          });
          if (offenders.length >= 6) break;
        }
      }
    }

    const header = document.querySelector('.topbar');
    const rail = document.querySelector('.rail');
    const navItems = [...document.querySelectorAll('.nav-item')];
    const wrappedNav = navItems.filter((n) => n.getBoundingClientRect().height > 54).length;

    const smallButtons = [...document.querySelectorAll('.topbar button, .topbar a.btn, .view.active button, .view.active a.btn')]
      .filter((b) => {
        const r = b.getBoundingClientRect();
        return r.width > 0 && r.height > 0 && r.height < 44;
      }).length;

    const imgsMissingAlt = [...document.images].filter((i) => !i.hasAttribute('alt') || !i.alt.trim()).length;

    return {
      theme: docEl.getAttribute('data-theme'),
      expectedTheme: '${expectedTheme}',
      view: '${view}',
      activeViewId: activeView ? activeView.id : null,
      viewport: '${viewportName}',
      clientWidth: vw,
      scrollWidth: sw,
      overflowPx: sw - vw,
      textLength: (activeView ? activeView.innerText : document.body.innerText || '').trim().length,
      totalBodyTextLength: (document.body.innerText || '').trim().length,
      topbarHeight: header ? Math.round(header.getBoundingClientRect().height) : 0,
      railScrollOverflow: rail ? rail.scrollWidth - rail.clientWidth : 0,
      wrappedNavItems: wrappedNav,
      buttonsUnder44px: smallButtons,
      imgsMissingAlt,
      offenders,
    };
  })()`);
}

async function setTheme(targetTheme) {
  const current = await evaluate(`document.documentElement.getAttribute('data-theme')`);
  if (current !== targetTheme) {
    await evaluate(`document.getElementById('btn-theme')?.click()`);
    await sleep(450);
  }
  const after = await evaluate(`document.documentElement.getAttribute('data-theme')`);
  if (after !== targetTheme) {
    throw new Error(`Failed to toggle theme to ${targetTheme}; got ${after}`);
  }
}

const results = [];

try {
  await connect();
  await send('Runtime.enable');
  await send('Page.enable');
  await send('Network.enable');
  await send('Network.setUserAgentOverride', { userAgent: REAL_UA });

  // 1. Desktop (1440x900) — Obsidian Dark Mode across all 7 tabs
  await send('Emulation.setDeviceMetricsOverride', VIEWPORTS.desktop);
  await send('Page.navigate', { url: BASE_URL });
  await sleep(1600);
  await evaluate(`localStorage.setItem('chronicle-vault-theme', 'dark')`);
  await setTheme('dark');

  for (const tab of TABS) {
    consoleErrors = [];
    await clickTab(tab);
    if (DARK_SHOTS.has(tab)) {
      await shot(`dark_${tab}.jpg`);
    }
    if (tab === 'overview') {
      await evaluate(`document.getElementById('cadence-canvas')?.scrollIntoView({ block: 'center' })`);
      await sleep(300);
      await shot('dark_overview_charts.jpg');
      await evaluate(`window.scrollTo(0, 0)`);
    }
    const m = await collectMetrics('dark', tab, 'desktop');
    results.push({ ...m, consoleErrors: [...consoleErrors] });
  }

  // 2. Desktop (1440x900) — Editorial Ivory Light Mode across all 7 tabs
  await setTheme('light');
  for (const tab of TABS) {
    consoleErrors = [];
    await clickTab(tab);
    if (LIGHT_SHOTS.has(tab)) {
      await shot(`light_${tab}.jpg`);
    }
    if (tab === 'overview') {
      await evaluate(`document.getElementById('cadence-canvas')?.scrollIntoView({ block: 'center' })`);
      await sleep(300);
      await shot('light_overview_charts.jpg');
      await evaluate(`window.scrollTo(0, 0)`);
    }
    const m = await collectMetrics('light', tab, 'desktop');
    results.push({ ...m, consoleErrors: [...consoleErrors] });
  }

  // 3. Mobile (390x844) — Editorial Ivory Light Mode (plus check all 7 tabs on mobile)
  await send('Emulation.setDeviceMetricsOverride', VIEWPORTS.mobile);
  await sleep(500);
  await setTheme('light');
  for (const tab of TABS) {
    consoleErrors = [];
    await clickTab(tab);
    if (tab === 'overview') {
      await shot('light_mobile.jpg');
    }
    if (tab === 'conversations') {
      await shot('light_mobile_conversations.jpg');
    }
    const m = await collectMetrics('light', tab, 'mobile');
    results.push({ ...m, consoleErrors: [...consoleErrors] });
  }

  // 4. Mobile (390x844) — Obsidian Dark Mode overview check
  await setTheme('dark');
  consoleErrors = [];
  await clickTab('overview');
  await shot('dark_mobile.jpg');
  const dm = await collectMetrics('dark', 'overview', 'mobile');
  results.push({ ...dm, consoleErrors: [...consoleErrors] });

  const summary = {
    url: BASE_URL,
    outDir: OUT_DIR,
    totalChecks: results.length,
    totalConsoleErrors: results.reduce((acc, r) => acc + r.consoleErrors.length, 0),
    overflowFailures: results.filter((r) => r.overflowPx > 0).length,
    emptyTextFailures: results.filter((r) => r.textLength < 50).length,
    results,
  };

  console.log(JSON.stringify(summary, null, 2));
} finally {
  cleanupChrome();
}
