// The editable grid inside the workspace page (app/templates/workspace.html): the page around it, the agent
// panel and the cell card are drawn by the server; this draws the workbook pane only.
import { useCallback, useEffect, useState } from 'react';
import { call, enc, person } from './api.js';
import { Ask, Screen } from './parts.jsx';
import Workbook from './workbook.jsx';

export default function Embedded({ id, first, onCell, onSheet }) {
  const [data, setData] = useState(null), [error, setError] = useState(''), [notice, setNotice] = useState('');
  const [asking, setAsking] = useState(null), [cell, setCell] = useState(null);
  const api = `/api/deals/${enc(id)}`;
  const refresh = useCallback(async () => {
    try { setData(await call(api)); setError(''); } catch (e) { setError(e.message); }
  }, [api]);

  useEffect(() => { refresh(); }, [refresh]);
  const quick = !!data && (data.running || data.filling);
  useEffect(() => {
    let live = true, timer;
    const tick = async () => { if (!document.hidden) await refresh(); if (live) timer = setTimeout(tick, quick ? 2000 : 15000); };
    timer = setTimeout(tick, quick ? 2000 : 15000);
    return () => { live = false; clearTimeout(timer); };
  }, [quick, refresh]);
  useEffect(() => {                                  // the panel's runs and answers: read the case again
    const again = () => refresh();
    const names = ['agents-done', 'agents-changed', 'workbook-changed', 'run-started', 'deal-changed'];
    names.forEach(n => document.body.addEventListener(n, again));
    return () => names.forEach(n => document.body.removeEventListener(n, again));
  }, [refresh]);

  const ask = (title, label) => new Promise(done => setAsking({ title, label, done: v => { setAsking(null); done(v); } }));
  const act = async work => { try { setNotice(''); await work(); await refresh(); return true; } catch (e) { setNotice(e.message); return false; } };
  const screen = {
    id, api, data, refresh, act, ask, setNotice, setView: () => {}, onCell, onSheet,
    openEvidence: href => window.htmx?.ajax('GET', href, { target: '#drawer-body' }),
    showCell: (sheet, words) => setCell({ sheet, words }),
    needName: async () => {
      if (person.get()) return;
      const name = await ask('Your name', 'Name');
      if (!name) throw new Error('Enter your name to edit.');
      person.set(name);
    },
  };
  if (!data) return <div className="empty-state">{error ? <span className="err">{error}</span> : <span className="spin on" />}</div>;
  const over = data.agents.filter(a => ['done', 'blocked', 'error'].includes(a.status)).length;
  return <Screen.Provider value={screen}>
    {notice && <div className="say" role="status">{notice}</div>}
    {data.built ? <Workbook embedded wanted={cell} first={first} />
      : <div className="empty-state">{data.running ? <><span className="spin on" /><span>Agents are still filling the workbook · {over} of {data.agents.length} done. You can edit it when they finish.</span></>
        : <span className="muted">Not built</span>}</div>}
    {asking && <Ask {...asking} />}
  </Screen.Provider>;
}
