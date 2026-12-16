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
      if (root.dataset.built === 'true') { await fetch(`/deals/${encodeURIComponent(id)}/build`, { method: 'POST', redirect: 'manual' }); location.href = `/deals/${encodeURIComponent(id)}?view=workbook`; } else location.reload();
    } catch (error) {
      button.disabled = false;
      const message = document.getElementById('request-message');
      if (message) message.textContent = error.message || 'Could not upload these files.';
    }
  });
  document.addEventListener('submit', async event => {
    const form = event.target.closest('.question form,.file-table form:not(.map-line-form),.attention-card form');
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
  const cookieName = 'ppa_case_person';
  let person = decodeURIComponent(document.cookie.split('; ').find(x => x.startsWith(`${cookieName}=`))?.split('=').slice(1).join('=') || '');
  let readOnly = false, meta = {};
  const showMeta = data => {
    meta = data; readOnly = !!data.editor;
    const set = (key, text) => { const node = document.getElementById(key); if (node) node.textContent = text; };
    set('version-label', `v${data.version}${data.edited ? ' · edited' : ''}`);
    set('case-status', data.status);
    set('change-count', `${data.changes} change${data.changes === 1 ? '' : 's'}`);
    document.getElementById('review-bar')?.toggleAttribute('hidden', data.status !== 'In review');
    document.querySelector('[data-action=send]')?.toggleAttribute('hidden', data.status === 'In review');
    document.querySelector('[data-action=undo]')?.toggleAttribute('disabled', !data.can_undo);
    document.querySelector('[data-action=redo]')?.toggleAttribute('disabled', !data.can_redo);
    document.querySelector('[data-action=update]')?.toggleAttribute('hidden', !data.update);
    const banner = document.getElementById('lock-banner');
    if (banner) { banner.hidden = !readOnly; banner.textContent = readOnly ? `Being edited by ${data.editor}. You can view the workbook.` : ''; }
    document.querySelectorAll('#sheet-tabs button').forEach(button => {
      const n = data.tabs.find(t => t.name === button.dataset.sheet)?.flags || 0;
      let badge = button.querySelector('.tab-count');
      if (!n) { badge?.remove(); return; }
      if (!badge) { badge = document.createElement('span'); badge.className = 'tab-count'; button.append(badge); }
      badge.textContent = n;
    });
  };
  const syncMetadata = async () => {
    if (root.dataset.built !== 'true') return;
    try { showMeta(await request('')); } catch (error) { say(error.message); }
  };
  const json = body => ({ method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body || {}) });
  const ask = (title, label, value = '') => new Promise(resolve => {
    showDialog(title, `<form id="ask-form"><label>${esc(label)}<input id="ask-value" value="${esc(value)}" autocomplete="off"></label><div class="dialog-actions"><button type="button" data-close>Cancel</button><button class="primary" type="submit">OK</button></div></form>`);
    const input = document.getElementById('ask-value'); let answer = '';
    input.focus(); input.select();
    document.getElementById('ask-form').addEventListener('submit', event => { event.preventDefault(); answer = input.value.trim(); dialog.close(); });
    dialog.addEventListener('close', () => resolve(answer), { once: true });
  });
  const ensurePerson = async () => {
    if (readOnly) throw new Error(`Being edited by ${meta.editor}.`);
    if (person) return;
    person = await ask('Your name', 'Name');
    if (!person) throw new Error('Enter your name to edit.');
    document.cookie = `${cookieName}=${encodeURIComponent(person)}; path=/; SameSite=Lax`;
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
    showDialog('Changes', '<p>Loading…</p>');
    try {
      const rows = (await request('/changes')).changes;
      const table = rows.length ? `<table><thead><tr><th>Input</th><th>First build</th><th>Now</th><th>Goodwill moves by</th><th>By</th><th>Reason</th></tr></thead><tbody>${rows.map(r => `<tr><td><button class="link" data-jump-sheet="${esc(r.sheet)}" data-jump-cell="${esc(r.cell)}">${esc(r.label)}</button></td><td>${esc(r.first)}</td><td>${esc(r.value)}</td><td>${esc(r.effect)}</td><td>${esc(r.by)}</td><td>${r.needs_reason || r.reason ? `<input data-reason="${esc(r.id)}" ${r.needs_reason ? 'data-needed' : ''} aria-label="Reason for ${esc(r.label)}" value="${esc(r.reason)}">` : ''}</td></tr>`).join('')}</tbody></table>` : '<p>No changes since the first build.</p>';
      showDialog('Changes', `${table}<div class="dialog-actions"><button data-close>Close</button><button data-draft>Download as draft</button><button class="primary" data-confirm-download>Confirm and download</button></div>`);
      dialogContent.querySelectorAll('[data-reason]').forEach(input => input.addEventListener('change', () => request('/reason', json({ id: input.dataset.reason, reason: input.value })).catch(error => { document.getElementById('dialog-error').textContent = error.message; })));
    } catch (error) { showDialog('Changes', `<p role="alert">${esc(error.message)}</p><div class="dialog-actions"><button data-close>Close</button></div>`); }
  };
  const saveReasons = async () => {
    for (const input of dialogContent.querySelectorAll('[data-reason]')) {
      if (input.hasAttribute('data-needed') && !input.value.trim()) { input.focus(); throw new Error('Add a reason.'); }
      await request('/reason', json({ id: input.dataset.reason, reason: input.value }));
    }
  };
  const showUpdate = async () => {
    showDialog('Update workbook', '<p>Loading…</p>');
    try {
      const data = await request('/update'), rows = data.rows;
      const moves = data.summary.length ? `<h3>Summary</h3><table><thead><tr><th>Figure</th><th>Current</th><th>New</th></tr></thead><tbody>${data.summary.map(m => `<tr><td>${esc(m.label)}</td><td>${esc(m.current)}</td><td>${esc(m.new)}</td></tr>`).join('')}</tbody></table>` : '';
      const table = rows.length ? `<table><thead><tr><th>Figure</th><th>Tab</th><th>Current</th><th>New</th><th>Use</th></tr></thead><tbody>${rows.map(r => `<tr><td>${esc(r.what)}${r.typed ? ' <span class="badge">You typed this</span>' : ''}</td><td>${esc(r.sheet)}</td><td>${esc(r.current)}</td><td>${esc(r.new)}</td><td>${r.cell ? `<select data-update-choice="${esc(`${r.sheet}!${r.cell}`)}" aria-label="Use for ${esc(r.what)}"><option value="new">New</option><option value="keep" ${r.typed ? 'selected' : ''}>Current</option></select>` : 'New'}</td></tr>`).join('')}</tbody></table>` : '<p>No figures differ.</p>';
      showDialog('Update workbook', `${moves}<h3>Figures that differ</h3>${table}<div class="dialog-actions"><button data-close>Not now</button><button class="primary" data-update>Update workbook</button></div>`);
    } catch (error) { showDialog('Update workbook', `<p role="alert">${esc(error.message)}</p><div class="dialog-actions"><button data-close>Close</button></div>`); }
  };
  document.addEventListener('click', async event => {
    const target = event.target.closest('[data-action],[data-close],[data-draft],[data-confirm-download],[data-row-action],[data-row],[data-update],[data-jump-sheet],[data-confirm-map],[data-confirm-all],[data-check-action]');
    if (!target) return;
    const action = target.dataset.action;
    if (target.matches('[data-close]')) { dialog?.close(); return; }
    if (target.matches('[data-draft]')) { location.href = `${url}/download?draft=1`; return; }
    if (target.matches('[data-jump-sheet]')) {
      dialog?.close();
      if (window.caseGrid) window.caseGrid.go(target.dataset.jumpSheet, target.dataset.jumpCell);
      else location.href = `/deals/${encodeURIComponent(id)}?view=workbook#${encodeURIComponent(`${target.dataset.jumpSheet}!${target.dataset.jumpCell}`)}`;
      return;
    }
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
      const reason = action === 'keep' ? await ask('Keep as is', 'Reason') : '';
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
      try { await saveReasons(); location.href = `${url}/download`; dialog.close(); setTimeout(syncMetadata, 4000); }
      catch (error) { document.getElementById('dialog-error').textContent = error.message; }
      return;
    }
    if (target.matches('[data-update]')) {
      const choices = {};
      dialogContent.querySelectorAll('[data-update-choice]').forEach(select => { choices[select.dataset.updateChoice] = select.value; });
      target.disabled = true;
      try { await request('/update', json({ choices })); location.href = `/deals/${encodeURIComponent(id)}?view=workbook`; }
      catch (error) { target.disabled = false; document.getElementById('dialog-error').textContent = error.message; }
      return;
    }
    if (target.matches('[data-row-action="restore"]')) {
      try { await request('/version/restore', { method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ n: Number(target.dataset.version) }) }); location.reload(); }
      catch (error) { document.getElementById('dialog-error').textContent = error.message; }
      return;
    }
    if (!action) return;
    event.preventDefault();
    if (action === 'versions') return loadList('/versions', 'Versions', 'versions', ['Version', 'What changed', 'By', 'Status', ''], ['n', 'note', 'by', 'status']);
    if (action === 'changes' || action === 'download') return showChanges();
    if (action === 'update') return showUpdate();
    if (action === 'send' || action === 'approve' || action === 'return') {
      try { await ensurePerson(); await request(`/version/${action}`, json()); await syncMetadata(); say(''); }
      catch (error) { if (/reason/i.test(error.message)) await showChanges(); say(error.message); }
      return;
    }
    window.caseGrid?.action(action);
  });
  const saveMap = async form => {
    const line = form.querySelector('select'), row = form.closest('[data-map-row]');
    try {
      await ensurePerson();
      showMeta(await request('/map', json({ id: form.dataset.mapKey, fsa_id: line.value })));
      row.dataset.fsa = line.value; row.dataset.confidence = 'high'; say('');
      const button = row.querySelector('[data-confirm-map]'); if (button) button.outerHTML = '<span class="badge">Confirmed</span>';
    } catch (error) { line.value = row.dataset.fsa || 'unmapped'; say(error.message || 'The line could not be saved.'); }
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
  });
  document.addEventListener('click', event => {
    const button = event.target.closest('[data-map-filter]');
    if (!button) return;
    event.preventDefault(); document.querySelectorAll('[data-map-filter]').forEach(x => x.classList.toggle('active', x === button));
    filterMappings(button.dataset.mapFilter);
  });
  document.querySelector('[data-map-search]')?.addEventListener('input', () => filterMappings(document.querySelector('[data-map-filter].active')?.dataset.mapFilter || 'mapped'));
  filterMappings(); document.querySelector('[data-map-filter=confirm]')?.classList.add('active');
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
  if (mode === 'workbook') window.caseScreen = { id, url, request, json, say, esc, ask, showDialog, ensurePerson, showMeta, syncMetadata, state: () => ({ readOnly, meta }) };
})();
