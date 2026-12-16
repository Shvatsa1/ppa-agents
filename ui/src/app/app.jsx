// The workbench: header, then the deals list or one deal. Routes by the address bar; the document viewer, the
// run log and the evidence drawer are still drawn by the server.
import { useEffect, useState } from 'react';
import Deal from './deal.jsx';
import Deals from './deals.jsx';
import { Link, enc, navigate } from './util.jsx';

function useLocation() {
  const [loc, setLoc] = useState(() => ({ path: window.location.pathname, search: window.location.search }));
  useEffect(() => {
    const on = () => setLoc({ path: window.location.pathname, search: window.location.search });
    window.addEventListener('popstate', on);
    return () => window.removeEventListener('popstate', on);
  }, []);
  return loc;
}

export default function App({ logo }) {
  const { path, search } = useLocation();
  const m = path.match(/^\/deals\/([^/]+)\/?$/);
  const id = m ? decodeURIComponent(m[1]) : null;
  useEffect(() => {                                  // links inside the evidence drawer that point at a cell
    const on = e => {
      const b = e.target.closest?.('#drawer [data-goto]');
      if (!b || !id) return;
      e.preventDefault();
      window.closeDrawer?.();
      if (window.wbGoto) window.wbGoto(b.dataset.goto);
      else navigate(`/deals/${enc(id)}?step=workspace&goto=${enc(b.dataset.goto)}`);
    };
    document.addEventListener('click', on);
    return () => document.removeEventListener('click', on);
  }, [id]);
  return <div className="shell">
    <header className="hdr"><div className="hdr-in">
      <Link className="brand" href="/" aria-label="All deals">{logo ? <img className="logo" src={logo} alt="GT" /> : <span className="wordmark">GT</span>}</Link>
      <span className="app">PPA Workbench</span>
      <nav>{id ? <><Link href="/">Deals</Link><a href={`/deals/${enc(id)}/docs`}>Documents</a><a href={`/deals/${enc(id)}/log`}>Run log</a></>
        : <Link href="/" aria-current="page">Deals</Link>}</nav>
    </div></header>
    <main className="main">{id ? <Deal key={id} id={id} query={new URLSearchParams(search)} /> : <Deals />}</main>
  </div>;
}
