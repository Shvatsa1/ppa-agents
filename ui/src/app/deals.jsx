// The deals list and the new deal dialog (was app/templates/deals.html).
import { useEffect, useRef, useState } from 'react';
import { Badge, Icon, getJson, navigate, toast } from './util.jsx';

export default function Deals() {
  const [data, setData] = useState(null);
  const dlg = useRef(null);
  useEffect(() => { getJson('/api/page/deals').then(setData).catch(e => toast(e.message)); }, []);
  useEffect(() => { document.title = 'PPA Workbench'; }, []);
  if (!data) return <div className="empty-state"><Icon name="loader-circle" cls="spin" /></div>;
  const open = () => dlg.current?.showModal();
  return <>
    <div className="page-hd">
      <h1>Deals <span className="count">{data.deals.length}</span></h1>
      <button className="btn primary" type="button" onClick={open}><Icon name="plus" />New deal</button>
    </div>
    <section className="panel">
      {data.deals.length ? <table className="tbl deals">
        <thead><tr><th>Deal</th><th>Standard</th><th>FSA unit</th><th className="r">Documents</th><th>Status</th><th>Questions</th><th>Created</th><th></th></tr></thead>
        <tbody>{data.deals.map(d => <tr key={d.id} className="rowlink" onClick={() => navigate(`/deals/${d.id}`)}>
          <td><a className="entity" href={`/deals/${d.id}`} onClick={e => { e.preventDefault(); navigate(`/deals/${d.id}`); }}>
            <span className="fileic"><Icon name="briefcase" /></span>
            <span><strong>{d.name}</strong>{d.target && <small>{d.target}</small>}</span></a></td>
          <td>{d.standard}</td><td>{d.unit}</td><td className="r num">{d.files}</td>
          <td><Badge dot tone={d.tone}>{d.status_label}</Badge></td>
          <td>{d.open_q ? <Badge tone="amber">{d.open_q} open</Badge> : <span className="muted">None</span>}</td>
          <td className="muted nowrap">{(d.created || '').slice(0, 10)}</td>
          <td className="r"><Icon name="chevron-right" cls="muted" /></td>
        </tr>)}</tbody>
      </table> : <div className="empty-state"><Icon name="briefcase" /><strong>No deals yet</strong>
        <span>Create a deal, then upload the client's files inside it.</span>
        <button className="btn primary" type="button" onClick={open}><Icon name="plus" />New deal</button></div>}
    </section>
    <NewDeal dlg={dlg} units={data.units} />
  </>;
}

function NewDeal({ dlg, units }) {
  const [busy, setBusy] = useState(false);
  const submit = async e => {
    e.preventDefault();
    setBusy(true);
    try {
      const r = await fetch('/deals', { method: 'POST', body: new FormData(e.target) });
      if (!r.ok) throw new Error('That did not work. Try again.');
      dlg.current?.close();
      navigate(new URL(r.url).pathname);
    } catch (err) { toast(err.message); } finally { setBusy(false); }
  };
  return <dialog className="dialog" ref={dlg} aria-label="New deal"
    onClick={e => { if (e.target === dlg.current) dlg.current.close(); }}>
    <form onSubmit={submit}>
      <div className="dialog-hd"><h2>New deal</h2>
        <button className="iconbtn" type="button" aria-label="Close" onClick={() => dlg.current.close()}><Icon name="x" /></button></div>
      <div className="dialog-bd">
        <label className="field"><span>Deal name</span><input type="text" name="name" required placeholder="Project Falcon" />
          <small>Shown on the deals list. Only the name is required.</small></label>
        <div className="row2">
          <label className="field"><span>Target company</span><input type="text" name="target" placeholder="Company being acquired" /></label>
          <label className="field"><span>Acquirer</span><input type="text" name="acquirer" placeholder="Buyer" /></label>
        </div>
        <div className="row2">
          <label className="field"><span>FSA unit</span>
            <select name="base_unit" defaultValue="INR_mn">{units.map(u => <option key={u.value} value={u.value}>{u.label}</option>)}</select></label>
          <label className="field"><span>Currency</span><input type="text" name="currency" defaultValue="INR" /></label>
        </div>
        <div className="row2"><label className="field"><span>Valuation date</span><input type="date" name="valuation_date" /></label></div>
        <small className="muted">Client files in other units are converted to the FSA unit.</small>
      </div>
      <div className="dialog-ft">
        <button className="btn quiet" type="button" onClick={() => dlg.current.close()}>Cancel</button>
        <button className="btn primary" type="submit" disabled={busy}>Create deal</button>
      </div>
    </form>
  </dialog>;
}
