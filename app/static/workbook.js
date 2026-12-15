(() => {
  const root = document.body, id = root.dataset.case, mode = root.dataset.view;
  const upload = document.getElementById('upload-form');
  if (upload) upload.addEventListener('submit', async event => {
    event.preventDefault();
    const button = upload.querySelector('button[type=submit]'); button.disabled = true;
    try {
      const response = await fetch(upload.action, { method: 'POST', body: new FormData(upload) });
      if (!response.ok) throw new Error('Could not upload these files.');
      location.reload();
    } catch (error) {
      button.disabled = false;
      const message = document.getElementById('request-message');
      if (message) message.textContent = error.message || 'Could not upload these files.';
    }
  });
  if (mode === 'build') {
    let busy = false;
    window.setInterval(async () => {
      if (busy) return; busy = true;
      try {
        const response = await fetch(`/deals/${encodeURIComponent(id)}`, { headers: { 'HX-Request': 'true' } });
        if (!response.ok) return;
        const html = await response.text();
        if (html.includes('data-mode="workbook"')) location.href = `/deals/${encodeURIComponent(id)}?view=workbook`;
        else {
          const doc = new DOMParser().parseFromString(html, 'text/html');
          const next = doc.getElementById('build-progress'), current = document.getElementById('build-progress');
          if (next && current) current.innerHTML = next.innerHTML;
        }
      } catch (_) { /* The page can be reopened after a temporary connection failure. */ }
      finally { busy = false; }
    }, 1800);
    return;
  }
  if (mode !== 'workbook') return;
  const grid = document.getElementById('grid'), message = document.getElementById('request-message');
  const url = `/deals/${encodeURIComponent(id)}/workbook`, tabs = document.getElementById('sheet-tabs');
  let book, active = '', count = 0, requestLine = Promise.resolve(), lastCell = 'A1';
  const opened = new Set(), sheetData = new Map(), returnStack = [];
  const say = text => { if (message) message.textContent = text || ''; };
  const cellValue = cell => cell && (cell.display ?? cell.value ?? cell.result ?? '');
  const loadSheet = async name => {
    const r = await fetch(`${url}/sheet/${encodeURIComponent(name)}`);
    if (!r.ok) throw new Error((await r.json()).message || 'Could not open this sheet.');
    return r.json();
  };
  const gridData = data => {
    const cells = {}, styles = {};
    const colors = { input: '#FFFCEB', changed: '#E6DAF5', attention: '#F9D6D6', formula: '#FFFFFF' };
    const styleFor = cell => {
      const original = data.styles?.[cell.style_id] || data.styles?.[String(cell.style_id)] || {};
      const key = `${cell.style_id || 0}:${cell.flag === 'attention' ? 'attention' : cell.changed ? 'changed' : cell.kind}`;
      if (styles[key]) return styles[key].id;
      const id = Object.keys(styles).length + 1;
      const font = original.font || {}, fill = original.fill || {}, alignment = original.alignment || {};
      const foreground = font.color?.rgb || font.color || '#231F20';
      const background = cell.flag === 'attention' ? colors.attention : cell.changed ? colors.changed :
        cell.kind === 'input' ? colors.input : colors.formula;
      styles[key] = { id, value: { ff: font.name || 'Arial', fs: font.sz || 10,
        bl: !!font.b, it: !!font.i, cl: { rgb: String(foreground).replace(/^FF(?=[0-9A-F]{6}$)/i, '#') },
        bg: { rgb: background }, ht: alignment.horizontal === 'right' ? 3 : alignment.horizontal === 'center' ? 2 : 1,
        vt: 2, n: { pattern: cell.number_format || original.number_format || 'General' } } };
      return id;
    };
    Object.entries(data.cells || {}).forEach(([ref, cell]) => {
      const match = ref.match(/^([A-Z]+)(\d+)$/); if (!match) return;
      let col = 0; for (const ch of match[1]) col = col * 26 + ch.charCodeAt(0) - 64;
      const row = Number(match[2]);
      cells[row] ||= {}; cells[row][col] = { v: cellValue(cell), s: styleFor(cell) };
    });
    const width = {};
    Object.entries(data.column_widths || {}).forEach(([col, size]) => { width[col] = { w: size }; });
    const height = {};
    Object.entries(data.row_heights || {}).forEach(([row, size]) => { height[row] = { h: size }; });
    return { id: data.name, name: data.name, cellData: cells, rowData: height, columnData: width,
      rowCount: data.max_row || 100, columnCount: data.max_column || 20 };
  };
  const open = async name => {
    try {
      if (opened.has(name)) {
        const existing = book.getWorkbook?.(name);
        existing?.activate?.(); active = name; return;
      }
      const data = await loadSheet(name); active = name; sheetData.set(name, data);
      if (!book) {
        const U = window.UniverGrid, L = U.LocaleType.EN_US;
        const result = U.createUniver({ locale: L, locales: { [L]: U.mergeLocales(U.en) },
          presets: [U.UniverSheetsCorePreset({ container: 'grid', toolbar: false, formulaBar: false, footer: false, contextMenu: false })] });
        book = result.univerAPI;
      }
      book.createWorkbook({ id: data.name, name: data.name, sheetOrder: [data.name], sheets: { [data.name]: gridData(data) }, styles: data.styles || {} });
      opened.add(name);
      document.querySelectorAll('#sheet-tabs button').forEach(b => b.setAttribute('aria-selected', String(b.dataset.sheet === name)));
      connectGridEvents();
      say('');
    } catch (err) { say(err.message || 'Could not open this sheet.'); }
  };
  const showCell = (sheet, ref) => {
    const cell = sheetData.get(sheet)?.cells?.[ref] || {};
    lastCell = ref;
    document.getElementById('cell-name').textContent = ref;
    document.getElementById('formula-text').textContent = cell.formula || cell.display || cell.value || '';
    document.getElementById('cell-source').textContent = cell.source?.file || '';
    document.getElementById('cell-first').textContent = cell.first_value == null ? '' : `First build: ${cell.first_value}`;
    document.getElementById('cell-lock').textContent = cell.locked ? 'Locked' : '';
  };
  const connectGridEvents = () => {
    if (!book?.addEvent || !book.Event) return;
    const event = book.Event.SelectionChanged;
    if (!event) return;
    try { book.addEvent(event, info => {
      const range = info?.selections?.[0]?.range || info?.range;
      if (!range) return;
      const row = Number(range.startRow ?? range.start?.row ?? 0) + 1;
      const col = Number(range.startColumn ?? range.start?.column ?? 0);
      let letters = ''; for (let n = col + 1; n; n = Math.floor((n - 1) / 26)) letters = String.fromCharCode(65 + (n - 1) % 26) + letters;
      showCell(active, `${letters}${row}`);
    }); } catch (_) { /* The grid remains usable if this bundle omits selection events. */ }
    const changed = book.Event.SheetValueChanged;
    if (changed && !book.__caseSaveHook) {
      book.__caseSaveHook = true;
      try { book.addEvent(changed, info => {
        const ref = info?.cell || info?.range || info?.params?.cell;
        const value = info?.value ?? info?.params?.value ?? info?.cellValue;
        if (typeof ref === 'string' && value !== undefined) {
          const cell = sheetData.get(active)?.cells?.[ref];
          if (cell?.kind === 'input' && !cell.locked) window.caseWorkbook.save(active, ref, value).then(() => {
            cell.value = value; cell.display = String(value); showCell(active, ref);
          }).catch(() => {});
        }
      }); } catch (_) { /* Requests stay serialized by the workbook service. */ }
    }
  };
  const init = async () => {
    try {
      const r = await fetch(url); if (!r.ok) throw new Error((await r.json()).message || 'Could not load the workbook.');
      const data = await r.json(); count = data.operation_count || data.op_count || 0;
      const names = data.tabs || data.sheets || [];
      if (!names.length) throw new Error('No workbook sheets are available.');
      tabs.replaceChildren(...names.map(item => {
        const name = typeof item === 'string' ? item : item.name;
        const b = document.createElement('button'); b.type = 'button'; b.dataset.sheet = name;
        b.textContent = `${name}${item.count ? ` (${item.count})` : ''}`; b.setAttribute('role', 'tab');
        b.addEventListener('click', () => open(name)); return b;
      }));
      await open(typeof names[0] === 'string' ? names[0] : names[0].name);
      document.addEventListener('keydown', event => {
        if (!grid.contains(document.activeElement)) return;
        if (event.key === 'F5') {
          event.preventDefault();
          const previous = returnStack.pop();
          if (previous) open(previous.sheet).then(() => {
            showCell(previous.sheet, previous.cell);
            const activeSheet = book.getWorkbook?.(previous.sheet)?.getActiveSheet?.();
            activeSheet?.getRange?.(previous.cell)?.activate?.();
          });
        }
        if (event.ctrlKey && event.key === '[') {
          event.preventDefault();
          const target = sheetData.get(active)?.cells?.[lastCell]?.goto;
          if (target) {
            returnStack.push({ sheet: active, cell: lastCell });
            open(target[0]).then(() => {
              showCell(target[0], target[1]);
              book.getWorkbook?.(target[0])?.getActiveSheet?.()?.getRange?.(target[1])?.activate?.();
            });
          }
        }
      });
      document.addEventListener('click', event => {
        const action = event.target.closest('[data-action]')?.dataset.action;
        if (action === 'undo') post('/undo', {}).catch(err => say(err.message));
        if (action === 'versions') window.location.href = `${url}/versions`;
        if (action === 'changes') window.location.href = `${url}/changes`;
      });
    } catch (err) { say(err.message || 'Could not load the workbook.'); }
  };
  const post = (path, payload) => {
    requestLine = requestLine.then(async () => {
      const r = await fetch(`${url}${path}`, { method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ ...payload, operation_count: count }) });
      const body = await r.json(); if (!r.ok) { say(body.message || 'The change could not be saved.'); throw new Error(body.message); }
      count = body.operation_count ?? count + 1; say(''); return body;
    }); return requestLine;
  };
  window.caseWorkbook = { open, save: (sheet, cell, value) => post('/edit', { sheet, cell, value }) };
  init();
})();
