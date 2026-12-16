// One deal: its header and actions, the tabs (Documents, Workbook, Agents) and what each shows
// (was app/templates/workspace.html, partials/dealbar.html, summary.html).
import { useCallback, useEffect, useState } from 'react';
import Embedded from '../embed.jsx';
import { AgentList, AgentPage } from './agents.jsx';
import SheetPanel from './sheetpanel.jsx';
import CellCard from './cellcard.jsx';
import Documents from './documents.jsx';
import LineMapping from './mapping.jsx';
import { Icon, Link, act, enc, getJson, navigate, openEvidence, post, useDeal } from './util.jsx';

// Agents are how the work is split, not something the user deals with: their pages stay reachable by address
// (?step=agents) for us, off the tabs.
const TABS = [['documents', 'Documents', 'file-text'], ['workspace', 'Workbook', 'table-2']];

export default function Deal({ id, query }) {
  const { data: d, error } = useDeal(id);
  const asked = query.get('step') || '';
  useEffect(() => { if (d) document.title = `${d.deal.name} · PPA Workbench`; }, [d]);
  const fit = !!d && pickStep(d, asked, query) === 'workspace';
  useEffect(() => { document.body.classList.toggle('fit', fit); return () => document.body.classList.remove('fit'); }, [fit]);
  // links from elsewhere: ?fid=&period= opens that figure, ?mid= the evidence for one client line
  const fid = query.get('fid'), period = query.get('period'), mid = query.get('mid');
  const ref = d && fid && period ? d.cell_refs[`${fid}|${period}`] : '';
  useEffect(() => {
    if (!d) return;
    if (fid && period && !ref) openEvidence(`/deals/${enc(id)}/evidence/cell?fid=${enc(fid)}&period=${enc(period)}`);
    if (mid) openEvidence(`/deals/${enc(id)}/evidence/mapping?mid=${enc(mid)}`);
  }, [!!d, fid, period, mid]); // eslint-disable-line react-hooks/exhaustive-deps
  if (!d) return <div className="empty-state">{error ? <span>{error}</span> : <Icon name="loader-circle" cls="spin" />}</div>;
  const step = pickStep(d, asked, query);
  const toStep = s => navigate(`/deals/${enc(id)}?step=${s}`);
  return <>
    <section className="deal-hd"><div className="deal-row">
      <div className="deal-id">
        <div className="crumb"><Link href="/">Deals</Link><span>/</span></div>
        <h1>{d.deal.name}</h1>
        <div className="meta">
          {d.deal.target && d.deal.target !== d.deal.name && <span>Target<strong>{d.deal.target}</strong></span>}
          {d.deal.acquirer && <span>Acquirer<strong>{d.deal.acquirer}</strong></span>}
          <span>Standard<strong>{d.deal.standard}</strong></span>
          <span>FSA unit<strong>{d.deal.unit}</strong></span>
          {d.deal.valuation_date && <span>Valuation date<strong>{d.deal.valuation_date}</strong></span>}
        </div>
      </div>
      <DealBar d={d} />
    </div></section>
    <nav className="decktabs" aria-label="Deal">{TABS.map(([key, title, ic]) => {
      const open = key === 'workspace' ? (d.sheet_items || []).filter(x => x.kind === 'question').length : 0;
      const [t, tone] = key === 'documents' ? [d.files.length || '', '']
        : key === 'workspace' && d.running ? ['Running', 'brand'] : [open ? `${open} open` : '', 'amber'];
      return <Link key={key} href={`/deals/${enc(id)}?step=${key}`} aria-current={key === step || (key === 'agents' && step === 'mapping') ? 'page' : undefined}>
        <Icon name={ic} />{title}{t !== '' && <span className={`s ${tone}`}>{t}</span>}</Link>;
    })}</nav>

    {step === 'documents' ? <>
      <div className="block-hd"><div><h2>Documents</h2>
        <p>The client's statements, notes and plan. Each file is profiled: units, years and what each sheet holds.</p></div>
        {!!d.files.length && <a className="btn" href={`/deals/${enc(id)}/docs`}>Open document viewer</a>}</div>
      <Documents d={d} />
    </> : step === 'mapping' ? <>
      <div className="crumb"><Link href={`/deals/${enc(id)}?step=agents`}>Agents</Link><span>/</span>
        <Link href={`/deals/${enc(id)}?step=agents&agent=data_entry`}>Data Entry agent</Link><span>/</span></div>
      <div className="block-hd"><div><h2>Line mapping</h2>
        <p>Which FSA line each client line feeds. You can also change a line from its cell in the workspace.</p></div></div>
      <LineMapping d={d} start={query.get('tab')} />
    </> : step === 'agents' ? (query.get('agent') ? <AgentPage d={d} name={query.get('agent')} /> : <AgentList d={d} />)
      : <WorkbookTab d={d} first={query.get('goto') || ref || ''} onMapping={() => toStep('mapping&tab=unused')} />}
  </>;
}

// the tab a deal opens on: the one asked for, else where the analyst's attention is needed
function pickStep(d, asked, query) {
  if (TABS.some(t => t[0] === asked) || asked === 'mapping') return asked;
  if (query.get('fid') || query.get('goto') || d.running || ['run', 'statements', 'checks', 'output'].includes(asked)) return 'workspace';
  if (query.get('mid')) return 'mapping';
  return d.files.length ? 'workspace' : 'documents';
}

function DealBar({ d }) {
  const id = d.deal.id;
  const run = () => act(() => post(`/deals/${enc(id)}/run`));
  return <div className="actions" id="dealbar">
    {d.running ? <button className="btn busy" type="button" disabled><Icon name="loader-circle" />Running</button>
      : d.has_run ? <button className="btn" type="button" disabled={!d.files.length} onClick={run}><Icon name="rotate-cw" />Re-run</button>
        : <button className="btn primary" type="button" disabled={!d.files.length} title={d.files.length ? undefined : "Upload the client's files first"} onClick={run}><Icon name="play" />Run agents</button>}
    {d.output && (d.not_final ? <>
      <a className="btn" href={`/deals/${enc(id)}/download?draft=1`} title={`${d.qs.label}. The draft says what is still open.`}><Icon name="download" />Download draft</a>
      <button className="btn primary" type="button" disabled title={`Not ready: ${d.not_final}`}><Icon name="lock" />Final workbook</button>
    </> : d.qs.open ? <a className="btn" href={`/deals/${enc(id)}/download?draft=1`} title={d.qs.label}><Icon name="download" />Download draft</a>
      : <a className="btn primary" href={`/deals/${enc(id)}/download`}><Icon name="download" />Download workbook</a>)}
  </div>;
}

// Questions above; the picked cell's source below, half each. The grid fills the rest.
function WorkbookTab({ d, first, onMapping }) {
  const id = d.deal.id;
  const [folded, setFolded] = useState(false), [card, setCard] = useState(null), [at, setAt] = useState(null), [sheet, setSheet] = useState('');
  const load = useCallback(async (sheet, ref) => {
    setAt({ sheet, ref });
    try { setCard(await getJson(`/api/page/deals/${enc(id)}/cell?sheet=${enc(sheet)}&ref=${enc(ref)}`)); }
    catch { setCard(null); }
  }, [id]);
  useEffect(() => {                                    // after a change anywhere, the open card reads again
    const again = () => { if (at) load(at.sheet, at.ref); };
    document.body.addEventListener('deal-changed', again);
    return () => document.body.removeEventListener('deal-changed', again);
  }, [at, load]);
  return <div className={`split-ws${folded ? ' folded' : ''}`}>
    {folded ? <button className="ap-unfold" type="button" onClick={() => setFolded(false)}>
      Questions{(d.sheet_items || []).length ? ` · ${(d.sheet_items || []).length}` : ''}</button>
      : <aside className="ap ap-split" aria-label="Questions and inputs">
        <div className="ap-q"><SheetPanel d={d} sheet={sheet} onFold={() => setFolded(true)} onMapping={onMapping} /></div>
        <div className="cell-slot">{card && <CellCard d={d} c={card} onClose={() => { setCard(null); setAt(null); }} />}</div>
      </aside>}
    <section className="sheet wb" id="wb-root" aria-label="Workbook">
      <Embedded id={id} first={first} onCell={load} onSheet={setSheet} />
    </section>
  </div>;
}
