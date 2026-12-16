// Line mapping as a sheet: client lines down, years across, the FSA line each feeds (was partials/mappings.html,
// note_splits.html).
import { Fragment, useState } from 'react';
import { FsaSelect } from './cards.jsx';
import { Badge, Icon, act, enc, num, openEvidence, post } from './util.jsx';

export default function LineMapping({ d, start }) {
  const g = d.mapping;
  const [f, setF] = useState(start === 'unused' ? 'unused' : 'all'), [q, setQ] = useState('');
  if (!g.n) return <section className="panel"><div className="empty-state"><Icon name="arrow-left-right" /><strong>No mappings yet</strong>
    <span>They appear here after the Data Entry agent runs.</span></div></section>;
  const nrev = d.review.length;
  const shows = (r, sec) => (f === 'all' || (f === 'review' && r.unsure) || (f === 'unused' && sec === 'unused') || (f === 'decided' && r.decided))
    && (!q || r.text.includes(q.toLowerCase()));
  let any = false;
  const chip = (key, label) => <button className="chipbtn" type="button" aria-pressed={f === key} onClick={() => setF(key)}>{label}</button>;
  const body = g.sections.map(s => {
    const groups = s.groups.map((grp, gi) => {
      const rows = grp.rows.filter(r => shows(r, s.key));
      if (!rows.length) return null;
      any = true;
      return <tbody key={gi} className={`grp ${grp.sums ? 'many' : ''} ${s.key === 'unused' ? 'off' : ''}`}>
        {rows.map(r => <Row key={r.n} d={d} r={r} periods={g.periods} />)}
        {grp.sums && f === 'all' && !q && <tr className="sum"><td className="rn"></td><td className="ln">{grp.rows.length} lines add up</td>
          {grp.sums.map((v, k) => <td key={k} className="am">{v != null ? num(v) : ''}</td>)}<td className="to">{grp.label}</td></tr>}
      </tbody>;
    }).filter(Boolean);
    if (!groups.length) return null;
    return <Fragment key={s.key}><tbody className="sec"><tr><td className="rn"></td><td className="ln">{s.title}</td><td colSpan={g.periods.length + 1}></td></tr></tbody>{groups}</Fragment>;
  });
  return <>
    <section className="panel">
      <div className="panel-hd">
        <div className="filters" role="group" aria-label="Filter lines">
          {!!nrev && chip('review', `To review (${nrev})`)}
          {chip('all', `All lines (${g.n})`)}
          {chip('unused', `Not in the FSA (${g.n_unused})`)}
          {!!g.n_decided && chip('decided', `Decided by you (${g.n_decided})`)}
        </div>
        <label className="search"><Icon name="search" /><input type="search" placeholder="Search lines" aria-label="Search lines" value={q} onChange={e => setQ(e.target.value)} /></label>
      </div>
      <div className={`mapgrid ${d.running ? 'stale' : ''}`} tabIndex="0" aria-label="Client lines and the FSA lines they feed">
        <table>
          <thead><tr><th className="rn"></th><th className="ln">Client line<span>{d.deal.unit}</span></th>
            {g.periods.map(p => <th key={p} className="yr">{p}</th>)}<th className="to"><Icon name="arrow-right" />FSA line</th></tr></thead>
          {body}
          {!any && <tbody className="none"><tr><td className="rn"></td><td className="ln" colSpan={g.periods.length + 2}>No line matches.</td></tr></tbody>}
        </table>
      </div>
      <p className="gridnote">{d.running ? 'Updating: the agent is running.' : 'Same lines and figures as Master Data.'}</p>
    </section>
    <Splits d={d} />
  </>;
}

function Row({ d, r, periods }) {
  const id = d.deal.id;
  const [v, setV] = useState(r.fid);
  const send = val => act(() => post(`/deals/${enc(id)}/mappings/${enc(r.m.id)}`, { fsa_id: val }));
  return <tr className={r.unsure ? 'unsure' : ''}>
    <td className="rn">{r.n}</td>
    <td className="ln"><div className="lnrow"><span className="nm" title={r.label + (r.heading ? ` (${r.heading})` : '')}>{r.label}</span>
      {r.sources.map(x => <button key={x.mid} className="srcicon" type="button" title={x.tip} aria-label={`Show ${r.label} in ${x.file}`}
        onClick={e => openEvidence(`/deals/${enc(id)}/evidence/mapping?mid=${enc(x.mid)}`, e.currentTarget)}><Icon name={x.pdf ? 'file-text' : 'file-spreadsheet'} /></button>)}</div>
      {r.unsure && <p className="why">{r.why || 'The agent was unsure which FSA line this belongs to.'}</p>}</td>
    {r.values.map((x, k) => <td key={k} className="am">{x != null ? num(x) : ''}</td>)}
    <td className="to">{r.m ? <form className="maprow" title={`${r.how}${r.conf ? `, ${r.conf} confidence` : ''}${r.why ? `. ${r.why}` : ''}`}
      onSubmit={e => { e.preventDefault(); send(v); }}>
      <FsaSelect d={d} value={v} label={`FSA line for ${r.label}`} disabled={d.running} onChange={val => { setV(val); send(val); }} />
      {r.unsure && <button className="btn small primary" type="submit" disabled={d.running}><Icon name="check" />Confirm</button>}
    </form> : <span className="muted">{r.role === 'adjustment' ? 'From your change in the sheet' : ''}</span>}</td>
  </tr>;
}

function Splits({ d }) {
  if (!d.splits.length) return null;
  const actual = d.mapping.periods.filter(p => p.endsWith('A'));
  return <section className="panel note-splits">
    <div className="panel-hd"><div><h3>Note breakdowns</h3>
      <p className="muted">A face line is replaced by its note lines only in years where they add up to it. Greyed years kept the face amount.</p></div></div>
    <div className="panel-bd stack">{d.splits.map((sp, n) => <div key={n} className="split">
      <div className="split-hd"><strong>{sp.face_label}</strong> <span className="muted">{sp.face_where}</span>
        <Icon name="arrow-right" cls="muted" /> <strong>{sp.note_ref}</strong> <span className="muted">{sp.note_title}</span><span className="sp"></span>
        {sp.status === 'split' ? <Badge tone="emerald">Split · adds up</Badge>
          : sp.status === 'partial' ? <Badge tone="amber">Split except {(sp.kept_periods || []).join(', ')}</Badge>
            : <Badge tone="rose">Kept as one line · note doesn't add up</Badge>}</div>
      <div className="scroll"><table className="tbl math">
        <thead><tr><th>Note line</th><th>FSA line</th>{actual.map(p => <th key={p} className="r">{p}, {d.deal.unit}</th>)}</tr></thead>
        <tbody>{sp.lines.map((l, k) => <tr key={k}><td>{l.label}</td>
          <td>{l.fsa_label}{l.fsa_id !== sp.face_fsa && <> <Badge tone="brand">Moved</Badge></>}</td>
          {actual.map(p => <td key={p} className={`r ${(sp.kept_periods || []).includes(p) ? 'muted' : ''}`}>{num(l.values?.[p])}</td>)}</tr>)}</tbody>
      </table></div>
    </div>)}</div>
  </section>;
}
