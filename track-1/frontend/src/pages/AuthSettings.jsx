// Authentication settings — providers, their pricing and SLA commitments, personal API
// keys, and the IDE plugin auth panel.
//
// Provider toggles hit PUT auth-providers/{id}; everything else on this screen is a read
// plus the API-key lifecycle (create once, revoke).
import { useMemo, useState } from 'react';
import { api } from '../lib/api.js';
import { useApi } from '../lib/hooks.jsx';
import { Link } from '../lib/router.jsx';
import HelpTip from '../components/HelpTip.jsx';
import IDEAuthPanel from '../components/IDEAuthPanel.jsx';
import {
  Async, Banner, Card, CodeBlock, ConfirmModal, EmptyState, Modal, PageHeader, Skeleton,
  Stat, StatusPill, Tag, TextField, Toggle, fmtDate, fmtMoney, useToast,
} from '../lib/ui.jsx';

const TYPE_LABEL = {
  password: 'Password', oauth: 'OAuth', sso: 'SSO', magic_link: 'Magic link',
};

const SCOPES = ['deploy:read', 'deploy:write', 'logs:read', 'admin'];

export default function AuthSettings() {
  const toast = useToast();
  const providers = useApi('auth-providers');
  const metrics = useApi('auth-settings/sla-metrics');
  const pricing = useApi('pricing');
  const sla = useApi('sla');
  const keys = useApi('auth/api-keys');

  const [busyId, setBusyId] = useState('');
  const [expanded, setExpanded] = useState('');
  const [newKey, setNewKey] = useState(null);      // { name, scopes, error } while composing
  const [created, setCreated] = useState(null);    // one-time plaintext key
  const [revoking, setRevoking] = useState(null);
  const [busy, setBusy] = useState(false);

  const providerRows = useMemo(
    () => (Array.isArray(providers.data) ? providers.data : providers.data?.items || []),
    [providers.data],
  );
  const pricingRows = useMemo(
    () => (Array.isArray(pricing.data) ? pricing.data : pricing.data?.items || []),
    [pricing.data],
  );
  const slaRows = useMemo(
    () => (Array.isArray(sla.data) ? sla.data : sla.data?.items || []),
    [sla.data],
  );
  const keyRows = useMemo(
    () => (Array.isArray(keys.data) ? keys.data : keys.data?.items || []),
    [keys.data],
  );
  const overall = metrics.data?.overall || {};

  const toggleProvider = async (provider, enabled) => {
    setBusyId(provider.id);
    try {
      await api(`auth-providers/${provider.id}`, { method: 'PUT', body: { enabled } });
      toast.success(`${provider.name} ${enabled ? 'enabled' : 'disabled'}`);
      providers.reload();
      metrics.reload();
    } catch (err) {
      toast.error(err.message || 'Could not update the provider');
    } finally {
      setBusyId('');
    }
  };

  const createKey = async () => {
    const name = (newKey?.name || '').trim();
    if (!name) {
      setNewKey((k) => ({ ...k, error: 'Give the key a name so you can recognise it later.' }));
      return;
    }
    setBusy(true);
    try {
      const res = await api('auth/api-keys', {
        method: 'POST', body: { name, scopes: newKey.scopes },
      });
      setCreated(res);
      setNewKey(null);
      keys.reload();
      toast.success(`${name} created — copy it now`);
    } catch (err) {
      setNewKey((k) => ({ ...k, error: err.message }));
      toast.error(err.message || 'Could not create the key');
    } finally {
      setBusy(false);
    }
  };

  const revokeKey = async () => {
    setBusy(true);
    try {
      await api(`auth/api-keys/${revoking.id}`, { method: 'DELETE' });
      toast.success(`${revoking.name} revoked`);
      setRevoking(null);
      keys.reload();
    } catch (err) {
      toast.error(err.message || 'Could not revoke the key');
      setRevoking(null);
    } finally {
      setBusy(false);
    }
  };

  const toggleScope = (scope) => setNewKey((k) => ({
    ...k,
    error: '',
    scopes: k.scopes.includes(scope)
      ? k.scopes.filter((s) => s !== scope)
      : [...k.scopes, scope],
  }));

  return (
    <>
      <PageHeader title="Authentication" crumb="Account"
        subtitle="Which sign-in methods your workspace accepts, what they cost, and what we commit to."
        actions={(
          <>
            <HelpTip contextKey="roles" label="Roles and access" />
            <Link to="/app/pricing" className="btn">Plans &amp; billing</Link>
          </>
        )} />

      <div className="grid grid-4 mb-2">
        <Stat label="Providers enabled"
          value={`${providerRows.filter((p) => p.enabled).length}/${providerRows.length || 0}`} />
        <Stat label="Auth uptime (24h)"
          value={overall.uptime_percentage != null ? `${overall.uptime_percentage}%` : '—'}
          tone={overall.breaches ? 'bad' : 'ok'} />
        <Stat label="Incident response"
          value={overall.incident_response_time_minutes != null
            ? `${overall.incident_response_time_minutes}m` : '—'}
          delta="target across enabled providers" />
        <Stat label="SLA breaches" value={overall.breaches ?? 0}
          tone={overall.breaches ? 'bad' : 'ok'} />
      </div>

      <Card title="Sign-in providers"
        subtitle="Toggling a provider takes effect on the next sign-in attempt."
        actions={<button type="button" className="btn btn-sm" onClick={providers.reload}>Refresh</button>}>
        <Async loading={providers.loading} error={providers.error} onRetry={providers.reload}
          skeleton={<Skeleton rows={5} height={44} />}
          empty={providerRows.length ? null : (
            <EmptyState icon="⚿" title="No providers published"
              message="Without a provider nobody can sign in. Seed the workspace or add one via the API."
              action={<Link to="/app/docs/rbac-roles" className="btn btn-primary">Read the auth docs</Link>} />
          )}>
          {providerRows.map((p) => {
            const open = expanded === p.id;
            const live = metrics.data?.providers?.find((m) => m.provider_id === p.id);
            return (
              <div className="list-row" key={p.id}
                style={{ flexDirection: 'column', alignItems: 'stretch', gap: 8 }}>
                <div className="between" style={{ gap: 12 }}>
                  <div style={{ minWidth: 0 }}>
                    <div className="row" style={{ gap: 8 }}>
                      <span className="bold small truncate">{p.name}</span>
                      <Tag>{TYPE_LABEL[p.type] || p.type}</Tag>
                      <StatusPill status={p.enabled ? p.status : 'disabled'} />
                    </div>
                    <div className="tiny dim" style={{ marginTop: 2 }}>{p.description}</div>
                  </div>
                  <div className="row" style={{ gap: 10 }}>
                    <button type="button" className="btn btn-sm"
                      onClick={() => setExpanded(open ? '' : p.id)}>
                      {open ? 'Hide setup' : 'Setup'}
                    </button>
                    <Toggle checked={!!p.enabled} disabled={busyId === p.id}
                      label={p.enabled ? 'on' : 'off'}
                      onChange={(next) => toggleProvider(p, next)} />
                  </div>
                </div>

                <div className="row row-wrap" style={{ gap: 8 }}>
                  <Tag>uptime target {p.sla_uptime_percent}%</Tag>
                  <Tag>response {p.sla_response_time_minutes}m</Tag>
                  {live && (
                    <Tag>
                      measured {live.uptime_percentage}% · {live.events_24h} events / 24h
                    </Tag>
                  )}
                  {live && !live.meets_sla && <StatusPill status="breached" />}
                </div>

                {open && (
                  <div style={{
                    background: 'var(--bg-deep)', border: '1px solid var(--border)',
                    borderRadius: 'var(--radius-sm)', padding: '12px 14px',
                  }}>
                    <div className="small bold mb-1">Setup steps</div>
                    <ol style={{
                      margin: 0, paddingLeft: 20, display: 'grid', gap: 5,
                      fontSize: 13, color: 'var(--text-dim)',
                    }}>
                      {(p.setup_steps || []).map((s) => <li key={s}>{s}</li>)}
                    </ol>
                    <div className="small dim mt-2">{p.pricing_note}</div>
                    <div className="row row-wrap mt-1" style={{ gap: 8 }}>
                      <Link to="/app/pricing" className="btn btn-sm">Plan pricing</Link>
                      <Link to="/app/docs/rbac-roles" className="btn btn-sm">Provider docs</Link>
                    </div>
                  </div>
                )}
              </div>
            );
          })}
        </Async>
      </Card>

      <div className="grid grid-2 mt-2">
        <Card title="What each plan includes"
          subtitle="Authentication limits and support level per tier."
          actions={<Link to="/app/pricing" className="btn btn-sm">Compare plans</Link>}>
          <Async loading={pricing.loading} error={pricing.error} onRetry={pricing.reload}
            skeleton={<Skeleton rows={4} height={30} />}
            empty={pricingRows.length ? null : (
              <EmptyState icon="◫" title="No pricing published"
                message="Pricing tiers have not been seeded for this workspace."
                action={<Link to="/app/pricing" className="btn btn-primary">Open billing</Link>} />
            )}>
            <div className="table-wrap">
              <table className="tbl">
                <thead>
                  <tr>
                    <th>Plan</th><th>Monthly</th><th>Auth MAU</th><th>Support</th>
                  </tr>
                </thead>
                <tbody>
                  {pricingRows.map((t) => (
                    <tr key={t.id}>
                      <td>
                        <span className="row" style={{ gap: 6 }}>
                          {t.name}
                          {t.highlighted && <Tag>popular</Tag>}
                        </span>
                      </td>
                      <td className="mono">{fmtMoney(t.price_monthly)}</td>
                      <td className="mono">{(t.auth_mau_included ?? 0).toLocaleString()}</td>
                      <td className="small dim">{t.support_level}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </Async>
        </Card>

        <Card title="Service level agreements"
          subtitle="What we commit to, and the credit if we miss it."
          actions={<Link to="/app/docs/sla-and-support" className="btn btn-sm">SLA docs</Link>}>
          <Async loading={sla.loading} error={sla.error} onRetry={sla.reload}
            skeleton={<Skeleton rows={4} height={30} />}
            empty={slaRows.length ? null : (
              <EmptyState icon="◎" title="No SLA documents"
                message="No availability commitments are published for this workspace."
                action={<Link to="/app/assurance" className="btn btn-primary">Open assurance</Link>} />
            )}>
            {slaRows.map((s) => (
              <div className="list-row" key={s.id}
                style={{ flexDirection: 'column', alignItems: 'stretch', gap: 4 }}>
                <div className="between">
                  <span className="bold small">{s.name}</span>
                  <Tag>{s.scope}</Tag>
                </div>
                <dl className="kv" style={{ fontSize: 12.5 }}>
                  <dt>Uptime</dt><dd>{s.uptime_guarantee}</dd>
                  <dt>Response</dt><dd>{s.support_response}</dd>
                  <dt>Credits</dt><dd>{s.credit_policy}</dd>
                </dl>
              </div>
            ))}
          </Async>
        </Card>
      </div>

      <div className="grid grid-2 mt-2">
        <Card title="API keys"
          subtitle="Machine credentials for CI and the CLI. The secret is shown once."
          actions={(
            <button type="button" className="btn btn-sm btn-primary"
              onClick={() => setNewKey({ name: '', scopes: ['deploy:read'], error: '' })}>
              New key
            </button>
          )}>
          <Async loading={keys.loading} error={keys.error} onRetry={keys.reload}
            skeleton={<Skeleton rows={3} height={34} />}
            empty={keyRows.length ? null : (
              <EmptyState icon="⚿" title="No API keys yet"
                message="Create a scoped key to deploy from CI or drive the CLI without your password."
                action={(
                  <button type="button" className="btn btn-primary"
                    onClick={() => setNewKey({ name: '', scopes: ['deploy:read'], error: '' })}>
                    Create your first key
                  </button>
                )} />
            )}>
            {keyRows.map((k) => (
              <div className="list-row" key={k.id}>
                <div style={{ flex: 1, minWidth: 0 }}>
                  <div className="small bold truncate">{k.name}</div>
                  <div className="tiny faint mono truncate">{k.masked_key}</div>
                </div>
                <div className="row row-wrap" style={{ gap: 6 }}>
                  {(k.scopes || []).map((s) => <Tag key={s}>{s}</Tag>)}
                </div>
                <span className="tiny faint nowrap">
                  {k.last_used_at ? `used ${fmtDate(k.last_used_at)}` : 'never used'}
                </span>
                <button type="button" className="btn btn-sm btn-danger"
                  onClick={() => setRevoking(k)}>Revoke</button>
              </div>
            ))}
          </Async>
        </Card>

        <IDEAuthPanel />
      </div>

      <Modal open={!!newKey} title="Create an API key" onClose={() => setNewKey(null)}
        footer={(
          <>
            <button type="button" className="btn" onClick={() => setNewKey(null)} disabled={busy}>
              Cancel
            </button>
            <button type="button" className="btn btn-primary" onClick={createKey} disabled={busy}>
              {busy ? 'Creating…' : 'Create key'}
            </button>
          </>
        )}>
        {newKey?.error && <Banner tone="error" title="Rejected">{newKey.error}</Banner>}
        <TextField label="Name" value={newKey?.name || ''} placeholder="ci-deploy-bot"
          autoComplete="off" hint="Only you see this — make it descriptive."
          onChange={(e) => setNewKey((k) => ({ ...k, name: e.target.value, error: '' }))} />
        <div className="field">
          <label htmlFor="key-scopes">Scopes</label>
          <div id="key-scopes">
            {SCOPES.map((s) => (
              <label className="check-row" key={s}>
                <input type="checkbox" checked={!!newKey?.scopes?.includes(s)}
                  onChange={() => toggleScope(s)} />
                <span className="mono small">{s}</span>
              </label>
            ))}
          </div>
          <div className="hint">Defaults to deploy:read — grant the minimum the job needs.</div>
        </div>
      </Modal>

      <Modal open={!!created} title="Copy your API key" onClose={() => setCreated(null)}
        footer={<button type="button" className="btn btn-primary" onClick={() => setCreated(null)}>Done</button>}>
        <Banner tone="warn" title="Shown once">
          {created?.warning || 'Copy this key now — it is never shown again.'}
        </Banner>
        <CodeBlock>{created?.key || ''}</CodeBlock>
        <div className="row row-wrap mt-1" style={{ gap: 6 }}>
          {(created?.scopes || []).map((s) => <Tag key={s}>{s}</Tag>)}
        </div>
      </Modal>

      <ConfirmModal open={!!revoking} title="Revoke this key?" tone="danger" busy={busy}
        confirmLabel="Revoke key"
        message={revoking
          ? `${revoking.name} stops working immediately. Any CI job using it will fail on its next run.`
          : ''}
        onConfirm={revokeKey} onClose={() => setRevoking(null)} />
    </>
  );
}
