// Tiny history-API router — no dependency, base-path aware so deep links keep working
// behind the Meridian preview proxy (vite `base` becomes a URL prefix).
import { useCallback, useEffect, useState } from 'react';

const RAW_BASE = import.meta.env.BASE_URL || '/';
const BASE = RAW_BASE.endsWith('/') ? RAW_BASE.slice(0, -1) : RAW_BASE; // '' or '/preview/x'

const normalise = (p) => {
  let path = p || '/';
  if (BASE && path.startsWith(BASE)) path = path.slice(BASE.length);
  if (!path.startsWith('/')) path = `/${path}`;
  path = path.replace(/\/{2,}/g, '/');
  if (path.length > 1) path = path.replace(/\/+$/, '');
  return path || '/';
};

export const currentPath = () => normalise(window.location.pathname);

export const href = (to) => `${BASE}${to.startsWith('/') ? to : `/${to}`}` || '/';

export const navigate = (to, { replace = false } = {}) => {
  const url = href(to);
  if (replace) window.history.replaceState({}, '', url);
  else window.history.pushState({}, '', url);
  window.dispatchEvent(new Event('cl:navigate'));
  window.scrollTo(0, 0);
};

export function useRoute() {
  const [path, setPath] = useState(currentPath);
  useEffect(() => {
    const sync = () => setPath(currentPath());
    window.addEventListener('popstate', sync);
    window.addEventListener('cl:navigate', sync);
    return () => {
      window.removeEventListener('popstate', sync);
      window.removeEventListener('cl:navigate', sync);
    };
  }, []);
  return path;
}

export function Link({ to, children, className = '', onClick, ...rest }) {
  const handle = useCallback((e) => {
    if (e.metaKey || e.ctrlKey || e.shiftKey || e.button !== 0) return;
    e.preventDefault();
    onClick?.(e);
    navigate(to);
  }, [to, onClick]);
  return (
    <a href={href(to)} className={className} onClick={handle} {...rest}>{children}</a>
  );
}

/**
 * match('/app/deployments/:id', path) -> { id } | null
 * Supports a trailing '*' segment to match any remainder.
 */
export function match(pattern, path) {
  const pp = pattern.split('/').filter(Boolean);
  const cp = path.split('/').filter(Boolean);
  if (pattern.endsWith('*')) {
    if (cp.length < pp.length - 1) return null;
  } else if (pp.length !== cp.length) return null;
  const params = {};
  for (let i = 0; i < pp.length; i += 1) {
    const seg = pp[i];
    if (seg === '*') return params;
    if (seg.startsWith(':')) params[seg.slice(1)] = decodeURIComponent(cp[i]);
    else if (seg !== cp[i]) return null;
  }
  return params;
}

export const query = () => Object.fromEntries(new URLSearchParams(window.location.search));
