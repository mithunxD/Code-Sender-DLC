// ==UserScript==
// @name         GSFS WhatsApp Core
// @namespace    gsfs_autopilot
// @version      1.0.0
// @description  Rotation engine: cycles all HC/CC-eligible groups, detects code requests, posts to backend. Runs in a dedicated WhatsApp browser separate from the ingest browser.
// @match        https://web.whatsapp.com/*
// @grant        GM_xmlhttpRequest
// @grant        GM_setValue
// @grant        GM_getValue
// @connect      127.0.0.1
// @connect      localhost
// @run-at       document-idle
// ==/UserScript==

(function (rootScope) {
  'use strict';

  // ── Config ──────────────────────────────────────────────────────────────────
  const API_BASE    = 'http://127.0.0.1:8001';
  const SLOT_MS     = 10000;   // ms to stay on each group
  const LOAD_MS     = 1500;    // ms to wait after clicking before scanning
  const COOLDOWN_MS = 60000;   // ms before a group can be re-promoted via unread
  const SEEN_KEY    = 'gsfs_core_seen_codes_v1';
  const ACTIVE_KEY  = 'gsfs_core_rotation_active';
  const MAX_SEEN    = 1000;

  // ── Regexes ──────────────────────────────────────────────────────────────────
  const RNA_REGEX_G    = /\b(RNA\d{12})\b/gi;
  const CC_REQUEST_RE  = /\b(cc|c\/c|c\.c|can(?:c|s)(?:e|a)?l+(?:ation)?|cancl|cnsl|cncel|cxl|cancil(?:ation)?|cancalation|kanc[ei]l)\b/i;
  const HC_REQUEST_RE  = /\b(hp|hc|h\.p|h\.c|h\s*code|happy|happi|hapy|happee|happie|happiness|hapiness|happynes|happines|hip|hap|hpy|close\s*code|closing\s*code|work\s*done\s*code)\b/i;
  const CODE_ANY_KW_RE = /\b(hp|hc|h\.p|h\.c|h\s*code|happy|happi|hapy|happee|happie|happiness|hapiness|happynes|happines|hip|hap|hpy|close\s*code|closing\s*code|work\s*done\s*code|cc|c\/c|c\.c|can(?:c|s)(?:e|a)?l+(?:ation)?|cancl|cnsl|cncel|cxl|cancil(?:ation)?|cancalation|kanc[ei]l)\b/i;

  // ── All HC/CC-eligible groups (alphabetical) ─────────────────────────────────
  const CODE_WATCH_GROUPS = [
    'ajay--------allocation',
    'ajay lg reports',
    'arun ((magadi))--------allocation',
    'arun lg report',
    'arun(( rm nagar))--------allocation',
    'basavaraju--------allocation',
    'basavaraju lg report',
    'harsha--------allocation',
    'harsha lg reports',
    'lakshmi narashmha report',
    'lakshmi narasimha report',
    'mahesh--------allocation',
    'mahesh lg reports',
    'narashimha--------allocation',
    'prem--------allocation',
    'prem lg report',
    'rohith--------allocation',
    'rohith reports',
    'ruthesh--------allocation',
    'ruthesh lg report',
  ];

  // ── GM helpers ───────────────────────────────────────────────────────────────
  const hasGM = typeof GM_getValue === 'function' && typeof GM_setValue === 'function';
  function storageGet(key, fb) { try { return hasGM ? GM_getValue(key, fb) : fb; } catch (e) { return fb; } }
  function storageSet(key, val) { try { if (hasGM) GM_setValue(key, val); } catch (e) {} }

  // ── State ────────────────────────────────────────────────────────────────────
  let rotationActive  = storageGet(ACTIVE_KEY, true);
  let isBusy          = false;
  let rotationQueue   = [];
  let currentGroup    = null;
  let currentSlotStart = 0;
  let slotIndex       = 0;
  let totalToday      = 0;
  let lastDetectMsg   = '';
  let visitedAt       = {};

  let seenCodes = (() => {
    try {
      const parsed = JSON.parse(storageGet(SEEN_KEY, '[]'));
      return new Set(Array.isArray(parsed) ? parsed : []);
    } catch (e) {
      return new Set();
    }
  })();
  function trimSeen() {
    if (seenCodes.size > MAX_SEEN) {
      const arr = Array.from(seenCodes);
      seenCodes = new Set(arr.slice(arr.length - MAX_SEEN));
    }
    storageSet(SEEN_KEY, JSON.stringify(Array.from(seenCodes)));
  }

  // ── Network ──────────────────────────────────────────────────────────────────
  function gmPost(url, data) {
    return new Promise((resolve, reject) => {
      GM_xmlhttpRequest({
        method:    'POST',
        url,
        headers:   { 'Content-Type': 'application/json' },
        data:      JSON.stringify(data),
        onload:    r => {
          let p = r.responseText;
          try { p = JSON.parse(r.responseText); } catch (e) {}
          if (r.status < 200 || r.status >= 300) {
            reject(new Error((p && p.detail) || `HTTP ${r.status}`));
            return;
          }
          resolve(p);
        },
        onerror:   e => reject(new Error(e?.error || 'Network error')),
        ontimeout: () => reject(new Error('Timeout')),
        timeout:   30000,
      });
    });
  }

  // ── Utility ──────────────────────────────────────────────────────────────────
  const waitMs = ms => new Promise(r => setTimeout(r, ms));

  function norm(name) {
    return (name || '').toLowerCase().replace(/\s+/g, ' ').trim();
  }

  // ── Sidebar DOM helpers ──────────────────────────────────────────────────────
  function getSidebarPane() {
    return (
      document.querySelector('[data-testid="pane-side"]') ||
      document.querySelector('#pane-side') ||
      document.querySelector('[aria-label="Chat list"]') ||
      document.querySelector('[aria-label="Daftar obrolan"]')
    );
  }

  function getSidebarItems(pane) {
    if (!pane) return [];
    const items = pane.querySelectorAll('[data-testid="cell-frame-container"]');
    if (items.length) return Array.from(items);
    return Array.from(pane.querySelectorAll('[role="listitem"]'));
  }

  function getItemName(item) {
    const t = item.querySelector('[data-testid="cell-frame-title"]');
    if (t) return t.textContent.trim();
    const d = item.querySelector('span[dir="auto"][title]');
    if (d) return (d.getAttribute('title') || d.textContent || '').trim();
    const s = item.querySelector('span[title]');
    if (s) return (s.getAttribute('title') || s.textContent || '').trim();
    return (item.getAttribute('aria-label') || '').trim();
  }

  function itemHasUnread(item) {
    return !!(
      item.querySelector('[data-testid="icon-unread-count"]') ||
      item.querySelector('[data-testid="unread-count"]') ||
      item.querySelector('span[aria-label*="unread"], span[aria-label*="Unread"]') ||
      item.querySelector('span[data-testid*="unread"]') ||
      item.querySelector('[data-testid*="unread"]')
    );
  }

  // ── Open a group by name (reset to top & scroll sidebar to find it) ──────────
  async function openGroupByName(targetName) {
    const normTarget = norm(targetName);
    const pane = getSidebarPane();
    if (!pane) return false;

    pane.scrollTop = 0;
    await waitMs(150);

    for (let pass = 0; pass < 10; pass++) {
      const items = getSidebarItems(pane);
      // Prefer exact match first to avoid short contact names colliding with allocation groups
      for (const item of items) {
        const n = norm(getItemName(item));
        if (n && n === normTarget) {
          item.click();
          return true;
        }
      }
      if (normTarget.length >= 8) {
        for (const item of items) {
          const n = norm(getItemName(item));
          if (n && n.length >= 8 && (n.includes(normTarget) || normTarget.includes(n))) {
            item.click();
            return true;
          }
        }
      }
      if (pass < 9) {
        const prevTop = pane.scrollTop;
        pane.scrollTop += 500;
        await waitMs(250);
        if (pane.scrollTop === prevTop) break;
      }
    }
    return false;
  }

  // ── Collect groups with unread badges from sidebar ───────────────────────────
  function getUnreadGroupsInSidebar() {
    const pane = getSidebarPane();
    if (!pane) return [];
    const seen = new Set();
    const result = [];
    for (const item of getSidebarItems(pane)) {
      if (!itemHasUnread(item)) continue;
      const n = norm(getItemName(item));
      if (!n) continue;
      const matched = CODE_WATCH_GROUPS.find(g => {
        const gn = norm(g);
        return gn === n || (n.length >= 8 && (n.includes(gn) || gn.includes(n)));
      });
      if (matched && !seen.has(matched)) {
        seen.add(matched);
        result.push(matched);
      }
    }
    return result;
  }

  // ── HC/CC text detection ─────────────────────────────────────────────────────
  function extractCodeRequest(text) {
    if (!text) return null;
    const lines = String(text).split(/\r?\n/);
    for (let i = lines.length - 1; i >= 0; i--) {
      const raw = lines[i].trim();
      if (!raw) continue;
      if (/if you want happiness code|kalsidini/i.test(raw)) continue;
      const cleaned = raw
        .replace(/\bRNA\d{12}\b/gi, ' ')
        .replace(/\b\d{10}\b/g, ' ')
        .replace(/\b\d{1,2}[/-]\d{1,2}[/-]\d{2,4}\b/g, ' ')
        .trim();
      if (!cleaned) continue;
      // Line that has a 4-5 digit code alongside keywords = technician already providing the code
      if (/\b\d{4,5}\b/.test(cleaned) && CODE_ANY_KW_RE.test(cleaned)) continue;
      if (CC_REQUEST_RE.test(cleaned)) return { request_type: 'CANCEL', snippet: raw.slice(0, 200) };
      if (HC_REQUEST_RE.test(cleaned)) return { request_type: 'HAPPINESS', snippet: raw.slice(0, 200) };
    }
    return null;
  }

  // ── Get current open chat name ───────────────────────────────────────────────
  function getChatName() {
    const header = document.querySelector('#main header');
    if (!header) return null;
    const lines = header.innerText.split('\n').map(s => s.trim()).filter(Boolean);
    const ignoreRe = /^(search|menu|attach|video|voice|call|more|profile|status|community|online|typing|click here)/i;
    for (const line of lines) {
      if (line.length >= 2 && !ignoreRe.test(line) && !line.includes('+91') && !line.includes('~') && !line.includes(',')) {
        return line;
      }
    }
    return lines[0] || null;
  }

  // ── Scan current open chat for HC/CC code requests ───────────────────────────
  async function scanCurrentChat(chatName) {
    const main = document.querySelector('#main');
    if (!main) return 0;

    const msgPanel =
      main.querySelector('[role="application"]') ||
      main.querySelector('[data-testid="conversation-panel-messages"]') ||
      main;

    const rows = Array.from(msgPanel.querySelectorAll('[role="row"]'));
    if (!rows.length) return 0;

    // Partition messages by RNA into {rna, lines[]}
    let currentRna = null;
    const partitions = [];
    let currentLines = [];

    for (const row of rows) {
      // Strip quoted-reply blocks so old quoted RNAs/keywords never re-trigger
      let text = '';
      if (row.querySelector('[data-testid="quoted-message"]')) {
        const clone = row.cloneNode(true);
        clone.querySelectorAll('[data-testid="quoted-message"]').forEach(q => q.remove());
        text = (clone.innerText || clone.textContent || '').trim();
      } else {
        text = (row.innerText || row.textContent || '').trim();
      }
      const rnaMatches = Array.from(text.matchAll(RNA_REGEX_G));
      if (rnaMatches.length > 0) {
        if (currentRna) partitions.push({ rna: currentRna, lines: currentLines });
        currentRna = rnaMatches[rnaMatches.length - 1][1].toUpperCase();
        currentLines = [text];
      } else if (currentRna) {
        currentLines.push(text);
      }
    }
    if (currentRna) partitions.push({ rna: currentRna, lines: currentLines });
    if (!partitions.length) return 0;

    let detected = 0;
    for (const { rna, lines } of partitions) {
      const text = lines.join('\n');
      const req = extractCodeRequest(text);
      if (!req) continue;

      const key = `core_req_${rna}_${req.request_type}`;
      if (seenCodes.has(key)) continue;

      try {
        const res = await gmPost(API_BASE + '/api/code-requests', {
          rna_no:       rna,
          request_type: req.request_type,
          group_name:   chatName,
          sender_text:  req.snippet,
        });
        seenCodes.add(key);
        trimSeen();
        if (res && res.created) {
          const type = req.request_type === 'CANCEL' ? 'CC' : 'HC';
          totalToday++;
          lastDetectMsg = `📲 ${type} → ${rna}`;
          updateHUD(lastDetectMsg, 'success');
          detected++;
        }
      } catch (e) {
        console.warn('[GSFS Core] Code request POST failed:', e.message);
        // Not marking seen — will retry next visit
      }
    }
    return detected;
  }

  // ── Build queue with smart priority ─────────────────────────────────────────
  // Unread groups that haven't been visited recently go to the front;
  // everything else follows alphabetical order.
  function buildInitialQueue() {
    const unread = getUnreadGroupsInSidebar();
    const now = Date.now();
    const front = unread.filter(g => now - (visitedAt[norm(g)] || 0) > COOLDOWN_MS);
    const rest  = CODE_WATCH_GROUPS.filter(g => !front.includes(g));
    return [...front, ...rest];
  }

  // Before each slot, promote any newly-unread groups that are still ahead in
  // the remaining queue (not yet visited this cycle).
  function promotePendingUnread(queue) {
    const unread = getUnreadGroupsInSidebar();
    const now = Date.now();
    for (const g of unread) {
      const normG = norm(g);
      const idx = queue.findIndex(q => norm(q) === normG);
      if (idx <= 0) continue; // already at front or not in remaining queue
      if (now - (visitedAt[normG] || 0) < COOLDOWN_MS) continue; // visited too recently
      queue.splice(idx, 1);
      queue.unshift(g);
    }
  }

  // ── Main rotation loop ────────────────────────────────────────────────────────
  async function runRotationLoop() {
    if (isBusy) return;
    isBusy = true;

    try {
      // Wait for WhatsApp Web to be ready
      while (!getSidebarPane() && rotationActive) await waitMs(1500);

      while (rotationActive) {
        rotationQueue = buildInitialQueue();
        slotIndex = 0;

        while (rotationQueue.length > 0 && rotationActive) {
          // Promote unread groups within remaining queue before each slot
          promotePendingUnread(rotationQueue);

          const group = rotationQueue.shift();
          currentGroup    = group;
          currentSlotStart = Date.now();
          slotIndex++;

          const normG = norm(group);
          const displayName = group.length > 30 ? group.slice(0, 30) + '…' : group;
          updateHUD(`🔍 ${displayName}`, 'info');
          updateProgress();

          const opened = await openGroupByName(group);
          if (!opened) {
            updateHUD(`⚠️ Not found: ${displayName}`, 'warning');
            await waitMs(800);
            continue;
          }

          await waitMs(LOAD_MS);
          if (!rotationActive) break;

          // Verify #main actually switched to the target group before scanning
          let chatName = getChatName() || '';
          if (norm(chatName) !== normG && !norm(chatName).includes(normG) && !normG.includes(norm(chatName))) {
            await waitMs(1000);
            chatName = getChatName() || '';
          }
          if (norm(chatName) === normG || norm(chatName).includes(normG) || normG.includes(norm(chatName))) {
            visitedAt[normG] = Date.now();
            await scanCurrentChat(chatName);
          } else {
            updateHUD(`⚠️ Chat switch mismatch (${chatName || 'unknown'})`, 'warning');
          }

          // Stay for the rest of the slot
          const elapsed = Date.now() - currentSlotStart;
          const remaining = SLOT_MS - elapsed;
          if (remaining > 50 && rotationActive) await waitMs(remaining);
        }
      }
    } catch (err) {
      console.error('[GSFS Core Watcher] Rotation loop error:', err);
      updateHUD(`❌ Loop error: ${err?.message || err}`, 'danger');
    } finally {
      isBusy        = false;
      currentGroup  = null;
      updateHUD('⏸ Rotation paused', 'warning');
      updateProgress();
    }
  }

  // ── HUD ───────────────────────────────────────────────────────────────────────
  let statusEl, progressEl, nextGroupEl, progressBarFillEl, expandBtn;
  let isExpanded = false;

  function updateHUD(text, type) {
    if (!statusEl) return;
    statusEl.textContent = text;
    const C = { success: '#34d399', danger: '#f87171', warning: '#fbbf24', info: '#38bdf8' };
    const color = C[type] || C.info;
    statusEl.style.color = color;
    const dot = document.getElementById('gsfs-core-dot');
    if (dot) { dot.style.background = color; dot.style.boxShadow = `0 0 6px ${color}`; }
  }

  function updateProgress() {
    const total = CODE_WATCH_GROUPS.length;
    const done  = slotIndex;
    const pct   = total > 0 ? Math.round((done / total) * 100) : 0;
    if (progressEl)        progressEl.textContent        = `${done} / ${total}`;
    if (progressBarFillEl) progressBarFillEl.style.width = `${pct}%`;
    if (nextGroupEl) {
      const next = rotationQueue[0];
      nextGroupEl.textContent = next
        ? `Next: ${next.length > 26 ? next.slice(0, 26) + '…' : next}`
        : (currentGroup ? 'Last slot' : '');
    }
  }

  function btnStyle(color) {
    const hex = color.slice(1);
    const r = parseInt(hex.slice(0, 2), 16);
    const g = parseInt(hex.slice(2, 4), 16);
    const b = parseInt(hex.slice(4, 6), 16);
    return (
      `background:rgba(${r},${g},${b},0.15);border:1px solid rgba(${r},${g},${b},0.35);` +
      `border-radius:9999px;color:${color};font-size:11px;font-weight:600;padding:5px 12px;cursor:pointer;` +
      `display:inline-flex;align-items:center;gap:4px;outline:none;transition:all 0.15s;`
    );
  }

  function injectHUD() {
    if (document.getElementById('gsfs-core-hud')) return;

    const glass  = 'background:rgba(14,20,32,0.85);-webkit-backdrop-filter:blur(32px) saturate(220%);backdrop-filter:blur(32px) saturate(220%);';
    const border = 'border:1px solid rgba(255,255,255,0.14);border-top:1px solid rgba(255,255,255,0.28);';
    const shadow = 'box-shadow:0 24px 50px -12px rgba(0,0,0,0.65),0 0 0 1px rgba(255,255,255,0.06) inset,0 1px 0 rgba(255,255,255,0.25) inset;';
    const font   = 'font-family:-apple-system,BlinkMacSystemFont,"SF Pro Text","Segoe UI",Roboto,sans-serif;';

    const root = document.createElement('div');
    root.id = 'gsfs-core-hud';
    root.style.cssText = `position:fixed;bottom:20px;left:20px;z-index:999999;${glass}${border}${shadow}${font}border-radius:18px;user-select:none;min-width:270px;transition:all 0.2s ease;`;

    // ── Collapsed bar ──────────────────────────────────────────────────────────
    const bar = document.createElement('div');
    bar.style.cssText = 'display:flex;align-items:center;gap:8px;padding:10px 14px;';

    // macOS traffic lights
    bar.innerHTML =
      '<div style="display:flex;gap:5px;align-items:center;flex-shrink:0;">' +
        '<div style="width:9px;height:9px;border-radius:50%;background:#ff5f56;box-shadow:0 0 5px rgba(255,95,86,.5);"></div>' +
        '<div style="width:9px;height:9px;border-radius:50%;background:#ffbd2e;box-shadow:0 0 5px rgba(255,189,46,.5);"></div>' +
        '<div style="width:9px;height:9px;border-radius:50%;background:#27c93f;box-shadow:0 0 5px rgba(39,201,63,.5);"></div>' +
      '</div>' +
      '<div id="gsfs-core-dot" style="width:6px;height:6px;border-radius:50%;background:#38bdf8;box-shadow:0 0 6px #38bdf8;flex-shrink:0;"></div>';

    statusEl = document.createElement('span');
    statusEl.style.cssText = 'font-size:11.5px;font-family:"SF Mono",Menlo,monospace;color:#38bdf8;font-weight:600;flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;';
    statusEl.textContent = 'Starting…';
    bar.appendChild(statusEl);

    progressEl = document.createElement('span');
    progressEl.style.cssText = 'font-size:10.5px;color:rgba(255,255,255,0.4);font-family:"SF Mono",Menlo,monospace;white-space:nowrap;flex-shrink:0;';
    progressEl.textContent = `0 / ${CODE_WATCH_GROUPS.length}`;
    bar.appendChild(progressEl);

    // Pause/Resume button (inline in bar)
    const pauseBtn = document.createElement('button');
    pauseBtn.style.cssText = 'background:none;border:none;cursor:pointer;font-size:14px;padding:2px 4px;line-height:1;outline:none;flex-shrink:0;transition:color 0.15s;';

    function syncPauseBtn() {
      pauseBtn.textContent = rotationActive ? '⏸' : '▶';
      pauseBtn.style.color = rotationActive ? '#fda4af' : '#6ee7b7';
      pauseBtn.title       = rotationActive ? 'Pause rotation' : 'Resume rotation';
    }
    syncPauseBtn();

    pauseBtn.onclick = () => {
      rotationActive = !rotationActive;
      storageSet(ACTIVE_KEY, rotationActive);
      syncPauseBtn();
      if (rotationActive && !isBusy) {
        updateHUD('▶ Resuming…', 'info');
        runRotationLoop();
      } else if (!rotationActive) {
        updateHUD('⏸ Paused', 'warning');
      }
    };
    bar.appendChild(pauseBtn);

    // Expand/collapse button
    expandBtn = document.createElement('button');
    expandBtn.style.cssText = 'background:none;border:none;cursor:pointer;font-size:11px;padding:2px 4px;color:rgba(255,255,255,0.4);outline:none;flex-shrink:0;transition:color 0.15s;';
    expandBtn.textContent = '▾';
    expandBtn.title = 'Expand details';
    expandBtn.onclick = () => {
      isExpanded = !isExpanded;
      panel.style.display = isExpanded ? 'block' : 'none';
      expandBtn.textContent = isExpanded ? '▴' : '▾';
    };
    bar.appendChild(expandBtn);

    root.appendChild(bar);

    // ── Expanded panel ─────────────────────────────────────────────────────────
    const panel = document.createElement('div');
    panel.id = 'gsfs-core-panel';
    panel.style.cssText = 'display:none;padding:0 14px 12px;border-top:1px solid rgba(255,255,255,0.08);';

    // Now / Next labels
    const nowEl = document.createElement('div');
    nowEl.id = 'gsfs-core-now';
    nowEl.style.cssText = 'font-size:11px;color:rgba(255,255,255,0.75);font-family:"SF Mono",Menlo,monospace;margin-top:10px;';
    nowEl.textContent = 'Now: —';
    panel.appendChild(nowEl);

    nextGroupEl = document.createElement('div');
    nextGroupEl.style.cssText = 'font-size:10.5px;color:rgba(255,255,255,0.4);font-family:"SF Mono",Menlo,monospace;margin-top:3px;';
    nextGroupEl.textContent = 'Next: —';
    panel.appendChild(nextGroupEl);

    // Progress bar
    const barWrap = document.createElement('div');
    barWrap.style.cssText = 'margin-top:9px;background:rgba(255,255,255,0.08);border-radius:9999px;height:3px;overflow:hidden;';
    progressBarFillEl = document.createElement('div');
    progressBarFillEl.style.cssText = 'height:100%;background:linear-gradient(90deg,#38bdf8,#818cf8);border-radius:9999px;width:0%;transition:width 0.4s ease;';
    barWrap.appendChild(progressBarFillEl);
    panel.appendChild(barWrap);

    // Last detect + daily count
    const detectRow = document.createElement('div');
    detectRow.style.cssText = 'display:flex;justify-content:space-between;align-items:center;margin-top:8px;';

    const lastDetectEl = document.createElement('div');
    lastDetectEl.id = 'gsfs-core-last';
    lastDetectEl.style.cssText = 'font-size:10.5px;color:rgba(255,255,255,0.35);font-family:"SF Mono",Menlo,monospace;flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;';
    lastDetectEl.textContent = 'No detections yet';

    const countEl = document.createElement('div');
    countEl.id = 'gsfs-core-count';
    countEl.style.cssText = 'font-size:10px;color:rgba(255,255,255,0.3);font-family:"SF Mono",Menlo,monospace;white-space:nowrap;margin-left:8px;flex-shrink:0;';
    countEl.textContent = '0 today';

    detectRow.appendChild(lastDetectEl);
    detectRow.appendChild(countEl);
    panel.appendChild(detectRow);

    // Action buttons
    const btnRow = document.createElement('div');
    btnRow.style.cssText = 'display:flex;gap:7px;margin-top:10px;';

    const scanNowBtn = document.createElement('button');
    scanNowBtn.style.cssText = btnStyle('#38bdf8');
    scanNowBtn.innerHTML = '<span>⚡</span><span>Scan Now</span>';
    scanNowBtn.title = 'Immediately scan current open chat for HC/CC requests';
    scanNowBtn.onclick = async () => {
      const name = getChatName();
      if (!name) { updateHUD('⚠️ No chat open', 'warning'); return; }
      updateHUD('⚡ Scanning…', 'info');
      const n = await scanCurrentChat(name);
      updateHUD(n > 0 ? lastDetectMsg : '✅ Nothing new', n > 0 ? 'success' : 'info');
    };
    btnRow.appendChild(scanNowBtn);

    panel.appendChild(btnRow);
    root.appendChild(panel);
    document.body.appendChild(root);

    // ── Ticker: countdown + live "now" label ──────────────────────────────────
    setInterval(() => {
      const nowD   = document.getElementById('gsfs-core-now');
      const countD = document.getElementById('gsfs-core-count');
      const lastD  = document.getElementById('gsfs-core-last');

      if (nowD) {
        if (currentGroup) {
          const rem = Math.max(0, Math.ceil((SLOT_MS - (Date.now() - currentSlotStart)) / 1000));
          const dn  = currentGroup.length > 26 ? currentGroup.slice(0, 26) + '…' : currentGroup;
          nowD.textContent = `Now: ${dn}  (${rem}s)`;
        } else {
          nowD.textContent = rotationActive ? 'Now: transitioning…' : 'Now: idle';
        }
      }
      if (countD) countD.textContent = `${totalToday} today`;
      if (lastD && lastDetectMsg) lastD.textContent = lastDetectMsg;

      updateProgress();
    }, 500);
  }

  // ── Init ─────────────────────────────────────────────────────────────────────
  function init() {
    injectHUD();
    if (rotationActive) {
      updateHUD('▶ Starting rotation…', 'info');
      runRotationLoop();
    } else {
      updateHUD('⏸ Paused — press ▶ to start', 'warning');
    }
    console.log('[GSFS Core v1.0.0] Initialized — group rotation + HC/CC detection active');
  }

  if (typeof document !== 'undefined') {
    if (document.body) init();
    else document.addEventListener('DOMContentLoaded', init);
  }
})(typeof window !== 'undefined' ? window : globalThis);
