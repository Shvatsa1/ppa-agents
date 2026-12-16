// The panel beside the workbook: for the sheet that is open, what the user has to look at, in three tabs.
//   Questions        what an agent could not decide (its questions, failed checks, a moved edit, a missing file)
//   Judgements       calls an agent made with less than full confidence (a mapping, a customer row left out,
//                    a merge, a peer, a deal term)
//   Variable inputs  typed figures nothing in the workbook feeds, and sheets of client data copied in: each
//                    confirmed once (served by /deals/<id>/workbook/inputs)
// Items for other sheets follow, grouped by sheet; a click opens the sheet at the cell. Agents are not named.
import { useCallback, useEffect, useState } from 'react';
import { IssueCard, MovedEditCard, QuestionCard, ReviewCard } from './cards.jsx';
import { Badge, Icon, enc, goto, num, toast, useLater } from './util.jsx';

const TABS = [['question', 'Questions'], ['judgement', 'Judgements'], ['input', 'Variable inputs']];

function useInputs(id) {
  const [items, setItems] = useState([]);
  const load = useCallback(async () => {
    try {
      const r = await fetch(`/deals/${enc(id)}/workbook/inputs`, { headers: { Accept: 'application/json' } });
      if (r.ok) setItems((await r.json()).items || []);
    } catch { /* the workbook is not open yet: the tab stays empty */ }
  }, [id]);
  useEffect(() => {
    load();
    const names = ['deal-changed', 'workbook-changed', 'agents-done'];
    names.forEach(n => document.body.addEventListener(n, load));
    return () => names.forEach(n => document.body.removeEventListener(n, load));
  }, [load]);
  const confirm = async (key, undo) => {
    const r = await fetch(`/deals/${enc(id)}/workbook/inputs/confirm`, {
      method: 'POST', headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
      body: JSON.stringify({ key, undo }),
    });
    const j = await r.json().catch(() => ({}));
    if (r.ok) setItems(j.items || []); else toast(j.message || j.detail || 'That did not work. Try again.');
  };
  return [items, confirm];
}

function bySheet(list, sheet) {
  const here = list.filter(x => x.sheet === sheet), groups = {};
  list.filter(x => x.sheet !== sheet).forEach(x => { (groups[x.sheet] = groups[x.sheet] || []).push(x); });
  return [here, Object.entries(groups)];
}

export default function SheetPanel({ d, sheet, onFold, onMapping }) {
  const id = d.deal.id;
  const [tab, setTab] = useState('question');
  const [inputs, confirm] = useInputs(id);
  const [later, toggle] = useLater(id);
  const [shut, setShut] = useState(0);              // bumped by "Collapse all": every group starts closed again
  useEffect(() => {                                  // a cell's card asks for one card: open its tab, then the card
    const on = e => {
      const card = e.detail;
      setTab(card.startsWith('m:') ? 'judgement' : 'question');
      setTimeout(() => {
        const el = document.querySelector(`[data-card="${CSS.escape(card)}"]`);
        if (el) { el.closest('details.sp-group')?.setAttribute('open', ''); el.open = true; el.scrollIntoView({ block: 'nearest', behavior: 'smooth' }); }
      }, 50);
    };
    document.body.addEventListener('show-card', on);
    return () => document.body.removeEventListener('show-card', on);
  });
  const items = d.sheet_items || [];
  const open = {
    question: items.filter(x => x.kind === 'question'),
    judgement: items.filter(x => x.kind === 'judgement'),
    input: inputs.filter(x => !x.confirmed),
  };
  const count = k => (k === 'input' ? open.input.filter(x => x.sheet === sheet).length : open[k].filter(x => x.sheet === sheet).length);
  const list = tab === 'input' ? inputs : open[tab];
  const [here, others] = bySheet(list, sheet);
  const draw = x => (tab === 'input' ? <InputRow key={x.key} id={id} x={x} confirm={confirm} />
    : <Item key={`${x.type}:${x.id}`} d={d} x={x} later={later} toggle={toggle} onMapping={onMapping} />);
  return <section className="agentp sheetp" id="agent-panel">
    <div className="sp-tabs" role="tablist">
      {TABS.map(([k, label]) => <button key={k} type="button" role="tab" aria-selected={tab === k} className={tab === k ? 'on' : ''}
        onClick={() => setTab(k)}>{label}{!!count(k) && <span className="n">{count(k)}</span>}</button>)}
      {onFold && <button className="iconbtn" type="button" aria-label="Hide the panel" title="Hide the panel" onClick={onFold}><Icon name="arrow-left" /></button>}
    </div>
    <div className="sp-body">
      {others.length > 0 && <div className="sp-fold"><button className="btn link small" type="button" onClick={() => setShut(shut + 1)}>Collapse all</button></div>}
      <details key={`here-${shut}`} className="sp-group" open={shut === 0 || undefined}>
        <summary className="sp-sheet">{sheet}<span className="n">{here.length}</span></summary>
        {here.length ? here.map(draw) : <p className="muted sp-none">Nothing on this sheet</p>}
      </details>
      {others.map(([name, xs]) => <details key={`${name}-${shut}`} className="sp-group">
        <summary className="sp-sheet">{name}<span className="n">{xs.filter(x => tab !== 'input' || !x.confirmed).length}</span>
          <button className="btn link small" type="button" onClick={e => { e.preventDefault(); goto(id, `${name}!A1`); }}>Open</button></summary>
        {xs.map(draw)}
      </details>)}
    </div>
  </section>;
}

function Item({ d, x, later, toggle, onMapping }) {
  const id = d.deal.id, p = { later, toggle };
  if (x.type === 'question') { const q = d.questions.find(y => y.id === x.id); if (q) return <QuestionCard d={d} q={q} open={false} {...p} />; }
  if (x.type === 'issue') { const i = d.issues.find(y => y.key === x.id); if (i) return <IssueCard d={d} i={i} onMapping={onMapping} {...p} />; }
  if (x.type === 'edit') { const e = d.moved_edits.find(y => y.id === x.id); if (e) return <MovedEditCard d={d} e={e} {...p} />; }
  if (x.type === 'mapping') { const r = d.review.find(y => y.m?.id === x.id); if (r) return <ReviewCard d={d} r={r} {...p} />; }
  const at = x.cell ? `${x.sheet}!${x.cell}` : `${x.sheet}!A1`;
  return <div className={`sp-item ${x.type}`}>
    <div className="sp-t">{x.type === 'blocked' && <Icon name="triangle-alert" cls="amber" />}<span>{x.title}</span></div>
    {x.detail && <p className="sp-d">{x.detail}</p>}
    {x.type !== 'blocked' && <button className="btn small ghost" type="button" onClick={() => goto(id, at)}>Show in the sheet</button>}
  </div>;
}

function InputRow({ id, x, confirm }) {
  const at = x.cell ? `${x.sheet}!${x.cell}` : `${x.sheet}!A1`;
  const value = x.value === null || x.value === undefined || x.value === '' ? 'blank'
    : typeof x.value === 'number' ? num(x.value, Math.abs(x.value) < 1 ? 4 : 2) : String(x.value);
  return <div className={`sp-item input${x.confirmed ? ' done' : ''}`}>
    <div className="sp-t"><button className="linkish" type="button" onClick={() => goto(id, at)}>{x.label}</button>
      {x.cell && <span className="sp-v">{value}</span>}</div>
    <div className="sp-m">
      <Badge tone={x.kind === 'documented' ? 'brand' : x.kind === 'data' ? 'neutral' : 'amber'}>
        {x.kind === 'documented' ? 'Documented' : x.kind === 'data' ? 'Client data' : 'Rule of thumb'}</Badge>
      {x.cell && <small>{x.sheet} {x.cell}</small>}
      {!!x.source?.length && <small className="sp-src">{x.source.map(s => s.file && `${s.file.split(/[\\/]/).pop()}${s.page ? ` p.${s.page}` : ''}`).filter(Boolean).join(', ')}</small>}
    </div>
    {x.confirmed ? <div className="sp-ok"><Icon name="circle-check" cls="emerald" /><span>{x.by === 'typed' ? 'Typed by you' : 'Confirmed'}</span>
      {x.by !== 'typed' && <button className="btn small ghost" type="button" onClick={() => confirm(x.key, true)}>Undo</button>}</div>
      : <button className="btn small" type="button" onClick={() => confirm(x.key, false)}>Confirm</button>}
  </div>;
}
