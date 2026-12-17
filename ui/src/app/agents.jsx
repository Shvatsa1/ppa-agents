// Agents: every agent with what is open, and one agent's page (inputs, what it does, output, its questions).
import { useEffect, useState } from 'react';
import AgentPanel, { openCount } from './panel.jsx';
import { Badge, Icon, Link, enc, getJson, navigate, toast, when } from './util.jsx';

// how long the agent's last run took; while it runs, how long so far
function took(a, busy) {
  if (!a.started) return '';
  const end = busy && a.status === 'running' ? Date.now() : Date.parse(a.last_run || '');
  const s = Math.round((end - Date.parse(a.started)) / 1000);
  if (!(s >= 0)) return '';
  return s < 60 ? `${s} s` : `${Math.floor(s / 60)} min ${s % 60} s`;
}

export function AgentList({ d }) {
  const id = d.deal.id;
  return <>
    <div className="block-hd"><div><h2>Agents</h2></div></div>
    <section className="panel"><table className="tbl agent-list">
      <thead><tr><th>Agent</th><th>Status</th><th>Last run</th><th className="r">Time</th><th className="r">Open</th><th></th></tr></thead>
      <tbody>{d.board.map(a => {
        const busy = d.running && ['queued', 'running'].includes(a.status), k = openCount(d, a), href = `/deals/${enc(id)}?step=agents&agent=${a.name}`;
        return <tr key={a.name} onClick={() => navigate(href)}>
          <td><Link href={href}><strong>{a.title}</strong></Link><small>{a.plain}</small></td>
          <td>{a.status !== 'not_run' && <Badge dot tone={busy ? 'brand' : a.tone}>{busy ? 'Running' : a.status_label}</Badge>}</td>
          <td className="muted">{when(a.last_run)}</td>
          <td className="r muted">{took(a, busy)}</td>
          <td className="r">{!!k && <Badge tone="amber">{k}</Badge>}</td>
          <td className="r"><Icon name="chevron-right" /></td></tr>;
      })}</tbody>
    </table></section>
  </>;
}

export function AgentPage({ d, name }) {
  const id = d.deal.id, a = d.board.find(x => x.name === name);
  const [spec, setSpec] = useState(null);
  useEffect(() => { getJson(`/api/page/deals/${enc(id)}/agents/${enc(name)}`).then(setSpec).catch(e => toast(e.message)); }, [id, name]);
  if (!a) return <AgentList d={d} />;
  const busy = d.running && ['queued', 'running'].includes(a.status);
  return <>
    <div className="block-hd"><div>
      <div className="crumb"><Link href={`/deals/${enc(id)}?step=agents`}>Agents</Link><span>/</span></div>
      <h2>{a.title} agent{a.status !== 'not_run' && <> <Badge dot tone={busy ? 'brand' : a.tone}>{busy ? 'Running' : a.status_label}</Badge></>}</h2>
      {spec && <p>{spec.purpose}</p>}</div>
      {name === 'data_entry' && <Link className="btn" href={`/deals/${enc(id)}?step=mapping`}><Icon name="arrow-left-right" />Line mapping</Link>}</div>
    <div className="agent-page">
      <div className="agent-spec">{spec && <>
        <section className="panel"><div className="panel-hd"><h3>Inputs</h3></div><div className="panel-bd">
          <ul className="ap-list">{spec.inputs.map((i, n) => <li key={n}><Icon name={i.required ? 'circle-check' : 'circle'} /><span>{i.what}<small>{i.from}</small></span></li>)}</ul>
          {!!a.needs.length && <p className="muted">After {a.needs.join(', ')}</p>}</div></section>
        <section className="panel"><div className="panel-hd"><h3>What it does</h3></div><div className="panel-bd">
          <ol className="agent-does">{spec.does.map((x, n) => <li key={n}>{x}</li>)}</ol>
          {!!spec.checks.length && <><h4>Checks</h4><ul className="ap-list">{spec.checks.map((c, n) => <li key={n}><Icon name="list-checks" /><span>{c}</span></li>)}</ul></>}</div></section>
        <section className="panel"><div className="panel-hd"><h3>Output</h3></div><div className="panel-bd">
          <ul className="ap-list">{spec.outputs.map((o, n) => <li key={n}><Icon name="arrow-right" /><span>{o.what}{o.tab && <small>{o.tab}</small>}</span></li>)}</ul>
          {!!spec.tabs.length && <div className="cot-chips">{spec.tabs.map(t => <span key={t} className="chip">{t}</span>)}</div>}</div></section>
      </>}</div>
      <aside className="ap agent-q" aria-label="Queries"><AgentPanel d={d} only={name}
        onMapping={() => navigate(`/deals/${enc(id)}?step=mapping&tab=unused`)} /></aside>
    </div>
  </>;
}
