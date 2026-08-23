// Admin console — the platform-wide view: KPIs, the user/role roster, every project, the
// account-wide audit trail and platform health.
//
// Gated on `is_admin || is_demo`, which is exactly what `core.is_platform_admin` enforces
// on the server (and what the sidebar uses to show the entry), so a member who deep-links
// here gets a clean explanation instead of a wall of 403s.
import { useEffect, useMemo, useState } from 'react';
import { api } from '../lib/api.js';
import { useApi, useSession } from '../lib/hooks.jsx';
import { navigate } from '../lib/router.jsx';
import AuditLogViewer from '../components/AuditLogViewer.jsx';
import {
  Async, Bar, Banner, Card, DataTable, EmptyState, PageHeader, Skeleton, Stat, StatusPill,
  Tabs, Tag, Tooltip, fmtAgo, fmtDate, fmtPct, initials, toneFor,
} from '../lib/ui.jsx';

/* ------------------------------------------------------------------ helpers */

const asList = (data) => (Array.isArray(data) ? data : data?.items || []);

const SERVICE_TONE = { operational: 'green', degraded: 'amber', down: 'red' };
const ROLE_TONE = { admin: 'violet', deployer: 'cyan', editor: 'cyan', viewer: 'gray' };
const RANK = { viewer: 1, editor: 2, deployer: 2, admin: 3 };

const severityTone = (s) => ({ critical: 'red', error: 'red', warning: 'amber', info: 'cyan' }[
  String(s || '').toLowerCase()] || 'gray');

const pretty = (s) => String(s || '').replace(/_/g, ' ');

/** One roster row per human, aggregated across every project the admin can see. */
function useUserRoster(projects, enabled) {
  const [state, setState] = useState({ rows: [], loading: true, error: null });
  const key = projects.map((p) => p.id).join(',');

  useEffect(() => {
    if (!enabled) { setState({ rows: [], loading: false, error: null }); return undefined; }
    if (!projects.length) { setState({ rows: [], loading: false, error: null }); return undefined; }
    let cancelled = false;
    setState((s) => ({ ...s, loading: true, error: null }));

    Promise.all(projects.map((p) => api(`projects/${p.id}/members`)
      .then((members) => ({ project: p, members: asList(members) }))
      // A project the caller cannot read must not blank the whole roster.
      .catch(() => ({ project: p, members: [] }))))
      .then((results) => {
        if (cancelled) return;
        const index = new Map();
        results.forEach(({ project, members }) => {
          members.forEach((m) => {
            const id = m.user_id || m.email;
            if (!id) return;
            const row = index.get(id) || {
              user_id: id,
              name: m.name || m.email,
              email: m.email || '',
              memberships: [],
              owns: 0,
              joined: m.created_at,
            };
            row.name = row.name || m.name;
            row.memberships.push({
              project_id: project.id,
              project_name: project.name,
              role: m.role,
              is_owner: !!m.is_owner,
            });
            if (m.is_owner) row.owns += 1;
            if (m.created_at && (!row.joined || m.created_at < row.joined)) {
              row.joined = m.created_at;
            }
            index.set(id, row);
          });
        });
        const rows = [...index.values()].map((row) => ({
          ...row,
          top_role: row.memberships.reduce(
            (best, m) => ((RANK[m.role] || 0) > (RANK[best] || 0) ? m.role : best), 'viewer',
          ),
        })).sort((a, b) => (RANK[b.top_role] || 0) - (RANK[a.top_role] || 0)
          || String(a.email).localeCompare(String(b.email)));
        setState({ rows, loading: false, error: null });
      })
      .catch((error) => { if (!cancelled) setState({ rows: [], loading: false, error }); });

    return () => { cancelled = true; };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [key, enabled]);

  return state;
}

/* ------------------------------------------------------------------ overview */

function OverviewTab({ health, overview }) {
  const h = health.data || {};
  const services = h.services || [];
  const alerts = overview.data?.alerts || [];
  const deployments = overview.data?.deployments || {};
  const sla = overview.data?.sla || {};

  return (
    <>
      <Async loading={health.loading} error={health.error} onRetry={health.reload}
        skeleton={<Skeleton rows={4} height={72} />}>
        <div className="grid grid-4 mb-2">
          <Stat label="Users" value={h.users ?? 0} delta="accounts on the platform" />
          <Stat label="Projects" value={h.projects ?? 0} delta="across every workspace" />
          <Stat label="Deployments · 24h" value={h.deployments_24h ?? 0}
            delta={`${h.failed_24h ?? 0} failed`} tone={h.failed_24h ? 'warn' : ''} />
          <Stat label="Success rate · 24h" value={fmtPct(h.success_rate_24h ?? 0, 1)}
            tone={(h.success_rate_24h ?? 100) >= 95 ? 'ok' : 'bad'}
            delta={`error rate ${fmtPct(h.error_rate ?? 0, 2)}`} />
        </div>
        <div className="grid grid-4 mb-2">
          <Stat label="Uptime · 24h" value={fmtPct(h.uptime_percentage ?? 0, 3)}
            tone={(h.uptime_percentage ?? 100) >= 99.9 ? 'ok' : 'warn'}
            delta="platform availability" />
          <Stat label="Active incidents" value={h.active_incidents ?? 0}
            tone={h.active_incidents ? 'bad' : 'ok'}
            delta={h.active_incidents ? 'open breaches + failures' : 'nothing open'} />
          <Stat label="Log storage" value={`${h.storage_mb ?? 0} MB`}
            delta="deployment logs and artefacts" />
          <Stat label="Deploys · 30d" value={deployments.total ?? '—'}
            delta={deployments.total
              ? `${deployments.success ?? 0} ok · ${deployments.failed ?? 0} failed · ${deployments.rolled_back ?? 0} rolled back`
              : 'no window data'} />
        </div>
      </Async>

      <div className="grid grid-2">
        <Card title="Service health" subtitle="Latency and status derived from the measured error rate."
          actions={<button type="button" className="btn btn-sm" onClick={health.reload}>Re-check</button>}>
          <Async loading={health.loading} error={health.error} onRetry={health.reload}
            skeleton={<Skeleton rows={5} height={30} />}
            empty={services.length ? null : (
              <EmptyState icon="◍" title="No services reporting"
                message="The health probe returned no services. Re-run it once the platform has handled a request."
                action={(
                  <button type="button" className="btn btn-primary" onClick={health.reload}>
                    Run the probe
                  </button>
                )} />
            )}>
            {services.map((s) => (
              <div className="list-row" key={s.name}>
                <StatusPill status={s.status} tone={SERVICE_TONE[s.status] || 'gray'} />
                <span className="small" style={{ flex: 1 }}>{s.name}</span>
                <span className="mono-sha">{s.latency_ms}ms</span>
              </div>
            ))}
            <div className="tiny faint mono mt-2">computed {fmtAgo(h.computed_at)}</div>
          </Async>
        </Card>

        <Card title="Platform alerts"
          subtitle="Everything the analytics engine currently considers actionable."
          actions={<button type="button" className="btn btn-sm" onClick={overview.reload}>Refresh</button>}>
          <Async loading={overview.loading} error={overview.error} onRetry={overview.reload}
            skeleton={<Skeleton rows={4} height={40} />}
            empty={alerts.length ? null : (
              <EmptyState icon="✓" title="No alerts raised"
                message="Every tracked objective is being met right now."
                action={(
                  <button type="button" className="btn btn-primary" onClick={overview.reload}>
                    Re-evaluate
                  </button>
                )} />
            )}>
            {alerts.map((a) => (
              <div className="inline-alert" key={a.id} data-severity={a.severity}>
                <span className="ia-icon">
                  {a.severity === 'error' ? '✕' : a.severity === 'success' ? '✓' : '⚠'}
                </span>
                <div className="ia-body">
                  <div className="ia-title">{a.title}</div>
                  <div className="ia-msg">{a.message}</div>
                </div>
              </div>
            ))}
            {sla.status && (
              <div className="between mt-2">
                <span className="small dim">SLA posture (30 day window)</span>
                <StatusPill status={sla.status} />
              </div>
            )}
          </Async>
        </Card>
      </div>
    </>
  );
}

/* ------------------------------------------------------------------ users & roles */

function PermissionMatrix({ matrix, roles }) {
  const actions = matrix.data?.actions || [];
  const cols = useMemo(() => {
    const declared = matrix.data?.assignable_roles;
    if (Array.isArray(declared) && declared.length) return declared;
    return asList(roles.data).map((r) => r.key);
  }, [matrix.data, roles.data]);

  return (
    <Card title="Permission matrix"
      subtitle="Action × role, straight from the backend permission service — ranks are cumulative.">
      <Async loading={matrix.loading} error={matrix.error} onRetry={matrix.reload}
        skeleton={<Skeleton rows={6} height={26} />}
        empty={actions.length && cols.length ? null : (
          <EmptyState icon="⚿" title="No permission matrix published"
            message="The permission service returned no actions, so role capabilities cannot be explained yet."
            action={(
              <button type="button" className="btn btn-primary" onClick={matrix.reload}>
                Reload the matrix
              </button>
            )} />
        )}>
        <div className="table-wrap">
          <table className="tbl">
            <thead>
              <tr>
                <th>Action</th>
                {cols.map((c) => (
                  <th key={c} style={{ width: 110, textAlign: 'center' }}>{c}</th>
                ))}
              </tr>
            </thead>
            <tbody>
              {actions.map((row) => (
                <tr key={row.action}>
                  <td>
                    <span className="row" style={{ gap: 6 }}>
                      <span className="small">{row.label || row.action}</span>
                      {row.description && <Tooltip text={row.description} />}
                    </span>
                    <div className="tiny faint mono">{row.action} · needs {row.min_role}+</div>
                  </td>
                  {cols.map((c) => (
                    <td key={c} style={{ textAlign: 'center' }}>
                      {(row.allowed_roles || []).includes(c)
                        ? <span className="ok bold">✓</span>
                        : <span className="faint">—</span>}
                    </td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </Async>
    </Card>
  );
}

function UsersTab({ roster, projects, matrix, roles }) {
  const columns = [
    {
      key: 'user',
      header: 'User',
      render: (u) => (
        <div className="row" style={{ gap: 10 }}>
          <span className="avatar">{initials(u.name || u.email)}</span>
          <div style={{ minWidth: 0 }}>
            <div className="small bold truncate">{u.name || u.email}</div>
            <div className="tiny faint mono truncate">{u.email || u.user_id}</div>
          </div>
        </div>
      ),
    },
    {
      key: 'top_role',
      header: 'Highest role',
      width: 140,
      render: (u) => (
        <StatusPill status={u.top_role} label={u.top_role} tone={ROLE_TONE[u.top_role] || 'gray'} />
      ),
    },
    {
      key: 'memberships',
      header: 'Project access',
      render: (u) => (
        <div className="row row-wrap" style={{ gap: 6 }}>
          {u.memberships.map((m) => (
            <Tag key={m.project_id}>
              {m.project_name} · {m.role}{m.is_owner ? ' · owner' : ''}
            </Tag>
          ))}
        </div>
      ),
    },
    {
      key: 'owns',
      header: 'Owns',
      width: 90,
      render: (u) => <span className="mono-sha">{u.owns}</span>,
    },
    {
      key: 'joined',
      header: 'First joined',
      width: 160,
      render: (u) => <span className="small dim">{fmtDate(u.joined)}</span>,
    },
  ];

  const admins = roster.rows.filter((u) => u.top_role === 'admin').length;

  return (
    <>
      <div className="grid grid-4 mb-2">
        <Stat label="People" value={roster.rows.length} delta="with access to a project" />
        <Stat label="Admins" value={admins} delta="hold admin somewhere" />
        <Stat label="Projects covered" value={projects.length} delta="scanned for membership" />
        <Stat label="Assignable roles" value={asList(roles.data).length || '—'}
          delta="viewer < deployer < admin" />
      </div>

      <Card title="User roster"
        subtitle="Every account with a role on a project the platform admin can see.">
        <Async loading={roster.loading} error={roster.error}
          skeleton={<Skeleton rows={5} height={44} />}>
          <DataTable columns={columns} rows={roster.rows} keyField="user_id"
            empty={(
              <EmptyState icon="⚇" title="No members to show"
                message="No project has members yet, so there is no roster to build. Create a project and invite a teammate."
                action={(
                  <button type="button" className="btn btn-primary" onClick={() => navigate('/app/team')}>
                    Open Team & Roles
                  </button>
                )} />
            )} />
        </Async>
      </Card>

      <div className="mt-2">
        <PermissionMatrix matrix={matrix} roles={roles} />
      </div>
    </>
  );
}

/* ------------------------------------------------------------------ projects */

function ProjectsTab({ projects, state, deployments }) {
  const counts = useMemo(() => {
    const index = {};
    asList(deployments.data).forEach((d) => {
      const bucket = index[d.project_id] || { total: 0, success: 0, failed: 0, last: 0 };
      bucket.total += 1;
      if (d.status === 'success') bucket.success += 1;
      if (d.status === 'failed') bucket.failed += 1;
      const ts = Number(d.started_at || d.created_at || 0);
      if (ts > bucket.last) bucket.last = ts;
      index[d.project_id] = bucket;
    });
    return index;
  }, [deployments.data]);

  const columns = [
    {
      key: 'name',
      header: 'Project',
      render: (p) => (
        <div style={{ minWidth: 0 }}>
          <div className="small bold truncate">{p.name}</div>
          <div className="tiny faint mono truncate">
            {p.provider || 'github'} · {p.branch || 'main'} · {p.region || '—'}
          </div>
        </div>
      ),
    },
    {
      key: 'owner',
      header: 'Owner',
      width: 200,
      render: (p) => (
        <div style={{ minWidth: 0 }}>
          <div className="small truncate">{p.owner_name || p.owner_email || 'unknown'}</div>
          <div className="tiny faint mono truncate">{p.owner_id || '—'}</div>
        </div>
      ),
    },
    {
      key: 'status',
      header: 'Status',
      width: 120,
      render: (p) => <StatusPill status={p.status || 'active'} />,
    },
    {
      key: 'role',
      header: 'Your role',
      width: 120,
      render: (p) => (
        <StatusPill status={p.role || 'viewer'} label={p.role || 'viewer'}
          tone={ROLE_TONE[p.role] || 'gray'} />
      ),
    },
    {
      key: 'member_count',
      header: 'Members',
      width: 100,
      render: (p) => <span className="mono-sha">{p.member_count ?? 0}</span>,
    },
    {
      key: 'deployments',
      header: 'Deployments',
      width: 200,
      render: (p) => {
        const c = counts[p.id];
        if (!c) return <span className="tiny faint">none recorded</span>;
        const rate = c.total ? Math.round((c.success / c.total) * 100) : 0;
        return (
          <div style={{ minWidth: 130 }}>
            <div className="between">
              <span className="tiny mono">{c.total} total</span>
              <span className={`tiny mono ${c.failed ? 'bad' : 'ok'}`}>{rate}% ok</span>
            </div>
            <Bar value={rate} tone={rate >= 90 ? 'green' : rate >= 70 ? 'amber' : 'red'} />
          </div>
        );
      },
    },
    {
      key: 'created_at',
      header: 'Created',
      width: 150,
      render: (p) => <span className="small dim">{fmtDate(p.created_at)}</span>,
    },
  ];

  return (
    <Card title="Projects" subtitle={`${projects.length} project(s) visible platform-wide`}
      actions={(
        <button type="button" className="btn btn-sm"
          onClick={() => { state.reload(); deployments.reload(); }}>Refresh</button>
      )}>
      <Async loading={state.loading} error={state.error} onRetry={state.reload}
        skeleton={<Skeleton rows={5} height={44} />}>
        <DataTable columns={columns} rows={projects} onRowClick={() => navigate('/app')}
          empty={(
            <EmptyState icon="▣" title="No projects on the platform"
              message="Nothing has been created yet. The first project unlocks deployments, environments and the whole audit trail."
              action={(
                <button type="button" className="btn btn-primary" onClick={() => navigate('/app')}>
                  Create the first project
                </button>
              )} />
          )} />
      </Async>
    </Card>
  );
}

/* ------------------------------------------------------------------ platform health */

function HealthTab({ breaches, failures, integrations }) {
  const breachRows = asList(breaches.data);
  const failureRows = asList(failures.data);
  const integrationRows = integrations.data?.integrations || [];
  const openBreaches = breaches.data?.open ?? breachRows.filter((b) => !b.resolved).length;
  const openFailures = failureRows.filter((f) => !f.resolved).length;

  return (
    <>
      <div className="grid grid-4 mb-2">
        <Stat label="Open SLA breaches" value={openBreaches}
          tone={openBreaches ? 'bad' : 'ok'} delta={`${breachRows.length} in the window`} />
        <Stat label="Unresolved failures" value={openFailures}
          tone={openFailures ? 'warn' : 'ok'} delta={`${failureRows.length} detected`} />
        <Stat label="Integrations errored" value={integrations.data?.errored ?? 0}
          tone={integrations.data?.errored ? 'bad' : 'ok'}
          delta={`${integrations.data?.connected ?? 0} connected of ${integrations.data?.total ?? 0}`} />
        <Stat label="Last integration sync"
          value={integrations.data?.last_sync_at ? fmtAgo(integrations.data.last_sync_at) : '—'}
          delta={integrations.data?.pending ? `${integrations.data.pending} pending` : 'all settled'} />
      </div>

      <Card title="SLA breaches"
        subtitle="Thresholds from the SLA engine that were crossed, newest first."
        actions={<button type="button" className="btn btn-sm" onClick={breaches.reload}>Refresh</button>}>
        <Async loading={breaches.loading} error={breaches.error} onRetry={breaches.reload}
          skeleton={<Skeleton rows={3} height={40} />}
          empty={breachRows.length ? null : (
            <EmptyState icon="⛨" title="No SLA breaches recorded"
              message="Every configured threshold has held. Breaches land here the moment one is crossed."
              action={(
                <button type="button" className="btn btn-primary"
                  onClick={() => navigate('/app/assurance')}>Review SLA thresholds</button>
              )} />
          )}>
          {breachRows.map((b) => (
            <div className="list-row" key={b.id}>
              <StatusPill status={b.severity} tone={severityTone(b.severity)} />
              <div style={{ flex: 1, minWidth: 0 }}>
                <div className="small bold truncate">
                  {b.threshold_name || pretty(b.metric) || 'SLA threshold'}
                </div>
                <div className="tiny dim">{b.message}</div>
                <div className="tiny faint mono">
                  observed {b.observed} · target {b.target} · {b.window_hours || 24}h window
                </div>
              </div>
              <div className="col" style={{ gap: 4, alignItems: 'flex-end' }}>
                <StatusPill status={b.resolved ? 'resolved' : 'breached'} />
                <span className="tiny faint mono">{fmtAgo(b.detected_at)}</span>
              </div>
            </div>
          ))}
        </Async>
      </Card>

      <div className="grid grid-2 mt-2">
        <Card title="Monitoring failures"
          subtitle="Failure events raised by the deployment monitor."
          actions={<button type="button" className="btn btn-sm" onClick={failures.reload}>Refresh</button>}>
          <Async loading={failures.loading} error={failures.error} onRetry={failures.reload}
            skeleton={<Skeleton rows={4} height={36} />}
            empty={failureRows.length ? null : (
              <EmptyState icon="◎" title="No failures detected"
                message="The monitor has not recorded a single failure event. That is the state you want."
                action={(
                  <button type="button" className="btn btn-primary"
                    onClick={() => navigate('/app/deployments')}>Open deployments</button>
                )} />
            )}>
            <div className="scroll-y">
              {failureRows.map((f) => (
                <div className="list-row" key={f.id}>
                  <StatusPill status={f.severity} tone={severityTone(f.severity)} />
                  <div style={{ flex: 1, minWidth: 0 }}>
                    <div className="small bold truncate">
                      {f.label || pretty(f.failure_type)}
                    </div>
                    <div className="tiny dim truncate" title={f.detail}>{f.detail}</div>
                    <div className="tiny faint mono truncate">
                      {f.project_name || f.project_id} · {f.deployment_id || 'no deployment'}
                    </div>
                  </div>
                  <div className="col" style={{ gap: 4, alignItems: 'flex-end' }}>
                    <StatusPill status={f.resolved ? 'resolved' : 'error'}
                      label={f.resolved ? 'resolved' : 'open'} />
                    <span className="tiny faint mono">{fmtAgo(f.detected_at)}</span>
                  </div>
                </div>
              ))}
            </div>
          </Async>
        </Card>

        <Card title="Integration status"
          subtitle="Every connected tool across the projects you can see."
          actions={<button type="button" className="btn btn-sm" onClick={integrations.reload}>Refresh</button>}>
          <Async loading={integrations.loading} error={integrations.error}
            onRetry={integrations.reload} skeleton={<Skeleton rows={4} height={36} />}
            empty={integrationRows.length ? null : (
              <EmptyState icon="⚯" title="Nothing connected"
                message="No project has an integration installed yet. Connect CI, chat or monitoring and its health reports here."
                action={(
                  <button type="button" className="btn btn-primary"
                    onClick={() => navigate('/app/integrations')}>Browse the catalogue</button>
                )} />
            )}>
            <div className="scroll-y">
              {integrationRows.map((row) => (
                <div className="list-row" key={row.id}>
                  <StatusPill status={row.status} />
                  <div style={{ flex: 1, minWidth: 0 }}>
                    <div className="small bold truncate">{row.name}</div>
                    <div className="tiny faint mono truncate">
                      {pretty(row.type)} · {row.enabled ? 'enabled' : 'disabled'} · last sync{' '}
                      {row.last_sync_at ? fmtAgo(row.last_sync_at) : 'never'}
                    </div>
                    {row.error && <div className="tiny bad truncate">{row.error}</div>}
                  </div>
                  {row.last_sync_status && (
                    <StatusPill status={row.last_sync_status}
                      tone={toneFor(row.last_sync_status)} />
                  )}
                </div>
              ))}
            </div>
          </Async>
        </Card>
      </div>
    </>
  );
}

/* ------------------------------------------------------------------ page */

export default function Admin() {
  const user = useSession();
  const allowed = !!(user?.is_admin || user?.is_demo);
  const [tab, setTab] = useState('overview');

  const health = useApi('analytics/system-health', { skip: !allowed });
  const overview = useApi('analytics/overview', { skip: !allowed });
  const projectsState = useApi('projects', { skip: !allowed });
  const deployments = useApi('deployments?page=1&page_size=500', { skip: !allowed });
  const roles = useApi('roles', { skip: !allowed });
  const matrix = useApi('permissions/matrix', { skip: !allowed });
  const breaches = useApi('sla/breaches?page=1&page_size=25', { skip: !allowed });
  const failures = useApi('monitoring/failures', { skip: !allowed });
  const integrations = useApi('integrations/status', { skip: !allowed });

  const projects = useMemo(() => asList(projectsState.data), [projectsState.data]);
  const roster = useUserRoster(projects, allowed);

  if (!allowed) {
    return (
      <>
        <PageHeader title="Admin" subtitle="Platform administration." />
        <Card>
          <EmptyState icon="⛨" title="Admin access required"
            message="This console reads platform-wide health, every project and the account-wide audit trail, so it is limited to platform admins. Your session is signed in as a member — ask an admin to grant platform access, or head back to your workspace."
            action={(
              <div className="row" style={{ gap: 8 }}>
                <button type="button" className="btn btn-primary" onClick={() => navigate('/app')}>
                  Back to the dashboard
                </button>
                <button type="button" className="btn" onClick={() => navigate('/app/settings')}>
                  View my account
                </button>
              </div>
            )} />
        </Card>
      </>
    );
  }

  const openIncidents = health.data?.active_incidents ?? 0;
  const tabs = [
    { key: 'overview', label: 'Overview' },
    { key: 'users', label: 'Users & Roles', count: roster.rows.length || undefined },
    { key: 'projects', label: 'Projects', count: projects.length || undefined },
    { key: 'audit', label: 'Audit' },
    { key: 'health', label: 'Platform health', count: openIncidents || undefined },
  ];

  const refreshAll = () => {
    health.reload();
    overview.reload();
    projectsState.reload();
    deployments.reload();
    breaches.reload();
    failures.reload();
    integrations.reload();
  };

  return (
    <>
      <PageHeader title="Admin console" crumb="Platform"
        subtitle="Platform-wide KPIs, the user roster, every project and the append-only audit trail."
        actions={(
          <>
            <Tag>{user?.is_admin ? 'platform admin' : 'demo session'}</Tag>
            <button type="button" className="btn" onClick={refreshAll}>Refresh all</button>
          </>
        )} />

      {health.error && (
        <Banner tone="error" title="Platform health is unavailable"
          actions={<button type="button" className="btn btn-sm" onClick={health.reload}>Retry</button>}>
          {String(health.error.message || health.error)}
        </Banner>
      )}

      <Tabs tabs={tabs} value={tab} onChange={setTab} />

      {tab === 'overview' && <OverviewTab health={health} overview={overview} />}

      {tab === 'users' && (
        <UsersTab roster={roster} projects={projects} matrix={matrix} roles={roles} />
      )}

      {tab === 'projects' && (
        <ProjectsTab projects={projects} state={projectsState} deployments={deployments} />
      )}

      {tab === 'audit' && (
        <AuditLogViewer title="Platform audit trail" />
      )}

      {tab === 'health' && (
        <HealthTab breaches={breaches} failures={failures} integrations={integrations} />
      )}
    </>
  );
}
