// IMPORTANT: keep API URLs RELATIVE ('api/...', never '/api/...') so the app works both
// behind the Meridian preview proxy and standalone.
//
// The api() helper OWNS JSON encoding: pass a plain `body` object and it stringifies it exactly
// ONCE with Content-Type: application/json. Call sites must NEVER JSON.stringify the body
// themselves — double-encoding sends a quoted string and the backend 422s with
// "Input should be a valid dictionary or object to extract fields from".
//
// It also attaches the signed-in session's Authorization header automatically (see auth.js) —
// call sites never handle tokens.
import { getToken, clearSession } from './auth.js';

// Every backend route lives under this base; call sites pass only the remainder
// ('deployments', 'auth/signin'). A leading slash or a redundant 'api/' prefix on the
// remainder is normalised away here, so a call site can never build '/api/...' (escapes
// the preview proxy) or 'api/api/...' (404s).
const API_BASE = 'api';

export const apiUrl = (path) => {
  const rest = String(path ?? '').replace(/^\/+/, '').replace(/^api\//, '');
  return rest ? `${API_BASE}/${rest}` : API_BASE;
};

export const api = (path, { body, headers, ...opts } = {}) => {
  const init = { ...opts, headers: { ...headers } };
  const token = getToken();
  if (token && !init.headers.Authorization) init.headers.Authorization = `Bearer ${token}`;
  if (body !== undefined) {
    init.body = typeof body === 'string' ? body : JSON.stringify(body);
    init.headers['Content-Type'] = 'application/json';
  }
  return fetch(apiUrl(path), init).then(async (r) => {
    if (r.status === 401 && token) clearSession(); // stale token — drop it so the UI recovers
    if (!r.ok) {
      const detail = await r.json().then((d) => d.error || d.detail).catch(() => null);
      throw new Error(detail || `${r.status}`);
    }
    return r.json();
  });
};
