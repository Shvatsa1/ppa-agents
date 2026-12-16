import { useCallback, useEffect, useRef, useState } from 'react';
import { call, enc, form, json, person } from './api.js';
import { Ask, Drawer, Header, Screen } from './parts.jsx';
import Files from './files.jsx';
import Agents from './agents.jsx';
import Workbook from './workbook.jsx';

const VIEWS = ['files', 'agents', 'workbook'];
const first = c => c.built ? 'workbook' : c.running || c.ran ? 'agents' : 'files';

export default function Case({ id }) {
  const query = new URLSearchParams(location.search);
  const [data, setData] = useState(null), [error, setError] = useState(''), [notice, setNotice] = useState('');
  const [view, setViewState] = useState(VIEWS.includes(query.get('view')) ? query.get('view') : null);
  const [agent, setAgent] = useState(query.get('agent'));
  const [evidence, setEvidence] = useState(query.get('evidence')?.startsWith('/deals/') ? query.get('evidence') : null), [asking, setAsking] = useState(null), [cell, setCell] = useState(null);
  const api = `/api/deals/${enc(id)}`, was = useRef(null);

  const refresh = useCallback(async () => {
    try { const d = await call(api); setData(d); setError(''); } catch (e) { setError(e.message); }
  }, [api]);
  const setView = useCallback((name, at) => {
    setViewState(name); if (at) setAgent(at);
    history.pushState({}, '', `${location.pathname}?view=${name}${at ? `&agent=${at}` : ''}`);
  }, []);

  useEffect(() => { refresh(); }, [refresh]);
  useEffect(() => {
    const back = () => { const q = new URLSearchParams(location.search); setViewState(VIEWS.includes(q.get('view')) ? q.get('view') : null); if (q.get('agent')) setAgent(q.get('agent')); };
    window.addEventListener('popstate', back); return () => window.removeEventListener('popstate', back);
  }, []);
  const quick = !!data && (data.running || data.reading);
  useEffect(() => {
    let live = true, timer;
    const tick = async () => { if (!document.hidden) await refresh(); if (live) timer = setTimeout(tick, quick ? 2000 : 15000); };
    timer = setTimeout(tick, quick ? 2000 : 15000);
    return () => { live = false; clearTimeout(timer); };
  }, [quick, refresh]);
  const now = view || (data && first(data));
  useEffect(() => {                                  // the workbook opens by itself the moment there is one
    if (!data) return;
    if (was.current === false && data.built && now === 'agents') setView('workbook');
    was.current = data.built;
  }, [data, now, setView]);

  const closeEvidence = useCallback(() => setEvidence(null), []);
  const ask = (title, label) => new Promise(done => setAsking({ title, label, done: v => { setAsking(null); done(v); } }));
  const act = async work => { try { setNotice(''); await work(); await refresh(); return true; } catch (e) { setNotice(e.message); return false; } };
  const screen = {
    id, api, data, refresh, act, ask, setView, setNotice, openEvidence: setEvidence,
    showCell: (sheet, words) => { setCell({ sheet, words }); if (now !== 'workbook') setView('workbook'); },
    build: () => act(async () => { await call(`${api}/build`, json()); setView('agents'); }),
    answer: (qid, value) => act(() => call(`/deals/${enc(id)}/questions/${enc(qid)}/answer`, form({ answer: value }))),
    needName: async () => {
      if (person.get()) return;
      const name = await ask('Your name', 'Name');
      if (!name) throw new Error('Enter your name to edit.');
      person.set(name);
    },
  };

  if (!data) return <div className="page"><Header /><div className="loading">{error ? <p className="err">{error}</p> : <span className="spin on" />}</div></div>;
  const d = data.deal, over = data.agents.filter(a => ['done', 'blocked', 'error'].includes(a.status)).length, held = data.files.some(f => f.held);
  const steps = [
    { key: 'files', name: 'Files', done: data.files.length > 0 && !data.reading && !held, busy: data.reading,
      note: data.reading ? 'Recognising' : held ? 'Check types' : `${data.files.length} added` },
    { key: 'agents', name: 'Agents', done: data.ran && !data.running, busy: data.running,
      note: data.running ? `${over} of ${data.agents.length} done` : data.ran ? data.questions.length ? `${data.questions.length} questions` : 'Done' : 'Not run' },
    { key: 'workbook', name: 'Workbook', done: data.built && !data.filling, busy: data.filling, off: !data.built,
      note: data.filling ? 'Filling in' : data.built ? 'Ready' : 'Not built' },
  ];
  return <Screen.Provider value={screen}><div className={`page ${now === 'workbook' ? 'fixed' : ''}`}>
    <Header right={<nav className="steps" aria-label="Steps">{steps.map((s, i) => <button key={s.key} disabled={s.off} aria-current={now === s.key ? 'step' : undefined}
      className={s.done ? 'done' : ''} onClick={() => setView(s.key)}>
      <span className="n">{s.busy ? <span className="spin on" /> : s.done ? '✓' : i + 1}</span><span className="lab"><b>{s.name}</b><small>{s.note}</small></span></button>)}</nav>}>
      <div className="case-name"><h1><a href="/">Cases</a> <i>/</i> {d.name}</h1>
        <div className="facts">{d.target && <span className="fact"><b>Target</b>{d.target}</span>}<span className="fact"><b>Standard</b>{d.standard}</span>
          <span className="fact"><b>Unit</b>{d.unit}</span><span className="fact"><b>Valuation date</b>{d.valuation_date || 'Not set'}</span></div></div>
    </Header>
    {(notice || error) && <div className="notice" role="status"><span>{notice || error}</span><button className="x" aria-label="Close" onClick={() => setNotice('')}>×</button></div>}
    {now === 'files' && <Files />}
    {now === 'agents' && <Agents selected={agent} select={name => setView('agents', name)} />}
    {now === 'workbook' && (data.built ? <Workbook wanted={cell} /> : <div className="loading"><p className="muted">Not built</p></div>)}
    {evidence && <Drawer href={evidence} onClose={closeEvidence} onQuestions={() => { closeEvidence(); setView('agents'); }} />}
    {asking && <Ask {...asking} />}
  </div></Screen.Provider>;
}
