/* The workbook grid. The server holds the workbook and calculates it; the grid draws one sheet at a time and
   sends what is typed. Nothing is calculated or changed in the browser. */
(() => {
  const screen = window.caseScreen;
  if (!screen) return;
  const { url, request, json, say, esc, ask, showDialog, ensurePerson, showMeta, state } = screen;
  const $ = key => document.getElementById(key);
  const box = $('grid-box'), editor = $('cell-editor'), bar = $('formula-text'), menu = $('row-menu'), dialog = $('screen-dialog');
  const COLOURS = { input: '#FFFCEB', changed: '#E6DAF5', attention: '#F9D6D6' };
  const sheets = new Map(), places = new Map(), back = [];
  let api, active = '', row = 1, col = 1, range = null, detail = null, editing = null, drawing = false, seen = 0, queue = Promise.resolve();

  const letters = n => { let out = ''; for (; n; n = Math.floor((n - 1) / 26)) out = String.fromCharCode(65 + (n - 1) % 26) + out; return out; };
  const position = ref => { const m = /^([A-Z]+)(\d+)$/.exec(ref); return [Number(m[2]), [...m[1]].reduce((n, ch) => n * 26 + ch.charCodeAt(0) - 64, 0)]; };
  const record = (r = row, c = col) => sheets.get(active)?.cells[r]?.[c] || {};
  const sheet = () => api.getActiveWorkbook().getActiveSheet();

  // ---------------------------------------------------------------------------------------------- drawing
  const styleOf = (data, cell) => {
    const look = cell.att ? 'attention' : cell.ch ? 'changed' : cell.k === 'input' ? 'input' : '';
    const key = `${cell.s ?? 'x'}${look[0] || ''}${cell.nc ? 'n' : ''}`;
    if (!data.drawn[key]) {
      const style = { ...(data.styles[cell.s] || { ff: 'Calibri', fs: 11, vt: 3 }) };
      if (look) style.bg = { rgb: COLOURS[look] };
      if (cell.nc) { style.cl = { rgb: '#8A8385' }; style.ht = 3; }
      if (look && style.cl && /^#F[0-9A-F]F[0-9A-F]F[0-9A-F]$/i.test(style.cl.rgb)) style.cl = { rgb: '#231F20' };
      data.drawn[key] = style;
    }
    return key;
  };
  const drawn = (data, cell) => {
    const out = { s: styleOf(data, cell) };
    if (cell.v !== undefined) { out.v = typeof cell.v === 'boolean' ? (cell.v ? 'TRUE' : 'FALSE') : cell.v; out.t = typeof out.v === 'number' ? 2 : 1; }
    return out;
  };
  const snapshot = data => {
    data.drawn = {};
    const cellData = {}, rowData = {}, columnData = {};
    for (const [r, cells] of Object.entries(data.cells)) {
      const line = cellData[r - 1] = {};
      for (const [c, cell] of Object.entries(cells)) line[c - 1] = drawn(data, cell);
    }
    for (const [r, h] of Object.entries(data.heights)) rowData[r - 1] = { h, ia: 0 };
    for (const r of data.hidden) rowData[r - 1] = { ...(rowData[r - 1] || {}), hd: 1 };
    for (const [c, w] of Object.entries(data.widths)) columnData[c - 1] = w ? { w } : { hd: 1 };
    const freeze = data.freeze && (data.freeze[0] || data.freeze[1]) && data.freeze[0] < 30
      ? { ySplit: data.freeze[0], xSplit: data.freeze[1], startRow: data.freeze[0], startColumn: data.freeze[1] }
      : { ySplit: 0, xSplit: 0, startRow: -1, startColumn: -1 };
    return { id: 'sheet', name: data.name, cellData, rowData, columnData, freeze, rowCount: Math.max(data.rows, 60),
      columnCount: Math.max(data.cols, 18), defaultColumnWidth: data.default_width, defaultRowHeight: 20,
      showGridlines: data.gridlines ? 1 : 0,
      mergeData: data.merges.map(m => ({ startRow: m[0] - 1, startColumn: m[1] - 1, endRow: m[2] - 1, endColumn: m[3] - 1 })) };
  };
  const start = () => {
    const U = window.UniverGrid, L = U.LocaleType.EN_US;
    api = U.createUniver({ locale: L, locales: { [L]: U.mergeLocales(U.en) }, presets: [U.UniverSheetsCorePreset({
      container: 'grid', header: false, toolbar: false, formulaBar: false, footer: false, contextMenu: false })] }).univerAPI;
    api.addEvent(api.Event.BeforeSheetEditStart, info => { info.cancel = true; });
    api.addEvent(api.Event.SelectionChanged, info => { if (!drawing && info.selections?.[0]) selected(info.selections[0]); });
    api.addEvent(api.Event.BeforeCommandExecute, info => {
      if (!drawing && /clear-selection|delete|insert|remove|cut|paste|auto-fill|fill|move-range|move-rows|move-cols|bold|italic|underline|strike|set-style|merge|univer\.command\.(undo|redo)/i.test(info.id)) info.cancel = true;
    });
  };
  const draw = data => {
    drawing = true;
    try {
      const old = api.getActiveWorkbook(); if (old) api.disposeUnit(old.getId());
      const one = snapshot(data);
      api.createWorkbook({ id: `book-${++seen}`, name: 'book', sheetOrder: ['sheet'], sheets: { sheet: one }, styles: data.drawn });
    } finally { drawing = false; }
  };
  const load = async name => {
    if (!sheets.has(name)) sheets.set(name, await request(`/sheet/${encodeURIComponent(name)}`));
    return sheets.get(name);
  };
  const go = async (name, ref, remember = true) => {
    closeEditor(); menu.hidden = true;
    try {
      const changing = name !== active;
      const data = await load(name);
      if (active) { if (remember) { back.push([active, `${letters(col)}${row}`]); if (back.length > 100) back.shift(); } places.set(active, `${letters(col)}${row}`); }
      if (changing || !api.getActiveWorkbook()) {
        active = name; draw(data);
        document.querySelectorAll('#sheet-tabs button').forEach(b => b.setAttribute('aria-selected', String(b.dataset.sheet === name)));
        document.querySelector('#sheet-tabs [aria-selected=true]')?.scrollIntoView({ block: 'nearest', inline: 'nearest' });
      }
      select(ref || places.get(name) || 'A1', !!ref);
      say('');
    } catch (error) { say(error.message); }
  };
  const select = (ref, scroll = false) => {
    const [r, c] = position(ref);
    const target = sheet().getRange(r - 1, c - 1);
    if (scroll) { try { sheet().scrollToCell(Math.max(0, r - 8), Math.max(0, c - 5)); } catch (_) { /* already in view */ } }
    target.activate();
    selected({ startRow: r - 1, endRow: r - 1, startColumn: c - 1, endColumn: c - 1 });
    focusGrid();
  };
  const focusGrid = () => { if (document.activeElement && document.activeElement !== document.body && !box.contains(document.activeElement)) document.activeElement.blur(); };

  // ---------------------------------------------------------------------------------------------- the selected cell
  const text = value => typeof value === 'number' ? value.toLocaleString('en-US', { maximumFractionDigits: 2 }) : String(value);
  const stats = () => {
    const out = $('selection-stats'); out.textContent = '';
    if (!range || (range.startRow === range.endRow && range.startColumn === range.endColumn)) return;
    const found = [];
    for (const [r, cells] of Object.entries(sheets.get(active).cells)) {
      if (r - 1 < range.startRow || r - 1 > range.endRow) continue;
      for (const [c, cell] of Object.entries(cells)) if (c - 1 >= range.startColumn && c - 1 <= range.endColumn && typeof cell.v === 'number') found.push(cell.v);
    }
    if (found.length) { const sum = found.reduce((a, b) => a + b, 0); out.textContent = `Average ${text(sum / found.length)} · Count ${found.length} · Sum ${text(sum)}`; }
  };
  const selected = picked => {
    range = picked; const r = picked.startRow + 1, c = picked.startColumn + 1;
    stats();
    if (r === row && c === col && detail?.sheet === active) return;
    row = r; col = c; detail = null;
    const cell = record(), ref = `${letters(c)}${r}`;
    $('cell-name').textContent = ref;
    bar.value = cell.f || (cell.nc ? '' : cell.v ?? ''); bar.readOnly = cell.k !== 'input';
    $('cell-source').textContent = ''; $('cell-first').textContent = '';
    $('cell-lock').textContent = cell.k === 'input' || cell.v === undefined ? '' : 'Locked';
    $('row-actions').hidden = !sheets.get(active)?.rows_allowed;
    document.querySelector('[data-action=trace]').hidden = !cell.f;
    clearTimeout(selected.timer); selected.timer = setTimeout(() => describe(active, r, c).catch(() => {}), 120);
  };
  const describe = async (name, r, c) => {
    const got = await request(`/cell?sheet=${encodeURIComponent(name)}&row=${r}&col=${c}`);
    if (name !== active || r !== row || c !== col) return got;
    detail = { ...got, sheet: name };
    if (!got.formula && !editing) bar.value = got.text;
    const source = $('cell-source');
    source.innerHTML = got.source ? (got.source.href ? `<a href="${esc(got.source.href)}" target="_blank">${esc(got.source.text)}</a>` : esc(got.source.text)) : '';
    $('cell-first').textContent = got.first ? `First build: ${got.first}` : '';
    return got;
  };
  const follow = async () => {
    const got = detail?.sheet === active && detail.cell === `${letters(col)}${row}` ? detail : await describe(active, row, col);
    if (got?.goto) await go(got.goto[0], got.goto[1]);
  };
  const goBack = () => { const last = back.pop(); if (last) go(last[0], last[1], false); };

  // ---------------------------------------------------------------------------------------------- saving
  const take = body => {
    showMeta(body);
    if (body.reload) { const ref = `${letters(col)}${row}`, here = active; sheets.clear(); places.clear(); active = ''; return go(here, ref, false); }
    for (const [name, rows] of Object.entries(body.cells || {})) {
      const data = sheets.get(name); if (!data) continue;
      for (const [r, cells] of Object.entries(rows)) for (const [c, cell] of Object.entries(cells)) {
        const old = data.cells[r]?.[c]; (data.cells[r] ||= {})[c] = { ...cell, s: old?.s };
        if (cell.v === null) delete data.cells[r][c].v;
      }
    }
    if (body.cells?.[active]) redraw(body.cells[active]);
    detail = null; describe(active, row, col).catch(() => {});
  };
  const redraw = rows => {
    const data = sheets.get(active), target = sheet();
    drawing = true;
    try {
      for (const [r, cells] of Object.entries(rows)) for (const c of Object.keys(cells)) {
        const cell = data.cells[r][c], key = styleOf(data, cell), out = drawn(data, cell);
        target.getRange(r - 1, c - 1).setValue({ v: out.v ?? null, t: out.t, s: data.drawn[key], f: null, p: null });
      }
    } finally { drawing = false; }
  };
  const post = (path, body) => {
    queue = queue.catch(() => {}).then(async () => {
      try { await ensurePerson(); await take(await request(path, json(body))); say(''); return true; }
      catch (error) { say(error.message); detail = null; describe(active, row, col).catch(() => {}); return false; }
    });
    return queue;
  };
  const save = (value, r = row, c = col) => post('/edit', { sheet: active, cell: `${letters(c)}${r}`, value });

  // ---------------------------------------------------------------------------------------------- typing
  const move = (down, right) => select(`${letters(Math.max(1, col + right))}${Math.max(1, row + down)}`);
  const openEditor = async typed => {
    if (record().k !== 'input' && !(sheets.get(active).added || []).includes(row)) {
      if (record().v !== undefined) say('This cell is locked.');
      return;
    }
    if (state().readOnly) { say(`Being edited by ${state().meta.editor}.`); return; }
    const known = detail?.sheet === active && detail.cell === `${letters(col)}${row}`;
    const at = { row, col };
    const cellInfo = typed === undefined || active === 'Master Data' ? (known ? detail : await describe(active, row, col)) : null;
    if (cellInfo?.options) return chooseLine(cellInfo.options);
    if (at.row !== row || at.col !== col) return;
    const rect = sheet().getRange(row - 1, col - 1).getCellRect(), home = box.getBoundingClientRect();
    Object.assign(editor.style, { left: `${rect.left - home.left}px`, top: `${rect.top - home.top}px`,
      width: `${Math.max(rect.width, 90)}px`, height: `${Math.max(rect.height, 22)}px` });
    editing = at; editor.hidden = false;
    editor.value = typed ?? (cellInfo.formula || (cellInfo.text === 'Not calculated' ? '' : cellInfo.text) || '');
    editor.focus(); if (typed === undefined) editor.setSelectionRange(editor.value.length, editor.value.length);
    editor.dataset.was = typed === undefined ? editor.value : '\u0000';
  };
  const closeEditor = keepValue => {
    if (!editing) return;
    const at = editing, value = editor.value, changed = value !== editor.dataset.was;
    editing = null; editor.hidden = true;
    if (keepValue && changed) save(value, at.row, at.col);
  };
  const chooseLine = options => {
    showDialog('FSA line', `<input id="line-search" type="search" placeholder="Search" aria-label="Search lines"><div class="line-options"><button type="button" data-line="">None</button>${options.map(o => `<button type="button" data-line="${esc(o)}">${esc(o)}</button>`).join('')}</div>`);
    const search = $('line-search'), buttons = [...dialog.querySelectorAll('[data-line]')];
    search.focus();
    search.addEventListener('input', () => buttons.forEach(b => { b.hidden = !b.textContent.toLowerCase().includes(search.value.toLowerCase()); }));
    search.addEventListener('keydown', event => { if (event.key === 'Enter') { event.preventDefault(); buttons.find(b => !b.hidden)?.click(); } });
    buttons.forEach(b => b.addEventListener('click', () => { dialog.close(); save(b.dataset.line); }));
  };
  editor.addEventListener('keydown', event => {
    event.stopPropagation();
    if (event.key === 'Escape') { editing = null; editor.hidden = true; }
    else if (event.key === 'Enter') { event.preventDefault(); closeEditor(true); move(event.shiftKey ? -1 : 1, 0); }
    else if (event.key === 'Tab') { event.preventDefault(); closeEditor(true); move(0, event.shiftKey ? -1 : 1); }
  });
  editor.addEventListener('blur', () => closeEditor(true));
  bar.addEventListener('keydown', event => {
    if (event.key === 'Enter' && !bar.readOnly) { event.preventDefault(); save(bar.value); bar.blur(); }
    if (event.key === 'Escape') { bar.blur(); detail = null; describe(active, row, col).catch(() => {}); }
  });
  const clear = async () => {
    for (let r = range.startRow + 1; r <= Math.min(range.endRow + 1, range.startRow + 200); r++)
      for (let c = range.startColumn + 1; c <= range.endColumn + 1; c++)
        if (record(r, c).k === 'input' && record(r, c).v !== undefined) await save('', r, c);
  };
  const paste = async raw => {
    const lines = raw.replace(/\r/g, '').replace(/\n$/, '').split('\n').map(line => line.split('\t'));
    const top = row, left = col; let skipped = 0;
    for (let r = 0; r < Math.min(lines.length, 200); r++) for (let c = 0; c < lines[r].length; c++) {
      if (record(top + r, left + c).k === 'input' || sheets.get(active).added.includes(top + r)) await save(lines[r][c], top + r, left + c);
      else skipped++;
    }
    if (skipped) say(`${skipped} locked cell${skipped === 1 ? '' : 's'} not changed.`);
  };

  // ---------------------------------------------------------------------------------------------- rows
  const openMenu = (x, y) => {
    const data = sheets.get(active), parts = [];
    if (data.rows_allowed) parts.push(['above', 'Insert row above'], ['below', 'Insert row below']);
    if (data.rows_allowed && /^FSA/.test(active)) parts.push(['line', 'Add FSA line here']);
    if (data.added.includes(row)) parts.push(['delete', 'Delete row']);
    if (!parts.length) return;
    menu.innerHTML = parts.map(([key, label]) => `<button type="button" role="menuitem" data-row-menu="${key}">${label}</button>`).join('');
    menu.hidden = false;
    menu.style.left = `${Math.min(x, box.clientWidth - 190)}px`; menu.style.top = `${Math.min(y, box.clientHeight - 130)}px`;
  };
  menu.addEventListener('click', async event => {
    const key = event.target.dataset.rowMenu; if (!key) return;
    menu.hidden = true; const at = row;
    if (key === 'line') { const name = await ask('Add FSA line', 'Line name'); if (name) post('/fsa-line', { sheet: active, before: at, name }); }
    else if (key === 'delete') post('/rows', { type: 'delete_rows', sheet: active, before: at, count: 1 });
    else post('/rows', { sheet: active, before: key === 'above' ? at : at + 1, count: 1 });
  });
  box.addEventListener('contextmenu', event => {
    event.preventDefault(); event.stopPropagation();
    const home = box.getBoundingClientRect(); setTimeout(() => openMenu(event.clientX - home.left, event.clientY - home.top), 60);
  }, true);
  document.addEventListener('pointerdown', event => { if (!menu.contains(event.target)) menu.hidden = true; }, true);
  box.addEventListener('dblclick', event => { if (event.target !== editor) openEditor(); });

  // ---------------------------------------------------------------------------------------------- keys, as in Excel
  const typingElsewhere = () => {
    const now = document.activeElement;
    return dialog.open || now === editor || now === bar || (now && /INPUT|TEXTAREA|SELECT/.test(now.tagName) && !box.contains(now));
  };
  window.addEventListener('keydown', event => {
    if (event.key === 'F5' && !dialog.open) { event.preventDefault(); event.stopImmediatePropagation(); goBack(); return; }
    if (typingElsewhere()) return;
    const ctrl = event.ctrlKey || event.metaKey, key = event.key.toLowerCase();
    const run = work => { event.preventDefault(); event.stopImmediatePropagation(); work(); };
    if (ctrl && (event.key === '[' || event.code === 'BracketLeft')) return run(follow);
    if (ctrl && key === 'z') return run(() => post(event.shiftKey ? '/redo' : '/undo'));
    if (ctrl && key === 'y') return run(() => post('/redo'));
    if (ctrl && (event.key === 'PageDown' || event.key === 'PageUp')) return run(() => {
      const tabs = [...document.querySelectorAll('#sheet-tabs button')], at = tabs.findIndex(t => t.dataset.sheet === active);
      const next = tabs[at + (event.key === 'PageDown' ? 1 : -1)]; if (next) go(next.dataset.sheet, null, false);
    });
    if (ctrl || event.altKey) return;
    if (event.key === 'F2') return run(() => openEditor());
    if (event.key === 'Delete' || event.key === 'Backspace') return run(clear);
    if (event.key.length === 1) return run(() => openEditor(event.key));
  }, true);
  document.addEventListener('paste', event => {
    if (typingElsewhere()) return;
    event.preventDefault(); event.stopImmediatePropagation(); paste(event.clipboardData.getData('text/plain'));
  }, true);

  const find = async (name, words) => {
    try {
      const data = await load(name), wanted = new RegExp(`\\b(${words})\\b`, 'i');
      const at = Object.keys(data.cells).map(Number).sort((a, b) => a - b).find(r => typeof data.cells[r][2]?.v === 'string' && wanted.test(data.cells[r][2].v));
      const filled = at ? Object.keys(data.cells[at]).map(Number).filter(c => c > 2 && c <= 8 && typeof data.cells[at][c].v === 'number' && data.cells[at][c].v) : [];
      await go(name, at ? `${letters(filled.length ? Math.max(...filled) : 3)}${at}` : null);
    } catch (error) { say(error.message); }
  };
  document.addEventListener('click', event => {
    const button = event.target.closest('[data-find]'); if (button) find(button.dataset.findSheet, button.dataset.find);
  });

  // ---------------------------------------------------------------------------------------------- opening
  window.caseGrid = {
    go,
    action: name => ({ undo: () => post('/undo'), redo: () => post('/redo'), trace: follow,
      'row-actions': () => openMenu(60, 30) })[name]?.(),
    book: () => api,
  };
  (async () => {
    const wait = document.createElement('div'); wait.className = 'grid-wait'; wait.textContent = 'Opening the workbook…'; box.append(wait);
    try {
      let meta = await request('');
      $('sheet-tabs').replaceChildren(...meta.tabs.map(tab => {
        const b = document.createElement('button');
        b.type = 'button'; b.dataset.sheet = tab.name; b.textContent = tab.name; b.setAttribute('role', 'tab');
        b.addEventListener('click', () => go(tab.name)); return b;
      }));
      start(); showMeta(meta);
      const wanted = decodeURIComponent(location.hash.slice(1)).match(/^(.+)!([A-Z]+\d+)$/);
      wait.remove();
      await go(wanted?.[1] || (meta.tabs.find(t => t.name === 'Summary') || meta.tabs[0]).name, wanted?.[2], false);
      let running = meta.running;
      if (running) say('New client files are being read.');
      window.setInterval(async () => {
        if (document.hidden || editing) return;
        try {
          const now = await request('');
          if (running && !now.running) say('');
          const moved = now.base !== meta.base || (now.editor && now.count !== state().meta.count);
          running = now.running; meta = now; showMeta(now);
          if (moved) { const here = active, ref = `${letters(col)}${row}`; sheets.clear(); active = ''; await go(here, ref, false); }
        } catch (_) { /* tried again on the next tick */ }
      }, 8000);
    } catch (error) { wait.remove(); say(error.message); }
  })();
})();
