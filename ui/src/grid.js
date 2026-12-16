/* The workbook grid. The server holds the workbook and calculates it; the grid draws one sheet at a time and
   sends what is typed. Nothing is calculated or changed in the browser. React draws everything around it and is
   told what happens through `on`. */
import { json } from './api.js';

const COLOURS = { input: '#FFFCEB', changed: '#E6DAF5', attention: '#F9D6D6' };
const last = new Map();                                 // case -> where the user was, for the next time it is opened
export const letters = n => { let out = ''; for (; n; n = Math.floor((n - 1) / 26)) out = String.fromCharCode(65 + (n - 1) % 26) + out; return out; };
const position = ref => { const m = /^([A-Z]+)(\d+)$/.exec(ref); return [Number(m[2]), [...m[1]].reduce((n, ch) => n * 26 + ch.charCodeAt(0) - 64, 0)]; };
const text = value => typeof value === 'number' ? value.toLocaleString('en-US', { maximumFractionDigits: 2 }) : String(value);

let loading;
const library = () => loading ||= new Promise((done, fail) => {
  const s = document.createElement('script'); s.src = window.GRID_JS; s.onload = done;
  s.onerror = () => { loading = null; fail(new Error('The workbook could not be opened. Reload the page.')); };
  document.head.append(s);
});

export function createGrid({ id, box, host, editor, bar, request, on }) {
  const sheets = new Map(), places = new Map(), back = [], gone = new AbortController(), listen = { signal: gone.signal }, early = { ...listen, capture: true };
  let api, active = '', row = 1, col = 1, range = null, detail = null, editing = null, drawing = false, seen = 0, queue = Promise.resolve(), timer, poll, meta = {};

  const record = (r = row, c = col) => sheets.get(active)?.cells[r]?.[c] || {};
  const sheet = () => api.getActiveWorkbook().getActiveSheet();
  const here = () => `${letters(col)}${row}`;
  const say = message => on.say(message || '');
  const closed = () => meta.editor ? `Being edited by ${meta.editor}.` : meta.filling ? 'Agents are still filling the workbook. You can edit it when they finish.' : '';
  const showMeta = data => { meta = data; on.meta(data); };

  // ---------------------------------------------------------------------------------------------- drawing
  // an unformatted number keeps the decimals its column has room for, as in Excel
  const plain = (data, cell, c) => {
    if (typeof cell.v !== 'number' || data.styles[cell.s]?.n) return '';
    const room = Math.floor(((data.widths[c] || data.default_width || 64) - 6) / 7.2), whole = String(Math.trunc(Math.abs(cell.v))).length + (cell.v < 0 ? 1 : 0);
    const places = Math.max(0, Math.min(9, room - whole - 1)), rounded = Number(cell.v.toFixed(places));
    return whole > room && room < 12 ? '' : Number.isInteger(rounded) ? '0' : `0.${'#'.repeat(places)}`;
  };
  const styleOf = (data, cell, c) => {
    const look = cell.att ? 'attention' : cell.ch ? 'changed' : cell.k === 'input' ? 'input' : '';
    const pattern = plain(data, cell, c), wrong = typeof cell.v === 'string' && cell.v[0] === '#', key = [cell.s ?? 'x', look, cell.nc ? 'n' : '', wrong ? 'e' : '', pattern].join('|');
    if (!data.drawn[key]) {
      const style = { ...(data.styles[cell.s] || { ff: 'Calibri', fs: 11, vt: 3 }) };
      if (look) style.bg = { rgb: COLOURS[look] };
      if (pattern) style.n = { pattern };
      if (wrong) style.ht = 2;
      if (cell.nc) { style.cl = { rgb: '#8A8385' }; style.ht = 3; }
      if (look && style.cl && /^#F[0-9A-F]F[0-9A-F]F[0-9A-F]$/i.test(style.cl.rgb)) style.cl = { rgb: '#231F20' };
      data.drawn[key] = style;
    }
    return key;
  };
  const drawn = (data, cell, c) => {
    const out = { s: styleOf(data, cell, c) };
    if (cell.v !== undefined) { out.v = typeof cell.v === 'boolean' ? (cell.v ? 'TRUE' : 'FALSE') : cell.v; out.t = typeof out.v === 'number' ? 2 : 1; }
    return out;
  };
  const snapshot = data => {
    data.drawn = {};
    const cellData = {}, rowData = {}, columnData = {};
    for (const [r, cells] of Object.entries(data.cells)) {
      const line = cellData[r - 1] = {};
      for (const [c, cell] of Object.entries(cells)) line[c - 1] = drawn(data, cell, c);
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
      container: host, header: false, toolbar: false, formulaBar: false, footer: false, contextMenu: false })] }).univerAPI;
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
    closeEditor(); on.menu(null);
    try {
      const changing = name !== active, data = await load(name);
      if (gone.signal.aborted) return;
      if (active) { if (remember) { back.push([active, here()]); if (back.length > 100) back.shift(); } places.set(active, here()); }
      if (changing || !api.getActiveWorkbook()) { active = name; draw(data); on.active(name); }
      select(ref || places.get(name) || 'A1', !!ref);
      say('');
    } catch (error) { say(error.message); }
  };
  const select = (ref, scroll = false) => {
    const [r, c] = position(ref), target = sheet().getRange(r - 1, c - 1);
    if (scroll) { try { sheet().scrollToCell(Math.max(0, r - 8), Math.max(0, c - 5)); } catch { /* already in view */ } }
    target.activate();
    selected({ startRow: r - 1, endRow: r - 1, startColumn: c - 1, endColumn: c - 1 });
    focusGrid();
  };
  const focusGrid = () => { if (document.activeElement && document.activeElement !== document.body && !box.contains(document.activeElement)) document.activeElement.blur(); };

  // ---------------------------------------------------------------------------------------------- the selected cell
  const stats = () => {
    if (!range || (range.startRow === range.endRow && range.startColumn === range.endColumn)) { on.stats(''); return; }
    const found = [];
    for (const [r, cells] of Object.entries(sheets.get(active).cells)) {
      if (r - 1 < range.startRow || r - 1 > range.endRow) continue;
      for (const [c, cell] of Object.entries(cells)) if (c - 1 >= range.startColumn && c - 1 <= range.endColumn && typeof cell.v === 'number') found.push(cell.v);
    }
    const sum = found.reduce((a, b) => a + b, 0);
    on.stats(found.length ? `Average ${text(sum / found.length)} · Count ${found.length} · Sum ${text(sum)}` : '');
  };
  const selected = picked => {
    range = picked; const r = picked.startRow + 1, c = picked.startColumn + 1;
    stats();
    if (r === row && c === col && detail?.sheet === active) return;
    row = r; col = c; detail = null; last.set(id, [active, here()]);
    const cell = record();
    on.cell({ ref: here(), text: String(cell.f || (cell.nc ? '' : cell.v ?? '')), input: cell.k === 'input', locked: cell.k !== 'input' && cell.v !== undefined,
      formula: !!cell.f, rows: !!sheets.get(active)?.rows_allowed, source: null, first: '' });
    clearTimeout(timer); timer = setTimeout(() => describe(active, r, c).catch(() => {}), 120);
  };
  const describe = async (name, r, c) => {
    const got = await request(`/cell?sheet=${encodeURIComponent(name)}&row=${r}&col=${c}`);
    if (name !== active || r !== row || c !== col) return got;
    detail = { ...got, sheet: name };
    on.cell(old => ({ ...old, text: !got.formula && !editing ? got.text : old.text, source: got.source || null, first: got.first || '' }));
    return got;
  };
  const again = () => { detail = null; describe(active, row, col).catch(() => {}); };
  const follow = async () => {
    const got = detail?.sheet === active && detail.cell === here() ? detail : await describe(active, row, col);
    if (got?.goto) await go(got.goto[0], got.goto[1]);
  };
  const goBack = () => { const at = back.pop(); if (at) go(at[0], at[1], false); };

  // ---------------------------------------------------------------------------------------------- saving
  const reopen = () => { const name = active, ref = here(); sheets.clear(); active = ''; return go(name, ref, false); };
  const take = body => {
    showMeta(body);
    if (body.reload) { places.clear(); return reopen(); }
    for (const [name, rows] of Object.entries(body.cells || {})) {
      const data = sheets.get(name); if (!data) continue;
      for (const [r, cells] of Object.entries(rows)) for (const [c, cell] of Object.entries(cells)) {
        const old = data.cells[r]?.[c]; (data.cells[r] ||= {})[c] = { ...cell, s: old?.s };
        if (cell.v === null) delete data.cells[r][c].v;
      }
    }
    if (body.cells?.[active]) redraw(body.cells[active]);
    again();
  };
  const redraw = rows => {
    const data = sheets.get(active), target = sheet();
    drawing = true;
    try {
      for (const [r, cells] of Object.entries(rows)) for (const c of Object.keys(cells)) {
        const cell = data.cells[r][c], out = drawn(data, cell, c), key = out.s;
        target.getRange(r - 1, c - 1).setValue({ v: out.v ?? null, t: out.t, s: data.drawn[key], f: null, p: null });
      }
    } finally { drawing = false; }
  };
  const post = (path, body) => {
    queue = queue.catch(() => {}).then(async () => {
      try { if (closed()) throw new Error(closed()); await on.person(); await take(await request(path, json(body))); say(''); return true; }
      catch (error) { say(error.message); again(); return false; }
    });
    return queue;
  };
  const save = (value, r = row, c = col) => post('/edit', { sheet: active, cell: `${letters(c)}${r}`, value });

  // ---------------------------------------------------------------------------------------------- typing
  const move = (down, right) => select(`${letters(Math.max(1, col + right))}${Math.max(1, row + down)}`);
  const openEditor = async typed => {
    if (record().k !== 'input' && !(sheets.get(active).added || []).includes(row)) { if (record().v !== undefined) say('This cell is locked.'); return; }
    if (closed()) { say(closed()); return; }
    const known = detail?.sheet === active && detail.cell === here(), at = { row, col };
    const info = typed === undefined || active === 'Master Data' ? (known ? detail : await describe(active, row, col)) : null;
    if (info?.options) { const line = await on.choose(info.options); if (line !== null) save(line, at.row, at.col); return; }
    if (at.row !== row || at.col !== col) return;
    const rect = sheet().getRange(row - 1, col - 1).getCellRect(), home = box.getBoundingClientRect();
    Object.assign(editor.style, { left: `${rect.left - home.left}px`, top: `${rect.top - home.top}px`,
      width: `${Math.max(rect.width, 90)}px`, height: `${Math.max(rect.height, 22)}px` });
    editing = at; editor.hidden = false;
    editor.value = typed ?? (info.formula || (info.text === 'Not calculated' ? '' : info.text) || '');
    editor.focus(); if (typed === undefined) editor.setSelectionRange(editor.value.length, editor.value.length);
    editor.dataset.was = typed === undefined ? editor.value : '\u0000';
  };
  const closeEditor = keep => {
    if (!editing) return;
    const at = editing, value = editor.value, changed = value !== editor.dataset.was;
    editing = null; editor.hidden = true;
    if (keep && changed) save(value, at.row, at.col);
  };
  const clear = async () => {
    for (let r = range.startRow + 1; r <= Math.min(range.endRow + 1, range.startRow + 200); r++)
      for (let c = range.startColumn + 1; c <= range.endColumn + 1; c++)
        if (record(r, c).k === 'input' && record(r, c).v !== undefined) await save('', r, c);
  };
  const paste = async raw => {
    const lines = raw.replace(/\r/g, '').replace(/\n$/, '').split('\n').map(line => line.split('\t'));
    const top = row, left = col; let skipped = 0;
    for (let r = 0; r < Math.min(lines.length, 200); r++) for (let c = 0; c < lines[r].length; c++) {
      if (record(top + r, left + c).k === 'input' || (sheets.get(active).added || []).includes(top + r)) await save(lines[r][c], top + r, left + c);
      else skipped++;
    }
    if (skipped) say(`${skipped} locked cell${skipped === 1 ? '' : 's'} not changed.`);
  };
  editor.addEventListener('keydown', event => {
    event.stopPropagation();
    if (event.key === 'Escape') { editing = null; editor.hidden = true; }
    else if (event.key === 'Enter') { event.preventDefault(); closeEditor(true); move(event.shiftKey ? -1 : 1, 0); }
    else if (event.key === 'Tab') { event.preventDefault(); closeEditor(true); move(0, event.shiftKey ? -1 : 1); }
  }, listen);
  editor.addEventListener('blur', () => closeEditor(true), listen);

  // ---------------------------------------------------------------------------------------------- rows
  const openMenu = (x, y) => {
    const data = sheets.get(active), items = [];
    if (data.rows_allowed) items.push(['above', 'Insert row above'], ['below', 'Insert row below']);
    if (data.rows_allowed && /^FSA/.test(active)) items.push(['line', 'Add FSA line here']);
    if ((data.added || []).includes(row)) items.push(['delete', 'Delete row']);
    if (items.length) on.menu({ items, x: Math.min(x, box.clientWidth - 190), y: Math.min(y, box.clientHeight - 130) });
  };
  const rowAction = async key => {
    on.menu(null); const at = row;
    if (key === 'line') { const name = await on.ask('Add FSA line', 'Line name'); if (name) post('/fsa-line', { sheet: active, before: at, name }); }
    else if (key === 'delete') post('/rows', { type: 'delete_rows', sheet: active, before: at, count: 1 });
    else post('/rows', { sheet: active, before: key === 'above' ? at : at + 1, count: 1 });
  };
  box.addEventListener('contextmenu', event => {
    event.preventDefault(); event.stopPropagation();
    const home = box.getBoundingClientRect(), x = event.clientX - home.left, y = event.clientY - home.top;
    setTimeout(() => openMenu(x, y), 60);
  }, early);
  document.addEventListener('pointerdown', event => { if (!event.target.closest?.('.row-menu')) on.menu(null); }, early);
  box.addEventListener('dblclick', event => { if (event.target !== editor) openEditor(); }, listen);

  // ---------------------------------------------------------------------------------------------- keys, as in Excel
  const busyElsewhere = () => {
    const now = document.activeElement;
    return document.querySelector('dialog[open], .evidence') || now === editor || now === bar || (now && /INPUT|TEXTAREA|SELECT/.test(now.tagName) && !box.contains(now));
  };
  window.addEventListener('keydown', event => {
    if (!active) return;
    if (event.key === 'F5' && !document.querySelector('dialog[open], .evidence')) { event.preventDefault(); event.stopImmediatePropagation(); goBack(); return; }
    if (busyElsewhere()) return;
    const ctrl = event.ctrlKey || event.metaKey, key = event.key.toLowerCase();
    const run = work => { event.preventDefault(); event.stopImmediatePropagation(); work(); };
    if (ctrl && (event.key === '[' || event.code === 'BracketLeft')) return run(follow);
    if (ctrl && key === 'z') return run(() => post(event.shiftKey ? '/redo' : '/undo'));
    if (ctrl && key === 'y') return run(() => post('/redo'));
    if (ctrl && (event.key === 'PageDown' || event.key === 'PageUp')) return run(() => {
      const next = meta.tabs[meta.tabs.findIndex(t => t.name === active) + (event.key === 'PageDown' ? 1 : -1)]; if (next) go(next.name, null, false);
    });
    if (ctrl || event.altKey) return;
    if (event.key === 'F2') return run(() => openEditor());
    if (event.key === 'Delete' || event.key === 'Backspace') return run(clear);
    if (event.key.length === 1 && document.activeElement?.tagName !== 'BUTTON') return run(() => openEditor(event.key));
  }, early);
  document.addEventListener('paste', event => {
    if (!active || busyElsewhere()) return;
    event.preventDefault(); event.stopImmediatePropagation(); paste(event.clipboardData.getData('text/plain'));
  }, early);

  const find = async (name, words) => {
    try {
      const data = await load(name), wanted = new RegExp(`\\b(${words})\\b`, 'i');
      const at = Object.keys(data.cells).map(Number).sort((a, b) => a - b).find(r => typeof data.cells[r][2]?.v === 'string' && wanted.test(data.cells[r][2].v));
      const filled = at ? Object.keys(data.cells[at]).map(Number).filter(c => c > 2 && c <= 8 && typeof data.cells[at][c].v === 'number' && data.cells[at][c].v) : [];
      await go(name, at ? `${letters(filled.length ? Math.max(...filled) : 3)}${at}` : null);
    } catch (error) { say(error.message); }
  };

  // ---------------------------------------------------------------------------------------------- opening
  const check = async () => {
    if (document.hidden || editing) return;
    try {
      const now = await request('');
      if (gone.signal.aborted) return;
      const moved = now.base !== meta.base || (now.editor && now.count !== meta.count);
      showMeta(now);
      if (moved) await reopen();
    } catch { /* tried again on the next tick */ }
  };
  const ready = (async () => {
    const [first] = await Promise.all([request(''), library()]);
    if (gone.signal.aborted) return;
    start(); showMeta(first);
    const at = last.get(id), names = first.tabs.map(t => t.name);
    await (at && names.includes(at[0]) ? go(at[0], at[1], false) : go(names.includes('Summary') ? 'Summary' : names[0], null, false));
    on.ready();
    poll = setInterval(check, 8000);
  })();
  ready.catch(error => { if (!gone.signal.aborted) { say(error.message); on.ready(); } });

  return {
    go, follow, back: goBack, rowAction, check, showMeta, find: (name, words) => ready.then(() => find(name, words)),
    reload: async () => { showMeta(await request('')); places.clear(); await reopen(); },
    rows: () => openMenu(60, 30), undo: () => post('/undo'), redo: () => post('/redo'),
    typeInBar: value => { save(value); }, resetBar: again,
    destroy: () => { gone.abort(); clearInterval(poll); clearTimeout(timer); try { const book = api?.getActiveWorkbook(); if (book) api.disposeUnit(book.getId()); api?.dispose?.(); } catch { /* already closed */ } },
  };
}
