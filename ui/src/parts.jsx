import { createContext, useContext, useEffect, useRef, useState } from 'react';

export const Screen = createContext(null);
export const useScreen = () => useContext(Screen);

export function Header({ children, right }) {
  const logo = document.getElementById('root').dataset.logo;
  return <header className="top">
    <a className="logo" href="/" aria-label="All cases">{logo ? <img src={logo} alt="GT" /> : <span className="wordmark">GT</span>}</a>
    {children}<span className="sp" />{right}
  </header>;
}

export function Dialog({ title, wide, onClose, actions, children }) {
  const ref = useRef(null);
  useEffect(() => { ref.current.showModal(); }, []);
  return <dialog ref={ref} className={wide ? 'wide' : ''} onCancel={e => { e.preventDefault(); onClose(); }}
    onMouseDown={e => { if (e.target === ref.current) onClose(); }}>
    <div className="dlg"><h2>{title}</h2><div className="dlg-body">{children}</div>{actions && <div className="dlg-actions">{actions}</div>}</div>
  </dialog>;
}

export function Ask({ title, label, done }) {
  const [value, setValue] = useState('');
  return <Dialog title={title} onClose={() => done('')}>
    <form onSubmit={e => { e.preventDefault(); if (value.trim()) done(value.trim()); }}>
      <label className="field">{label}<input type="text" autoFocus value={value} onChange={e => setValue(e.target.value)} autoComplete="off" /></label>
      <div className="dlg-actions"><button type="button" className="btn" onClick={() => done('')}>Cancel</button><button className="btn primary">OK</button></div>
    </form>
  </Dialog>;
}

const STATUS = { done: ['Done', 'done'], running: ['Working', 'running'], queued: ['Waiting', 'queued'], blocked: ['Needs input', 'low'], error: ['Could not finish', 'error'], not_run: ['Not run', 'not_run'] };
export function Status({ value }) {
  const [label, look] = STATUS[value] || STATUS.not_run;
  return <span className={`pill ${look}`}>{value === 'running' ? <span className="spin on" /> : <span className={`dot ${look}`} />}{label}</span>;
}

export function Points({ items }) {
  if (!items?.length) return null;
  return <ul className="points">{items.map((p, i) => {
    const m = /^(FY\d{2}[AE]?|\d{4}-\d{2}-\d{2}):\s*(.*)$/.exec(p);
    return <li key={i}>{m ? <><b>{m[1]}</b><span>{m[2]}</span></> : <span>{p}</span>}</li>;
  })}</ul>;
}

/** A question with its differences as a list. `compact` is the narrow pane beside the workbook. */
export function Question({ q, compact }) {
  const { answer, openEvidence } = useScreen();
  const [value, setValue] = useState(''), [busy, setBusy] = useState(false);
  const save = async e => {
    e.preventDefault(); setBusy(true);
    if (!await answer(q.id, value.trim())) setBusy(false);
  };
  return <article className={`ask ${q.blocking ? 'blocking' : ''}`}>
    {q.blocking && <span className="pill blocking">Must answer</span>}
    <p className="ask-text">{q.text}</p>
    <Points items={q.points} />
    {q.detail?.kind === 'names' && <table className="names-t mini"><thead><tr><th />{q.detail.years.map(y => <th key={y} className="n">{y}</th>)}</tr></thead>
      <tbody>{q.detail.names.map(n => <tr key={n.name}><td>{n.name}</td>{n.values.map((v, k) => <td key={k} className="n">{v ? v.toFixed(1) : '–'}</td>)}</tr>)}</tbody></table>}
    {q.note && <p className="muted small">{q.note}</p>}
    {q.evidence && <button className="btn link small" onClick={() => openEvidence(q.evidence)}>See the evidence →</button>}
    <form onSubmit={save} className={compact ? 'stack' : ''}>
      {q.options.length
        ? <div className="choices">{q.options.map(o => <label key={o}><input type="radio" name={q.id} checked={value === o} onChange={() => setValue(o)} />{o[0].toUpperCase() + o.slice(1)}</label>)}</div>
        : <input type="text" aria-label="Answer" placeholder="Type your answer" value={value} onChange={e => setValue(e.target.value)} />}
      <button className="btn small primary" disabled={!value.trim() || busy}>{busy ? 'Saving…' : 'Save answer'}</button>
    </form>
  </article>;
}

/** The evidence panel: the server's evidence view, opened over the screen and followed inside it. */
export function Drawer({ href, onClose, onQuestions }) {
  const [at, setAt] = useState(href), [html, setHtml] = useState(''), body = useRef(null);
  useEffect(() => setAt(href), [href]);
  useEffect(() => {
    let live = true; setHtml('');
    fetch(at, { headers: { 'X-Panel': '1' } }).then(r => r.ok ? r.text() : Promise.reject()).then(t => { if (live) setHtml(t); })
      .catch(() => live && setHtml('<div class="ev-sec"><p class="muted">No source recorded.</p></div>'));
    return () => { live = false; };
  }, [at]);
  useEffect(() => {
    const key = e => { if (e.key === 'Escape') { e.stopPropagation(); onClose(); } };
    window.addEventListener('keydown', key, true); return () => window.removeEventListener('keydown', key, true);
  }, [onClose]);
  useEffect(() => {                                   // bring the figure into view inside each preview, not the whole panel
    for (const at of body.current?.querySelectorAll('.xl .x-focus, .pdfwin .hl.focus') || []) {
      const box = at.closest('.xl, .pdfwin'), a = at.getBoundingClientRect(), b = box.getBoundingClientRect();
      box.scrollTo(box.scrollLeft + a.left - b.left - 120, box.scrollTop + a.top - b.top - 100);
    }
  }, [html]);
  const click = e => {
    const go = e.target.closest('[hx-get]');
    if (go) { e.preventDefault(); e.stopPropagation(); setAt(go.getAttribute('hx-get')); return; }
    if (e.target.closest('a[href$="#questions"]')) { e.preventDefault(); e.stopPropagation(); onQuestions(); }
  };
  return <><div className="veil" onClick={onClose} /><aside className="evidence" role="dialog" aria-label="Evidence">
    <div className="drawer-top"><b>Evidence</b><button className="x" aria-label="Close" onClick={onClose}>×</button></div>
    <div id="drawer-body" ref={body} onClickCapture={click}>
      {html ? <div dangerouslySetInnerHTML={{ __html: html }} /> : <div className="loading"><span className="spin on" /></div>}</div>
  </aside></>;
}
