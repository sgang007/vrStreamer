// Overview — the first screen after sign-in. Answers four questions at a glance: is
// anything broken, is anything shipping, how healthy is the last 30 days, what does it cost.
import { useMemo } from 'react';
import { useApi, useApp } from '../lib/hooks.jsx';
import { Link, navigate } from '../lib/router.jsx';
import {
  Async, Banner, Card, EmptyState, PageHeader, Skeleton, Spark, Stat, Tag, Timeline,
  fmtDate, fmtPct,
} from '../lib/ui.jsx';
import DashboardDeploymentStatus from '../components/DashboardDeploymentStatus.jsx';
import { deployTone } from '../components/IDEDeploymentStatus.jsx';

const QUICK_ACTIONS = [
  { to: '/app/deployments', icon: '▲', title: 'Deploy a commit', copy: 'Pick a branch and ship it.' },
  { to: '/app/environments', icon: '❏', title: 'Environments', copy: 'Runtimes, secrets and versions.' },
  { to: '/app/ide', icon: '⌘', title: 'IDE workspace', copy: 'Edit and watch the pipeline side by side.' },
  { to: '/app/assurance', icon: '◎', title: 'Assurance', copy: 'SLA, incidents and recovery history.' },
  { to: '/app/onboarding', icon: '➜', title: 'Finish onboarding', copy: 'Five steps to an automated repo.' },
  { to: '/app/docs', icon: '❍', title: 'Docs', copy: 'Config reference and troubleshooting.' },
];

const TONE_FOR_TIMELINE = { green: 'success', red: 'error', amber: 'warning', live: 'info' };

export default function Dashboard() {
  const { project, projects, loading: projectsLoading } = useApp();
  const projectId = project?.id || '';
  const scope = projectId ? `?project_id=${encodeURIComponent(projectId)}` : '';

  const overview = useApi(`analytics/overview${scope}`);
  const recent = useApi(`deployments?page_size=8${projectId ? `&project_id=${projectId}` : ''}`);

  const deployments = overview.data?.deployments || {};
  const sla = overview.data?.sla || {};
  const cost = overview.data?.cost || {};
  const alerts = overview.data?.alerts || [];

  const runs = useMemo(
    () => (Array.isArray(recent.data) ? recent.data : recent.data?.items || []),
    [recent.data],
  );

  const series = deployments.series || [];
  const sparkPoints = series.map((d) => Math.max(d.total || 0, 0.15));
  const sparkTones = series.map((d) => (d.failed ? 'bad' : d.success ? 'ok' : 'warn'));

  const timelineItems = runs.map((d) => ({
    id: d.id,
    tone: TONE_FOR_TIMELINE[deployTone(d.status)] || 'info',
    title: `${(d.commit_sha || '').slice(0, 7) || 'run'} · ${String(d.status || '').replace(/_/g, ' ')}`,
    timestamp: d.started_at,
    description: `${d.project_name || 'project'} · ${d.branch || 'main'} · ${d.commit_message || 'no commit message'}`,
  }));

  if (!projectsLoading && !projects.length) {
    return (
      <>
        <PageHeader title="Overview" subtitle="No project is connected to this workspace yet." />
        <EmptyState icon="◈" title="Connect your first repository"
          message="Onboarding walks you from an empty workspace to a repo that deploys itself in five steps."
          action={(
            <button type="button" className="btn btn-primary" onClick={() => navigate('/app/onboarding')}>
              Start onboarding
            </button>
          )} />
      </>
    );
  }

  return (
    <>
      <PageHeader
        title="Overview"
        subtitle={project ? `${project.name} · ${project.region || 'us-east-1'} · ${project.runtime || 'runtime'}`
          : 'Everything you can see, across every project.'}
        actions={(
          <>
            <button type="button" className="btn" onClick={() => navigate('/app/ide')}>
              Open IDE workspace
            </button>
            <button type="button" className="btn btn-primary"
              onClick={() => navigate('/app/deployments?new=1')}>
              New deployment
            </button>
          </>
        )}
      />

      {alerts.length > 0 && (
        <div className="col mb-2">
          {alerts.slice(0, 3).map((a) => (
            <Banner key={a.id} tone={a.severity === 'error' ? 'error' : 'warn'} title={a.title}
              actions={(
                <button type="button" className="btn btn-sm"
                  onClick={() => navigate('/app/assurance')}>Investigate</button>
              )}>
              {a.message}
            </Banner>
          ))}
        </div>
      )}

      <Async loading={overview.loading && !overview.data} error={overview.error}
        onRetry={overview.reload} skeleton={<Skeleton rows={4} height={72} />}>
        <div className="grid grid-4 mb-3">
          <Stat label="Deployments (30d)" value={deployments.total ?? 0}
            delta={`${deployments.success ?? 0} shipped · ${deployments.failed ?? 0} failed`} />
          <Stat label="Success rate" value={fmtPct(deployments.success_rate ?? 0, 1)}
            tone={(deployments.success_rate ?? 100) >= 90 ? 'ok' : 'warn'}
            delta={`${deployments.rolled_back ?? 0} rolled back`} />
          <Stat label="Uptime / SLA" value={fmtPct(sla.uptime_percentage ?? 0, 2)}
            tone={sla.status === 'healthy' ? 'ok' : sla.status === 'breached' ? 'bad' : 'warn'}
            delta={`target ${fmtPct(sla.uptime_target ?? 99.9, 1)} · ${sla.status || 'unknown'}`} />
          <Stat label="Spend this month" value={`$${Number(cost.current_month_usd || 0).toFixed(2)}`}
            delta={`projected $${Number(cost.projected_usd || 0).toFixed(2)}`} />
        </div>
      </Async>

      <div className="mb-3">
        <DashboardDeploymentStatus projectId={projectId} />
      </div>

      <div className="grid grid-2">
        <Card title="Recent activity" subtitle="Every run in this scope, newest first."
          actions={<Link to="/app/deployments" className="btn btn-sm">Open list</Link>}>
          <Async loading={recent.loading && !recent.data} error={recent.error}
            onRetry={recent.reload} skeleton={<Skeleton rows={5} height={26} />}
            empty={timelineItems.length ? null : (
              <EmptyState icon="◷" title="No activity yet"
                message="Once you deploy, every queue, build, rollback and recovery lands here in order."
                action={(
                  <button type="button" className="btn btn-primary"
                    onClick={() => navigate('/app/deployments?new=1')}>
                    Deploy your first commit
                  </button>
                )} />
            )}>
            <Timeline items={timelineItems} />
          </Async>
        </Card>

        <div className="col">
          <Card title="Deploy volume" subtitle={`Last ${deployments.window_days || 30} days.`}
            actions={deployments.avg_duration_seconds
              ? <Tag>avg {Math.round(deployments.avg_duration_seconds)}s</Tag> : null}>
            {sparkPoints.length ? (
              <>
                <Spark points={sparkPoints} tones={sparkTones} />
                <div className="between tiny faint mt-1">
                  <span>{series[0]?.date || ''}</span>
                  <span>{series[series.length - 1]?.date || ''}</span>
                </div>
              </>
            ) : (
              <EmptyState icon="▤" title="No deploy history"
                message="The chart fills in as soon as your first build runs."
                action={(
                  <button type="button" className="btn btn-sm btn-primary"
                    onClick={() => navigate('/app/deployments?new=1')}>Deploy now</button>
                )} />
            )}
          </Card>

          <Card title="Quick actions" subtitle="The six places you go most.">
            <div className="grid grid-2">
              {QUICK_ACTIONS.map((a) => (
                <Link key={a.to} to={a.to} className="quick-action">
                  <span className="qa-icon" aria-hidden="true">{a.icon}</span>
                  <span style={{ minWidth: 0 }}>
                    <span className="small bold" style={{ display: 'block' }}>{a.title}</span>
                    <span className="tiny faint truncate" style={{ display: 'block' }}>{a.copy}</span>
                  </span>
                </Link>
              ))}
            </div>
          </Card>

          <Card title="Last successful release"
            subtitle="Your current rollback target if the next deploy goes wrong.">
            {(() => {
              const stable = runs.find((d) => d.status === 'success');
              if (!stable) {
                return (
                  <EmptyState icon="✓" title="No stable release yet"
                    message="The first deployment that passes health checks becomes your rollback target."
                    action={(
                      <button type="button" className="btn btn-sm btn-primary"
                        onClick={() => navigate('/app/deployments?new=1')}>Ship one</button>
                    )} />
                );
              }
              return (
                <dl className="kv">
                  <dt>Commit</dt><dd>{(stable.commit_sha || '').slice(0, 7)} — {stable.commit_message}</dd>
                  <dt>Branch</dt><dd>{stable.branch || 'main'}</dd>
                  <dt>Region</dt><dd>{stable.region || '—'}</dd>
                  <dt>Shipped</dt><dd>{fmtDate(stable.started_at)}</dd>
                  <dt>Duration</dt><dd>{stable.duration_seconds ? `${stable.duration_seconds}s` : '—'}</dd>
                </dl>
              );
            })()}
            <button type="button" className="btn btn-sm mt-2"
              onClick={() => navigate('/app/deployments?status=success')}>
              See every successful run
            </button>
          </Card>
        </div>
      </div>
    </>
  );
}
