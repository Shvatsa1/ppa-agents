/* The workbook grid. The server holds the workbook and calculates it; the grid draws one sheet at a time and
   sends what is typed. Nothing is calculated or changed in the browser. React draws everything around it and is
   told what happens through `on`. */
import { json } from './api.js';

const COLOURS = { input: '#FFFCEB', changed: '#E6DAF5', attention: '#F9D6D6' };
const last = new Map();                                 // case -> where the user was, for the next time it is opened
export const letters = n => { let out = ''; for (; n; n = Math.floor((n - 1) / 26)) out = String.fromCharCode(65 + (n - 1) % 26) + out; return out; };
const position = ref => { const m = /^([A-Z]+)(\d+)$/.exec(ref); return [Number(m[2]), [...m[1]].reduce((n, ch) => n * 26 + ch.charCodeAt(0) - 64, 0)]; };
const PEN = ['#1F6FD1', '#D13B3B', '#7B3FB8', '#2E8B57', '#C26A00', '#0E8C9C', '#B8307A'];
const REF = /(?<![A-Za-z_\d.$])(?:('(?:[^']|'')+'|[A-Za-z_][\w.]*)!)?\$?([A-Z]{1,3})\$?(\d{1,7})(?::\$?([A-Z]{1,3})\$?(\d{1,7}))?(?![\w(])/g;
/** The ranges a formula reads, as Excel colours them while it is edited: [sheet or '', top, left, bottom, right]. */
export const refsOf = formula => {
  const out = [], plainText = String(formula).replace(/"[^"]*"/g, m => ' '.repeat(m.length));
  for (const m of plainText.matchAll(REF)) {
    const [, where, c1, r1, c2, r2] = m, a = position(`${c1}${r1}`), b = c2 ? position(`${c2}${r2}`) : a;
    out.push([where ? where.replace(/^'|'$/g, '').replace(/''/g, "'") : '', Math.min(a[0], b[0]), Math.min(a[1], b[1]), Math.max(a[0], b[0]), Math.max(a[1], b[1])]);
  }
  return out;
};
const text = value => typeof value === 'number' ? value.toLocaleString('en-US', { maximumFractionDigits: 2 }) : String(value);

let loading;
const library = () => loading ||= new Promise((done, fail) => {
  const s = document.createElement('script'); s.src = window.GRID_JS; s.onload = done;
  s.onerror = () => { loading = null; fail(new Error('The workbook could not be opened. Reload the page.')); };
  document.head.append(s);
});

export function createGrid({ id, box, host, editor, bar, request, on }) {
  const sheets = new Map(), places = new Map(), back = [], gone = new AbortController(), listen = { signal: gone.signal }, early = { ...listen, capture: true };
  let api, whole = null, active = '', row = 1, col = 1, range = null, detail = null, editing = null, drawing = false, seen = 0, queue = Promise.resolve(), timer, poll, meta = {}, sizing = null;
  const marks = [];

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
    api = U.createUniver({ locale: L, locales: { [L]: U.mergeLocales(U.en, U.enFilter) }, presets: [U.UniverSheetsCorePreset({
      container: host, header: false, toolbar: false, formulaBar: false, footer: false, contextMenu: false }), U.UniverSheetsFilterPreset()] }).univerAPI;
    api.addEvent(api.Event.BeforeSheetEditStart, info => { info.cancel = true; });
    api.addEvent(api.Event.CommandExecuted, info => { if (/set-worksheet-(col-width|row-height)$/.test(info.id)) sized(info); });
    api.addEvent(api.Event.SelectionChanged, info => { if (!drawing && info.selections?.[0]) selected(info.selections[0]); });
    api.addEvent(api.Event.BeforeCommandExecute, info => {
      if (/filter/i.test(info.id)) return;         // filtering only hides rows from view; the workbook is unchanged
      if (!drawing && /set-col-hidden|set-rows-hidden|set-row-hidden|set-specific/i.test(info.id)) { info.cancel = true; return; }
      if (!drawing && /clear-selection|delete|insert|remove|cut|paste|auto-fill|fill|move-range|move-rows|move-cols|bold|italic|underline|strike|set-style|merge|univer\.command\.(undo|redo)/i.test(info.id)) info.cancel = true;
    });
  };
  const sized = info => {
    if (drawing || !active) return;
    const p = info.params || {}, cols = info.id === 'sheet.mutation.set-worksheet-col-width', each = cols ? p.colWidth : p.rowHeight;
    if (!p.ranges || each == null) return;
    const data = sheets.get(active), out = (sizing ||= { sheet: active, cols: {}, rows: {} });
    for (const r of p.ranges) for (let i = cols ? r.startColumn : r.startRow; i <= (cols ? r.endColumn : r.endRow); i++) {
      const px = typeof each === 'number' ? each : each[i]; if (px == null) continue;
      out[cols ? 'cols' : 'rows'][i + 1] = Math.round(px); (cols ? data.widths : data.heights)[i + 1] = Math.round(px);
    }
    clearTimeout(sized.later); sized.later = setTimeout(() => { const body = sizing; sizing = null; request('/layout', json(body)).catch(() => {}); }, 700);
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
  const focusGrid = () => {
    if (document.activeElement && document.activeElement !== document.body && !box.contains(document.activeElement)) document.activeElement.blur();
    if (!box.contains(document.activeElement)) host.querySelector('[contenteditable]')?.focus({ preventScroll: true });
  };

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
    row = r; col = c; whole = null; detail = null; last.set(id, [active, here()]);
    const cell = record();
    on.cell({ ref: here(), text: String(cell.f || (cell.nc ? '' : cell.v ?? '')), input: cell.k === 'input', locked: cell.k !== 'input' && cell.v !== undefined,
      formula: !!cell.f, rows: !!sheets.get(active)?.rows_allowed, source: null, first: '' });
    clearTimeout(timer); timer = setTimeout(() => describe(active, r, c).catch(() => {}), 120);
  };
  const describe = async (name, r, c) => {
    const got = await request(`/cell?sheet=${encodeURIComponent(name)}&row=${r}&col=${c}`);
    if (name !== active || r !== row || c !== col) return got;
    detail = { ...got, sheet: name };
    on.cell(old => ({ ...old, text: !got.formula && !editing ? got.text : old.text, source: got.source || null, first: got.first || '', locked: old.locked && !got.override }));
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
  // where a cell is drawn inside the grid box: the library gives its place on the whole sheet, before scrolling
  const place = (r, c) => {
    const ws = sheet(), at = ws.getRange(r - 1, c - 1).getCellRect(), s = ws.getScrollState?.() || {}, f = ws.getFreeze?.() || {};
    const rows = f.ySplit > 0 ? f.startRow : 0, cols = f.xSplit > 0 ? f.startColumn : 0;
    const dy = r - 1 >= rows && s.sheetViewStartRow != null ? ws.getRange(rows + s.sheetViewStartRow, 0).getCellRect().top - ws.getRange(rows, 0).getCellRect().top + (s.offsetY || 0) : 0;
    const dx = c - 1 >= cols && s.sheetViewStartColumn != null ? ws.getRange(0, cols + s.sheetViewStartColumn).getCellRect().left - ws.getRange(0, cols).getCellRect().left + (s.offsetX || 0) : 0;
    return { left: at.left - dx, top: at.top - dy, right: at.right - dx, bottom: at.bottom - dy, width: at.width, height: at.height };
  };
  const highlight = formula => {
    for (const m of marks.splice(0)) m.remove();
    if (!formula || !String(formula).startsWith('=')) return;
    refsOf(formula).forEach(([where, r1, c1, r2, c2], i) => {
      if (where && where !== active) return;
      try {
        const a = place(r1, c1), b = place(r2, c2);
        const m = document.createElement('div'); m.className = 'ref-mark'; m.style.borderColor = PEN[i % PEN.length];
        Object.assign(m.style, { left: `${a.left}px`, top: `${a.top}px`, width: `${b.right - a.left}px`, height: `${b.bottom - a.top}px` });
        box.append(m); marks.push(m);
      } catch { /* outside the sheet */ }
    });
  };
  const openEditor = async typed => {
    if (closed()) { say(closed()); return; }
    const input = record().k === 'input' || (sheets.get(active).added || []).includes(row);
    const known = detail?.sheet === active && detail.cell === here(), at = { row, col, override: false };
    const info = typed === undefined || active === 'Master Data' || !input ? (known ? detail : await describe(active, row, col)) : null;
    if (!input) { if (!info?.override) { if (record().v !== undefined) say('This cell is locked.'); return; } at.override = true; }
    if (info?.options) { const line = await on.choose(info.options); if (line !== null) save(line, at.row, at.col); return; }
    if (at.row !== row || at.col !== col) return;
    const rect = place(row, col);
    Object.assign(editor.style, { left: `${rect.left}px`, top: `${rect.top}px`,
      width: `${Math.max(rect.width, 90)}px`, height: `${Math.max(rect.height, 22)}px` });
    editing = at; editor.hidden = false;
    editor.value = typed ?? (info.formula || (info.text === 'Not calculated' ? '' : info.text) || '');
    editor.focus(); if (typed === undefined) editor.setSelectionRange(editor.value.length, editor.value.length);
    editor.dataset.was = typed === undefined ? editor.value : '\u0000';
    highlight(editor.value);
  };
  const closeEditor = async keep => {
    if (!editing) return;
    const at = editing, value = editor.value, changed = value !== editor.dataset.was;
    editing = null; editor.hidden = true; highlight('');
    if (!keep || !changed) return;
    if (!at.override) { save(value, at.row, at.col); return; }
    const reason = await on.ask('Change a calculated cell', 'Reason');
    if (reason) post('/edit', { sheet: active, cell: `${letters(at.col)}${at.row}`, value, reason });
    else again();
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
    if (event.key === 'Escape') { editing = null; editor.hidden = true; highlight(''); }
    else if (event.key === 'Enter') { event.preventDefault(); closeEditor(true); move(event.shiftKey ? -1 : 1, 0); }
    else if (event.key === 'Tab') { event.preventDefault(); closeEditor(true); move(0, event.shiftKey ? -1 : 1); }
  }, listen);
  editor.addEventListener('blur', () => closeEditor(true), listen);
  editor.addEventListener('input', () => highlight(editor.value), listen);

  // ---------------------------------------------------------------------------------------------- rows
  const openMenu = (x, y) => {
    const data = sheets.get(active), items = [];
    if (data.rows_allowed) items.push(['above', 'Insert row above'], ['below', 'Insert row below'], ['left', 'Insert column left'], ['right', 'Insert column right']);
    if (data.rows_allowed && /^FSA/.test(active)) items.push(['line', 'Add FSA line here']);
    if ((data.added || []).includes(row)) items.push(['delete', 'Delete row']);
    if ((data.added_cols || []).includes(col)) items.push(['delete-col', 'Delete column']);
    items.push(['hide-row', 'Hide row'], ['hide-col', 'Hide column']);
    if (data.hidden.length || Object.values(data.widths).includes(0)) items.push(['show', 'Show hidden rows and columns']);
    if (items.length) on.menu({ items, x: Math.min(x, box.clientWidth - 190), y: Math.min(y, box.clientHeight - 32 * items.length - 10) });
  };
  const rowAction = async key => {
    on.menu(null); const at = row;
    if (key === 'line') { const name = await on.ask('Add FSA line', 'Line name'); if (name) post('/fsa-line', { sheet: active, before: at, name }); }
    else if (key.startsWith('hide') || key === 'show') {
      const body = key === 'show' ? { sheet: active, show_all: true } : { sheet: active, hide: key === 'hide-row' ? { rows: [at] } : { cols: [col] } };
      try { await request('/layout', json(body)); sheets.delete(active); await reopen(); } catch (error) { say(error.message); }
    }
    else if (key === 'delete') post('/rows', { type: 'delete_rows', sheet: active, before: at, count: 1 });
    else if (key === 'left' || key === 'right') post('/rows', { type: 'insert_cols', sheet: active, before: key === 'left' ? col : col + 1, count: 1 });
    else if (key === 'delete-col') post('/rows', { type: 'delete_cols', sheet: active, before: col, count: 1 });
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
    if (ctrl && key === 'f') return run(() => on.find());
    if (ctrl && key === 'z') return run(() => post(event.shiftKey ? '/redo' : '/undo'));
    if (ctrl && key === 'y') return run(() => post('/redo'));
    if (ctrl && (event.key === 'PageDown' || event.key === 'PageUp')) return run(() => {
      const next = meta.tabs[meta.tabs.findIndex(t => t.name === active) + (event.key === 'PageDown' ? 1 : -1)]; if (next) go(next.name, null, false);
    });
    // whole rows and columns, as in Excel: Shift+Space row, Ctrl+Space column, Ctrl+Shift+= insert, Ctrl+- delete,
    // Ctrl+9 / Ctrl+0 hide, Ctrl+Shift+9 / Ctrl+Shift+0 show again
    if (event.key === ' ' && (event.shiftKey || ctrl) && !(event.shiftKey && ctrl)) return run(() => {
      const ws = sheet(), r0 = row, c0 = col;
      if (ctrl) ws.getRange(0, c0 - 1, ws.getMaxRows(), 1).activate(); else ws.getRange(r0 - 1, 0, 1, ws.getMaxColumns()).activate();
      row = r0; col = c0; whole = ctrl ? 'col' : 'row';
    });
    if (ctrl && event.shiftKey && (event.key === '+' || event.key === '=' || event.code === 'Equal')) return run(() => {
      if (!sheets.get(active)?.rows_allowed) say(whole === 'col' ? 'Columns cannot be added to this sheet.' : 'Rows cannot be added to this sheet.');
      else rowAction(whole === 'col' ? 'left' : 'above');
    });
    if (ctrl && !event.shiftKey && (event.key === '-' || event.code === 'Minus')) return run(() => {
      const d = sheets.get(active) || {};
      if (whole === 'col' ? (d.added_cols || []).includes(col) : (d.added || []).includes(row)) rowAction(whole === 'col' ? 'delete-col' : 'delete');
    });
    if (ctrl && (event.code === 'Digit9' || event.code === 'Digit0')) return run(() => rowAction(event.shiftKey ? 'show' : event.code === 'Digit9' ? 'hide-row' : 'hide-col'));
    if (ctrl || event.altKey) return;
    if (event.key === 'F2') return run(() => openEditor());
    if (event.key === 'Delete' || event.key === 'Backspace') return run(clear);
    if (event.key.length === 1 && document.activeElement?.tagName !== 'BUTTON') return run(() => openEditor(event.key));
  }, early);
  document.addEventListener('paste', event => {
    if (!active || busyElsewhere()) return;
    event.preventDefault(); event.stopImmediatePropagation(); paste(event.clipboardData.getData('text/plain'));
  }, early);

  const search = words => {
    const data = sheets.get(active), wanted = String(words || '').trim().toLowerCase();
    if (!data || !wanted) return;
    const hits = [];
    for (const [r, cells] of Object.entries(data.cells)) for (const [c, cell] of Object.entries(cells)) {
      const shown = cell.v === undefined ? '' : typeof cell.v === 'number' ? `${cell.v} ${text(cell.v)}` : String(cell.v);
      if (`${shown} ${cell.f || ''}`.toLowerCase().includes(wanted)) hits.push([Number(r), Number(c)]);
    }
    hits.sort((a, b) => a[0] - b[0] || a[1] - b[1]);
    const next = hits.find(([r, c]) => r > row || (r === row && c > col)) || hits[0];
    if (next) select(`${letters(next[1])}${next[0]}`, true); else say('Not found on this sheet.');
  };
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
    filter: () => {                                  // the library's own filter, on the selected range (or the used range)
      try {
        const sheet = api.getActiveWorkbook().getActiveSheet();
        const old = sheet.getFilter();
        if (old) { old.remove(); return; }
        const picked = sheet.getSelection()?.getActiveRange();
        const target = picked && (picked.getHeight() > 1 || picked.getWidth() > 1) ? picked : sheet.getDataRange();
        target.createFilter();
      } catch { /* no range to filter */ }
    },
    search, rows: () => openMenu(60, 4), undo: () => post('/undo'), redo: () => post('/redo'),
    typeInBar: value => { save(value); }, resetBar: again,
    destroy: () => { gone.abort(); clearInterval(poll); clearTimeout(timer); try { const book = api?.getActiveWorkbook(); if (book) api.disposeUnit(book.getId()); api?.dispose?.(); } catch { /* already closed */ } },
  };
}
