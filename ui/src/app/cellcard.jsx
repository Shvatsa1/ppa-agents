// What the picked cell holds, what feeds it and what is wrong with it, with a change and its reason
// (was partials/cell_card.html).
import { useState } from 'react';
import { LineForm } from './cards.jsx';
import { Badge, Icon, act, amount, enc, goto, num, openEvidence, post, showCard, toast } from './util.jsx';

export default function CellCard({ d, c, onClose, onSaved }) {
  const id = d.deal.id;
  const go = ref => goto(id, ref);
  return <article className="cc">
    <header className="cc-hd">
      <div><span className="cc-ref">{c.sheet}!{c.ref}</span>
        {c.kind === 'other' ? <h3>{c.text || 'Empty cell'}</h3>
          : c.kind === 'client' ? <><h3>{c.label}</h3><p>{c.period} · {c.tab?.file}</p></>
            : <><h3>{c.label}</h3><p>{c.period}{c.projection && ' (projection)'}{c.kind === 'line' && ` · client line, feeds ${c.fsa_label}`}</p></>}</div>
      <button className="iconbtn" type="button" aria-label="Close" onClick={onClose}><Icon name="x" /></button>
    </header>
    {c.kind === 'other' ? <p className="muted">{c.formula ? 'A formula. It stays locked and updates when the figures it uses change.' : 'Part of the template. It holds no client figure.'}</p>
      : c.kind === 'client' ? <>
        <div className="cc-val">{amount(c.value)} <span>as the client sent it</span></div>
        <div className="cc-rows">{c.rows.map(r => <div key={r.ref} className="cc-row">
          <div className="cc-line"><span className="cc-name"><button className="linkish" type="button" onClick={() => go(r.ref)}>{r.ref}</button></span><strong>{amount(r.value)}</strong></div>
          {r.fsa_ref ? <div className="cc-line"><span className="cc-name">then <button className="linkish" type="button" onClick={() => go(r.fsa_ref)}>{r.fsa_ref}</button> {r.fsa_label}</span></div>
            : <p className="muted">Listed in Master Data for checking. It does not feed the FSA.</p>}</div>)}</div>
      </> : <Figure d={d} c={c} go={go} onSaved={onSaved} />}
  </article>;
}

function Figure({ d, c, go, onSaved }) {
  const id = d.deal.id;
  const [value, setValue] = useState(''), [reason, setReason] = useState('');
  const save = async e => {
    e.preventDefault();
    const ok = await act(() => post(`/deals/${enc(id)}/figures`, { sheet: c.sheet, ref: c.ref, value, reason }));
    if (ok) { setValue(''); setReason(''); onSaved?.(); }
  };
  return <>
    <div className="cc-val">{amount(c.value)} <span>{d.deal.unit}</span>
      {c.kind === 'total' && <Badge>Formula, locked</Badge>}
      {!!c.edits.length && <Badge tone="brand">Changed by you</Badge>}</div>
    {c.fail && <><div className="callout rose"><Icon name="circle-x" /><div className="callout-body"><strong>A check fails here</strong>{c.fail}</div></div>
      {c.issue && <button className="btn small" type="button" onClick={() => showCard(`c:${c.issue.key}`)}><Icon name="arrow-right" />See how to settle it</button>}</>}
    {c.accepted && <div className="callout amber"><Icon name="info" /><div className="callout-body"><strong>Gap accepted</strong>{c.accepted.reason}</div></div>}
    {c.edits.map(e => <div key={e.id} className="cc-edit"><div>Was <strong>{amount(e.original)}</strong>, now <strong>{amount(e.value)}</strong><p>{e.reason}</p></div>
      <button className="btn small" type="button" disabled={d.running} onClick={() => act(() => post(`/deals/${enc(id)}/figures/${enc(e.id)}/undo`)).then(ok => ok && onSaved?.())}><Icon name="undo-2" />Undo</button></div>)}
    {c.kind === 'total' ? <table className="cc-tbl"><tbody>
      {c.parts.map((p, n) => <tr key={n}><td className="op">{p.sign > 0 ? '+' : '−'}</td>
        <td>{p.ref ? <button className="linkish" type="button" onClick={() => go(p.ref)}>{p.label}</button> : p.label}</td>
        <td className="r">{p.value != null ? num(p.value, 2) : '–'}</td></tr>)}
      <tr className="total"><td></td><td>{c.label}</td><td className="r">{num(c.sum, 2)}</td></tr>
    </tbody></table> : <>
      {c.rows.length ? <div className="cc-rows">{c.rows.map((r, n) => <div key={n} className={`cc-row ${r.review ? 'unsure' : ''}`}>
        <div className="cc-line"><span className="cc-name">{r.ref && c.kind === 'input'
          ? <button className="linkish" type="button" title="Show this line in Master Data" onClick={() => go(r.ref)}>{r.label}</button> : r.label}</span>
          <strong>{amount(r.value)}</strong>
          {r.m && <button className="srcicon" type="button" aria-label={`Show ${r.label} in ${r.m.source.file}`}
            title={`${r.m.source.file}${r.m.source.sheet ? ` › ${r.m.source.sheet}` : r.m.source.page ? `, page ${r.m.source.page}` : ''}`}
            onClick={e => openEvidence(`/deals/${enc(id)}/evidence/mapping?mid=${enc(r.m.id)}`, e.currentTarget)}>
            <Icon name={r.m.source.page ? 'file-text' : 'file-spreadsheet'} /></button>}</div>
        {!!r.client?.length && <div className="cc-from">From {r.client.map((x, k) => <span key={x}><button className="linkish" type="button" title="Show the cell in the client's file" onClick={() => go(x)}>{x}</button>{k < r.client.length - 1 ? ', ' : ''}</span>)}</div>}
        {r.review && <p className="cc-why"><Icon name="triangle-alert" cls="amber" />{r.m?.reasoning || 'The agent was unsure which FSA line this belongs to.'}</p>}
        {r.m && (r.review ? <LineForm d={d} m={r.m} />
          : <details className="cc-move"><summary><Icon name="chevron-right" />Move to another FSA line</summary><LineForm d={d} m={r.m} /></details>)}
      </div>)}</div> : <p className="muted">No client line feeds this cell.</p>}
      {c.kind === 'line' && c.fsa_ref && <button className="btn small" type="button" onClick={() => go(c.fsa_ref)}><Icon name="arrow-right" />Show on the FSA sheet</button>}
      {c.adjustment ? <p className="muted">This row is worked out from your change. Change or undo it on the FSA sheet.</p>
        : <form className="cc-form" onSubmit={save}>
          <label><span>New figure</span><input inputMode="decimal" autoComplete="off" placeholder={amount(c.value)} required value={value} onChange={e => setValue(e.target.value)} /></label>
          <label><span>Reason</span><input autoComplete="off" maxLength="200" placeholder="For example: restated in the signed accounts" required value={reason} onChange={e => setReason(e.target.value)} /></label>
          <button className="btn small primary" type="submit" disabled={d.running} title={d.running ? 'Wait for the run to finish' : undefined}>Save change</button>
        </form>}
    </>}
    {c.questions.map(q => <button key={q.id} className="btn small" type="button" onClick={() => showCard(`q:${q.id}`)}><Icon name="info" />See the open question</button>)}
  </>;
}

export { toast };
