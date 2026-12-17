// Shared pieces of the deal screens: icons (the server's Lucide set, window.ICONS), number formats as the server
// writes them, posting to the routes the pages used, and the deal's data with refresh.
import { useCallback, useEffect, useRef, useState } from 'react';

export const enc = encodeURIComponent;

export function Icon({ name, cls = '' }) {
  const body = (window.ICONS || {})[name] || '';
  return <svg className={`ic ${cls}`} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.5"
    strokeLinecap="round" strokeLinejoin="round" aria-hidden="true" dangerouslySetInnerHTML={{ __html: body }} />;
}

// as app/web.py _num: brackets for negatives, a dash for nothing
export function num(v, dp = 1) {
  if (v === null || v === undefined || v === '') return '';
  const x = Number(v);
  if (Number.isNaN(x)) return String(v);
  if (Math.abs(x) < 0.5 * 10 ** -dp) return '–';
  const s = Math.abs(x).toLocaleString('en-US', { minimumFractionDigits: dp, maximumFractionDigits: dp });
  return x < 0 ? `(${s})` : s;
}
export const amount = v => (v === null || v === undefined ? 'blank' : num(v, 2));
export const filesize = n => (n >= 1048576 ? `${(n / 1048576).toFixed(1)} MB` : `${Math.max(1, Math.round((n || 0) / 1024))} KB`);
export const when = t => (t ? `${t.slice(0, 10)} ${t.slice(11, 16)} UTC` : '');

export function toast(msg) { if (window.toast) window.toast(msg); else console.warn(msg); }

async function reason(r) {
  try { const b = await r.json(); return typeof b.detail === 'string' ? b.detail : 'That did not work. Try again.'; }
  catch { return 'That did not work. Try again.'; }
}

// A form post to one of the page routes. Their HTML answer is not used: the screen reads the deal again.
export async function post(url, fields = {}, method = 'POST') {
  const body = new FormData();
  Object.entries(fields).forEach(([k, v]) => { if (v !== undefined && v !== null) body.append(k, v); });
  const r = await fetch(url, { method, body, headers: { 'HX-Request': 'true' } });
  if (!r.ok) throw new Error(await reason(r));
  return r;
}

export async function getJson(url) {
  const r = await fetch(url);
  if (!r.ok) throw new Error(await reason(r));
  return r.json();
}

// Changes made anywhere on the deal page tell the rest to read again.
export const changed = () => document.body.dispatchEvent(new CustomEvent('deal-changed'));

export function useDeal(id) {
  const [data, setData] = useState(null), [error, setError] = useState('');
  const url = `/api/page/deals/${enc(id)}`;
  const busy = useRef(false);
  const refresh = useCallback(async () => {
    if (busy.current) return;
    busy.current = true;
    try { setData(await getJson(url)); setError(''); } catch (e) { setError(e.message); }
    finally { busy.current = false; }
  }, [url]);
  useEffect(() => { refresh(); }, [refresh]);
  const running = !!(data?.running || data?.classifying);      // read often while agents run or files are being typed
  useEffect(() => {
    let live = true, timer;
    const tick = async () => { if (!document.hidden) await refresh(); if (live) timer = setTimeout(tick, running ? 2000 : 20000); };
    timer = setTimeout(tick, running ? 2000 : 20000);
    return () => { live = false; clearTimeout(timer); };
  }, [running, refresh]);
  useEffect(() => {
    const again = () => refresh();
    const names = ['deal-changed', 'workbook-changed', 'agents-changed'];
    names.forEach(n => document.body.addEventListener(n, again));
    return () => names.forEach(n => document.body.removeEventListener(n, again));
  }, [refresh]);
  return { data, error, refresh };
}

// Runs an action, reports a refusal as the server words it, and reads the deal again.
export async function act(work) {
  try { await work(); changed(); return true; } catch (e) { toast(e.message); return false; }
}

// Evidence opens in the page's drawer (app/templates/partials/drawer.html), drawn by the server.
export function openEvidence(href, source) {
  if (window.htmx) window.htmx.ajax('GET', href, { target: '#drawer-body', source: source || document.body });
}

// Cards set aside with "Later", remembered per deal in this browser (as the pages did)
export function useLater(deal) {
  const key = `ppa:${deal}:later`;
  const [later, setLater] = useState(() => { try { return JSON.parse(localStorage.getItem(key)) || {}; } catch { return {}; } });
  const toggle = id => setLater(prev => {
    const next = { ...prev };
    if (next[id]) delete next[id]; else next[id] = 1;
    try { localStorage.setItem(key, JSON.stringify(next)); } catch { /* private mode */ }
    return next;
  });
  return [later, toggle];
}

export function navigate(href) {
  window.history.pushState({}, '', href);
  window.dispatchEvent(new PopStateEvent('popstate'));
}

export function Link({ href, className, children, ...rest }) {
  return <a href={href} className={className} {...rest} onClick={e => {
    if (e.metaKey || e.ctrlKey || e.shiftKey || e.button !== 0) return;
    e.preventDefault(); navigate(href);
  }}>{children}</a>;
}

export function Badge({ tone = 'neutral', dot, children }) {
  return <span className={`badge ${dot ? 'dot ' : ''}${tone}`}>{children}</span>;
}

// A cell of the workbook: moves the grid when it is on screen, else opens the Workbook tab on it.
export function goto(deal, ref) {
  if (window.wbGoto) window.wbGoto(ref);
  else navigate(`/deals/${enc(deal)}?step=workspace&goto=${enc(ref)}`);
}

// Opens one card of the agent panel ("See how to settle it" on a cell's card).
export function showCard(card) {
  document.body.dispatchEvent(new CustomEvent('show-card', { detail: card }));
}
