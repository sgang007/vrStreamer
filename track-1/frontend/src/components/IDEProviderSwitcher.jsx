// Provider switcher as an IDE plugin would render it: one dropdown over
// GET auth-providers plus POST auth/switch-provider. Self-contained — drop it into any
// panel, pass `onSwitched` if the host needs to refresh its own copy of the user.
import { useEffect, useMemo, useState } from 'react';
import { api } from '../lib/api.js';
import { useApi } from '../lib/hooks.jsx';
import { Async, Banner, Skeleton, StatusPill, useToast } from '../lib/ui.jsx';

const TYPE_LABEL = {
  password: 'Password', oauth: 'OAuth', sso: 'SSO', magic_link: 'Magic link',
};

export default function IDEProviderSwitcher({
  current = '', onSwitched, compact = false, disabled = false,
}) {
  const providers = useApi('auth-providers');
  const [value, setValue] = useState(current);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const toast = useToast();

  useEffect(() => { setValue(current); }, [current]);

  const rows = useMemo(
    () => (Array.isArray(providers.data) ? providers.data : providers.data?.items || []),
    [providers.data],
  );
  const enabled = rows.filter((p) => p.enabled);
  const active = rows.find((p) => p.id === value) || null;

  const switchTo = async (providerId) => {
    if (!providerId || providerId === current) { setValue(providerId); return; }
    setBusy(true);
    setError('');
    try {
      const user = await api('auth/switch-provider', {
        method: 'POST', body: { provider: providerId },
      });
      setValue(providerId);
      toast.success(`Signing in with ${rows.find((p) => p.id === providerId)?.name || providerId} from now on`);
      onSwitched?.(user);
    } catch (err) {
      setValue(current);
      setError(err.message || 'Could not switch provider');
      toast.error(err.message || 'Could not switch provider');
    } finally {
      setBusy(false);
    }
  };

  return (
    <div>
      <Async loading={providers.loading} error={providers.error} onRetry={providers.reload}
        skeleton={<Skeleton rows={1} height={34} />}
        empty={rows.length ? null : (
          <p className="small faint">No authentication providers are published.</p>
        )}>
        <div className="field" style={{ marginBottom: compact ? 0 : 14 }}>
          {!compact && <label htmlFor="ide-provider">Sign-in provider</label>}
          <select id="ide-provider" value={value || ''} disabled={busy || disabled}
            aria-label="Sign-in provider"
            onChange={(e) => switchTo(e.target.value)}>
            <option value="">Choose a provider…</option>
            {enabled.map((p) => (
              <option key={p.id} value={p.id}>
                {p.name} · {TYPE_LABEL[p.type] || p.type}
              </option>
            ))}
          </select>
          {!compact && (
            <div className="hint">
              {busy ? 'Switching…' : active
                ? active.description
                : `${enabled.length} provider(s) enabled for this workspace.`}
            </div>
          )}
        </div>

        {!compact && active && (
          <div className="row row-wrap" style={{ gap: 8 }}>
            <StatusPill status={active.status} />
            <span className="tiny faint">
              SLA {active.sla_uptime_percent}% · response {active.sla_response_time_minutes}m
            </span>
          </div>
        )}

        {rows.length > 0 && enabled.length < rows.length && !compact && (
          <p className="tiny faint mt-1">
            {rows.length - enabled.length} provider(s) are disabled — enable them in
            Authentication settings before they appear here.
          </p>
        )}

        {error && <Banner tone="error" title="Switch rejected">{error}</Banner>}
      </Async>
    </div>
  );
}
