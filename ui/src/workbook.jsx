import { useCallback, useEffect, useRef, useState } from 'react';
import { call, enc, json } from './api.js';
import { createGrid } from './grid.js';
import { Dialog, Points, Question, Status, useScreen } from './parts.jsx';

const EMPTY = { ref: '', text: '', input: false, locked: false, formula: false, rows: false, source: null, first: '' };
const LOOK = { Draft: '', 'In review': 'running', Approved: 'done', 'Changes requested': 'error' };

export default function Workbook({ wanted, embedded, first }) {
  const screen = useScreen(), { id, data } = screen, url = `/deals/${enc(id)}/workbook`;
  const request = useCallback((path, options) => call(`${url}${path}`, options), [url]);
  const box = useRef(null), host = useRef(null), editor = useRef(null), bar = useRef(null), tabs = useRef(null), grid = useRef(null), live = useRef(screen);
  live.current = screen;
  const [meta, setMeta] = useState(null), [active, setActive] = useState(''), [cell, setCell] = useState(EMPTY), [typed, setTyped] = useState(null);
  const [stats, setStats] = useState(''), [message, setMessage] = useState(''), [menu, setMenu] = useState(null), [opening, setOpening] = useState(true);
  const finder = useRef(null), [seek, setSeek] = useState('');
  const [page, setPage] = useState(null);           // a client document's page, open beside the grid
  const [choosing, setChoosing] = useState(null), [panel, setPanel] = useState(null), [pane, setPane] = useState(true), [stepping, setStepping] = useState('');

  useEffect(() => {
    grid.current = createGrid({ id, box: box.current, host: host.current, editor: editor.current, bar: bar.current, request, on: {
      say: setMessage, meta: setMeta, active: setActive, cell: v => { setCell(v); if (typeof v !== 'function') setTyped(null); }, stats: setStats, menu: setMenu, ready: () => { setOpening(false); if (first) window.wbGoto?.(first); },
      person: () => live.current.needName(), find: () => { finder.current?.focus(); finder.current?.select(); }, ask: (...a) => live.current.ask(...a),
      choose: options => new Promise(done => setChoosing({ options, done: v => { setChoosing(null); done(v); } })),
    } });
    return () => grid.current.destroy();
  }, [id, request]);
  useEffect(() => { tabs.current?.querySelector('[aria-selected=true]')?.scrollIntoView({ block: 'nearest', inline: 'nearest' }); }, [active]);
  useEffect(() => { if (wanted) grid.current.find(wanted.sheet, wanted.words); }, [wanted]);
  useEffect(() => {                                  // the workspace page's links to a cell open it here
    if (!embedded) return;
    const goto = ref => { const i = ref.lastIndexOf('!'); grid.current.go(ref.slice(0, i).replace(/^'|'$/g, ''), ref.slice(i + 1)); };
    window.wbGoto = goto;
    const again = () => grid.current.check();
    ['workbook-changed', 'agents-done', 'deal-changed'].forEach(n => document.body.addEventListener(n, again));
    return () => { delete window.wbGoto; ['workbook-changed', 'agents-done', 'deal-changed'].forEach(n => document.body.removeEventListener(n, again)); };
  }, [embedded, first]);
  useEffect(() => { if (embedded && active && screen.onSheet) screen.onSheet(active); }, [embedded, active]); // eslint-disable-line react-hooks/exhaustive-deps
  useEffect(() => {                                  // the selected cell's source, in the panel's cell card
    if (!embedded || !active || !cell.ref || !screen.onCell) return;
    const wait = setTimeout(() => screen.onCell(active, cell.ref), 150);
    return () => clearTimeout(wait);
  }, [embedded, active, cell.ref]);

  const step = async action => {
    setStepping(action);
    try { await screen.needName(); await request(`/version/${action}`, json()); await grid.current.check(); setMessage(''); }
    catch (e) { if (/reason/i.test(e.message)) setPanel('changes'); setMessage(e.message); }
    setStepping('');
  };
  const g = () => grid.current, over = data.agents.filter(a => ['done', 'blocked', 'error'].includes(a.status)).length;
  return <main className={`book-view${embedded ? ' in-page' : ''}`}>
    <div className="toolbar">
      {!embedded && <button className="btn small ghost" aria-pressed={pane} onClick={() => setPane(!pane)}>Needs attention <span className="count">{data.attention.fixes.length + data.questions.length}</span></button>}
      <span className="sp" />
      {meta && <>
        {meta.version > 0 && <span className={`pill ${LOOK[meta.status] || ''}`}>v{meta.version}{meta.edited ? ' · edited' : ''} · {meta.status}</span>}
        <button className="btn small" onClick={() => setPanel('changes')}>{meta.changes} change{meta.changes === 1 ? '' : 's'}</button>
        <button className="btn small" onClick={() => setPanel('versions')}>Versions</button>
        {meta.update && <button className="btn small accent" onClick={() => setPanel('update')}>Update workbook</button>}
        <button className="btn small" onClick={() => setPanel('changes')}>Download</button>
        {meta.status !== 'In review' && <button className="btn small primary" disabled={meta.filling || !!stepping} onClick={() => step('send')}>{stepping === 'send' && <span className="spin on" />}Send for review</button>}</>}
    </div>
    {meta?.filling && <div className="band"><span className="spin on" /><span>Agents are still filling the workbook · {over} of {data.agents.length} done. You can edit it when they finish.</span><span className="sp" />{!embedded && <button className="btn small" onClick={() => screen.setView('agents')}>See agents</button>}</div>}
    {meta?.running && !meta.filling && <div className="band"><span className="spin on" /><span>New client files are being read.</span></div>}
    {meta?.editor && <div className="band warn">Being edited by {meta.editor}. You can view the workbook.</div>}
    {meta?.status === 'In review' && <div className="band"><b>In review</b><span className="sp" /><button className="btn small" disabled={!!stepping} onClick={() => step('return')}>Request changes</button><button className="btn small primary" disabled={!!stepping} onClick={() => step('approve')}>{stepping === 'approve' && <span className="spin on" />}Approve</button></div>}
    <div className="book-body">
      {pane && !embedded && <Attention />}
      <section className="book">
        <div className="gridbar">
          <button className="btn small ghost" title="Ctrl+Z" disabled={!meta?.can_undo} onClick={() => g().undo()}>Undo</button>
          <button className="btn small ghost" title="Ctrl+Y" disabled={!meta?.can_redo} onClick={() => g().redo()}>Redo</button>
          <i className="rule" /><button className="btn small ghost" onClick={() => g().rows()}>Rows and columns</button>
          <button className="btn small ghost" onClick={() => g().filter()}>Filter</button>
          <span className="sp" /><input ref={finder} type="search" className="find" aria-label="Find" placeholder="Find" value={seek} onChange={e => setSeek(e.target.value)}
            onKeyDown={e => { if (e.key === 'Enter') { e.preventDefault(); g().search(seek); } if (e.key === 'Escape') { finder.current.blur(); } }} /></div>
        <div className="fx"><span className="fx-ref">{cell.ref || '–'}</span><span className="fx-f">fx</span>
          <input ref={bar} className="fx-val" aria-label="Cell contents" placeholder="Click a cell to see its formula and its source" readOnly={!cell.input} value={typed ?? cell.text} onChange={e => setTyped(e.target.value)}
            onKeyDown={e => {
              if (e.key === 'Enter' && cell.input) { e.preventDefault(); if (typed !== null) g().typeInBar(typed); setTyped(null); bar.current.blur(); }
              if (e.key === 'Escape') { setTyped(null); bar.current.blur(); g().resetBar(); }
            }} />{cell.locked && <span className="fx-legend"><span className="badge">Locked</span></span>}</div>
        <div className="src-strip">{!cell.source ? <span className="muted" />
          : cell.source.sheet ? <button className="btn link small" onClick={() => g().go(cell.source.sheet, cell.source.cell)}>{cell.source.text}</button>
            : cell.source.page ? <button className="btn link small" onClick={() => setPage({ file: cell.source.file, page: cell.source.page })}>{cell.source.text}</button>
              : <span>{cell.source.text}</span>}
          {cell.first && <span className="muted">First build: {cell.first}</span>}<span className="sp" />
          {cell.formula && <button className="btn link small" title="Ctrl+[" onClick={() => g().follow()}>Go to the input</button>}<button className="btn link small" title="F5" onClick={() => g().back()}>Back</button></div>
        {message && <div className="say" role="status">{message}</div>}
        <div className="grid-box" ref={box}><div ref={host} className="grid-host" /><input ref={editor} className="cell-editor" hidden aria-label="Edit cell" />
          {menu && <div className="row-menu" role="menu" style={{ left: menu.x, top: menu.y }}>{menu.items.map(([k, l]) => <button key={k} role="menuitem" onClick={() => g().rowAction(k)}>{l}</button>)}</div>}
          {opening && <div className="grid-wait"><span className="spin on" />Opening the workbook…</div>}</div>
        <div className="key"><span className="input">Input</span><span className="calc">Calculated</span><span className="changed">Changed</span><span className="att">Needs attention</span><span className="sp" /><b>{stats}</b></div>
        <div className="tabs" role="tablist" ref={tabs}>{meta?.tabs.map(t => <button key={t.name} role="tab" className={[t.dark && 'dark', t.client && 'client'].filter(Boolean).join(' ') || undefined} aria-selected={t.name === active} onClick={() => g().go(t.name)}>{t.name}{t.flags > 0 && <span className="count">{t.flags}</span>}</button>)}</div>
      </section>
      {page && <aside className="doc-side" aria-label={page.file}>
        <div className="doc-side-hd"><span>{page.file}</span><span className="sp" />
          <button className="btn small ghost" disabled={page.page <= 1} onClick={() => setPage({ ...page, page: page.page - 1 })}>‹</button>
          <b>{page.page}</b>
          <button className="btn small ghost" onClick={() => setPage({ ...page, page: page.page + 1 })}>›</button>
          <button className="btn small ghost" aria-label="Close" onClick={() => setPage(null)}>×</button></div>
        <div className="doc-side-body"><img alt="" src={`/deals/${enc(id)}/docs/${enc(page.file)}/page/${page.page}.png`} /></div>
      </aside>}
    </div>
    {choosing && <Lines {...choosing} />}
    {panel === 'changes' && <Changes {...{ request, url }} filling={meta?.filling} go={(s, c) => { setPanel(null); g().go(s, c); }} close={() => { setPanel(null); g().check(); }} reload={() => { setPanel(null); g().reload(); }} />}
    {panel === 'versions' && <Versions request={request} close={() => setPanel(null)} restored={() => { setPanel(null); g().reload(); }} />}
    {panel === 'update' && <Update request={request} close={() => setPanel(null)} updated={() => { setPanel(null); g().reload(); screen.refresh(); }} />}
  </main>;
}

function Attention() {
  const { id, data, act, ask, showCell } = useScreen(), a = data.attention, count = a.fixes.length;
  const groups = data.questions.reduce((m, q) => m.set(q.from, [...(m.get(q.from) || []), q]), new Map());
  const decide = async (key, action) => {
    const reason = action === 'keep' ? await ask('Keep as is', 'Reason') : '';
    if (action === 'keep' && !reason) return;
    act(() => call(`/deals/${enc(id)}/attention/decision`, json({ action, key, reason })));
  };
  const [width, setWidth] = useState(() => +localStorage.getItem('pane-width') || 336);
  const drag = e => {
    e.preventDefault(); const x0 = e.clientX, w0 = width;
    const moveTo = m => setWidth(Math.min(720, Math.max(260, w0 + m.clientX - x0)));
    const stop = () => { window.removeEventListener('pointermove', moveTo); window.removeEventListener('pointerup', stop);
      setWidth(w => { localStorage.setItem('pane-width', w); return w; }); };
    window.addEventListener('pointermove', moveTo); window.addEventListener('pointerup', stop);
  };
  return <aside className="pane" aria-label="Needs attention" style={{ width }}>
    <i className="pane-drag" onPointerDown={drag} />
    <div className="pane-body">
      {count > 0 && <section><h2>To fix <span className="count">{count}</span></h2>{a.fixes.map(f => <article className="fix" key={f.key}><b>{f.name}</b>{f.files.map(x => <div className="muted small" key={x}>{x}</div>)}<Points items={f.points} />
        <div className="row">{f.find && <button className="btn link small" onClick={() => showCell(f.sheet, f.find)}>Show cell</button>}<span className="sp" /><button className="btn small" onClick={() => decide(f.key, 'client')}>Ask client</button><button className="btn small" onClick={() => decide(f.key, 'keep')}>Keep as is</button></div></article>)}</section>}
      <section><h2>Agents <span className="muted small">{data.agents.filter(x => ['done', 'blocked', 'error'].includes(x.status)).length} of {data.agents.length}</span></h2>
        {data.agents.map(ag => { const list = groups.get(ag.title) || []; return <details key={ag.name} open={list.length > 0 && ag.title === [...groups.keys()][0]}>
          <summary>{ag.title}<span className="sp" />{list.length > 0 && <span className="count">{list.length}</span>}<Status value={ag.status} /></summary>
          {ag.notes.length > 0 && <ul className="agent-notes small">{ag.notes.map((n, i) => <li key={i}>{n}</li>)}</ul>}
          {list.map(q => <Question key={q.id} q={q} compact />)}</details>; })}</section>
      {!count && !data.questions.length && !data.running && <p className="callout ok">Nothing to fix</p>}
      {a.with_client.length > 0 && <section><h2>With client</h2>{a.with_client.map(x => <article className="fix" key={x.name}>{x.name}</article>)}</section>}
      {a.kept.length > 0 && <section><h2>Kept as is</h2>{a.kept.map(x => <article className="fix" key={x.name}><b>{x.name}</b><div className="muted small">{x.reason}</div></article>)}</section>}
    </div>
    <div className="pane-checks"><h3>Checks</h3>{a.checks.map(c => <div key={c.label} className={c.failed ? 'bad' : ''}><span>{c.label}</span><b>{c.result}</b></div>)}</div>
  </aside>;
}

function Lines({ options, done }) {
  const [search, setSearch] = useState(''), found = options.filter(o => o.toLowerCase().includes(search.toLowerCase()));
  return <Dialog title="FSA line" onClose={() => done(null)}>
    <input type="search" autoFocus placeholder="Search" aria-label="Search lines" value={search} onChange={e => setSearch(e.target.value)} onKeyDown={e => { if (e.key === 'Enter' && found[0]) { e.preventDefault(); done(found[0]); } }} />
    <div className="line-options">{!search && <button onClick={() => done('')}>None</button>}{found.map(o => <button key={o} onClick={() => done(o)}>{o}</button>)}</div>
  </Dialog>;
}

const useLoad = (request, path) => {
  const [state, set] = useState({});
  useEffect(() => { request(path).then(data => set({ data })).catch(e => set({ error: e.message })); }, [request, path]);
  return state;
};
const Wait = ({ error }) => error ? <p className="err">{error}</p> : <div className="loading"><span className="spin on" /></div>;

function Changes({ request, url, filling, go, close, reload }) {
  const { data, error } = useLoad(request, '/changes'), [reasons, setReasons] = useState({}), [problem, setProblem] = useState('');
  const value = r => reasons[r.id] ?? r.reason ?? '';
  const restore = async r => {
    try { await request('/edit', json({ sheet: r.sheet, cell: r.cell, value: r.restore, reason: 'Formula restored' })); reload(); }
    catch (e) { setProblem(e.message); }
  };
  const store = r => request('/reason', json({ id: r.id, reason: value(r) }));
  const download = async () => {
    try {
      for (const r of data.changes) { if (r.needs_reason && !value(r).trim()) throw new Error(`Add a reason for ${r.label}.`); if (r.id in reasons) await store(r); }
      location.href = `${url}/download`; setTimeout(close, 1500);
    } catch (e) { setProblem(e.message); }
  };
  return <Dialog wide title="Changes" onClose={close} actions={data && <>{problem && <span className="err">{problem}</span>}<span className="sp" /><button className="btn" onClick={close}>Close</button>
    <button className="btn" onClick={() => { location.href = `${url}/download?draft=1`; }}>Download as draft</button><button className="btn primary" disabled={filling} onClick={download}>Confirm and download</button></>}>
    {!data ? <Wait error={error} /> : data.changes.length ? <table><thead><tr><th>Input</th><th>First build</th><th>Now</th><th>Goodwill moves by</th><th>By</th><th>Reason</th><th /></tr></thead>
      <tbody>{data.changes.map(r => <tr key={r.id}><td><button className="btn link" onClick={() => go(r.sheet, r.cell)}>{r.label}</button></td><td>{r.first}</td><td><b>{r.value}</b></td><td>{r.effect}</td><td>{r.by}</td>
        <td>{(r.needs_reason || r.reason) && <input type="text" aria-label={`Reason for ${r.label}`} value={value(r)} onChange={e => setReasons({ ...reasons, [r.id]: e.target.value })} onBlur={() => r.id in reasons && store(r).catch(e => setProblem(e.message))} />}</td>
        <td>{r.restore != null && <button className="btn small" onClick={() => restore(r)}>Restore formula</button>}</td></tr>)}</tbody></table> : <p>No changes since the first build.</p>}
  </Dialog>;
}

function Versions({ request, close, restored }) {
  const { data, error } = useLoad(request, '/versions'), { needName } = useScreen(), [problem, setProblem] = useState('');
  const restore = async n => { try { await needName(); await request('/version/restore', json({ n })); restored(); } catch (e) { setProblem(e.message); } };
  return <Dialog wide title="Versions" onClose={close} actions={<>{problem && <span className="err">{problem}</span>}<span className="sp" /><button className="btn" onClick={close}>Close</button></>}>
    {!data ? <Wait error={error} /> : <table><thead><tr><th>Version</th><th>What changed</th><th>By</th><th>Status</th><th /></tr></thead>
      <tbody>{data.versions.map((v, i) => <tr key={v.n}><td><b>v{v.n}</b></td><td>{v.note}</td><td>{v.by}</td><td>{v.status}</td><td>{i > 0 && <button className="btn small" onClick={() => restore(v.n)}>Restore</button>}</td></tr>)}</tbody></table>}
  </Dialog>;
}

function Update({ request, close, updated }) {
  const { data, error } = useLoad(request, '/update'), { needName } = useScreen(), [use, setUse] = useState({}), [problem, setProblem] = useState(''), [busy, setBusy] = useState(false);
  const key = r => `${r.sheet}!${r.cell}`, pick = r => use[key(r)] ?? (r.typed ? 'keep' : 'new');
  const apply = async () => {
    setBusy(true);
    try { await needName(); await request('/update', json({ choices: Object.fromEntries(data.rows.filter(r => r.cell).map(r => [key(r), pick(r)])) })); updated(); }
    catch (e) { setProblem(e.message); setBusy(false); }
  };
  return <Dialog wide title="Update workbook" onClose={close} actions={data && <>{problem && <span className="err">{problem}</span>}<span className="sp" /><button className="btn" onClick={close}>Not now</button><button className="btn primary" disabled={busy} onClick={apply}>Update workbook</button></>}>
    {!data ? <Wait error={error} /> : <>
      {data.summary.length > 0 && <><h3>Summary</h3><table><thead><tr><th>Figure</th><th>Current</th><th>New</th></tr></thead><tbody>{data.summary.map(m => <tr key={m.label}><td>{m.label}</td><td>{m.current}</td><td>{m.new}</td></tr>)}</tbody></table></>}
      <h3>Figures that differ</h3>{data.rows.length ? <table><thead><tr><th>Figure</th><th>Tab</th><th>Current</th><th>New</th><th>Use</th></tr></thead>
        <tbody>{data.rows.map((r, i) => <tr key={i}><td>{r.what}{r.typed && <> <span className="pill brand">You typed this</span></>}</td><td>{r.sheet}</td><td>{r.current}</td><td>{r.new}</td>
          <td>{r.cell ? <select aria-label={`Use for ${r.what}`} value={pick(r)} onChange={e => setUse({ ...use, [key(r)]: e.target.value })}><option value="new">New</option><option value="keep">Current</option></select> : 'New'}</td></tr>)}</tbody></table> : <p>No figures differ.</p>}</>}
  </Dialog>;
}
