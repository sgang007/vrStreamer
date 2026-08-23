// One deployment, end to end: live pipeline on the left, and the four things you read after
// a run — logs, events, metrics and the post-deploy debrief — behind tabs on the right.
import { useMemo, useState } from 'react';
import { api } from '../lib/api.js';
import { useApi, usePolledApi } from '../lib/hooks.jsx';
import { Link, navigate } from '../lib/router.jsx';
import {
  Async, Banner, Card, ConfirmModal, EmptyState, LogFeed, PageHeader, Skeleton, Spark, Stat,
  Tabs, Tag, Timeline, fmtDate, useToast,
} from '../lib/ui.jsx';
import IDEDeploymentStatus, {
  DeployPill, SyncBadge, isInFlight,
} from '../components/IDEDeploymentStatus.jsx';
import DeploymentSummary from '../components/DeploymentSummary.jsx';

const TABS = [
  { key: 'logs', label: 'Logs' },
  { key: 'events', label: 'Events' },
  { key: 'metrics', label: 'Metrics' },
  { key: 'summary', label: 'Summary' },
];

const LOG_LEVELS = ['all', 'error', 'warn', 'info', 'success', 'debug'];

const EVENT_TONE = {
  success: 'success', failed: 'error', error: 'error', cancelled: 'error',
  running: 'info', queued: 'info', paused: 'warning', rolled_back: 'warning',
};

export default function DeploymentDetail({ id }) {
  const toast = useToast();
  const [tab, setTab] = useState('logs');
  const [confirm, setConfirm] = useState(null);
  const [busy, setBusy] = useState('');

  const dep = usePolledApi(id ? `deployments/${id}` : null, 8000, { skip: !id });
  const data = dep.data;
  const status = data?.status || '';
  const paused = data?.sync_state === 'paused' || status === 'paused';
  const inFlight = isInFlight(status);

  const run = async (action, body, message) => {
    setBusy(action);
    try {
      const res = await api(`deployments/${id}/${action}`, { method: 'POST', body });
      toast.success(message || `${action} done`);
      dep.reload();
      if (action === 'retry' && res?.id) navigate(`/app/deployments/${res.id}`);
    } catch (err) {
      toast.error(err.message || `Could not ${action} this deployment`);
    } finally {
      setBusy('');
      setConfirm(null);
    }
  };

  const CONFIRMS = {
    rollback: {
      title: 'Roll back to the last stable release?',
      message: 'This run stops serving and the previous stable release is restored. The reason is written to the audit log.',
      confirmLabel: 'Roll back',
      tone: 'danger',
      go: () => run('rollback', { reason: 'manual rollback from the deployment page' },
        'Rolled back to the last stable release'),
    },
    cancel: {
      title: 'Cancel this deployment?',
      message: 'The build stops where it is. Whatever was live before keeps serving traffic.',
      confirmLabel: 'Cancel deployment',
      tone: 'danger',
      go: () => run('cancel', { reason: 'cancelled from the deployment page' },
        'Deployment cancelled — the previous release is still live'),
    },
  };

  const actions = (
    <>
      {inFlight && !paused && (
        <button type="button" className="btn" disabled={!!busy}
          onClick={() => run('pause', undefined, 'Paused — sync will resume where it stopped')}>
          {busy === 'pause' ? 'Pausing…' : 'Pause'}
        </button>
      )}
      {paused && (
        <button type="button" className="btn" disabled={!!busy}
          onClick={() => run('resume', undefined, 'Resumed from the last acknowledged chunk')}>
          {busy === 'resume' ? 'Resuming…' : 'Resume'}
        </button>
      )}
      {(inFlight || paused) && (
        <button type="button" className="btn btn-danger" disabled={!!busy}
          onClick={() => setConfirm('cancel')}>Cancel</button>
      )}
      {!inFlight && (
        <button type="button" className="btn" disabled={!!busy}
          onClick={() => run('retry', undefined, 'Retry queued — same commit, fresh build agent')}>
          {busy === 'retry' ? 'Retrying…' : 'Retry'}
        </button>
      )}
      {!inFlight && status !== 'rolled_back' && (
        <button type="button" className="btn btn-danger" disabled={!!busy}
          onClick={() => setConfirm('rollback')}>Roll back</button>
      )}
      <button type="button" className="btn btn-primary"
        onClick={() => window.dispatchEvent(new CustomEvent('cl:tutor-open', {
          detail: {
            prompt: status === 'failed'
              ? `Why did deployment ${(data?.commit_sha || '').slice(0, 7)} fail?`
              : 'Walk me through this deployment',
          },
        }))}>
        ✦ Ask the tutor
      </button>
    </>
  );

  const sha7 = (data?.commit_sha || '').slice(0, 7);

  return (
    <>
      <PageHeader
        crumb={<Link to="/app/deployments">← All deployments</Link>}
        title={sha7 ? `Deployment ${sha7}` : 'Deployment'}
        subtitle={data
          ? `${data.project_name || data.project?.name || 'project'} · ${data.branch || 'main'} · ${data.region || ''} · ${fmtDate(data.started_at)}`
          : 'Loading the run…'}
        actions={data ? actions : null}
      />

      <Async
        loading={dep.loading && !data}
        error={dep.error}
        onRetry={dep.reload}
        skeleton={<Skeleton rows={6} height={44} />}
        empty={!id ? <EmptyState title="No deployment selected" /> : null}
      >
        {data && (
          <>
            <div className="row row-wrap mb-2">
              <DeployPill status={status} />
              <SyncBadge state={data.sync_state} />
              <Tag>{data.trigger || 'manual'}</Tag>
              {data.retry_count > 0 && <Tag>retry #{data.retry_count}</Tag>}
              {data.is_stable && <Tag>rollback target</Tag>}
              {data.url && (
                <a className="btn btn-sm" href={data.url} target="_blank" rel="noreferrer">
                  Open live URL ↗
                </a>
              )}
            </div>

            {status === 'failed' && (
              <Banner tone="error" title="This deployment failed"
                actions={(
                  <button type="button" className="btn btn-sm" onClick={() => setTab('summary')}>
                    Read the debrief
                  </button>
                )}>
                {data.error_message || 'The pipeline stopped before health checks passed.'}
              </Banner>
            )}

            <div className="grid" style={{ gridTemplateColumns: 'minmax(0, 320px) minmax(0, 1fr)' }}>
              <div className="col">
                <Card title="Pipeline" subtitle="Polled every four seconds.">
                  <IDEDeploymentStatus deploymentId={id} fallbackStatus={status} />
                </Card>

                <Card title="Run detail">
                  <dl className="kv">
                    <dt>Commit</dt><dd>{sha7 || '—'}</dd>
                    <dt>Message</dt>
                    <dd style={{ fontFamily: 'inherit' }}>{data.commit_message || '—'}</dd>
                    <dt>Branch</dt><dd>{data.branch || 'main'}</dd>
                    <dt>Author</dt><dd>{data.author || '—'}</dd>
                    <dt>Region</dt><dd>{data.region || '—'}</dd>
                    <dt>Runtime</dt><dd>{data.config?.runtime || data.project?.runtime || '—'}</dd>
                    <dt>Environment</dt>
                    <dd>{data.config?.environment_name || '—'} (v{data.config?.environment_version ?? 1})</dd>
                    <dt>Duration</dt><dd>{data.duration_seconds ? `${data.duration_seconds}s` : '—'}</dd>
                    <dt>Est. cost</dt><dd>${Number(data.cost_estimate_usd || 0).toFixed(2)}</dd>
                    <dt>Started</dt><dd>{fmtDate(data.started_at)}</dd>
                  </dl>
                </Card>
              </div>

              <Card tight>
                <Tabs tabs={TABS} value={tab} onChange={setTab} />
                {tab === 'logs' && <LogsTab id={id} status={status} sha7={sha7} />}
                {tab === 'events' && <EventsTab id={id} />}
                {tab === 'metrics' && <MetricsTab id={id} />}
                {tab === 'summary' && (
                  <DeploymentSummary
                    deploymentId={id}
                    url={data.url}
                    onOpenTab={setTab}
                    onAction={(key) => (key === 'retry'
                      ? run('retry', undefined, 'Retry queued — same commit, fresh build agent')
                      : setConfirm('rollback'))}
                  />
                )}
              </Card>
            </div>
          </>
        )}
      </Async>

      <ConfirmModal
        open={!!confirm}
        busy={!!busy}
        title={CONFIRMS[confirm]?.title || ''}
        message={CONFIRMS[confirm]?.message || ''}
        confirmLabel={CONFIRMS[confirm]?.confirmLabel}
        tone={CONFIRMS[confirm]?.tone}
        onConfirm={() => CONFIRMS[confirm]?.go()}
        onClose={() => setConfirm(null)}
      />
    </>
  );
}

/* ------------------------------------------------------------------ tabs */

function LogsTab({ id, status, sha7 }) {
  const [level, setLevel] = useState('all');
  const logs = usePolledApi(
    `deployments/${id}/logs${level === 'all' ? '' : `?level=${level}`}`,
    isInFlight(status) ? 4000 : 15000,
  );
  const lines = Array.isArray(logs.data) ? logs.data : logs.data?.items || [];
  const firstError = lines.find((l) => l.level === 'error');

  return (
    <>
      <div className="between mb-1" style={{ flexWrap: 'wrap', gap: 8 }}>
        <span className="chip-row">
          {LOG_LEVELS.map((l) => (
            <button type="button" key={l} className="chip" data-active={level === l}
              onClick={() => setLevel(l)}>{l}</button>
          ))}
        </span>
        <span className="row" style={{ gap: 8 }}>
          <span className="tiny faint">{lines.length} lines</span>
          <button type="button" className="btn btn-sm" onClick={logs.reload}>Refresh</button>
        </span>
      </div>

      {firstError && (
        <Banner tone="error" title="First error in this run"
          actions={(
            <button type="button" className="btn btn-sm"
              onClick={() => window.dispatchEvent(new CustomEvent('cl:tutor-open', {
                detail: { prompt: `Explain this build error from ${sha7}: ${firstError.message}` },
              }))}>
              ✦ Explain it
            </button>
          )}>
          <span className="mono">{firstError.message}</span>
        </Banner>
      )}

      <Async loading={logs.loading && !logs.data} error={logs.error} onRetry={logs.reload}
        skeleton={<Skeleton rows={8} height={12} />}
        empty={lines.length ? null : (
          <EmptyState icon="☰" title={level === 'all' ? 'No log output yet' : `No ${level} lines`}
            message={level === 'all'
              ? 'Lines stream in as each pipeline phase runs.'
              : 'Switch the filter back to all to see the rest of the stream.'}
            action={level === 'all' ? null : (
              <button type="button" className="btn" onClick={() => setLevel('all')}>
                Show every level
              </button>
            )} />
        )}>
        <LogFeed lines={lines} />
      </Async>
    </>
  );
}

function EventsTab({ id }) {
  const events = useApi(`deployments/${id}/events`);
  const attempts = useApi(`deployments/${id}/attempts`);

  const items = useMemo(() => {
    const rows = Array.isArray(events.data) ? events.data : events.data?.items || [];
    return rows.map((e) => ({
      id: e.id,
      tone: EVENT_TONE[String(e.status || '').toLowerCase()] || 'info',
      title: String(e.event_type || 'event').replace(/[._]/g, ' '),
      timestamp: e.timestamp,
      description: e.details || '',
    }));
  }, [events.data]);

  const attemptRows = Array.isArray(attempts.data) ? attempts.data : attempts.data?.items || [];

  return (
    <>
      <Async loading={events.loading && !events.data} error={events.error} onRetry={events.reload}
        skeleton={<Skeleton rows={6} height={22} />}
        empty={items.length ? null : (
          <EmptyState icon="◷" title="No events recorded"
            message="Queue, phase transitions, pauses and rollbacks all land here as they happen." />
        )}>
        <Timeline items={items} />
      </Async>

      {attemptRows.length > 0 && (
        <>
          <hr className="hr" />
          <div className="small bold mb-1">Attempts</div>
          {attemptRows.map((a) => (
            <div className="list-row" key={a.id || a.attempt_number}>
              <DeployPill status={a.status} />
              <div style={{ flex: 1, minWidth: 0 }}>
                <div className="small bold">Attempt #{a.attempt_number}</div>
                <div className="tiny faint truncate">
                  {a.error_message
                    || (a.bandwidth_kbps ? `uploaded at ${a.bandwidth_kbps} kbps` : 'no error recorded')}
                </div>
              </div>
              <span className="tiny faint nowrap">{fmtDate(a.timestamp || a.started_at)}</span>
            </div>
          ))}
        </>
      )}
    </>
  );
}

function MetricsTab({ id }) {
  const metrics = useApi(`deployments/${id}/metrics?window=24h`);
  const points = metrics.data?.points || [];
  const avg = metrics.data?.averages || {};
  const peak = metrics.data?.peak || {};
  const current = metrics.data?.current || {};

  return (
    <Async loading={metrics.loading && !metrics.data} error={metrics.error} onRetry={metrics.reload}
      skeleton={<Skeleton rows={4} height={60} />}
      empty={points.length ? null : (
        <EmptyState icon="◎" title="No metrics for this run"
          message="Samples start arriving once the release passes its health checks and takes traffic." />
      )}>
      <div className="grid grid-4 mb-2">
        <Stat label="CPU now" value={`${Number(current.cpu_percent || 0).toFixed(1)}%`}
          delta={`avg ${Number(avg.cpu_percent || 0).toFixed(1)}% · peak ${Number(peak.cpu_percent || 0).toFixed(1)}%`} />
        <Stat label="Memory now" value={`${Math.round(current.memory_mb || 0)}MB`}
          delta={`avg ${Math.round(avg.memory_mb || 0)}MB`} />
        <Stat label="Requests / min" value={Math.round(current.requests_per_min || 0)}
          delta={`avg ${Math.round(avg.requests_per_min || 0)}`} />
        <Stat label="Error rate" value={`${Number(current.error_rate || 0).toFixed(2)}%`}
          tone={Number(current.error_rate || 0) > 1 ? 'bad' : 'ok'}
          delta={`peak ${Number(peak.error_rate || 0).toFixed(2)}%`} />
      </div>

      <div className="small bold mb-1">CPU over the window</div>
      <Spark points={points.map((p) => Number(p.cpu_percent || 0))}
        tones={points.map((p) => (Number(p.cpu_percent || 0) > 80 ? 'bad'
          : Number(p.cpu_percent || 0) > 60 ? 'warn' : 'ok'))} />
      <div className="between tiny faint mt-1">
        <span>{points.length} samples</span>
        <span>{metrics.data?.window_applied ? metrics.data?.window : 'last known samples'}</span>
      </div>
    </Async>
  );
}
