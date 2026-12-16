// One agent's side of the deal: what waits on the analyst, set-aside cards, changes, accepted gaps, checks passed,
// answers and what the agent did (was partials/agent_panel.html). `only` fixes the agent (its page under Agents);
// without it a picker chooses among all of them.
import { useEffect, useState } from 'react';
import { IssueCard, MovedEditCard, QuestionCard, ReviewCard } from './cards.jsx';
import { Badge, Icon, act, enc, goto, num, post, useLater, when } from './util.jsx';

const MARK = { complete: 'circle-check', active: 'loader-circle', pending: 'circle', warn: 'triangle-alert', error: 'circle-x' };

export function deOpen(d) { return d.issues.length + d.review.length + d.moved_edits.length; }
export function openCount(d, a) { return a.open_questions + (a.name === 'data_entry' ? deOpen(d) : 0); }

export default function AgentPanel({ d, only, onFold, onMapping }) {
  const id = d.deal.id;
  const board = only ? d.board.filter(a => a.name === only) : d.board;
  const first = board.find(a => a.open_questions);
  const live = d.running && board.find(a => a.status === 'running');
  const auto = live ? live.name : deOpen(d) || !first ? 'data_entry' : first.name;
  const [picked, setPicked] = useState(() => { try { return localStorage.getItem(`ppa:${id}:agent`) || ''; } catch { return ''; } });
  const shown = only || (picked === '-' ? '' : board.some(a => a.name === picked) ? picked : auto);
  const pick = name => { setPicked(name); try { localStorage.setItem(`ppa:${id}:agent`, name); } catch { /* private mode */ } };
  useEffect(() => {                                  // a cell's card asks for one card: show its agent and open it
    const on = e => {
      const card = e.detail, q = card.startsWith('q:') && d.questions.find(x => `q:${x.id}` === card);
      if (!only) pick(q ? q.agent : 'data_entry');
      setTimeout(() => {
        const el = document.querySelector(`[data-card="${CSS.escape(card)}"]`);
        if (el) { el.open = true; el.scrollIntoView({ block: 'nearest', behavior: 'smooth' }); }
      }, 50);
    };
    document.body.addEventListener('show-card', on);
    return () => document.body.removeEventListener('show-card', on);
  });
  if (!board.length) return null;
  if (only) return <section className="agentp" id="agent-panel"><Agent d={d} a={board[0]} only={only} onMapping={onMapping} /></section>;
  return <section className="agentp" id="agent-panel">
    {onFold && <div className="ap-top"><button className="iconbtn" type="button" aria-label="Hide the agent panel" title="Hide the agent panel" onClick={onFold}><Icon name="arrow-left" /></button></div>}
    <ul className="ap-agents">{board.map(x => {
      const on = x.name === shown, busy = d.running && ['queued', 'running'].includes(x.status), k = openCount(d, x);
      return <li key={x.name} className={on ? 'on' : ''}>
        <button className="ap-row" type="button" aria-expanded={on} onClick={() => pick(on ? '-' : x.name)}>
          <Icon name="chevron-right" cls="chev" /><span className="nm">{x.title}</span>
          {!!k && !busy && <Badge tone="amber">{k} open</Badge>}
          {x.status !== 'not_run' && <Badge dot tone={busy ? 'brand' : x.tone}>{busy ? 'Running' : x.status_label}</Badge>}
        </button>
        {on && <Agent d={d} a={x} listed onMapping={onMapping} />}
      </li>;
    })}</ul>
  </section>;
}

function Agent({ d, a, only, listed, onMapping }) {
  const id = d.deal.id, de = a.name === 'data_entry';
  const busy = d.running && ['queued', 'running'].includes(a.status);
  const st = busy ? 'running' : a.status;
  const [later, toggle] = useLater(id);
  const mine = d.questions.filter(q => q.agent === a.name);
  const cards = [];
  if (de) d.issues.filter(i => i.blocking).forEach(i => cards.push([`c:${i.key}`, p => <IssueCard key={i.key} d={d} i={i} onMapping={onMapping} {...p} />]));
  mine.forEach((q, n) => cards.push([`q:${q.id}`, p => <QuestionCard key={q.id} d={d} q={q} open={n === 0 && !d.not_final} {...p} />]));
  if (de) d.moved_edits.forEach(e => cards.push([`e:${e.id}`, p => <MovedEditCard key={e.id} d={d} e={e} {...p} />]));
  if (de) d.review.forEach(r => cards.push([`m:${r.m.id}`, p => <ReviewCard key={r.m.id} d={d} r={r} {...p} />]));
  if (de) d.issues.filter(i => !i.blocking).forEach(i => cards.push([`c:${i.key}`, p => <IssueCard key={i.key} d={d} i={i} onMapping={onMapping} {...p} />]));
  const here = cards.filter(([k]) => !later[k]), away = cards.filter(([k]) => later[k]);
  const answered = d.answered.filter(q => q.agent === a.name);
  const p = { later, toggle };
  return <div className="ap-agent" data-agent={a.name}>
    {listed ? <p className="ap-when">{busy ? (de ? 'Reading and mapping the files' : 'Running') : a.last_run ? `Last run ${when(a.last_run)}` : 'Not run yet'}</p>
      : <header className="ap-hd"><div><h3>{a.title} agent</h3>
        <p>{busy ? (de ? 'Reading and mapping the files' : 'Running') : a.last_run ? `Last run ${when(a.last_run)}` : 'Not run yet'}</p></div>
        {st !== 'not_run' && <Badge dot tone={busy ? 'brand' : a.tone}>{busy ? 'Running' : a.status_label}</Badge>}
      </header>}
    {a.error && <div className="callout rose"><Icon name="circle-x" /><div className="callout-body"><strong>The run failed</strong>{a.error}</div></div>}

    {!busy && a.last_run && !a.error && <>
      <div className="ap-sec">
        <h4>Waiting on you<span className="n">{here.length}</span></h4>
        {here.map(([, draw]) => draw(p))}
        {!cards.length && <div className="callout emerald"><Icon name="circle-check" /><div className="callout-body"><strong>Nothing is waiting on you</strong>
          {d.output && 'The workbook is ready to check and download.'}</div></div>}
      </div>
      {!!away.length && <details className="ap-fold"><summary><Icon name="chevron-right" cls="chev" />Set aside<span className="n">{away.length}</span></summary>
        <div>{away.map(([, draw]) => draw(p))}</div></details>}
    </>}

    {de && !!d.edits.length && <details className="ap-fold" open><summary><Icon name="chevron-right" cls="chev" />Your changes<span className="n">{d.edits.length}</span></summary>
      <ul className="ap-edits">{d.edits.map(e => {
        const ref = d.cell_refs[`${e.fsa_id}|${e.period}`];
        return <li key={e.id}><div>{ref ? <button className="linkish" type="button" onClick={() => goto(id, ref)}>{e.name}, {e.period}</button> : `${e.name}, ${e.period}`}
          <p>{e.applied ? <>{e.original != null ? num(e.original, 2) : 'blank'} → <strong>{num(e.value, 2)}</strong>. {e.reason}</> : 'Not applied: this line now feeds another FSA line.'}</p></div>
          <button className="iconbtn" type="button" title="Undo" aria-label="Undo this change" disabled={d.running}
            onClick={() => act(() => post(`/deals/${enc(id)}/figures/${enc(e.id)}/undo`))}><Icon name="undo-2" /></button></li>;
      })}</ul></details>}
    {de && !!d.accepted.length && !d.running && <details className="ap-fold" open><summary><Icon name="chevron-right" cls="chev" />Accepted gaps<span className="n">{d.accepted.length}</span></summary>
      <ul className="ap-edits">{d.accepted.map(i => <li key={i.key}><div>{i.title}
        <p>{i.gaps.filter(g => g.diff).map(g => `${g.period} ${num(g.diff)}`).join(', ')}{i.kind !== 'years' ? '. ' : ''}{i.accepted?.reason}</p></div>
        <button className="iconbtn" type="button" title="Take the acceptance back" aria-label="Take the acceptance back"
          onClick={() => act(() => post(`/deals/${enc(id)}/issues/reopen`, { key: i.key }))}><Icon name="undo-2" /></button></li>)}</ul></details>}
    {de && !!d.passed.length && !d.running && <details className="ap-fold"><summary><Icon name="chevron-right" cls="chev" />Checks passed<span className="n">{d.passed.length}</span></summary>
      <ul className="ap-list">{d.passed.map((g, n) => <li key={n}><Icon name="circle-check" cls="emerald" /><span>{g.title}{g.where && <small>{g.where}</small>}</span></li>)}</ul></details>}
    {!!answered.length && !d.running && <details className="ap-fold"><summary><Icon name="chevron-right" cls="chev" />Answered<span className="n">{answered.length}</span></summary>
      <ul className="ap-list">{answered.map(q => <li key={q.id}><Icon name="check" /><span>{q.title || (q.text.length > 110 ? q.text.slice(0, 109) + '…' : q.text)}<small>{q.answer}</small></span></li>)}</ul></details>}
    {(de || !!a.notes?.length) && <details className="ap-fold" open={busy || !a.last_run}><summary><Icon name="chevron-right" cls="chev" />{busy ? 'What the agent is doing' : 'What the agent did'}</summary>
      {de && <ol className="cot">{d.run_steps.map((s, n) => <li key={n} className={`cot-step ${s.status}`}><span className="cot-mark"><Icon name={MARK[s.status]} cls={s.status === 'active' ? 'spin' : ''} /></span>
        <div className="cot-body"><div className="cot-label">{s.label}</div><div className="cot-desc">{s.desc}</div></div></li>)}</ol>}
      {!!a.notes?.length && <ul className="ap-notes">{a.notes.map((n, k) => <li key={k}>{n}</li>)}</ul>}
    </details>}
  </div>;
}
