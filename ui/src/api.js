const read = async response => {
  const body = response.headers.get('content-type')?.includes('json') ? await response.json() : {};
  if (!response.ok) throw new Error(typeof body.detail === 'string' ? body.detail : body.message || 'That did not work. Try again.');
  return body;
};
export const call = async (path, options) => {
  let response;
  try { response = await fetch(path, options); } catch { throw new Error('The workbench is not responding. Check that it is running.'); }
  return read(response);
};
export const json = (body, method = 'POST') => ({ method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body || {}) });
export const form = fields => { const data = new FormData(); Object.entries(fields).forEach(([k, v]) => data.append(k, v)); return { method: 'POST', body: data }; };
export const enc = encodeURIComponent;

const COOKIE = 'ppa_case_person';
export const person = {
  get: () => decodeURIComponent(document.cookie.split('; ').find(x => x.startsWith(`${COOKIE}=`))?.split('=').slice(1).join('=') || ''),
  set: name => { document.cookie = `${COOKIE}=${enc(name)}; path=/; max-age=31536000; SameSite=Lax`; },
};
export const clock = seconds => `${Math.floor(seconds / 60)}:${String(Math.floor(seconds % 60)).padStart(2, '0')}`;
