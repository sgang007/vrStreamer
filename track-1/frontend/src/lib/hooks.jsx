// Data-access hooks + app-wide context (session, active project, notifications).
// Every screen reads its data through `useApi` so loading/error/empty states are uniform.
import {
  createContext, useCallback, useContext, useEffect, useMemo, useRef, useState,
} from 'react';
import { api } from './api.js';
import { getUser, subscribe } from './auth.js';

/* ------------------------------------------------------------------ session */

export function useSession() {
  const [user, setUser] = useState(getUser);
  useEffect(() => subscribe(setUser), []);
  return user;
}

/* ------------------------------------------------------------------ fetching */

/**
 * useApi('deployments?project_id=x') -> { data, loading, error, reload, setData }
 * `skip` short-circuits the request (e.g. while an id is still unknown).
 */
export function useApi(path, { skip = false, initial = null, deps = [] } = {}) {
  const [data, setData] = useState(initial);
  const [loading, setLoading] = useState(!skip);
  const [error, setError] = useState(null);
  const [nonce, setNonce] = useState(0);
  const alive = useRef(true);

  useEffect(() => () => { alive.current = false; }, []);

  useEffect(() => {
    if (skip || !path) { setLoading(false); return undefined; }
    let cancelled = false;
    setLoading(true);
    setError(null);
    api(path)
      .then((res) => { if (!cancelled) { setData(res); setError(null); } })
      .catch((err) => { if (!cancelled) setError(err); })
      .finally(() => { if (!cancelled) setLoading(false); });
    return () => { cancelled = true; };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [path, skip, nonce, ...deps]);

  const reload = useCallback(() => setNonce((n) => n + 1), []);
  return { data, loading, error, reload, setData };
}

/** Poll an endpoint on an interval — used for deployment status / live metrics. */
export function usePolledApi(path, intervalMs = 5000, opts = {}) {
  const state = useApi(path, opts);
  const { reload } = state;
  useEffect(() => {
    if (opts.skip || !path || !intervalMs) return undefined;
    const id = setInterval(reload, intervalMs);
    return () => clearInterval(id);
  }, [path, intervalMs, reload, opts.skip]);
  return state;
}

/** Wrap a write call with busy/error bookkeeping: `const [save, busy] = useAction(fn)`. */
export function useAction(fn) {
  const [busy, setBusy] = useState(false);
  const run = useCallback(async (...args) => {
    setBusy(true);
    try {
      return await fn(...args);
    } finally {
      setBusy(false);
    }
  }, [fn]);
  return [run, busy];
}

/** Persisted local UI state (wizard progress, panel toggles). */
export function useLocalState(key, initial) {
  const [value, setValue] = useState(() => {
    try {
      const raw = localStorage.getItem(key);
      return raw ? JSON.parse(raw) : initial;
    } catch { return initial; }
  });
  useEffect(() => {
    try { localStorage.setItem(key, JSON.stringify(value)); } catch { /* ignore */ }
  }, [key, value]);
  return [value, setValue];
}

/* ------------------------------------------------------------------ app context */

const AppCtx = createContext({
  projects: [], project: null, setProjectId: () => {}, loading: true, reloadProjects: () => {},
  notifications: [], unread: 0, reloadNotifications: () => {},
});

export const useApp = () => useContext(AppCtx);
export const useProject = () => useApp().project;

export function AppProvider({ children }) {
  const user = useSession();
  const { data, loading, reload } = useApi('projects', { skip: !user });
  const projects = useMemo(() => (Array.isArray(data) ? data : data?.items || []), [data]);
  const [projectId, setProjectId] = useLocalState('cl_project', null);
  const notif = useApi('notifications', { skip: !user });

  const project = useMemo(
    () => projects.find((p) => p.id === projectId) || projects[0] || null,
    [projects, projectId],
  );

  const notifications = useMemo(
    () => (Array.isArray(notif.data) ? notif.data : notif.data?.items || []),
    [notif.data],
  );

  const value = useMemo(() => ({
    user,
    projects,
    project,
    projectId: project?.id || null,
    setProjectId,
    loading,
    reloadProjects: reload,
    notifications,
    unread: notifications.filter((n) => !n.read).length,
    reloadNotifications: notif.reload,
  }), [user, projects, project, setProjectId, loading, reload, notifications, notif.reload]);

  return <AppCtx.Provider value={value}>{children}</AppCtx.Provider>;
}
