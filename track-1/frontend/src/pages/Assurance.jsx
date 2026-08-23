// Deployment Assurance — the operational scorecard for the active project: live SLA
// objectives, deployment success analytics, rollback capability (history *and* the action)
// and cloud-cost optimisation.
//
// Everything is project-scoped through the app context. Reads come from the analytics
// aggregations (`analytics/sla-metrics|deployments|rollbacks|cost-optimization/{id}`), the
// SLA monitor (`sla/thresholds`, `sla/breaches`) and the raw deploy/rollback history — the
// same numbers the SLA monitor evaluates, so a breach and this page never disagree.
import { useCallback, useMemo, useState } from 'react';
import { api } from '../lib/api.js';
import {
  useApi, useApp, useLocalState, usePolledApi,
} from '../lib/hooks.jsx';
import { navigate } from '../lib/router.jsx';
import {
  Async, Banner, Bar, Card, DataTable, Donut, EmptyState, Modal, PageHeader, Skeleton,
  Stat, StatusPill, Tag, TextField, fmtAgo, fmtDate, fmtMoney, fmtPct, useToast,
} from '../lib/ui.jsx';
import { DeployPill } from '../components/IDEDeploymentStatus.jsx';

/* ------------------------------------------------------------------ small helpers */

const num = (v, fallback = 0) => (Number.isFinite(Number(v)) ? Number(v) : fallback);
const clamp = (v, lo = 0, hi = 100) => Math.max(lo, Math.min(hi, v));
const shortId = (id) => String(id || '').slice(0, 7) || '—';
const pretty = (s) => String(s || '').replace(/_/g, ' ');

/** Same linear-interpolation percentile the backend uses, so the two agree. */
function percentile(values, pct) {
  if (!values.length) return 0;
  const ordered = [...values].sort((a, b) => a - b);
  if (ordered.length === 1) return ordered[0];
  const pos = (ordered.length - 1) * (pct / 100);
  const low = Math.floor(pos);
  const high = Math.ceil(pos);
  if (low === high) return ordered[low];
  return ordered[low] * (1 - (pos - low)) + ordered[high] * (pos - low);
}

const fmtSecs = (s) => {
  const v = num(s);
  if (!v) return '—';
  if (v < 60) return `${v < 10 ? v.toFixed(1) : Math.round(v)}s`;
  const mins = Math.floor(v / 60);
  if (mins < 60) return `${mins}m ${Math.round(v % 60)}s`;
  return `${Math.floor(mins / 60)}h ${mins % 60}m`;
};

const fmtMins = (m) => {
  const v = num(m);
  if (!v) return '—';
  return v < 60 ? `${Math.round(v)}m` : `${Math.floor(v / 60)}h ${Math.round(v % 60)}m`;
};

const SEVERITY_TONE = {
  critical: 'red', error: 'red', high: 'red', warning: 'amber', medium: 'amber',
  low: 'gray', info: 'cyan',
};
const severityTone = (s) => SEVERITY_TONE[String(s || '').toLowerCase()] || 'amber';

const slaTone = (status) => (
  { healthy: 'green', degraded: 'amber', breached: 'red' }[status] || 'gray'
);

/* ------------------------------------------------------------------ inline charts */

/** Stacked daily success/failure bars. Inline SVG — no chart dependency. */
function DeployTrend({ series }) {
  const points = series.slice(-30);
  const max = Math.max(1, ...points.map((p) => num(p.total)));
  const slot = 10;
  const width = Math.max(1, points.length) * slot;
  const height = 100;

  return (
    <>
      <svg className="assure-chart" viewBox={`0 0 ${width} ${height}`} height={132}
        preserveAspectRatio="none" role="img" aria-label="Deployments per day">
        {points.map((p, i) => {
          const total = num(p.total);
          const failed = num(p.failed);
          const success = num(p.success);
          const other = Math.max(0, total - failed - success);
          const unit = (height - 2) / max;
          const x = i * slot + 1.6;
          const w = slot - 3.2;
          let y = height;
          const stack = [
            { h: failed * unit, fill: 'var(--red)' },
            { h: other * unit, fill: 'var(--surface-3)' },
            { h: success * unit, fill: 'var(--green)' },
          ];
          return (
            <g key={p.date}>
              <title>{`${p.date} · ${success} ok · ${failed} failed · ${total} total`}</title>
              {total === 0 && (
                <rect x={x} y={height - 1.5} width={w} height={1.5} fill="var(--border)" />
              )}
              {stack.map((seg, k) => {
                if (seg.h <= 0) return null;
                y -= seg.h;
                return <rect key={k} x={x} y={y} width={w} height={seg.h} fill={seg.fill} />;
              })}
            </g>
          );
        })}
      </svg>
      <div className="chart-legend mt-1">
        <span><i style={{ background: 'var(--green)' }} />succeeded</span>
        <span><i style={{ background: 'var(--red)' }} />failed / rolled back</span>
        <span><i style={{ background: 'var(--surface-3)' }} />in flight</span>
        <span className="spacer" />
        <span>peak {max}/day</span>
      </div>
    </>
  );
}

/** Daily spend as a filled area + line. */
function CostTrend({ series }) {
  const points = series.slice(-30);
  const max = Math.max(0.01, ...points.map((p) => num(p.amount_usd)));
  const width = 300;
  const height = 90;
  const step = points.length > 1 ? width / (points.length - 1) : width;
  const line = points.map((p, i) => {
    const x = i * step;
    const y = height - (num(p.amount_usd) / max) * (height - 6) - 2;
    return `${x.toFixed(2)},${y.toFixed(2)}`;
  }).join(' ');

  return (
    <>
      <svg className="assure-chart" viewBox={`0 0 ${width} ${height}`} height={110}
        preserveAspectRatio="none" role="img" aria-label="Daily cloud spend">
        {points.length > 1 && (
          <polygon points={`0,${height} ${line} ${width},${height}`} fill="var(--accent-soft)" />
        )}
        <polyline points={line} fill="none" stroke="var(--accent)" strokeWidth="1.5"
          vectorEffect="non-scaling-stroke" strokeLinejoin="round" />
      </svg>
      <div className="chart-legend mt-1">
        <span>{points[0]?.date || '—'}</span>
        <span className="spacer" />
        <span>peak {fmtMoney(max)}/day</span>
        <span>{points[points.length - 1]?.date || '—'}</span>
      </div>
    </>
  );
}

function MetricCell({ label, value, hint, tone = '' }) {
  return (
    <div className="metric-cell">
      <div className="k">{label}</div>
      <div className={`v ${tone}`}>{value}</div>
      {hint && <div className="tiny faint">{hint}</div>}
    </div>
  );
}

/* ------------------------------------------------------------------ page */

export default function Assurance() {
  const toast = useToast();
  const { project, projects, loading: projectsLoading } = useApp();
  const pid = project?.id || '';
  const scoped = (path) => (pid ? path : null);

  // Real-time SLA — polled so the panel keeps moving while the page is open.
  const sla = usePolledApi(scoped(`analytics/sla-metrics/${pid}`), 30000, { skip: !pid });
  const deploys = useApi(scoped(`analytics/deployments/${pid}?days=30`), { skip: !pid });
  const rollups = useApi(scoped(`analytics/rollbacks/${pid}`), { skip: !pid });
  const cost = useApi(scoped(`analytics/cost-optimization/${pid}`), { skip: !pid });
  const breaches = useApi('sla/breaches?page_size=50');
  const thresholds = useApi('sla/thresholds');
  const history = useApi(scoped(`rollbacks?project_id=${encodeURIComponent(pid)}`), { skip: !pid });
  const runs = useApi(
    scoped(`deployments?project_id=${encodeURIComponent(pid)}&page_size=100`), { skip: !pid },
  );

  const [planned, setPlanned] = useLocalState('cl_assurance_planned', {});
  const [target, setTarget] = useState(null);
  const [reason, setReason] = useState('');
  const [busy, setBusy] = useState(false);
  const [checking, setChecking] = useState(false);

  const reloadSla = sla.reload;
  const reloadDeploys = deploys.reload;
  const reloadRollups = rollups.reload;
  const reloadCost = cost.reload;
  const reloadBreaches = breaches.reload;
  const reloadThresholds = thresholds.reload;
  const reloadHistory = history.reload;
  const reloadRuns = runs.reload;

  const refreshAll = useCallback(() => {
    [reloadSla, reloadDeploys, reloadRollups, reloadCost, reloadBreaches, reloadThresholds,
      reloadHistory, reloadRuns].forEach((fn) => fn());
  }, [reloadSla, reloadDeploys, reloadRollups, reloadCost, reloadBreaches, reloadThresholds,
    reloadHistory, reloadRuns]);

  /* -------------------------------------------------------------- derived data */

  const runRows = useMemo(
    () => (Array.isArray(runs.data) ? runs.data : runs.data?.items || []),
    [runs.data],
  );
  const shaById = useMemo(() => {
    const map = {};
    runRows.forEach((d) => { map[d.id] = (d.commit_sha || '').slice(0, 7); });
    return map;
  }, [runRows]);

  const windowDays = num(sla.data?.window_days, 30);

  // p50/p95/p99 over the same window the SLA snapshot measures, from real run durations.
  const latency = useMemo(() => {
    const since = Date.now() / 1000 - windowDays * 86400;
    const durations = runRows
      .filter((d) => num(d.started_at) >= since && num(d.duration_seconds) > 0)
      .map((d) => num(d.duration_seconds));
    return {
      count: durations.length,
      p50: percentile(durations, 50),
      p95: percentile(durations, 95),
      p99: percentile(durations, 99),
    };
  }, [runRows, windowDays]);

  const uptime = num(sla.data?.uptime_percentage, 0);
  const uptimeTarget = num(sla.data?.uptime_target, 99.9);
  const budget = useMemo(() => {
    const allowancePct = Math.max(0.0001, 100 - uptimeTarget);
    const burnedPct = Math.max(0, 100 - uptime);
    const remaining = clamp(((allowancePct - burnedPct) / allowancePct) * 100);
    const allowanceMinutes = windowDays * 24 * 60 * (allowancePct / 100);
    return {
      remaining,
      allowanceMinutes,
      remainingMinutes: Math.max(0, (allowanceMinutes * remaining) / 100),
      tone: remaining > 50 ? 'green' : remaining > 15 ? 'amber' : 'red',
    };
  }, [uptime, uptimeTarget, windowDays]);

  const breachRows = useMemo(() => {
    const items = Array.isArray(breaches.data) ? breaches.data : breaches.data?.items || [];
    return items.filter((b) => !b.resolved && (!b.project_id || b.project_id === pid));
  }, [breaches.data, pid]);

  const thresholdRows = useMemo(
    () => (Array.isArray(thresholds.data) ? thresholds.data : thresholds.data?.items || []),
    [thresholds.data],
  );

  const historyRows = useMemo(
    () => (Array.isArray(history.data) ? history.data : history.data?.items || []),
    [history.data],
  );

  // A run can be rolled back only if an earlier stable success exists — mirrors the
  // backend's `_last_stable`, so the button is never offered on a request that 404s.
  const candidates = useMemo(() => {
    const stable = runRows.filter((d) => d.status === 'success' && d.is_stable);
    return runRows
      .filter((d) => d.status !== 'rolled_back'
        && stable.some((s) => s.id !== d.id && num(s.started_at) <= num(d.started_at)))
      .sort((a, b) => num(b.started_at) - num(a.started_at))
      .slice(0, 6);
  }, [runRows]);

  const recommendations = cost.data?.recommendations || [];
  const potentialSaving = recommendations.reduce(
    (sum, r) => sum + num(r.estimated_saving_usd), 0,
  );
  const byService = Object.entries(cost.data?.by_service || {})
    .sort((a, b) => num(b[1]) - num(a[1]));
  const serviceMax = Math.max(0.01, ...byService.map(([, v]) => num(v)));

  const successRate = num(deploys.data?.success_rate, 0);
  const costChange = num(cost.data?.change_percent);

  /* -------------------------------------------------------------- actions */

  const runSlaCheck = async () => {
    setChecking(true);
    try {
      const res = await api(`sla/check?project_id=${encodeURIComponent(pid)}`, { method: 'POST' });
      const open = (res.breaches || []).length;
      if (open) toast.warning(`${res.checked} objectives checked — ${open} breaching.`);
      else toast.success(`${res.checked} objectives checked — all within target.`);
      reloadBreaches();
      reloadThresholds();
      reloadSla();
    } catch (err) {
      toast.error(err.message || 'The SLA check could not run');
    } finally {
      setChecking(false);
    }
  };

  const resolveBreach = async (breach) => {
    try {
      await api(`sla/breaches/${breach.id}/resolve`, { method: 'POST' });
      toast.success(`${breach.threshold_name || pretty(breach.metric)} marked resolved.`);
      reloadBreaches();
      reloadThresholds();
    } catch (err) {
      toast.error(err.message || 'Could not resolve that breach');
    }
  };

  const confirmRollback = async () => {
    if (!target) return;
    setBusy(true);
    try {
      const res = await api(`deployments/${target.id}/rollback`, {
        method: 'POST',
        body: { reason: reason.trim() },
      });
      const to = (res.target?.commit_sha || '').slice(0, 7) || shortId(res.target?.id);
      toast.success(`Rolled back to ${to} — the restored release is deploying.`);
      setTarget(null);
      setReason('');
      refreshAll();
    } catch (err) {
      toast.error(err.message || 'The rollback could not be completed');
    } finally {
      setBusy(false);
    }
  };

  const togglePlanned = (id) => setPlanned((p) => ({ ...p, [id]: !p[id] }));

  /* -------------------------------------------------------------- guards */

  if (projectsLoading && !projects.length) {
    return (
      <>
        <PageHeader title="Deployment Assurance" subtitle="Loading your workspace…" />
        <Skeleton rows={6} height={40} />
      </>
    );
  }

  if (!pid) {
    return (
      <>
        <PageHeader title="Deployment Assurance"
          subtitle="SLA, deployment health, rollback and spend for one project at a time." />
        <EmptyState icon="◎" title="No project to measure"
          message="Assurance reads a project's own deploy history. Connect a repository and the SLA, rollback and cost panels fill in from the first build."
          action={(
            <button type="button" className="btn btn-primary"
              onClick={() => navigate('/app/onboarding')}>
              Connect a repository
            </button>
          )} />
      </>
    );
  }

  const slaStatus = sla.data?.status || 'unknown';

  return (
    <>
      <PageHeader
        title="Deployment Assurance"
        crumb={`${project.name} · rolling ${windowDays} days`}
        subtitle="Objectives, deploy health, rollback readiness and cloud spend — measured from this project's own runs."
        actions={(
          <>
            <StatusPill status={slaStatus}
              tone={sla.loading ? 'live' : slaTone(slaStatus)}
              label={sla.loading ? 'refreshing' : slaStatus} />
            <button type="button" className="btn" onClick={runSlaCheck} disabled={checking}>
              {checking ? 'Checking…' : 'Run SLA check'}
            </button>
            <button type="button" className="btn btn-primary" onClick={refreshAll}>Refresh</button>
          </>
        )}
      />

      {breachRows.length > 0 && (
        <div className="mb-2">
          <Banner tone="error"
            title={`${breachRows.length} SLA objective${breachRows.length > 1 ? 's are' : ' is'} breaching`}>
            {breachRows[0].message || 'An SLA threshold is currently outside its target.'}
          </Banner>
        </div>
      )}

      {/* ---------------------------------------------------------- headline stats */}
      <div className="grid grid-4 mb-3">
        <Stat label="Uptime" value={sla.loading && !sla.data ? '—' : fmtPct(uptime)}
          tone={uptime >= uptimeTarget ? 'ok' : 'bad'}
          delta={`target ${fmtPct(uptimeTarget)} · ${windowDays}d window`} />
        <Stat label="Error budget left" value={`${budget.remaining.toFixed(1)}%`}
          tone={budget.tone === 'green' ? 'ok' : budget.tone === 'amber' ? 'warn' : 'bad'}
          delta={`${fmtMins(budget.remainingMinutes)} of ${fmtMins(budget.allowanceMinutes)} downtime`} />
        <Stat label="Deploy success"
          value={deploys.loading && !deploys.data ? '—' : fmtPct(successRate, 1)}
          tone={successRate >= 90 ? 'ok' : successRate >= 75 ? 'warn' : 'bad'}
          delta={`${num(deploys.data?.success)} of ${num(deploys.data?.total)} runs`} />
        <Stat label="Open breaches" value={breachRows.length}
          tone={breachRows.length ? 'bad' : 'ok'}
          delta={breachRows.length ? 'action required' : 'every objective met'} />
      </div>

      {/* ---------------------------------------------------------- SLA + breaches */}
      <div className="grid grid-2 mb-3">
        <Card title="Service level objectives"
          subtitle={sla.data ? `Recomputed ${fmtAgo(Date.parse(sla.data.computed_at) / 1000)} · polls every 30s`
            : 'Live snapshot · polls every 30s'}
          actions={<StatusPill status="in_progress" tone="live" label="live" />}
        >
          <Async loading={sla.loading && !sla.data} error={sla.error} onRetry={reloadSla}
            skeleton={<Skeleton rows={5} height={26} />}>
            <div className="row row-wrap mb-2" style={{ gap: 18 }}>
              <Donut value={uptime} label={`${uptime.toFixed(2)}%`} />
              <div style={{ flex: 1, minWidth: 200 }}>
                <div className="progress-meta">
                  <span>error budget remaining</span>
                  <b>{budget.remaining.toFixed(1)}%</b>
                </div>
                <Bar value={budget.remaining} tone={budget.tone} />
                <div className="tiny faint mt-1">
                  {fmtPct(100 - uptimeTarget)} of {windowDays} days allows
                  {' '}{fmtMins(budget.allowanceMinutes)} of downtime —
                  {' '}{fmtMins(budget.remainingMinutes)} still in hand.
                </div>
              </div>
            </div>

            <div className="metric-row mb-2">
              <MetricCell label="p50" value={fmtSecs(latency.p50)} hint="deploy pipeline" />
              <MetricCell label="p95" value={fmtSecs(latency.p95)} hint="deploy pipeline"
                tone={latency.p95 > 600 ? 'warn' : ''} />
              <MetricCell label="p99" value={fmtSecs(latency.p99)} hint="deploy pipeline"
                tone={latency.p99 > 900 ? 'bad' : ''} />
              <MetricCell label="mean" value={fmtSecs(sla.data?.avg_deploy_duration_seconds)}
                hint={`${latency.count} runs`} />
              <MetricCell label="MTTR" value={fmtSecs(sla.data?.mean_time_to_recovery_seconds)}
                hint="fail → green" />
              <MetricCell label="support" value={fmtMins(sla.data?.support_response_minutes)}
                hint={`target ${fmtMins(sla.data?.support_target_minutes)}`} />
            </div>

            <div className="row row-wrap">
              <Tag>{num(sla.data?.incidents_30d)} incidents</Tag>
              <Tag>{num(sla.data?.rollback_count)} rollbacks</Tag>
              <Tag>rollback {sla.data?.rollback_capability === false ? 'unavailable' : 'ready'}</Tag>
            </div>

            <hr className="hr" />

            <div className="small bold mb-1">Monitored thresholds</div>
            <Async loading={thresholds.loading && !thresholds.data} error={thresholds.error}
              onRetry={reloadThresholds} skeleton={<Skeleton rows={3} height={22} />}
              empty={thresholdRows.length ? null : (
                <EmptyState icon="◎" title="No thresholds configured"
                  message="Nothing is being watched yet. Run a check to evaluate the built-in objectives against live numbers."
                  action={(
                    <button type="button" className="btn btn-sm" onClick={runSlaCheck}
                      disabled={checking}>Run SLA check</button>
                  )} />
              )}
            >
              <div className="col" style={{ gap: 6 }}>
                {thresholdRows.map((t) => (
                  <div className="svc-row" key={t.id}>
                    <span className="small truncate" title={t.description}>{t.name}</span>
                    <span className="tiny faint mono truncate">
                      {pretty(t.metric)} {t.comparator === 'gte' ? '≥' : '≤'} {t.target}
                      {' · '}{t.window_hours}h
                    </span>
                    <StatusPill
                      status={t.breached ? 'breached' : 'ok'}
                      tone={t.breached ? 'red' : t.enabled === false ? 'gray' : 'green'}
                      label={t.breached ? 'breached' : t.enabled === false ? 'off' : 'met'} />
                  </div>
                ))}
              </div>
            </Async>
          </Async>
        </Card>

        <Card title="SLA breaches" subtitle="Open first — each one names the metric that slipped."
          actions={(
            <button type="button" className="btn btn-sm" onClick={reloadBreaches}>Refresh</button>
          )}
        >
          <Async loading={breaches.loading && !breaches.data} error={breaches.error}
            onRetry={reloadBreaches} skeleton={<Skeleton rows={4} height={30} />}
            empty={breachRows.length ? null : (
              <EmptyState icon="✓" title="No open breaches"
                message="Every monitored objective is inside its target for this window. Re-run the check any time to confirm against live numbers."
                action={(
                  <button type="button" className="btn btn-primary btn-sm" onClick={runSlaCheck}
                    disabled={checking}>
                    {checking ? 'Checking…' : 'Run SLA check'}
                  </button>
                )} />
            )}
          >
            <div className="col scroll-y" style={{ gap: 8 }}>
              {breachRows.map((b) => (
                <div className="list-row" key={b.id} style={{ alignItems: 'flex-start' }}>
                  <div style={{ flex: 1, minWidth: 0 }}>
                    <div className="row row-wrap" style={{ gap: 8 }}>
                      <StatusPill status={b.severity} tone={severityTone(b.severity)}
                        label={b.severity} />
                      <span className="small bold">{b.threshold_name || pretty(b.metric)}</span>
                      <span className="tiny faint">{fmtAgo(b.detected_at)}</span>
                    </div>
                    <div className="small dim mt-1">{b.message}</div>
                    <div className="tiny faint mono mt-1">
                      observed {b.observed} · target {b.comparator === 'gte' ? '≥' : '≤'} {b.target}
                      {' · '}window {b.window_hours}h
                    </div>
                  </div>
                  <button type="button" className="btn btn-sm" onClick={() => resolveBreach(b)}>
                    Resolve
                  </button>
                </div>
              ))}
            </div>
          </Async>
        </Card>
      </div>

      {/* ---------------------------------------------------------- deployments */}
      <Card className="mb-3" title="Deployment success analytics"
        subtitle={`Every run in the last ${num(deploys.data?.window_days, 30)} days, bucketed by day.`}
        actions={(
          <button type="button" className="btn btn-sm"
            onClick={() => navigate('/app/deployments')}>Open deployments</button>
        )}
      >
        <Async loading={deploys.loading && !deploys.data} error={deploys.error}
          onRetry={reloadDeploys} skeleton={<Skeleton rows={5} height={30} />}
          empty={num(deploys.data?.total) ? null : (
            <EmptyState icon="▲" title="No deployments in this window"
              message="Success rate, duration percentiles and the trend chart all read from real runs. Ship one and this fills in immediately."
              action={(
                <button type="button" className="btn btn-primary"
                  onClick={() => navigate('/app/deployments?new=1')}>
                  Deploy a commit
                </button>
              )} />
          )}
        >
          <div className="metric-row mb-2">
            <MetricCell label="success rate" value={fmtPct(successRate, 1)}
              tone={successRate >= 90 ? 'ok' : 'warn'} hint="completed runs" />
            <MetricCell label="total" value={num(deploys.data?.total)} hint="runs" />
            <MetricCell label="succeeded" value={num(deploys.data?.success)} tone="ok" />
            <MetricCell label="failed" value={num(deploys.data?.failed)}
              tone={num(deploys.data?.failed) ? 'bad' : ''} />
            <MetricCell label="rolled back" value={num(deploys.data?.rolled_back)} />
            <MetricCell label="in flight" value={num(deploys.data?.in_progress)} />
            <MetricCell label="avg duration" value={fmtSecs(deploys.data?.avg_duration_seconds)}
              hint="build → live" />
          </div>

          <DeployTrend series={deploys.data?.series || []} />

          <div className="row row-wrap mt-2" style={{ gap: 8 }}>
            {Object.entries(deploys.data?.by_trigger || {}).map(([trigger, count]) => (
              <Tag key={trigger}>{pretty(trigger)} · {count}</Tag>
            ))}
            {deploys.data?.most_recent?.id && (
              <span className="tiny faint">
                last run {fmtAgo(deploys.data.most_recent.timestamp)}
                {' · '}{pretty(deploys.data.most_recent.status)}
              </span>
            )}
          </div>
        </Async>
      </Card>

      {/* ---------------------------------------------------------- rollback */}
      <div className="grid grid-2 mb-3">
        <Card title="Rollback readiness"
          subtitle="One click restores the last stable release and records why."
        >
          <Async loading={rollups.loading && !rollups.data} error={rollups.error}
            onRetry={reloadRollups} skeleton={<Skeleton rows={4} height={26} />}>
            <div className="metric-row mb-2">
              <MetricCell label="rollbacks" value={num(rollups.data?.total)} hint="all time" />
              <MetricCell label="clean" value={fmtPct(num(rollups.data?.success_rate), 0)}
                tone="ok" hint="restored first try" />
              <MetricCell label="avg time"
                value={fmtSecs(rollups.data?.avg_time_to_rollback_seconds)}
                hint="trigger → restored" />
            </div>

            <div className="small bold mb-1">Restore a previous release</div>
            <Async loading={runs.loading && !runs.data} error={runs.error} onRetry={reloadRuns}
              skeleton={<Skeleton rows={3} height={34} />}
              empty={candidates.length ? null : (
                <EmptyState icon="↺" title="Nothing to roll back to"
                  message="A rollback needs an earlier stable success to restore. Once this project has two green releases the action unlocks."
                  action={(
                    <button type="button" className="btn btn-primary btn-sm"
                      onClick={() => navigate('/app/deployments?new=1')}>
                      Deploy a commit
                    </button>
                  )} />
              )}
            >
              <div>
                {candidates.map((d) => (
                  <div className="deploy-row" key={d.id} style={{ cursor: 'default' }}>
                    <DeployPill status={d.status} />
                    <div style={{ flex: 1, minWidth: 0 }}>
                      <div className="mono-sha">
                        {(d.commit_sha || '').slice(0, 7) || shortId(d.id)}
                        <span className="faint"> · {d.branch || 'main'}</span>
                      </div>
                      <div className="tiny faint truncate">
                        {d.commit_message || 'no commit message'} · {fmtAgo(d.started_at)}
                      </div>
                    </div>
                    <button type="button" className="btn btn-sm btn-danger"
                      onClick={() => { setTarget(d); setReason(''); }}>
                      Roll back
                    </button>
                  </div>
                ))}
              </div>
            </Async>
          </Async>
        </Card>

        <Card title="Rollback history" subtitle="The audit trail behind every restored release."
          actions={(
            <button type="button" className="btn btn-sm" onClick={reloadHistory}>Refresh</button>
          )}
        >
          <Async loading={history.loading && !history.data} error={history.error}
            onRetry={reloadHistory} skeleton={<Skeleton rows={4} height={32} />}
            empty={historyRows.length ? null : (
              <EmptyState icon="↺" title="No rollbacks recorded"
                message="Nothing has needed reverting on this project — the record stays empty until a release is restored."
                action={(
                  <button type="button" className="btn btn-sm"
                    onClick={() => navigate('/app/deployments')}>
                    Review deployments
                  </button>
                )} />
            )}
          >
            <DataTable
              rows={historyRows}
              columns={[
                {
                  key: 'outcome',
                  header: 'Outcome',
                  width: 120,
                  render: (r) => <DeployPill status={r.outcome || 'success'} />,
                },
                {
                  key: 'restored',
                  header: 'Restored',
                  render: (r) => (
                    <span className="mono-sha nowrap">
                      {shaById[r.from_deployment_id] || shortId(r.from_deployment_id)}
                      <span className="faint"> → </span>
                      {shaById[r.to_deployment_id] || shortId(r.to_deployment_id)}
                    </span>
                  ),
                },
                {
                  key: 'reason',
                  header: 'Reason',
                  render: (r) => (
                    <span className="small dim truncate" style={{ maxWidth: 240, display: 'block' }}
                      title={r.reason}>{r.reason || 'unspecified'}</span>
                  ),
                },
                {
                  key: 'triggered_by',
                  header: 'By',
                  render: (r) => <span className="small dim">{r.triggered_by || 'system'}</span>,
                },
                {
                  key: 'timestamp',
                  header: 'When',
                  render: (r) => (
                    <span className="small dim nowrap" title={fmtDate(r.timestamp)}>
                      {fmtAgo(r.timestamp)}
                    </span>
                  ),
                },
              ]}
            />
          </Async>
        </Card>
      </div>

      {/* ---------------------------------------------------------- cost */}
      <Card title="Cloud cost optimisation"
        subtitle="Spend measured from this project's billed usage, with the savings the data supports."
        actions={<button type="button" className="btn btn-sm" onClick={reloadCost}>Refresh</button>}
      >
        <Async loading={cost.loading && !cost.data} error={cost.error} onRetry={reloadCost}
          skeleton={<Skeleton rows={6} height={30} />}
          empty={cost.data && !num(cost.data.current_month_usd) && !recommendations.length ? (
            <EmptyState icon="◈" title="No spend recorded yet"
              message="Cost records land once this project bills compute, storage or bandwidth. Until then there is nothing to optimise."
              action={(
                <button type="button" className="btn btn-sm" onClick={() => navigate('/app/docs')}>
                  How billing is measured
                </button>
              )} />
          ) : null}
        >
          <div className="grid grid-2 mb-2" style={{ alignItems: 'start' }}>
            <div>
              <div className="metric-row mb-2">
                <MetricCell label="this month" value={fmtMoney(cost.data?.current_month_usd)}
                  hint="billed to date" />
                <MetricCell label="projected" value={fmtMoney(cost.data?.projected_usd)}
                  hint="at current run rate" />
                <MetricCell label="last month" value={fmtMoney(cost.data?.previous_month_usd)} />
                <MetricCell label="change"
                  value={`${costChange > 0 ? '+' : ''}${costChange.toFixed(1)}%`}
                  tone={costChange > 10 ? 'bad' : costChange > 0 ? 'warn' : 'ok'}
                  hint="vs last month" />
              </div>
              <CostTrend series={cost.data?.series || []} />
            </div>

            <div>
              <div className="small bold mb-1">Spend by service</div>
              {byService.length ? (
                <div className="col" style={{ gap: 8 }}>
                  {byService.map(([service, amount]) => (
                    <div key={service}>
                      <div className="progress-meta">
                        <span>{pretty(service)}</span>
                        <b>{fmtMoney(amount)}</b>
                      </div>
                      <Bar value={num(amount)} max={serviceMax} />
                    </div>
                  ))}
                </div>
              ) : (
                <EmptyState icon="◈" title="No billed services this month"
                  message="Service-level spend appears as soon as usage is recorded for the current billing month."
                  action={(
                    <button type="button" className="btn btn-sm" onClick={reloadCost}>
                      Refresh
                    </button>
                  )} />
              )}
            </div>
          </div>

          <hr className="hr" />

          <div className="between mb-2">
            <div>
              <div className="small bold">Optimisation recommendations</div>
              <div className="tiny dim">
                Derived from recorded spend and utilisation samples — not generic advice.
              </div>
            </div>
            {potentialSaving > 0 && (
              <div style={{ textAlign: 'right' }}>
                <div className="tiny faint">identified savings</div>
                <div className="rec-save">{fmtMoney(potentialSaving)}/mo</div>
              </div>
            )}
          </div>

          {recommendations.length ? (
            <div className="grid grid-3">
              {recommendations.map((rec) => (
                <div className="rec-card" key={rec.id} data-planned={!!planned[rec.id]}>
                  <div className="row row-wrap" style={{ gap: 8 }}>
                    <Tag className="tag-accent">{pretty(rec.category)}</Tag>
                    <Tag>effort · {rec.effort}</Tag>
                    {planned[rec.id] && <StatusPill status="planned" tone="green" label="planned" />}
                  </div>
                  <div className="small bold">{rec.title}</div>
                  <div className="small dim" style={{ flex: 1 }}>{rec.detail}</div>
                  <div className="between">
                    {num(rec.estimated_saving_usd) > 0
                      ? <span className="rec-save">{fmtMoney(rec.estimated_saving_usd)}/mo</span>
                      : <span className="tiny faint">no measurable saving yet</span>}
                    <button type="button"
                      className={`btn btn-sm ${planned[rec.id] ? '' : 'btn-primary'}`}
                      onClick={() => togglePlanned(rec.id)}>
                      {planned[rec.id] ? 'Unplan' : 'Plan it'}
                    </button>
                  </div>
                </div>
              ))}
            </div>
          ) : (
            <EmptyState icon="◈" title="Nothing to optimise"
              message="No recorded spend has produced an actionable saving. Recommendations appear once compute, build or bandwidth usage accumulates."
              action={(
                <button type="button" className="btn btn-sm" onClick={reloadCost}>
                  Re-run the analysis
                </button>
              )} />
          )}
        </Async>
      </Card>

      {/* ---------------------------------------------------------- rollback modal */}
      <Modal
        open={!!target}
        title="Roll back this release"
        onClose={busy ? undefined : () => setTarget(null)}
        footer={(
          <>
            <button type="button" className="btn" onClick={() => setTarget(null)} disabled={busy}>
              Cancel
            </button>
            <button type="button" className="btn btn-danger" onClick={confirmRollback}
              disabled={busy}>
              {busy ? 'Rolling back…' : 'Roll back now'}
            </button>
          </>
        )}
      >
        {target && (
          <>
            <Banner tone="warn" title="This restores the last stable release">
              {(target.commit_sha || '').slice(0, 7) || shortId(target.id)} is marked rolled back
              and the previous green build redeploys as a new run. Nothing is deleted — both runs
              stay in the history.
            </Banner>
            <dl className="kv mt-2">
              <div style={{ display: 'contents' }}>
                <dt>Deployment</dt>
                <dd>{(target.commit_sha || '').slice(0, 7) || shortId(target.id)}</dd>
              </div>
              <div style={{ display: 'contents' }}>
                <dt>Branch</dt>
                <dd>{target.branch || 'main'}</dd>
              </div>
              <div style={{ display: 'contents' }}>
                <dt>Status</dt>
                <dd>{pretty(target.status)}</dd>
              </div>
              <div style={{ display: 'contents' }}>
                <dt>Started</dt>
                <dd>{fmtDate(target.started_at)}</dd>
              </div>
            </dl>
            <TextField
              label="Reason"
              value={reason}
              placeholder="elevated 5xx rate after deploy"
              hint="Recorded on the rollback so the audit trail explains the decision."
              onChange={(e) => setReason(e.target.value)}
            />
          </>
        )}
      </Modal>
    </>
  );
}
