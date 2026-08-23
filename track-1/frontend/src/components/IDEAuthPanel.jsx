// The panel the CloudLaunch IDE plugin renders in its sidebar, reproduced in the studio so
// both surfaces read the same identity: GET auth/me, the session token's own claims, the
// provider switcher and POST ide-plugins/sync-auth to push permissions into the editor.
//
// Self-contained: no props are required, so it can be embedded on any screen.
import { useMemo, useState } from 'react';
import { api } from '../lib/api.js';
import { getToken } from '../lib/auth.js';
import { useApi } from '../lib/hooks.jsx';
import { Link } from '../lib/router.jsx';
import {
  Async, Banner, Card, CodeBlock, EmptyState, Skeleton, StatusPill, Tag, fmtDate,
  useToast,
} from '../lib/ui.jsx';
import HelpTip from './HelpTip.jsx';
import IDEProviderSwitcher from './IDEProviderSwitcher.jsx';

/** Decode the session JWT's payload locally — issued-at / expiry are claims, not secrets. */
function tokenClaims(token) {
  if (!token || token.split('.').length !== 3) return null;
  try {
    const raw = token.split('.')[1].replace(/-/g, '+').replace(/_/g, '/');
    const padded = raw + '='.repeat((4 - (raw.length % 4)) % 4);
    return JSON.parse(atob(padded));
  } catch {
    return null;
  }
}

const mask = (token) => (token ? `${token.slice(0, 12)}…${token.slice(-8)}` : '—');

export default function IDEAuthPanel({ className = '', compact = false }) {
  const toast = useToast();
  const me = useApi('auth/me');
  const plugins = useApi('ide-plugins');
  const [pluginId, setPluginId] = useState('');
  const [sync, setSync] = useState(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [revealed, setRevealed] = useState(false);

  const token = getToken();
  const claims = useMemo(() => tokenClaims(token), [token]);
  const pluginRows = useMemo(
    () => (Array.isArray(plugins.data) ? plugins.data : plugins.data?.items || []),
    [plugins.data],
  );
  const plugin = pluginRows.find((p) => p.id === pluginId) || pluginRows[0] || null;
  const user = me.data || null;
  const provider = user?.preferred_auth_provider || user?.auth_provider || 'password';
  const expired = claims?.exp ? claims.exp * 1000 < Date.now() : false;

  const syncToPlugin = async () => {
    if (!plugin) return;
    setBusy(true);
    setError('');
    try {
      const res = await api('ide-plugins/sync-auth', {
        method: 'POST', body: { plugin_id: plugin.id },
      });
      setSync(res);
      plugins.reload();
      toast.success(`${res.plugin_name || plugin.name} received ${res.permissions?.length || 0} project grant(s)`);
    } catch (err) {
      setError(err.message || 'Sync failed');
      toast.error(err.message || 'Sync failed');
    } finally {
      setBusy(false);
    }
  };

  return (
    <Card className={className}
      title={(
        <span className="row" style={{ gap: 8 }}>
          IDE authentication
          <HelpTip contextKey="roles" label="" />
        </span>
      )}
      subtitle="What the editor plugin sees when it asks who you are."
      actions={<Link to="/app/docs/rbac-roles" className="btn btn-sm">Plugin docs</Link>}>

      <Async loading={me.loading} error={me.error} onRetry={me.reload}
        skeleton={<Skeleton rows={4} height={20} />}
        empty={user ? null : (
          <EmptyState icon="⚿" title="Not signed in"
            message="The plugin panel mirrors your studio session. Sign in to populate it."
            action={<Link to="/signin" className="btn btn-primary">Sign in</Link>} />
        )}>
        {user && (
          <>
            <div className="list-row" style={{ gap: 12 }}>
              <span className="avatar">
                {(user.name || user.email || '?').slice(0, 2).toUpperCase()}
              </span>
              <div style={{ flex: 1, minWidth: 0 }}>
                <div className="small bold truncate">{user.name || user.email}</div>
                <div className="tiny faint mono truncate">{user.email}</div>
              </div>
              <StatusPill status={expired ? 'expired' : 'connected'}
                label={expired ? 'session expired' : 'authenticated'} />
            </div>

            <div className="row row-wrap mt-1" style={{ gap: 6 }}>
              <Tag>provider: {provider}</Tag>
              {user.is_admin && <Tag>platform admin</Tag>}
              {user.is_demo && <Tag>demo session</Tag>}
              <Tag>user id: {user.id}</Tag>
            </div>

            {!compact && (
              <>
                <div className="small bold mt-2 mb-1">Session token</div>
                <dl className="kv">
                  <dt>Bearer token</dt>
                  <dd>
                    <span className="row" style={{ gap: 8 }}>
                      <span className="truncate">{revealed ? token : mask(token)}</span>
                      <button type="button" className="linklike tiny"
                        onClick={() => setRevealed((r) => !r)}>
                        {revealed ? 'hide' : 'reveal'}
                      </button>
                    </span>
                  </dd>
                  <dt>Algorithm</dt><dd>HS256 (JWT)</dd>
                  <dt>Issued</dt><dd>{claims?.iat ? fmtDate(claims.iat) : 'unknown'}</dd>
                  <dt>Expires</dt>
                  <dd className={expired ? 'bad' : ''}>
                    {claims?.exp ? fmtDate(claims.exp) : 'unknown'}
                  </dd>
                  <dt>Subject</dt><dd>{claims?.sub || user.id}</dd>
                </dl>
                {expired && (
                  <Banner tone="warn" title="Token expired">
                    Sign in again to refresh the session before syncing it to an editor.
                  </Banner>
                )}
              </>
            )}

            <div className="small bold mt-2 mb-1">Provider</div>
            <IDEProviderSwitcher current={provider} onSwitched={() => me.reload()} />

            <div className="small bold mt-2 mb-1">Sync to IDE plugin</div>
            <Async loading={plugins.loading} error={plugins.error} onRetry={plugins.reload}
              skeleton={<Skeleton rows={2} height={22} />}
              empty={pluginRows.length ? null : (
                <EmptyState icon="⌘" title="No editor plugins published"
                  message="Publish an IDE plugin and it becomes a sync target here."
                  action={<Link to="/app/integrations" className="btn btn-primary">Open integrations</Link>} />
              )}>
              <div className="row row-wrap" style={{ gap: 10 }}>
                <select value={plugin?.id || ''} style={{ flex: 1, minWidth: 200 }}
                  aria-label="IDE plugin"
                  onChange={(e) => { setPluginId(e.target.value); setSync(null); }}>
                  {pluginRows.map((p) => (
                    <option key={p.id} value={p.id}>{p.name} · v{p.version}</option>
                  ))}
                </select>
                <button type="button" className="btn btn-primary" disabled={busy || !plugin}
                  onClick={syncToPlugin}>
                  {busy ? 'Syncing…' : 'Sync to IDE plugin'}
                </button>
              </div>
              {plugin && (
                <div className="row row-wrap mt-1" style={{ gap: 8 }}>
                  <StatusPill status={plugin.status} />
                  <span className="tiny faint">
                    last sync {plugin.last_sync_at ? fmtDate(plugin.last_sync_at) : 'never'}
                  </span>
                  {plugin.docs_url && (
                    <Link to="/app/docs/rbac-roles" className="tiny">Setup guide →</Link>
                  )}
                </div>
              )}
            </Async>

            {error && <Banner tone="error" title="Sync rejected">{error}</Banner>}

            {sync && (
              <>
                <Banner tone="success" title={`${sync.plugin_name} is in sync`}>
                  Token valid until {fmtDate(sync.token_expires_at)} · provider {sync.provider}
                </Banner>
                <div className="small bold mb-1">Permissions handed to the plugin</div>
                {sync.permissions?.length ? sync.permissions.map((p) => (
                  <div className="list-row" key={p.project_id}>
                    <span className="small truncate" style={{ flex: 1 }}>{p.project_name}</span>
                    <StatusPill status={p.role} label={p.role}
                      tone={p.role === 'admin' ? 'violet' : p.role === 'viewer' ? 'gray' : 'cyan'} />
                    <span className="tiny faint nowrap">
                      {p.can_deploy ? 'can deploy' : 'read only'}
                    </span>
                  </div>
                )) : <p className="small faint">No projects are visible to this session.</p>}
                {!compact && (
                  <details className="mt-2">
                    <summary className="small dim" style={{ cursor: 'pointer' }}>
                      Raw sync payload
                    </summary>
                    <CodeBlock>{JSON.stringify(sync, null, 2)}</CodeBlock>
                  </details>
                )}
              </>
            )}
          </>
        )}
      </Async>
    </Card>
  );
}
