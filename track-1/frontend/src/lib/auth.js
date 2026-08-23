// Session storage + auth calls. The backend ships working signup/signin/demo/me endpoints
// (see backend app/auth.py or auth.js) — use these helpers, never rebuild auth.
//
// subscribe() lets components re-render on sign-in/out without a state library.
import { api } from './api.js';

const TOKEN_KEY = 'app_token';
const USER_KEY = 'app_user';
const listeners = new Set();

export const getToken = () => { try { return localStorage.getItem(TOKEN_KEY) || ''; } catch { return ''; } };
export const getUser = () => {
  try { return JSON.parse(localStorage.getItem(USER_KEY) || 'null'); } catch { return null; }
};

const notify = () => listeners.forEach((fn) => fn(getUser()));

export const subscribe = (fn) => { listeners.add(fn); return () => listeners.delete(fn); };

export const setSession = ({ token, user }) => {
  try {
    localStorage.setItem(TOKEN_KEY, token);
    localStorage.setItem(USER_KEY, JSON.stringify(user));
  } catch { /* storage unavailable — session lives for this page only */ }
  notify();
};

export const clearSession = () => {
  try { localStorage.removeItem(TOKEN_KEY); localStorage.removeItem(USER_KEY); } catch { /* noop */ }
  notify();
};

export const signup = (email, password, name = '') =>
  api('auth/signup', { method: 'POST', body: { email, password, name } }).then((s) => { setSession(s); return s.user; });

export const signin = (email, password) =>
  api('auth/signin', { method: 'POST', body: { email, password } }).then((s) => { setSession(s); return s.user; });

// One-click demo session — every gated screen must be reachable through this.
export const continueAsDemo = () =>
  api('auth/demo', { method: 'POST' }).then((s) => { setSession(s); return s.user; });

export const signout = () => clearSession();
