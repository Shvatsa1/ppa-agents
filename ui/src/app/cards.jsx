// The cards that wait on the analyst (was partials/agent_panel.html, issue_card.html, line_form.html).
import { useState } from 'react';
import { Badge, Icon, act, amount, enc, goto, num, openEvidence, post } from './util.jsx';

// FSA line picker: every FSA line, P&L then balance sheet (was #fsa-options)
export function FsaSelect({ d, value, onChange, label, disabled }) {
  const { labels, items } = d.fsa;
  return <select value={value} onChange={e => onChange(e.target.value)} aria-label={label} disabled={disabled}>
    <optgroup label="Other">
      <option value="unmapped">{labels.unmapped}</option>
      <option value="ignore">Ignore this line</option>
    </optgroup>
    {[['pnl', 'P&L'], ['bs', 'Balance sheet']].map(([st, title]) => <optgroup key={st} label={title}>
      {items.filter(li => li.statement === st).map(li => <option key={li.id} value={li.id}>{labels[li.id]}</option>)}
    </optgroup>)}
  </select>;
}

export function LineForm({ d, m }) {
  const [v, setV] = useState(m.fsa_id || 'unmapped');
  const unsure = m.confidence === 'low' && m.method !== 'user';
  return <form className="lineform" onSubmit={e => {
    e.preventDefault();
    act(() => post(`/deals/${enc(d.deal.id)}/mappings/${enc(m.id)}`, { fsa_id: v, view: 'panel' }));
  }}>
    <FsaSelect d={d} value={v} onChange={setV} label={`FSA line for ${m.source_label}`} disabled={d.running} />
    <button className={`btn small ${unsure ? 'primary' : ''}`} type="submit" disabled={d.running}><Icon name="check" /><span>{unsure ? 'Confirm' : 'Change'}</span></button>
  </form>;
}

function Later({ id, later, toggle }) {
  return <button className="btn small quiet" type="button" onClick={() => toggle(id)}><span>{later[id] ? 'Bring back' : 'Later'}</span></button>;
}

function Card({ id, bad, open, title, badge, children }) {
  return <details className={`acard ${bad ? 'bad' : ''}`} data-card={id} open={open}>
    <summary><Icon name="chevron-right" cls="chev" /><span>{title}</span>{badge}</summary>
    <div className="acard-bd">{children}</div>
  </details>;
}

export function QuestionCard({ d, q, open, later, toggle }) {
  const [pick, setPick] = useState(q.options.length ? q.options[0].value : '__other');
  const [other, setOther] = useState('');
  const title = q.title || (q.text.length > 90 ? q.text.slice(0, 89) + '…' : q.text);
  return <Card id={`q:${q.id}`} bad={q.blocking} open={open} title={title} badge={q.blocking && <Badge tone="rose">Blocking</Badge>}>
    <div className="md" dangerouslySetInnerHTML={{ __html: q.html }} />
    {q.detail?.kind === 'names' && <table className="cc-tbl names"><thead><tr><th>{q.detail.unit}</th>
      {q.detail.years.map(y => <th key={y} className="r">{y}</th>)}</tr></thead><tbody>
      {q.detail.names.map(x => <tr key={x.name}><td>{x.name}</td>{x.values.map((v, i) => <td key={i} className="r">{v ? num(v, 1) : '–'}</td>)}</tr>)}
    </tbody></table>}
    <form className="q-form" onSubmit={e => {
      e.preventDefault();
      act(() => post(`/deals/${enc(d.deal.id)}/questions/${enc(q.id)}/answer`, { answer: pick, other }));
    }}>
      {q.options.length ? <fieldset><legend>Your answer</legend>
        {q.options.map(o => <label key={o.value} className="opt"><input type="radio" name="answer" value={o.value}
          checked={pick === o.value} onChange={() => setPick(o.value)} /><span>{o.label}</span></label>)}
        <label className="opt other"><input type="radio" name="answer" value="__other" checked={pick === '__other'}
          onChange={() => setPick('__other')} /><span>Something else</span></label>
        <textarea className="other-text" rows="2" placeholder="Saved as a note for the reviewer" value={other}
          onChange={e => { setOther(e.target.value); setPick('__other'); }} />
      </fieldset>
        : <label className="q-value"><span>Your answer</span>
          <textarea rows="2" value={other} onChange={e => setOther(e.target.value)} /></label>}
      <div className="q-actions"><button className="btn small primary" type="submit" disabled={d.running || (!q.options.length && !other.trim())}>Save and re-run</button>
        <Later id={`q:${q.id}`} later={later} toggle={toggle} /></div>
    </form>
  </Card>;
}

export function MovedEditCard({ d, e, later, toggle }) {
  const base = `/deals/${enc(d.deal.id)}/figures/${enc(e.id)}`;
  return <Card id={`e:${e.id}`} open title={`Check your change to ${e.name}, ${e.period}`}>
    {e.applied ? <p>You typed <strong>{num(e.value, 2)}</strong> over {e.typed_over != null ? num(e.typed_over, 2) : 'a blank cell'}. The client
      figure under it is now <strong>{e.original != null ? num(e.original, 2) : 'blank'}</strong>, because a line feeding it changed.</p>
      : <p>You typed <strong>{num(e.value, 2)}</strong>, but this line now feeds another FSA line, so the change is not applied.</p>}
    <div className="q-actions">
      {e.applied && <button className="btn small primary" type="button" onClick={() => act(() => post(`${base}/keep`))}>Keep {num(e.value, 2)}</button>}
      <button className="btn small" type="button" onClick={() => act(() => post(`${base}/undo`))}><Icon name="undo-2" />Undo my change</button>
      <Later id={`e:${e.id}`} later={later} toggle={toggle} /></div>
  </Card>;
}

export function ReviewCard({ d, r, later, toggle }) {
  const ref = d.cell_refs[`${r.m.fsa_id}|${r.period}`];
  return <Card id={`m:${r.m.id}`} title={`Confirm the FSA line for “${r.m.source_label}”`}>
    <p>{r.value != null && <><strong>{num(r.value, 2)}</strong> {d.deal.unit}, {r.period}. </>}{r.m.reasoning}</p>
    <LineForm d={d} m={r.m} />
    <div className="q-actions">{ref && <button className="btn small" type="button" onClick={() => goto(d.deal.id, ref)}>Show in the sheet</button>}
      <Later id={`m:${r.m.id}`} later={later} toggle={toggle} /></div>
  </Card>;
}

function Evidence({ d, k, g, children }) {
  return <button className="linkish" type="button" title="Show the client's own figure in its document"
    onClick={e => openEvidence(`/deals/${enc(d.deal.id)}/evidence/total?key=${enc(k)}&period=${enc(g.period)}`, e.currentTarget)}>{children}</button>;
}

function FixBox({ d, i, f }) {
  const [fsa, setFsa] = useState(f.fits.length === 1 ? f.fits[0] : '');
  return <form className="fixbox" onSubmit={e => {
    e.preventDefault();
    act(() => post(`/deals/${enc(d.deal.id)}/issues/fix`, { key: i.key, part: f.part, sig: f.sig, fsa_id: fsa }));
  }}>
    <strong>Suggested fix</strong><p>{f.text}</p>
    <div className="fixrow">
      {!!f.fits.length && <select value={fsa} onChange={e => setFsa(e.target.value)} aria-label={`FSA line for ${f.row}`}>
        {f.fits.length > 1 && <option value="">Choose the FSA line</option>}
        {f.fits.map(x => <option key={x} value={x}>{d.fsa.labels[x] || x}</option>)}</select>}
      <button className="btn small primary" type="submit" disabled={d.running}><Icon name="check" /><span>{f.button}</span></button></div>
  </form>;
}

export function IssueCard({ d, i, later, toggle, onMapping }) {
  const [reason, setReason] = useState(i.lapsed ? i.lapsed.reason : i.default_reason);
  const ref0 = i.fid && i.gaps.length ? d.cell_refs[`${i.fid}|${i.gaps[0].period}`] : null;
  const open = i.whole_fix ? [] : i.parts.filter(p => !p.fix);
  const fileGap = open.length && open.every(p => p.file_gap);
  return <Card id={`c:${i.key}`} bad={i.kind !== 'years'} open={i.blocking} title={i.title}
    badge={i.blocking && <Badge tone="rose">Blocks final</Badge>}>
    {i.lapsed && <p className="cc-why"><Icon name="triangle-alert" cls="amber" />You accepted this before, but the gap has changed since.</p>}
    {i.kind === 'years' ? <p>{i.message}</p> : <>
      {i.where && <p className="muted">{i.where}</p>}
      <table className="cc-tbl"><thead><tr><th>{i.unit}</th>
        {i.kind === 'balance' ? <><th className="r">Assets</th><th className="r">Equity + liab.</th></>
          : i.kind === 'client_total' ? <><th className="r">Printed total</th><th className="r">Its lines</th></>
            : <><th className="r">Client's figure</th><th className="r">Its lines</th></>}<th className="r">Gap</th></tr></thead>
        <tbody>{i.gaps.map(g => {
          const ref = i.fid ? d.cell_refs[`${i.fid}|${g.period}`] : null;
          return <tr key={g.period}>
            <td>{ref ? <button className="linkish" type="button" title="Show in the sheet" onClick={() => goto(d.deal.id, ref)}>{g.period}</button> : g.period}</td>
            {i.kind === 'total' ? <><td className="r"><Evidence d={d} k={i.key} g={g}>{num(g.expected)}</Evidence></td><td className="r">{num(g.actual)}</td></>
              : i.kind === 'client_total' ? <><td className="r"><Evidence d={d} k={i.key} g={g}>{num(g.actual)}</Evidence></td><td className="r">{num(g.expected)}</td></>
                : <><td className="r">{num(g.actual)}</td><td className="r">{num(g.expected)}</td></>}
            <td className="r bad">{num(g.diff)}</td></tr>;
        })}</tbody></table></>}
    {i.kind === 'balance' && !!i.parts.length && <div className="parts">{i.parts.map(p => {
      const up = p.gaps.filter(g => g.diff > 0).length, mixed = up > 0 && up < p.gaps.length;
      return <div key={p.fid}><strong>{p.label}</strong> {mixed ? 'does not match' : up ? 'is above' : 'is below'} the client's own total:{' '}
        {p.gaps.map((g, n) => <span key={g.period}><Evidence d={d} k={`sub:${p.fid}`} g={g}>
          {g.period + (mixed ? ` ${g.diff > 0 ? '+' : ''}${num(g.diff)}` : ` by ${num(Math.abs(g.diff))}`)}</Evidence>{n < p.gaps.length - 1 ? ', ' : ''}</span>)}</div>;
    })}</div>}
    {i.parts.filter(p => p.carried.length).map(p => <p key={p.fid} className="muted">{p.carried.join(', ')} {p.carried.length === 1 ? 'is' : 'are'} off for the same reason and will clear with it.</p>)}
    {i.fixes.map(f => <FixBox key={f.part} d={d} i={i} f={f} />)}
    {!!open.length && <div className="fixbox plain"><strong>What to do</strong>
      <p>{fileGap ? `The client's own lines miss ${open.length > 1 ? 'these totals' : 'this total'} by the same amount${open.length > 1 ? 's' : ''}, so the mapping is not the cause. Ask the client for the missing lines.`
        : open.some(p => p.zero.length) ? "The client's file shows a line as zero in these years, and the total is off. Ask the client for its figures."
          : open.some(p => p.missing.length) ? "A line looks missing from the client's file for these years. Ask the client for it."
            : 'No single line explains the gap. Check the lines behind it, or ask the client.'}</p>
      {open.filter(p => p.zero.length).map(p => <p key={p.fid}>Shown as zero: <strong>{p.zero.join(', ')}</strong>.</p>)}
      {open.filter(p => p.missing.length).map(p => <p key={p.fid}>{p.label}: no figures in these years, though other years have them, for <strong>{p.missing.slice(0, 4).join(', ')}</strong>{p.missing.length > 4 && ` and ${p.missing.length - 4} more`}.</p>)}
      {open.filter(p => p.unused.length).map(p => <p key={p.fid}>Client lines not used so far: {p.unused.join(', ')}. <a href="#" onClick={e => { e.preventDefault(); onMapping(); }}>See line mapping</a></p>)}
    </div>}
    {i.kind === 'client_total' && <div className="fixbox plain"><strong>What to do</strong><p>The FSA is built from the lines, not from this total. Confirm with the client which one is right, or accept it.</p></div>}
    <details className="accept" open={!!(i.default_reason || i.lapsed)}><summary><Icon name="chevron-right" cls="chev" />Accept the gap with a reason</summary>
      <form onSubmit={e => { e.preventDefault(); act(() => post(`/deals/${enc(d.deal.id)}/issues/accept`, { key: i.key, reason })); }}>
        <textarea rows="2" maxLength="300" required aria-label="Reason" placeholder="Kept in the workbook for the reviewer" value={reason} onChange={e => setReason(e.target.value)} />
        <button className="btn small" type="submit">Accept</button></form></details>
    <div className="q-actions">{ref0 && <button className="btn small" type="button" onClick={() => goto(d.deal.id, ref0)}>Show in the sheet</button>}
      <Later id={`c:${i.key}`} later={later} toggle={toggle} /></div>
  </Card>;
}

export { amount };
