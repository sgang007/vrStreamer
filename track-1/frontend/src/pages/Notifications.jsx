// Full-page notification centre: grouping, filtering, dismissal and delivery preferences.
import { useMemo, useState } from 'react';
import { api } from '../lib/api.js';
import { useApi, useApp } from '../lib/hooks.jsx';
import { Link } from '../lib/router.jsx';
import {
  Async, Banner, Card, EmptyState, PageHeader, Skeleton, StatusPill, Tabs, Toggle,
  fmtAgo, useToast,
} from '../lib/ui.jsx';

const GROUPS = [
  { key: 'all', label: 'All' },
  { key: 'unread', label: 'Unread' },
  { key: 'deployment', label: 'Deployments' },
  { key: 'sla', label: 'SLA & recovery' },
  { key: 'community', label: 'Community' },
  { key: 'billing', label: 'Billing' },
];

const matchesGroup = (n, group) => {
  if (group === 'all') return true;
  if (group === 'unread') return !n.read;
  const type = String(n.type || '').toLowerCase();
  if (group === 'sla') return type.includes('sla') || type.includes('recovery') || type.includes('incident');
  return type.includes(group);
};

export default function NotificationsPage() {
  const { reloadNotifications } = useApp();
  const toast = useToast();
  const [group, setGroup] = useState('all');
  const { data, loading, error, reload } = useApi('notifications?limit=100');
  const prefs = useApi('notifications/preferences');

  const items = useMemo(() => (Array.isArray(data) ? data : data?.items || []), [data]);
  const shown = items.filter((n) => matchesGroup(n, group));

  const refresh = () => { reload(); reloadNotifications(); };

  const act = async (fn, message) => {
    try {
      await fn();
      if (message) toast.success(message);
      refresh();
    } catch (err) {
      toast.error(err.message);
    }
  };

  const savePref = async (patch) => {
    const next = { ...(prefs.data || {}), ...patch };
    prefs.setData(next);
    try {
      await api('notifications/preferences', { method: 'PUT', body: next });
      toast.success('Notification preferences saved');
    } catch (err) {
      toast.error(err.message);
      prefs.reload();
    }
  };

  return (
    <>
      <PageHeader
        title="Notifications"
        subtitle="Deployment outcomes, SLA breaches, recovery actions, community replies and billing alerts."
        actions={(
          <>
            <button type="button" className="btn btn-sm"
              onClick={() => act(() => api('notifications/dispatch', { method: 'POST' }), 'Checked for pending alerts')}>
              Check for new
            </button>
            <button type="button" className="btn btn-sm btn-primary"
              onClick={() => act(() => api('notifications/read-all', { method: 'POST' }), 'All caught up')}>
              Mark all read
            </button>
          </>
        )}
      />

      <div className="grid" style={{ gridTemplateColumns: 'minmax(0, 2.2fr) minmax(260px, 1fr)' }}>
        <div>
          <Tabs
            tabs={GROUPS.map((g) => ({
              ...g,
              count: g.key === 'all' ? items.length : items.filter((n) => matchesGroup(n, g.key)).length,
            }))}
            value={group}
            onChange={setGroup}
          />

          <Async loading={loading} error={error} onRetry={reload} skeleton={<Skeleton rows={6} height={44} />}
            empty={shown.length ? null : (
              <EmptyState icon="◔" title="Nothing here"
                message={group === 'all'
                  ? 'Alerts appear as soon as something happens in your projects.'
                  : `No ${group} notifications right now.`} />
            )}>
            <div>
              {shown.map((n) => (
                <div className="list-row" key={n.id} style={{ alignItems: 'flex-start' }}>
                  <StatusPill status={n.severity || 'info'} label={n.severity || 'info'} />
                  <div style={{ flex: 1, minWidth: 0 }}>
                    <div className="row row-wrap" style={{ gap: 8 }}>
                      <span className="bold small">{n.title}</span>
                      {!n.read && <span className="tag accent">new</span>}
                    </div>
                    {n.message && <div className="small dim">{n.message}</div>}
                    <div className="tiny faint">{n.type} · {fmtAgo(n.created_at)}</div>
                  </div>
                  <div className="row" style={{ gap: 6 }}>
                    {!n.read && (
                      <button type="button" className="btn btn-sm"
                        onClick={() => act(() => api(`notifications/${n.id}`, { method: 'PATCH', body: { read: true } }))}>
                        Mark read
                      </button>
                    )}
                    <button type="button" className="btn btn-sm btn-ghost" aria-label="Dismiss"
                      onClick={() => act(() => api(`notifications/${n.id}`, { method: 'DELETE' }), 'Dismissed')}>
                      ✕
                    </button>
                  </div>
                </div>
              ))}
            </div>
          </Async>
        </div>

        <Card title="Delivery preferences" subtitle="Applies to every project you can see.">
          {prefs.loading ? <Skeleton rows={4} /> : (
            <div className="col" style={{ gap: 14 }}>
              <div className="between">
                <span className="small">In-app alerts</span>
                <Toggle checked={prefs.data?.in_app !== false} onChange={(v) => savePref({ in_app: v })} />
              </div>
              <div className="between">
                <span className="small">Email</span>
                <Toggle checked={!!prefs.data?.email} onChange={(v) => savePref({ email: v })} />
              </div>
              <div className="between">
                <span className="small">Daily digest</span>
                <Toggle checked={!!prefs.data?.digest} onChange={(v) => savePref({ digest: v })} />
              </div>
              <Banner tone="info" title="Recovery alerts">
                Thresholds that decide when a breach fires live in{' '}
                <Link to="/app/settings">Settings → Recovery policies</Link>.
              </Banner>
            </div>
          )}
        </Card>
      </div>
    </>
  );
}
