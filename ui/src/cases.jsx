import { useEffect, useState } from 'react';
import { call, enc, json } from './api.js';
import { Header } from './parts.jsx';

const STAGE = { files: ['Files', 'not_run'], running: ['Working', 'running'], built: ['Workbook ready', 'done'] };

export default function Cases() {
  const [rows, setRows] = useState(null), [error, setError] = useState(''), [busy, setBusy] = useState(false);
  useEffect(() => { call('/api/deals').then(d => setRows(d.deals)).catch(e => { setError(e.message); setRows([]); }); }, []);
  const create = async e => {
    e.preventDefault(); setBusy(true); setError('');
    try { location.href = `/deals/${enc((await call('/api/deals', json(Object.fromEntries(new FormData(e.target))))).id)}`; }
    catch (x) { setError(x.message); setBusy(false); }
  };
  return <div className="page">
    <Header><div className="app"><b>PPA Workbench</b><span>Purchase price allocation</span></div></Header>
    <main className="wrap two-col">
      <section>
        <h1>Cases</h1>
        <div className="panel">{rows === null ? <div className="loading"><span className="spin on" /></div> : rows.length ? <table className="deals">
          <thead><tr><th>Case</th><th>Standard</th><th>Unit</th><th>Files</th><th>Status</th><th>Questions</th><th>Created</th></tr></thead>
          <tbody>{rows.map(d => <tr key={d.id} className="rowlink" onClick={() => { location.href = `/deals/${enc(d.id)}`; }}>
            <td className="name"><a href={`/deals/${enc(d.id)}`}>{d.name}</a>{d.target && <div className="muted small">Target: {d.target}</div>}</td>
            <td><span className="pill brand">{d.standard}</span></td><td className="small">{d.unit}</td><td>{d.files}</td>
            <td><span className={`pill ${STAGE[d.stage][1]}`}><span className={`dot ${STAGE[d.stage][1]}`} />{STAGE[d.stage][0]}</span></td>
            <td>{d.questions ? <span className="pill low">{d.questions} open</span> : <span className="muted">—</span>}</td>
            <td className="small muted nowrap">{d.created}</td></tr>)}</tbody></table> : <div className="bd"><p className="empty">No cases yet.</p></div>}</div>
      </section>
      <section className="panel new-case">
        <div className="hd"><h3>New case</h3><span className="muted small">Only the name is required</span></div>
        <div className="bd"><form className="form-grid" onSubmit={create}>
          <label className="field">Case name *<input type="text" name="name" required /></label>
          <label className="field">Target company<input type="text" name="target" /></label>
          <label className="field">Acquirer<input type="text" name="acquirer" /></label>
          <label className="field">Client code<input type="text" name="client" /><span className="hint">Mapping fixes are remembered for later deals with the same code.</span></label>
          <div className="field row2"><label className="field">Standard<select name="standard"><option value="INDAS103">Ind AS 103</option><option value="IFRS3">IFRS 3</option><option value="ASC805">ASC 805</option></select></label>
            <label className="field">Currency<input type="text" name="currency" defaultValue="INR" /></label></div>
          <div className="field row2"><label className="field">FSA unit<select name="base_unit"><option value="INR_mn">₹ million</option><option value="INR_crore">₹ crore</option><option value="INR_lakh">₹ lakh</option><option value="USD_mn">USD million</option></select></label>
            <label className="field">Valuation date<input type="date" name="valuation_date" /></label></div>
          {error && <p className="err small">{error}</p>}
          <div><button className="btn primary" disabled={busy}>Create case</button></div>
        </form></div>
      </section>
    </main>
  </div>;
}
