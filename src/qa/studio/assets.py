"""The one script of the AI QA engineer's pages, served as /static/app.js.

What it does: it asks the hub for news while a project is read or a run works (and
updates the page), it makes the test case sheet work like a spreadsheet (select a
cell, arrow keys, Enter or a double click to edit, Esc to cancel), it filters the
sheet, and it asks before a delete. Text from the server is always put in with
textContent, never as HTML.
"""

APP_JS = r"""
(function () {
  'use strict';
  const $ = (s, root) => (root || document).querySelector(s);
  const $$ = (s, root) => Array.from((root || document).querySelectorAll(s));
  const csrf = () => { const m = $('meta[name="csrf"]'); return m ? m.content : ''; };
  const post = (url, data) => fetch(url, { method: 'POST', credentials: 'same-origin',
    headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
    body: new URLSearchParams(Object.assign({ csrf: csrf() }, data)).toString() })
    .then(r => r.json().catch(() => ({ ok: false, error: 'The hub gave no answer.' })));
  const time = (iso) => { const d = new Date(iso); return isNaN(d) ? '' : d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' }); };

  // Fixed icons of this file for each kind of news (never built from data).
  const svg = (d) => '<svg class="ic" viewBox="0 0 24 24" aria-hidden="true">' + d + '</svg>';
  const ICONS = {
    explore: svg('<circle cx="11" cy="11" r="6.5"/><path d="m20 20-4.2-4.2"/>'),
    plan: svg('<path d="M12 3.5 13.8 8.7 19 10.5l-5.2 1.8L12 17.5l-1.8-5.2L5 10.5l5.2-1.8z"/>'),
    start: svg('<path d="M8 5.5v13l10.5-6.5z" fill="currentColor" stroke="none"/>'),
    case: svg('<path d="M5.5 3.5 19 10l-6 2-2.2 6.3z"/>'),
    retry: svg('<path d="M19.5 11A7.5 7.5 0 1 0 17.3 16.3"/><path d="M19.5 4.5V11H13"/>'),
    flaky: svg('<path d="M19.5 11A7.5 7.5 0 1 0 17.3 16.3"/><path d="M19.5 4.5V11H13"/>'),
    pass: svg('<path d="m5 12.5 4.5 4.5L19 7.5"/>'),
    done: svg('<path d="m5 12.5 4.5 4.5L19 7.5"/>'),
    ready: svg('<path d="m5 12.5 4.5 4.5L19 7.5"/>'),
    bug: svg('<rect x="8" y="7" width="8" height="12.5" rx="4"/><path d="M12 11v8.5M4 12.5h4M16 12.5h4M5 18l3-1.6M19 18l-3-1.6"/>'),
    fail: svg('<path d="M6.5 6.5l11 11M17.5 6.5l-11 11"/>'),
    stop: svg('<rect x="6.5" y="6.5" width="11" height="11" rx="2"/>'),
  };

  function addEvents(list, events) {
    for (const e of events) {
      const li = document.createElement('li');
      li.className = e.kind;
      const b = document.createElement('span'); b.className = 'bubble'; b.innerHTML = ICONS[e.kind] || ICONS.case;
      const s = document.createElement('span'); s.textContent = e.text;
      const t = document.createElement('time'); t.textContent = time(e.at);
      li.append(b, s, t); list.append(li);
    }
    if (events.length) list.scrollTop = list.scrollHeight;
  }

  // A project that is being read and planned.
  function feed(box) {
    const list = $('ol.feed', box); let after = 0;
    const tick = () => fetch(box.dataset.feed + '?after=' + after, { credentials: 'same-origin' }).then(r => r.json()).then(d => {
      addEvents(list, d.events); if (d.events.length) after = d.events[d.events.length - 1].id;
      const state = $('[data-state]', box); if (state) { state.textContent = d.note || d.state; }
      if (d.state === 'ready' || d.state === 'failed') { setTimeout(() => location.reload(), 900); return; }
      setTimeout(tick, 1500);
    }).catch(() => setTimeout(tick, 4000));
    tick();
  }

  // A run that is working: the screen of the test browser or test machine, live.
  function live(box) {
    const list = $('ol.feed', box); let after = 0; let picture = ''; let frame = 0; let point = 0; let loading = false; let hide = 0;
    const img = $('img[data-shot]', box); const none = $('[data-noshot]', box); const cursor = $('[data-cursor]', box);
    const frameUrl = box.dataset.live.replace(/live$/, 'frame.jpg');
    // The next picture is loaded first and then shown, so the screen never flickers.
    const show = (src) => {
      if (!img || loading) return;
      loading = true;
      const next = new Image();
      next.onload = () => { img.src = next.src; img.hidden = false; if (none) none.hidden = true; loading = false; };
      next.onerror = () => { loading = false; };
      next.src = src;
    };
    const steps = (items) => {
      const ol = $('[data-casesteps]', box); if (!ol) return;
      ol.textContent = '';
      for (const s of items || []) {
        const li = document.createElement('li'); li.className = s.state;
        const span = document.createElement('span'); span.textContent = s.text; li.append(span); ol.append(li);
      }
    };
    const tick = () => fetch(box.dataset.live + '?after=' + after, { credentials: 'same-origin' }).then(r => r.json()).then(d => {
      addEvents(list, d.events); if (d.events.length) after = d.events[d.events.length - 1].id;
      for (const k of ['passed', 'failed', 'skipped', 'done', 'total']) { const n = $('[data-count="' + k + '"]', box); if (n) n.textContent = d.counts[k]; }
      const bar = $('progress', box); if (bar) { bar.max = d.counts.total || 1; bar.value = d.counts.done; }
      const now = $('[data-now]', box); if (now) now.textContent = d.now || 'Starting…';
      const current = $('[data-current]', box); if (current) current.textContent = d.now || '';
      steps(d.steps);
      const doing = $('[data-action]', box); if (doing) doing.textContent = d.doing || '';
      const step = $('[data-step]', box); if (step) step.textContent = d.step || '';
      const address = $('[data-address]', box); if (address && d.url) address.textContent = d.url;
      const device = $('[data-device]', box);
      if (device && ['desktop', 'tablet', 'phone', 'android'].includes(d.device)) device.className = 'device ' + d.device;
      if (d.frame && d.frame !== frame) { frame = d.frame; show(frameUrl + '?f=' + frame); }
      else if (!d.frame && d.picture && d.picture !== picture) { picture = d.picture; show(d.picture); }
      if (cursor && d.point_seq !== undefined && d.point_seq !== point) {
        point = d.point_seq; clearTimeout(hide);
        if (d.point) {
          cursor.style.left = (d.point[0] * 100) + '%'; cursor.style.top = (d.point[1] * 100) + '%'; cursor.hidden = false;
          hide = setTimeout(() => { cursor.hidden = true; }, 1800);
        } else { cursor.hidden = true; }
      }
      if (['done', 'stopped', 'failed'].includes(d.state)) { setTimeout(() => location.reload(), 1200); return; }
      setTimeout(tick, 450);
    }).catch(() => setTimeout(tick, 3000));
    tick();
  }

  // The sheet of test cases.
  function sheet(table) {
    let sel = null;
    const select = (td) => { if (sel) sel.classList.remove('sel'); sel = td; if (td) { td.classList.add('sel'); td.scrollIntoView({ block: 'nearest', inline: 'nearest' }); } };
    const cellAt = (td, dr, dc) => {
      const rows = $$('tbody tr', table).filter(r => !r.hidden);
      const r = rows.indexOf(td.parentElement) + dr; if (r < 0 || r >= rows.length) return null;
      const cells = Array.from(rows[r].cells); const c = Math.min(cells.length - 1, Math.max(1, td.cellIndex + dc)); return cells[c];
    };
    const edit = (td) => {
      if (!td || !td.dataset.edit || td.isContentEditable) return;
      const old = td.textContent; td.contentEditable = 'true'; td.focus();
      const range = document.createRange(); range.selectNodeContents(td); const s = getSelection(); s.removeAllRanges(); s.addRange(range);
      const done = (keep) => {
        td.contentEditable = 'false'; td.removeEventListener('blur', onBlur); td.removeEventListener('keydown', onKey);
        const value = td.textContent.trim();
        if (!keep || value === old.trim()) { td.textContent = old; return; }
        post('/api/case/' + td.parentElement.dataset.case, { field: td.dataset.edit, value: value }).then(d => {
          if (!d.ok) { td.textContent = old; alert(d.error || 'It was not saved.'); } else { td.textContent = d.value; }
        });
      };
      const onBlur = () => done(true);
      const onKey = (e) => { if (e.key === 'Enter') { e.preventDefault(); done(true); select(td); } if (e.key === 'Escape') { e.preventDefault(); done(false); select(td); } };
      td.addEventListener('blur', onBlur); td.addEventListener('keydown', onKey);
    };
    table.addEventListener('click', (e) => { const td = e.target.closest('td'); if (td && td.cellIndex > 0 && !e.target.closest('a, input')) select(td); });
    table.addEventListener('dblclick', (e) => { const td = e.target.closest('td'); if (td) edit(td); });
    document.addEventListener('keydown', (e) => {
      if (!sel || document.activeElement && (document.activeElement.isContentEditable || /INPUT|SELECT|TEXTAREA/.test(document.activeElement.tagName))) return;
      const moves = { ArrowUp: [-1, 0], ArrowDown: [1, 0], ArrowLeft: [0, -1], ArrowRight: [0, 1] };
      if (moves[e.key]) { e.preventDefault(); const next = cellAt(sel, moves[e.key][0], moves[e.key][1]); if (next) select(next); }
      else if (e.key === 'Enter' || e.key === 'F2') { e.preventDefault(); edit(sel); }
    });
    table.addEventListener('change', (e) => {
      const box = e.target.closest('input[data-enable]'); if (!box) return;
      const row = box.closest('tr');
      post('/api/case/' + row.dataset.case, { field: 'enabled', value: box.checked ? '1' : '0' }).then(d => {
        if (d.ok) row.classList.toggle('off', !box.checked); else { box.checked = !box.checked; alert(d.error || 'It was not saved.'); }
      });
    });
    const find = $('[data-find]'), feature = $('[data-feature]'), shown = $('[data-shown]');
    const filter = () => {
      const q = (find && find.value || '').toLowerCase(), f = feature ? feature.value : ''; let n = 0;
      for (const row of $$('tbody tr', table)) {
        const hit = (!q || row.textContent.toLowerCase().includes(q)) && (!f || row.dataset.feature === f);
        row.hidden = !hit; if (hit) n++;
      }
      if (shown) shown.textContent = n;
    };
    if (find) find.addEventListener('input', filter);
    if (feature) feature.addEventListener('change', filter);
  }

  document.addEventListener('submit', (e) => { const f = e.target.closest('form[data-confirm]'); if (f && !confirm(f.dataset.confirm)) e.preventDefault(); });
  document.addEventListener('click', (e) => { if (e.target.closest('[data-print]')) { e.preventDefault(); window.print(); } });
  const start = () => {
    $$('[data-feed]').forEach(feed);
    $$('[data-live]').forEach(live);
    $$('table.sheet').forEach(sheet);
  };
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start); else start();
})();
"""
