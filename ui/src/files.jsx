import { useRef, useState } from 'react';
import { call, enc, json } from './api.js';
import { useScreen } from './parts.jsx';

const WANTED = [['fs_historic', 'FS - Historic'], ['fs_projection', 'FS - Projection'], ['customer_list', 'Customer revenue'], ['headcount', 'Employee details'],
  ['order_book', 'Order book'], ['spa', 'Share purchase agreement']];

export default function Files() {
  const { id, data, act, build, setView } = useScreen();
  const input = useRef(null), [over, setOver] = useState(false), [sending, setSending] = useState([]);
  const send = async list => {
    const files = [...list]; if (!files.length) return;
    setSending(files.map(f => f.name));
    const body = new FormData(); files.forEach(f => body.append('files', f));
    await act(() => call(`/deals/${enc(id)}/files`, { method: 'POST', body }));
    setSending([]); if (input.current) input.current.value = '';
  };
  const held = data.files.filter(f => f.held), reading = data.files.filter(f => f.reading);
  const waiting = sending.length > 0 || data.reading || data.running;
  const added = key => data.files.filter(f => f.type === key).length;
  return <main className="wrap files-view">
    <section>
      <div className={`drop ${over ? 'over' : ''}`} role="button" tabIndex={0} onClick={() => input.current.click()}
        onKeyDown={e => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); input.current.click(); } }}
        onDragOver={e => { e.preventDefault(); setOver(true); }} onDragLeave={() => setOver(false)}
        onDrop={e => { e.preventDefault(); setOver(false); send(e.dataTransfer.files); }}>
        <span className="big">Drop files here or choose files</span><span>Excel, CSV, PDF or Word</span>
        <input ref={input} type="file" multiple hidden onClick={e => e.stopPropagation()} onChange={e => send(e.target.files)} />
      </div>
      <div className="files">
        {sending.map(n => <div className="file" key={`s-${n}`}><div className="row"><span className="ext">{n.split('.').pop()}</span><span className="name">{n}</span><span className="sp" /><span className="pill running"><span className="spin on" />Uploading</span></div></div>)}
        {data.files.map(f => <File key={`${f.name}${f.held}`} f={f} />)}
      </div>
    </section>
    <aside className="panel next">
      <div className="hd"><h3>Files for this case</h3></div>
      <div className="bd">
        <ul className="have">{WANTED.map(([key, label]) => <li key={key} className={added(key) ? 'yes' : ''}><span className="tick">{added(key) ? '✓' : ''}</span>{label}<small>{added(key) ? `${added(key)} added` : 'Not added'}</small></li>)}</ul>
        {held.length > 0 && <p className="callout warn small">{held.length === 1 ? '1 file needs its type checked.' : `${held.length} files need their type checked.`}</p>}
        <button className="btn primary wide" disabled={!data.files.length || waiting || held.length > 0} onClick={build}>
          {data.running ? 'Agents are working' : reading.length ? `Recognising ${reading.length} of ${data.files.length}` : data.built ? 'Run agents on these files' : 'Build workbook'}</button>
        {data.built && <button className="btn wide" onClick={() => setView('workbook')}>Open workbook</button>}
      </div>
    </aside>
  </main>;
}

function File({ f }) {
  const { id, api, data, act } = useScreen();
  const [choice, setChoice] = useState(f.suggested || '');
  const set = type => act(() => call(`${api}/files/${enc(f.name)}/type`, json({ type })));
  const remove = () => act(() => call(`/deals/${enc(id)}/files/${enc(f.name)}`, { method: 'DELETE' }));
  const types = data.types.map(t => <option key={t.key} value={t.key}>{t.label}</option>);
  return <div className={`file ${f.held ? 'held' : ''}`}><div className="row">
    <span className={`ext ${f.kind}`}>{f.title.split('.').pop()}</span>
    <div className="file-text"><div className="name">{f.title}</div>{f.reason && !f.reading && <div className="muted small">{f.reason}</div>}</div>
    <span className="sp" />
    {f.reading ? <span className="pill running"><span className="spin on" />Recognising</span> : f.held ? <>
      <select aria-label={`Type of ${f.title}`} value={choice} onChange={e => setChoice(e.target.value)}><option value="" disabled>Choose type</option>{types}</select>
      <button className="btn small primary" disabled={!choice} onClick={() => set(choice)}>Confirm</button></>
      : <select aria-label={`Type of ${f.title}`} value={f.type} disabled={data.running} onChange={e => set(e.target.value)}>{types}</select>}
    <button className="x" aria-label={`Remove ${f.title}`} title="Remove" disabled={data.running} onClick={remove}>×</button>
  </div></div>;
}
