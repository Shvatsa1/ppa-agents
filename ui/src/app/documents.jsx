// Documents: upload, each file's type and how each sheet was read (was partials/files.html).
import { useRef, useState } from 'react';
import { Badge, Icon, act, enc, filesize, post, toast } from './util.jsx';

const KIND = { excel: 'Excel', csv: 'CSV', pdf: 'PDF', word: 'Word', html: 'HTML' };

export default function Documents({ d }) {
  const id = d.deal.id, base = `/deals/${enc(id)}/files`;
  const [busy, setBusy] = useState(false), [over, setOver] = useState(false);
  const input = useRef(null);
  const send = async files => {
    const list = [...files];
    if (!list.length) return;
    const room = d.max_files - d.files.length;
    if (list.length > room) {
      toast(room > 0 ? `This deal can take ${room} more file${room === 1 ? '' : 's'}.` : 'This deal already has the most files allowed. Remove one first.');
      return;
    }
    const big = list.find(f => f.size > d.max_mb * 1048576);
    if (big) { toast(`${big.name} is larger than ${d.max_mb} MB.`); return; }
    setBusy(true);
    const body = new FormData();
    list.forEach(f => body.append('files', f));
    await act(async () => {
      const r = await fetch(base, { method: 'POST', body, headers: { 'HX-Request': 'true' } });
      if (!r.ok) { let m = 'That did not work. Try again.'; try { const b = await r.json(); if (typeof b.detail === 'string') m = b.detail; } catch { /* html */ } throw new Error(m); }
    });
    setBusy(false);
    if (input.current) input.current.value = '';
  };
  return <section className="panel" id="files-panel">
    <div className="panel-bd">
      <label className={`drop${over ? ' over' : ''}${busy ? ' busy' : ''}`}
        onDragOver={e => { e.preventDefault(); setOver(true); }} onDragLeave={() => setOver(false)}
        onDrop={e => { e.preventDefault(); setOver(false); send(e.dataTransfer.files); }}>
        <input ref={input} type="file" multiple hidden accept=".xlsx,.xlsm,.xls,.csv,.pdf,.docx,.htm,.html" onChange={e => send(e.target.files)} />
        <Icon name="upload" />
        <strong>Drop files here, or click to browse</strong>
        <span>Statements, notes and plans: Excel, CSV or PDF · SPA and deal documents: PDF or Word (.docx)</span>
        <small>Up to {d.max_files} files per deal, {d.max_mb} MB each. The FSA template is built in.</small>
        <span className="drop-busy"><Icon name="loader-circle" />Uploading and profiling</span>
      </label>
    </div>
    {d.files.length ? <div className="files">{d.files.map(f => <File key={f.name} f={f} d={d} base={base} />)}</div>
      : <div className="panel-bd"><p className="empty">No documents yet. Upload the client's historical financials and any business plan.</p></div>}
  </section>;
}

function File({ f, d, base }) {
  const url = `${base}/${enc(f.name)}`;
  const facts = [`${KIND[f.kind] || f.kind} · ${filesize(f.size)}`];
  if (f.pages) facts.push(`${f.pages} pages`);
  if (f.sheets.length) facts.push(`${f.sheets.length} sheet${f.sheets.length !== 1 ? 's' : ''}`);
  if (f.used) facts.push(`${f.used} figures used`);
  return <div className="file">
    <div className="file-row">
      <span className="fileic"><Icon name={['pdf', 'word', 'html'].includes(f.kind) ? 'file-text' : 'file-spreadsheet'} /></span>
      <div className="file-name"><strong>{f.original_name}</strong><small>{facts.join(' · ')}</small></div>
      <select aria-label={`What ${f.original_name} is`} value={f.role} onChange={e => act(() => post(`${url}/role`, { role: e.target.value }))}>
        {d.roles.map(r => <option key={r.value} value={r.value}>{r.label}</option>)}
      </select>
      {['excel', 'csv', 'pdf'].includes(f.kind) && <a className="btn small" href={`/deals/${enc(d.deal.id)}/docs/${enc(f.name)}`}>View extracted values</a>}
      <button className="btn small quiet" type="button" onClick={() => {
        if (window.confirm(`Remove ${f.original_name}?`)) act(() => post(url, {}, 'DELETE'));
      }}>Remove</button>
    </div>
    {f.error && <div className="file-sheets"><div className="callout rose"><Icon name="circle-x" /><div className="callout-body">Could not profile: {f.error}</div></div></div>}
    {!!f.sheets.length && <details className="file-sheets">
      <summary><Icon name="chevron-down" />How each sheet was read</summary>
      <table className="tbl">
        <thead><tr><th>Sheet</th><th>Read as</th><th>Unit found</th><th>Years found</th></tr></thead>
        <tbody>{f.sheets.map(s => <tr key={s.name}>
          <td>{s.name}{s.hidden && <> <Badge>Hidden: skipped</Badge></>}</td>
          <td className="nowrap">
            <select aria-label={`What sheet ${s.name} holds`} value={s.classification || ''}
              onChange={e => act(() => post(`${url}/sheets/${enc(s.name)}/class`, { classification: e.target.value }))}>
              {d.classes.map(c => <option key={c.value} value={c.value}>{c.label}</option>)}
            </select>
            {s.overridden ? <Badge tone="brand">Set by you</Badge>
              : s.confidence && <Badge tone={s.conf_tone}>{s.confidence[0].toUpperCase() + s.confidence.slice(1)}</Badge>}
          </td>
          <td><code>{s.unit || 'None'}</code></td>
          <td className="muted">{s.periods.join(', ') || 'None'}</td>
        </tr>)}</tbody>
      </table>
    </details>}
  </div>;
}
