import { useEffect, useMemo, useState } from 'react';
import { call, clock, enc, form, json } from './api.js';
import { Question, Status, useScreen } from './parts.jsx';

const useNow = on => {
  const [now, set] = useState(Date.now());
  useEffect(() => { if (!on) return undefined; const t = setInterval(() => set(Date.now()), 1000); return () => clearInterval(t); }, [on]);
  return now;
};
const since = (ts, now) => ts ? clock(Math.max(0, (now - Date.parse(ts)) / 1000)) : '';

export default function Agents({ selected, select }) {
  const { id, data, build, setView, openEvidence } = useScreen();
  const now = useNow(data.running);
  const agent = data.agents.find(a => a.name === selected) || data.agents.find(a => a.status === 'running') || data.agents.find(a => a.questions) || data.agents[0];
  const over = data.agents.filter(a => ['done', 'blocked', 'error'].includes(a.status)).length;
  const working = data.agents.filter(a => a.status === 'running');
  const mine = data.questions.filter(q => q.agent === agent.name);
  const pairs = mine.filter(q => q.detail?.kind === 'names'), questions = mine.filter(q => q.detail?.kind !== 'names'), answered = data.answered.filter(q => q.from === agent.title);
  const figure = f => openEvidence(`/deals/${enc(id)}/evidence/figure?path=${enc(f.path)}&label=${enc(f.label)}&agent=${enc(agent.title)}`);
  const checking = data.reading || data.files.some(f => f.held);
  return <main className="wrap">
    <section className="panel stage"><div className="bd">
      {data.running ? <>
        <div className="stage-row"><h2>{working.length ? working.map(a => a.title).join(', ') : 'Starting'}</h2><span className="sp" /><span className="muted">{over} of {data.agents.length} done{data.started && ` · ${since(data.started, now)}`}</span></div>
        <div className="progress"><i style={{ width: `${Math.max(3, 100 * over / data.agents.length)}%` }} /></div>
        <p className="muted">{data.filling ? 'The workbook is open and fills in as each agent finishes.' : data.built ? 'The workbook stays open. You choose what to update when the agents finish.' : 'Next: the workbook opens here when Data Entry has read the statements.'}</p>
      </> : data.built ? <div className="stage-row"><h2>{data.questions.length ? `${data.questions.length} questions open` : 'All agents have finished'}</h2><span className="sp" /><button className="btn primary" onClick={() => setView('workbook')}>Open workbook</button></div>
        : <div className="stage-row"><h2>{data.ran ? 'The workbook was not built' : 'Agents have not run'}</h2><span className="sp" /><button className="btn" onClick={() => setView('files')}>Files</button>
          <button className="btn primary" disabled={!data.files.length || checking} onClick={build}>Build workbook</button></div>}
    </div></section>
    <div className="agents-view">
      <nav className="panel agent-nav" aria-label="Agents">{data.agents.map(a => <button key={a.name} aria-current={a.name === agent.name} onClick={() => select(a.name)}>
        <span className="t">{a.title}{a.status === 'blocked' && a.missing && <small>{a.missing}</small>}{a.status === 'running' && a.started && <small>{since(a.started, now)}</small>}</span>
        {a.questions > 0 && <span className="count" title="Open questions">{a.questions}</span>}<Status value={a.status} /></button>)}</nav>
      <div className="agent-main">
        <section className="panel"><div className="hd"><h2>{agent.title}</h2><Status value={agent.status} /></div>
          <div className="bd">{agent.what && <p>{agent.what}</p>}
            {agent.missing && <p className="callout warn">{agent.missing}. <button className="btn link" onClick={() => setView('files')}>Add file</button></p>}
            {agent.figures.length > 0 && <div className="figs">{agent.figures.map(f => {
              const inside = <><span className="k">{f.label}</span><span className={`v ${f.blank ? 'blank' : ''}`}>{f.text}{f.unit && <small> {f.unit}</small>}</span>{f.suggested && <span className="pill low">Suggested</span>}</>;
              return f.path ? <button key={f.label} className="fig-tile" onClick={() => figure(f)}>{inside}</button> : <div key={f.label} className="fig-tile plain">{inside}</div>;
            })}</div>}
            {agent.notes.length > 0 && <><h3 className="mini">Read in the document</h3><ul className="agent-notes">{agent.notes.map((n, i) => <li key={i}>{n}</li>)}</ul></>}
          </div></section>
        {pairs.length > 0 && <Names pairs={pairs} />}
        {questions.length > 0 && <section className="panel"><div className="hd"><h3>Questions</h3><span className="muted small">{questions.length} open</span></div><div className="bd flush">{questions.map(q => <Question key={q.id} q={q} />)}</div></section>}
        {agent.name === 'data_entry' && data.lines.mapped + data.lines.unused > 0 && <Lines />}
        {answered.length > 0 && <details className="panel answered"><summary>Answered ({answered.length})</summary><table><tbody>{answered.map(q => <tr key={q.id}><td>{q.text}</td><td><b>{q.answer}</b></td></tr>)}</tbody></table></details>}
      </div>
    </div>
  </main>;
}

function Lines() {
  const { api, id, data, act, openEvidence, needName } = useScreen();
  const [all, setAll] = useState(null), [tab, setTab] = useState(data.lines.confirm ? 'confirm' : 'mapped'), [search, setSearch] = useState(''), [busy, setBusy] = useState('');
  const key = `${data.lines.confirm}/${data.lines.mapped}/${data.lines.unused}`;
  useEffect(() => { call(`${api}/lines`).then(setAll).catch(() => {}); }, [api, key]);
  const rows = useMemo(() => (all?.rows || []).filter(r => (tab === 'confirm' ? !r.sure && r.fsa : tab === 'mapped' ? r.fsa : !r.fsa)
    && r.label.toLowerCase().includes(search.toLowerCase())), [all, tab, search]);
  const confirm = async ids => { setBusy('all'); await act(() => call(`${api}/lines/confirm`, json({ ids }))); setBusy(''); };
  const change = async (r, fsa) => {
    setBusy(r.id);
    await act(async () => {
      if (data.built) { await needName(); await call(`/deals/${enc(id)}/workbook/map`, json({ id: r.id, fsa_id: fsa || 'unmapped' })); }
      else {
        const response = await fetch(`/deals/${enc(id)}/mappings/${enc(r.id)}`, form({ fsa_id: fsa || 'unmapped' }));
        if (!response.ok) throw new Error('The line could not be saved.');
      }
      setAll(await call(`${api}/lines`));
    });
    setBusy('');
  };
  return <section className="panel"><div className="hd"><h3>Line mapping</h3>
    <div className="seg">{[['confirm', 'To confirm'], ['mapped', 'Mapped'], ['unused', 'Not used']].map(([k, l]) => <button key={k} aria-pressed={tab === k} onClick={() => setTab(k)}>{l} <small>{data.lines[k]}</small></button>)}</div>
    <span className="sp" /><input type="search" placeholder="Search" aria-label="Search lines" value={search} onChange={e => setSearch(e.target.value)} />
    {tab === 'confirm' && rows.length > 0 && <button className="btn small primary" disabled={!!busy} onClick={() => confirm(rows.map(r => r.id))}>{rows.length === 1 ? 'Confirm 1 line' : `Confirm these ${rows.length}`}</button>}</div>
    <div className="bd flush lines">{!all ? <div className="loading"><span className="spin on" /></div> : rows.length ? <table><thead><tr><th>Client line</th><th>FSA line</th><th>Matched by</th><th>Source</th>{tab === 'confirm' && <th />}</tr></thead>
      <tbody>{rows.map(r => <tr key={r.id}><td><b>{r.label}</b>{r.total && <> <span className="pill">Total</span></>}</td>
        <td><select aria-label={`FSA line for ${r.label}`} value={r.fsa} disabled={busy === r.id || data.running} onChange={e => change(r, e.target.value)}><option value="">Not used</option>
          {r.fsa && !all.options.some(o => o.id === r.fsa) && <option value={r.fsa}>{r.fsa_label}</option>}{all.options.map(o => <option key={o.id} value={o.id}>{o.label}</option>)}</select></td>
        <td className="small">{r.by}</td>
        <td><button className="btn link small src" title={r.file} onClick={() => openEvidence(`/deals/${enc(id)}/evidence/mapping?mid=${enc(r.id)}`)}>{r.file}<br />{r.where}</button></td>
        {tab === 'confirm' && <td><button className="btn small" disabled={!!busy} onClick={() => confirm([r.id])}>Confirm</button></td>}</tr>)}</tbody></table> : <p className="empty">Nothing here.</p>}</div></section>;
}

const num = v => v ? v.toLocaleString('en-IN', { minimumFractionDigits: 1, maximumFractionDigits: 1 }) : '–';

/** Similar customer names, side by side by year: each pair same or separate, any name not a customer, one save. */
function Names({ pairs }) {
  const { id, act } = useScreen();
  const [pick, setPick] = useState({}), [out, setOut] = useState({}), [busy, setBusy] = useState(false);
  const years = pairs[0].detail.years, unit = pairs[0].detail.unit;
  const chosen = Object.keys(pick).length + Object.values(out).filter(Boolean).length;
  const save = async () => {
    setBusy(true);
    const exclude = Object.entries(out).filter(([, v]) => v).map(([name]) => ({ name, reason: 'not_a_customer' }));
    const ok = await act(() => call(`/api/deals/${enc(id)}/names`, json({ answers: pick, exclude })));
    if (ok) { setPick({}); setOut({}); }
    setBusy(false);
  };
  return <section className="panel names"><div className="hd"><h3>Similar customer names</h3><span className="muted small">{pairs.length} pairs · {unit}</span></div>
    <div className="bd flush"><table className="names-t">
      <thead><tr><th>Customer</th>{years.map(y => <th key={y} className="n">{y}</th>)}<th>Same customer?</th><th>Not a customer</th></tr></thead>
      {pairs.map(q => <tbody key={q.id}>{q.detail.names.map((n, i) => <tr key={n.name} className={i ? 'second' : ''}>
        <td>{n.name}</td>{n.values.map((v, k) => <td key={k} className="n">{num(v)}</td>)}
        {i === 0 && <td rowSpan={2} className="pick">
          <label><input type="radio" name={q.id} checked={pick[q.id] === q.options[0]} onChange={() => setPick({ ...pick, [q.id]: q.options[0] })} />Same, as “{q.detail.into}”</label>
          <label><input type="radio" name={q.id} checked={pick[q.id] === q.options[1]} onChange={() => setPick({ ...pick, [q.id]: q.options[1] })} />Separate</label>
        </td>}
        <td className="pick"><input type="checkbox" aria-label="Not a customer" checked={!!out[n.name]} onChange={e => setOut({ ...out, [n.name]: e.target.checked })} /></td>
      </tr>)}</tbody>)}
    </table>
    <div className="names-save"><button className="btn primary small" disabled={!chosen || busy} onClick={save}>{busy ? 'Saving…' : 'Save'}</button></div></div>
  </section>;
}
