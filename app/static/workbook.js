(() => {
  const root = document.body, id = root.dataset.case, mode = root.dataset.view;
  const url = `/deals/${encodeURIComponent(id)}/workbook`;
  const say = text => { const message = document.getElementById('request-message'); if (message) message.textContent = text || ''; };
  const upload = document.getElementById('upload-form');
  const fileDrop = document.querySelector('.drop');
  if (fileDrop && upload) {
    fileDrop.addEventListener('dragover', event => { event.preventDefault(); fileDrop.classList.add('dragging'); });
    fileDrop.addEventListener('dragleave', () => fileDrop.classList.remove('dragging'));
    fileDrop.addEventListener('drop', event => {
      event.preventDefault(); fileDrop.classList.remove('dragging');
      const input = upload.querySelector('input[type=file]');
      if (input && event.dataTransfer?.files?.length) input.files = event.dataTransfer.files;
    });
  }
  if (upload) upload.addEventListener('submit', async event => {
    event.preventDefault();
    const button = upload.querySelector('button[type=submit]'); button.disabled = true;
    try {
      const response = await fetch(upload.action, { method: 'POST', body: new FormData(upload) });
      if (!response.ok) throw new Error('Could not upload these files.');
      if (root.dataset.built === 'true') await showUpdate(); else location.reload();
    } catch (error) {
      button.disabled = false;
      const message = document.getElementById('request-message');
      if (message) message.textContent = error.message || 'Could not upload these files.';
    }
  });
  document.addEventListener('submit', async event => {
    const form = event.target.closest('.question form,.file-table form');
    if (!form) return;
    event.preventDefault();
    const button = form.querySelector('button[type=submit],button:not([type])'); if (button) button.disabled = true;
    try {
      const response = await fetch(form.action, { method: 'POST', body: new FormData(form) });
      if (!response.ok) {
        const body = await response.json().catch(() => ({}));
        throw new Error(body.detail || body.message || 'The answer could not be saved.');
      }
      location.reload();
    } catch (error) { say(error.message || 'The answer could not be saved.'); if (button) button.disabled = false; }
  });
  const esc = value => String(value ?? '').replace(/[&<>"']/g, ch => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[ch]));
  const dialog = document.getElementById('screen-dialog'), dialogContent = document.getElementById('dialog-content');
  const request = async (path, options = {}) => {
    const response = await fetch(`${url}${path}`, options);
    const body = response.headers.get('content-type')?.includes('json') ? await response.json() : {};
    if (!response.ok) throw new Error(body.message || 'The request could not be completed.');
    return body;
  };
  const refreshChangeCount = async () => {
    const result = await request('/changes'), rows = Array.isArray(result) ? result : (result.changes || []);
    const label = document.getElementById('change-count'); if (label) label.textContent = `${rows.length} change${rows.length === 1 ? '' : 's'}`;
  };
  const syncMetadata = async () => {
    try {
      if (root.dataset.built !== 'true') return;
      const data = await request('');
      if (data.current_version || data.version) document.getElementById('version-label').textContent = `v${data.current_version || data.version}`;
      if (data.status) document.getElementById('case-status').textContent = data.status;
      await refreshChangeCount().catch(() => {});
      if (data.status === 'In review') document.getElementById('review-bar').hidden = false;
      if (data.lock?.user) {
        const current = document.cookie.split('; ').some(x => x === `${cookieName}=${encodeURIComponent(data.lock.user)}`);
        readOnly = !current;
        const banner = document.getElementById('lock-banner'); banner.hidden = false;
        banner.textContent = readOnly ? `Being edited by ${data.lock.user}. You can view the workbook.` : 'You are editing this workbook.';
      }
    } catch (_) { /* Case details remain available when workbook endpoints are unavailable. */ }
  };
  let person = '', readOnly = false;
  const cookieName = 'ppa_case_person';
  const ensureLock = async () => {
    if (readOnly) throw new Error('This workbook is locked for editing.');
    person = person || decodeURIComponent(document.cookie.split('; ').find(x => x.startsWith(`${cookieName}=`))?.split('=').slice(1).join('=') || '');
    if (!person) {
      person = (window.prompt('Your name') || '').trim();
      if (!person) throw new Error('Enter your name to edit.');
      document.cookie = `${cookieName}=${encodeURIComponent(person)}; path=/; SameSite=Lax`;
    }
    await request('/lock', { method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ user: person }) });
  };
  const showDialog = (title, content) => {
    if (!dialog || !dialogContent) return;
    dialogContent.innerHTML = `<h2>${esc(title)}</h2>${content}<div id="dialog-error" role="status" aria-live="polite"></div>`;
    if (!dialog.open) dialog.showModal();
  };
  const loadList = async (path, title, key, headers, fields) => {
    try {
      const data = await request(path), rows = Array.isArray(data) ? data : (data[key] || data.items || []);
      const table = rows.length ? `<table><thead><tr>${headers.map(x => `<th>${esc(x)}</th>`).join('')}</tr></thead><tbody>${rows.map(row => `<tr>${fields.map(field => `<td>${esc(row[field] ?? row.version ?? '')}</td>`).join('')}<td>${path.includes('versions') ? `<button data-row-action="restore" data-version="${esc(row.n ?? row.version)}">Restore</button>` : ''}</td></tr>`).join('')}</tbody></table>` : '<p>No changes since the first build.</p>';
      showDialog(title, `${table}<div class="dialog-actions"><button data-close>Close</button></div>`);
    } catch (error) { showDialog(title, `<p role="alert">${esc(error.message)}</p><div class="dialog-actions"><button data-close>Close</button></div>`); }
  };
  const showChanges = async () => {
    try {
      const data = await request('/changes'), rows = Array.isArray(data) ? data : (data.changes || []);
      const table = rows.length ? `<table><thead><tr><th>Input</th><th>First build</th><th>Now</th><th>Effect</th><th>Reason</th></tr></thead><tbody>${rows.map((r, i) => `<tr><td>${esc(r.label || r.what)}</td><td>${esc(r.first_value ?? r.first)}</td><td>${esc(r.value)}</td><td>${esc(r.effect)}</td><td>${r.needs_reason ? `<input data-reason-index="${i}" aria-label="Reason for ${esc(r.label || r.what)}" value="${esc(r.reason || '')}">` : esc(r.reason || '')}</td></tr>`).join('')}</tbody></table>` : '<p>No changes since the first build.</p>';
      showDialog('Confirm changes', `<p>These inputs differ from the first build.</p>${table}<div class="dialog-actions"><button data-close>Cancel</button><button data-draft>Download as draft</button><button class="primary" data-confirm-download>Confirm and download</button></div>`);
      dialog.dataset.changeRows = JSON.stringify(rows);
    } catch (error) { showDialog('Confirm changes', `<p role="alert">${esc(error.message)}</p><div class="dialog-actions"><button data-close>Close</button></div>`); }
  };
  const showUpdate = async () => {
    try {
      const data = await request('/update'), rows = data.differences || data.changes || [];
      const summary = data.summary || data.summary_movement || {};
      const summaryText = typeof summary === 'string' ? summary : Object.entries(summary).map(([k, v]) => `${k}: ${v}`).join(' · ');
      const table = rows.length ? `<table><thead><tr><th>Figure</th><th>Current</th><th>New</th><th>Use</th></tr></thead><tbody>${rows.map((row, i) => `<tr><td>${esc(row.what || row.label || `${row.sheet || ''}!${row.cell || ''}`)}${row.typed_by_user ? '<br><span class="badge">You typed this</span>' : ''}</td><td>${esc(row.current)}</td><td>${esc(row.new)}</td><td><select data-update-choice="${i}" aria-label="Use for ${esc(row.what || row.label || row.cell)}"><option value="keep">Keep mine</option><option value="new">New file</option></select></td></tr>`).join('')}</tbody></table>` : '<p>No figures differ.</p>';
      showDialog('Update workbook', `<p>Figures that differ in the new file.</p>${summaryText ? `<p>Summary: ${esc(summaryText)}</p>` : ''}${table}<div class="dialog-actions"><button data-close>Not now</button><button class="primary" data-update>Update workbook</button></div>`);
      dialog.dataset.updateRows = JSON.stringify(rows);
    } catch (error) { showDialog('Update workbook', `<p role="alert">${esc(error.message)}</p><div class="dialog-actions"><button data-close>Not now</button></div>`); }
  };
  document.addEventListener('click', async event => {
    const target = event.target.closest('[data-action],[data-close],[data-draft],[data-confirm-download],[data-row-action],[data-row],[data-update],[data-confirm-map],[data-confirm-all],[data-check-action]');
    if (!target) return;
    const action = target.dataset.action;
    if (target.matches('[data-close]')) { dialog?.close(); return; }
    if (target.matches('[data-draft]')) { location.href = `${url}/download?draft=1`; return; }
    if (target.matches('[data-confirm-map]')) {
      try {
        const response = await fetch(`/deals/${encodeURIComponent(id)}/mappings/${encodeURIComponent(target.dataset.confirmMap)}/confirm`, { method: 'POST' });
        const body = await response.json(); if (!response.ok) throw new Error(body.detail || body.message || 'The line could not be confirmed.');
        target.outerHTML = '<span class="badge">Confirmed</span>';
      } catch (error) { say(error.message); }
      return;
    }
    if (target.matches('[data-confirm-all]')) {
      target.disabled = true;
      for (const button of [...document.querySelectorAll('[data-confirm-map]')]) {
        try {
          const response = await fetch(`/deals/${encodeURIComponent(id)}/mappings/${encodeURIComponent(button.dataset.confirmMap)}/confirm`, { method: 'POST' });
          const body = await response.json(); if (!response.ok) throw new Error(body.detail || body.message || 'The line could not be confirmed.');
          button.outerHTML = '<span class="badge">Confirmed</span>';
        } catch (error) { say(error.message); target.disabled = false; return; }
      }
      return;
    }
    if (target.matches('[data-check-action]')) {
      const action = target.dataset.checkAction;
      const reason = action === 'keep' ? (window.prompt('Reason') || '').trim() : '';
      if (action === 'keep' && !reason) return;
      try {
        const response = await fetch(`/deals/${encodeURIComponent(id)}/attention/decision`, {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ action, key: target.dataset.checkKey, reason }) });
        const body = await response.json(); if (!response.ok) throw new Error(body.detail || body.message || 'The check could not be saved.');
        location.reload();
      } catch (error) { say(error.message); }
      return;
    }
    if (target.matches('[data-confirm-download]')) {
      const rows = JSON.parse(dialog.dataset.changeRows || '[]');
      try {
        for (const input of dialogContent.querySelectorAll('[data-reason-index]')) {
          const row = rows[Number(input.dataset.reasonIndex)];
          if (!input.value.trim()) { input.focus(); return; }
          await request('/reason', { method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ sheet: row.sheet, cell: row.cell, reason: input.value.trim() }) });
        }
        location.href = `${url}/download`;
      } catch (error) { document.getElementById('dialog-error').textContent = error.message; }
      return;
    }
    if (target.matches('[data-update]')) {
      const rows = JSON.parse(dialog.dataset.updateRows || '[]'), choices = {};
      dialogContent.querySelectorAll('[data-update-choice]').forEach(select => {
        const row = rows[Number(select.dataset.updateChoice)];
        choices[`${row.sheet}!${row.cell}`] = select.value;
      });
      try { await request('/update', { method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ choices }) }); location.href = `/deals/${encodeURIComponent(id)}?view=workbook`; }
      catch (error) { document.getElementById('dialog-error').textContent = error.message; }
      return;
    }
    if (target.matches('[data-row-action="restore"]')) {
      try { await request('/version/restore', { method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ n: Number(target.dataset.version) }) }); location.reload(); }
      catch (error) { document.getElementById('dialog-error').textContent = error.message; }
      return;
    }
    if (target.dataset.row) {
      const row = Number(lastCell.match(/\d+/)?.[0] || 1);
      try {
        if (target.dataset.row === 'fsa') {
          const name = (window.prompt('New line name') || '').trim(); if (!name) return;
          await post('/fsa-line', { sheet: active, before: row, name });
        } else if (target.dataset.row === 'delete') {
          await post('/rows', { type: 'delete_rows', sheet: active, before: row, count: 1 });
        } else {
          await post('/rows', { type: 'insert_rows', sheet: active, before: target.dataset.row === 'above' ? row : row + 1, count: 1 });
        }
        dialog?.close(); await open(active); showCell(active, lastCell);
      } catch (error) { document.getElementById('dialog-error').textContent = error.message; }
      return;
    }
    if (!action) return;
    event.preventDefault();
    if (action === 'trace') {
      const targetCell = sheetData.get(active)?.cells?.[lastCell], targetRef = targetCell?.goto;
      if (targetRef) {
        returnStack.push({ sheet: active, cell: lastCell });
        open(targetRef[0]).then(() => {
          showCell(targetRef[0], targetRef[1]);
          book.getWorkbook?.(targetRef[0])?.getActiveSheet?.()?.getRange?.(targetRef[1])?.activate?.();
        });
      }
      return;
    }
    if (action === 'row-actions') {
      const sheet = sheetData.get(active), row = Number(lastCell.match(/\d+/)?.[0] || 1);
      const allowed = !!sheet?.rows_addable, deletable = sheet?.added_rows?.includes?.(row);
      const fsa = /fsa/i.test(active) && allowed;
      const choices = `${allowed ? '<button data-row="above">Insert row above</button><button data-row="below">Insert row below</button>' : ''}${deletable ? '<button data-row="delete">Delete row</button>' : ''}${fsa ? '<button data-row="fsa">Add FSA line</button>' : ''}`;
      showDialog('Row actions', `${choices || '<p>No row actions are available.</p>'}<div class="dialog-actions"><button data-close>Close</button></div>`);
      return;
    }
    if (action === 'versions') return loadList('/versions', 'Versions', 'versions', ['Version', 'What changed', 'By', 'Status'], ['n', 'note', 'by', 'status']);
    if (action === 'changes' || action === 'download') return showChanges();
    if (action === 'send' || action === 'approve' || action === 'return') {
      const path = action === 'send' ? '/version/send' : action === 'approve' ? '/version/approve' : '/version/return';
      try { await request(path, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' }); location.reload(); }
      catch (error) { say(error.message); }
    }
    if (action === 'undo') {
      try { await request('/undo', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' }); location.reload(); }
      catch (error) { say(error.message); }
    }
  });
  const saveMap = async form => {
    const line = form.querySelector('select'), row = form.closest('[data-map-row]');
    if (!line || !row) return;
    try {
      await ensureLock();
      const index = await request('');
      await request('/edit', { method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ type: 'map', row_key: form.dataset.mapKey, fsa_line: line.value,
          operation_count: index.operation_count ?? index.op_count ?? 0 }) });
      row.dataset.fsa = line.value; say('');
    } catch (error) { say(error.message || 'The line could not be saved.'); }
  };
  const filterMappings = (filter = 'confirm') => {
    const query = document.querySelector('[data-map-search]')?.value.trim().toLowerCase() || '';
    document.querySelectorAll('[data-map-row]').forEach(row => {
      const mapped = row.dataset.fsa && row.dataset.fsa !== 'unmapped' && row.dataset.fsa !== 'ignore';
      const matchesFilter = filter === 'mapped' ? mapped : filter === 'unused' ? !mapped : row.dataset.confidence !== 'high';
      row.hidden = !matchesFilter || !row.dataset.label.includes(query);
    });
  };
  document.addEventListener('change', event => {
    const form = event.target.closest('.map-line-form');
    if (form) saveMap(form);
    if (event.target.matches('[data-map-search]')) filterMappings();
  });
  document.addEventListener('click', event => {
    const button = event.target.closest('[data-map-filter]');
    if (!button) return;
    event.preventDefault(); document.querySelectorAll('[data-map-filter]').forEach(x => x.classList.toggle('active', x === button));
    filterMappings(button.dataset.mapFilter);
  });
  filterMappings();
  syncMetadata();
  dialog?.addEventListener('click', event => { if (event.target === dialog) dialog.close(); });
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
  const tabs = document.getElementById('sheet-tabs');
  let book, active = '', count = 0, requestLine = Promise.resolve(), lastCell = 'A1';
  const opened = new Set(), sheetData = new Map(), returnStack = [];
  let eventHooks = false;
  const applyCells = (sheet, cells) => {
    const worksheet = book?.getWorkbook?.(sheet)?.getActiveSheet?.();
    Object.entries(cells || {}).forEach(([ref, cell]) => {
      const value = cell.display ?? cell.result ?? cell.value ?? '';
      worksheet?.getRange?.(ref)?.setValue?.(value);
      const current = sheetData.get(sheet)?.cells?.[ref];
      if (current) { current.value = value; current.display = String(value); }
    });
  };
  const cellValue = cell => !cell ? '' : cell.not_calculated ? 'Not calculated' : (cell.display ?? cell.value ?? cell.result ?? '');
  const loadSheet = async name => {
    const r = await fetch(`${url}/sheet/${encodeURIComponent(name)}`);
    if (!r.ok) throw new Error((await r.json()).message || 'Could not open this sheet.');
    const data = await r.json();
    Object.values(data.cells || {}).forEach(cell => {
      if (!cell.options) cell.options = cell.dropdown || cell.validation?.values || data.fsa_lines;
    });
    return data;
  };
  const gridData = data => {
    const cells = {}, styleIds = {}, generatedStyles = {};
    const colors = { input: '#FFFCEB', changed: '#E6DAF5', attention: '#F9D6D6', formula: '#FFFFFF' };
    const styleFor = cell => {
      const original = data.styles?.[cell.style_id] || data.styles?.[String(cell.style_id)] || {};
      const key = `${cell.style_id || 0}:${cell.flag === 'attention' ? 'attention' : cell.changed ? 'changed' : cell.kind}`;
      if (styleIds[key]) return styleIds[key];
      const id = Object.keys(generatedStyles).length + 1;
      const font = original.font || {}, fill = original.fill || {}, alignment = original.alignment || {};
      const foreground = font.color?.rgb || font.color || '#231F20';
      const background = cell.flag === 'attention' ? colors.attention : cell.changed ? colors.changed :
        cell.kind === 'input' ? colors.input : colors.formula;
      const border = original.border || {}, side = (name, edge) => border[name] ? {
        s: border[name].style === 'thin' ? 1 : border[name].style === 'medium' ? 2 : 0,
        cl: { rgb: border[name].color?.rgb || '#CCC4BD' },
      } : undefined;
      generatedStyles[id] = { ff: font.name || font.family || 'Arial', fs: font.sz || font.size || 10,
        bl: !!(font.b ?? font.bold), it: !!(font.i ?? font.italic), cl: { rgb: String(foreground).replace(/^FF(?=[0-9A-F]{6}$)/i, '#') },
        bg: { rgb: background }, ht: alignment.horizontal === 'right' ? 3 : alignment.horizontal === 'center' ? 2 : 1,
        vt: 2, n: { pattern: cell.number_format || original.number_format || 'General' },
        bd: { t: side('top'), b: side('bottom'), l: side('left'), r: side('right') } };
      styleIds[key] = id;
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
    const merges = {};
    (data.merged_ranges || data.merges || []).forEach((range, i) => {
      const parts = String(range).match(/^([A-Z]+)(\d+):([A-Z]+)(\d+)$/i); if (!parts) return;
      const column = value => [...value.toUpperCase()].reduce((n, ch) => n * 26 + ch.charCodeAt(0) - 64, 0) - 1;
      merges[`${i}`] = { startRow: Number(parts[2]) - 1, endRow: Number(parts[4]) - 1,
        startColumn: column(parts[1]), endColumn: column(parts[3]) };
    });
    const freeze = data.freeze_panes ? { xSplit: data.freeze_panes.column || 0,
      ySplit: data.freeze_panes.row || 0, startRow: data.freeze_panes.row || 0,
      startColumn: data.freeze_panes.column || 0 } : {};
    return { sheet: { id: data.name, name: data.name, cellData: cells, rowData: height, columnData: width,
      mergeData: merges, freeze, rowCount: data.max_row || 100, columnCount: data.max_column || 20 }, styles: generatedStyles };
  };
  const open = async name => {
    try {
      if (opened.has(name)) {
        const existing = book.getWorkbook?.(name);
        existing?.activate?.(); active = name;
        document.querySelectorAll('#sheet-tabs button').forEach(b => b.setAttribute('aria-selected', String(b.dataset.sheet === name)));
        return;
      }
      const data = await loadSheet(name); active = name; sheetData.set(name, data);
      if (!book) {
        const U = window.UniverGrid, L = U.LocaleType.EN_US;
        const result = U.createUniver({ locale: L, locales: { [L]: U.mergeLocales(U.en) },
          presets: [U.UniverSheetsCorePreset({ container: 'grid', toolbar: false, formulaBar: false, footer: false, contextMenu: false })] });
        book = result.univerAPI;
      }
      const rendered = gridData(data);
      book.createWorkbook({ id: data.name, name: data.name, sheetOrder: [data.name], sheets: { [data.name]: rendered.sheet }, styles: rendered.styles });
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
    const source = document.getElementById('cell-source');
    if (cell.source?.file) {
      const suffix = cell.source.page ? `?page=${encodeURIComponent(cell.source.page)}` : '';
      source.innerHTML = `<a href="/deals/${encodeURIComponent(id)}/docs/${encodeURIComponent(cell.source.file)}${suffix}">${esc(cell.source.file)}${cell.source.page ? `, page ${esc(cell.source.page)}` : ''}</a>`;
    } else source.textContent = '';
    document.getElementById('cell-first').textContent = cell.first_value == null ? '' : `First build: ${cell.first_value}`;
    document.getElementById('cell-lock').textContent = cell.locked ? 'Locked' : '';
    const rowButton = document.getElementById('row-actions');
    if (rowButton) rowButton.hidden = !sheetData.get(sheet)?.rows_addable;
  };
  const connectGridEvents = () => {
    if (eventHooks || !book?.addEvent || !book.Event) return;
    eventHooks = true;
    const event = book.Event.SelectionChanged;
    if (!event) return;
    const beforeEdit = book.Event.BeforeSheetEditStart;
    if (beforeEdit) book.addEvent(beforeEdit, info => {
      const row = Number(info?.row ?? 0) + 1, col = Number(info?.column ?? 0) + 1;
      let letters = ''; for (let n = col; n; n = Math.floor((n - 1) / 26)) letters = String.fromCharCode(65 + (n - 1) % 26) + letters;
      const ref = `${letters}${row}`, cell = sheetData.get(active)?.cells?.[ref];
      if (readOnly || cell?.locked || cell?.kind !== 'input') {
        info.cancel = true; say(readOnly ? 'This workbook is locked for editing.' : cell?.locked ? 'Locked' : 'This cell is calculated.');
        return;
      }
      if (Array.isArray(cell.options) && cell.options.length) {
        info.cancel = true;
        const options = cell.options.map(option => typeof option === 'object' ? option.value ?? option.label : option);
        showDialog('FSA line', `<input id="fsa-search" type="search" placeholder="Search" aria-label="Search lines"><div class="fsa-options">${options.map(option => `<button type="button" data-fsa-option="${esc(option)}">${esc(option)}</button>`).join('')}</div>`);
        dialogContent.querySelector('#fsa-search').addEventListener('input', event => dialogContent.querySelectorAll('[data-fsa-option]').forEach(button => { button.hidden = !button.textContent.toLowerCase().includes(event.target.value.toLowerCase()); }));
        dialogContent.querySelectorAll('[data-fsa-option]').forEach(button => button.addEventListener('click', () => {
          dialog.close(); window.caseWorkbook.save(active, ref, button.dataset.fsaOption).catch(error => say(error.message));
        }));
      }
    });
    try { book.addEvent(event, info => {
      const range = info?.selections?.[0]?.range || info?.range;
      if (!range) return;
      const row = Number(range.startRow ?? range.start?.row ?? 0) + 1;
      const col = Number(range.startColumn ?? range.start?.column ?? 0);
      let letters = ''; for (let n = col + 1; n; n = Math.floor((n - 1) / 26)) letters = String.fromCharCode(65 + (n - 1) % 26) + letters;
      showCell(active, `${letters}${row}`);
      const endRow = Number(range.endRow ?? range.end?.row ?? row - 1), endCol = Number(range.endColumn ?? range.end?.column ?? col);
      const stats = document.getElementById('selection-stats');
      if (stats) {
        if (endRow === row - 1 && endCol === col) stats.textContent = '';
        else {
          const values = Object.entries(sheetData.get(active)?.cells || {}).filter(([ref]) => {
            const match = ref.match(/^([A-Z]+)(\d+)$/); if (!match) return false;
            let n = 0; for (const ch of match[1]) n = n * 26 + ch.charCodeAt(0) - 64;
            return Number(match[2]) >= row && Number(match[2]) <= endRow + 1 && n - 1 >= col && n - 1 <= endCol;
          }).map(([, cell]) => Number(cell.result ?? cell.value)).filter(Number.isFinite);
          const sum = values.reduce((a, b) => a + b, 0);
          stats.textContent = values.length ? `Sum ${sum} · Average ${sum / values.length} · Count ${values.length}` : '';
        }
      }
    }); } catch (_) { /* The grid remains usable if this bundle omits selection events. */ }
    const changed = book.Event.SheetValueChanged;
    if (changed && !book.__caseSaveHook) {
      book.__caseSaveHook = true;
      try { book.addEvent(changed, info => {
        const sheetName = info?.worksheet?.getName?.() || active;
        for (const range of info?.effectedRanges || []) {
          const startRow = range.getRow?.() ?? 0, startColumn = range.getColumn?.() ?? 0;
          const values = range.getValues?.() || [[range.getValue?.()]];
          for (let r = 0; r < values.length; r++) for (let c = 0; c < (values[r] || []).length; c++) {
            let letters = ''; for (let n = startColumn + c + 1; n; n = Math.floor((n - 1) / 26)) letters = String.fromCharCode(65 + (n - 1) % 26) + letters;
            const ref = `${letters}${startRow + r + 1}`, cell = sheetData.get(sheetName)?.cells?.[ref], value = values[r][c];
            if (cell?.kind === 'input' && !cell.locked && !readOnly) window.caseWorkbook.save(sheetName, ref, value).then(body => {
              if (body.cells) applyCells(sheetName, body.cells);
              else { cell.value = value; cell.display = String(value); }
              showCell(sheetName, ref);
            }).catch(() => {
              const prior = cellValue(cell), target = book.getWorkbook?.(sheetName)?.getActiveSheet?.()?.getRange?.(ref);
              target?.setValue?.(prior);
            });
          }
        }
      }); } catch (_) { /* Requests stay serialized by the workbook service. */ }
    }
  };
  const init = async () => {
    try {
      const r = await fetch(url); if (!r.ok) throw new Error((await r.json()).message || 'Could not load the workbook.');
      const data = await r.json(); count = data.operation_count || data.op_count || 0;
      const version = document.getElementById('version-label'), status = document.getElementById('case-status');
      if (version && (data.current_version || data.version)) version.textContent = `v${data.current_version || data.version}`;
      if (status && data.status) status.textContent = data.status;
      await refreshChangeCount().catch(() => {});
      if (data.lock?.user) {
        const own = document.cookie.split('; ').some(x => x === `${cookieName}=${encodeURIComponent(data.lock.user)}`);
        readOnly = !own;
        const banner = document.getElementById('lock-banner'); banner.hidden = false;
        banner.textContent = readOnly ? `Being edited by ${data.lock.user}. You can view the workbook.` : 'You are editing this workbook.';
      }
      const review = document.getElementById('review-bar');
      if (review && data.status === 'In review') review.hidden = false;
      const names = data.tabs || data.sheets || [];
      if (!names.length) throw new Error('No workbook sheets are available.');
      tabs.replaceChildren(...names.map(item => {
        const name = typeof item === 'string' ? item : item.name;
        const b = document.createElement('button'); b.type = 'button'; b.dataset.sheet = name;
        const count = typeof item === 'string' ? data.counts?.[name] ?? data.flags?.[name] : item.count;
        b.textContent = name; if (count) { const badge = document.createElement('span'); badge.className = 'tab-count'; badge.textContent = count; b.append(' ', badge); }
        b.setAttribute('role', 'tab');
        b.addEventListener('click', () => { if (active) returnStack.push({ sheet: active, cell: lastCell }); open(name); }); return b;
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
        if (event.ctrlKey && event.key.toLowerCase() === 'z') {
          event.preventDefault(); request('/undo', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' })
            .then(() => location.reload()).catch(error => say(error.message));
        }
        if (event.ctrlKey && event.key.toLowerCase() === 'y') {
          event.preventDefault(); request('/redo', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' })
            .then(() => location.reload()).catch(error => say(error.message));
        }
      });
      grid.addEventListener('contextmenu', event => {
        if (!sheetData.get(active)?.rows_addable) return;
        event.preventDefault(); document.getElementById('row-actions').click();
      });
    } catch (err) { say(err.message || 'Could not load the workbook.'); }
  };
  const post = (path, payload) => {
    requestLine = requestLine.then(async () => {
      if (path === '/edit' || path === '/rows' || path === '/fsa-line') await ensureLock();
      const r = await fetch(`${url}${path}`, { method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ ...payload, operation_count: count }) });
      const body = await r.json(); if (!r.ok) { say(body.message || 'The change could not be saved.'); throw new Error(body.message); }
      count = body.operation_count ?? count + 1; applyCells(active, body.cells || {}); say(''); return body;
    }); return requestLine;
  };
  window.caseWorkbook = { open, save: (sheet, cell, value) => post('/edit', { sheet, cell, value }) };
  init();
})();
