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

  function addEvents(list, events) {
    for (const e of events) {
      const li = document.createElement('li');
      li.className = e.kind;
      const t = document.createElement('time'); t.textContent = time(e.at);
      const s = document.createElement('span'); s.textContent = e.text;
      li.append(t, s); list.append(li);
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

  // A run that is working.
  function live(box) {
    const list = $('ol.feed', box); let after = 0; let picture = '';
    const tick = () => fetch(box.dataset.live + '?after=' + after, { credentials: 'same-origin' }).then(r => r.json()).then(d => {
      addEvents(list, d.events); if (d.events.length) after = d.events[d.events.length - 1].id;
      for (const k of ['passed', 'failed', 'skipped', 'done', 'total']) { const n = $('[data-count="' + k + '"]', box); if (n) n.textContent = d.counts[k]; }
      const bar = $('progress', box); if (bar) { bar.max = d.counts.total || 1; bar.value = d.counts.done; }
      const now = $('[data-now]', box); if (now) now.textContent = d.now || 'Starting…';
      const step = $('[data-step]', box); if (step) step.textContent = d.step || '';
      if (d.picture && d.picture !== picture) { picture = d.picture; const img = $('img[data-shot]', box);
        if (img) { img.src = d.picture; img.hidden = false; const none = $('[data-noshot]', box); if (none) none.hidden = true; } }
      if (['done', 'stopped', 'failed'].includes(d.state)) { setTimeout(() => location.reload(), 1200); return; }
      setTimeout(tick, 1200);
    }).catch(() => setTimeout(tick, 4000));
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
