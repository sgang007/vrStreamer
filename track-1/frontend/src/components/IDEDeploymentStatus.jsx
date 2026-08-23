// Live deployment status: progress bar, ordered stage timeline, colour-coded chips and the
// error detail a developer needs to act. Polls `deployments/{id}/status` so it works the
// same embedded in the IDE right rail (variant="compact") as it does on a full page.
import { usePolledApi } from '../lib/hooks.jsx';
import {
  Bar, Banner, EmptyState, ErrorState, Skeleton, StatusPill, Tag,
} from '../lib/ui.jsx';

/** The backend build pipeline, mirrored so stages render before the first poll lands. */
export const STAGES = [
  { key: 'resolve_commit', label: 'Resolving commit', progress: 8 },
  { key: 'install_deps', label: 'Installing dependencies', progress: 28 },
  { key: 'build', label: 'Building application', progress: 55 },
  { key: 'push_image', label: 'Pushing image', progress: 72 },
  { key: 'deploy', label: 'Deploying to region', progress: 88 },
  { key: 'health_check', label: 'Running health checks', progress: 100 },
];

export const IN_FLIGHT = ['queued', 'building', 'deploying'];

/**
 * Status -> pill tone. `live` is the pulsing-blue tone added in styles.css; everything
 * else maps onto the shared success / warning / failure palette.
 */
export function deployTone(status) {
  const s = String(status || '').toLowerCase();
  if (IN_FLIGHT.includes(s)) return 'live';
  if (s === 'success') return 'green';
  if (s === 'failed' || s === 'cancelled' || s === 'canceled') return 'red';
  if (s === 'paused' || s === 'retrying') return 'amber';
  if (s === 'rolled_back') return 'violet';
  return 'gray';
}

export const isInFlight = (status) => IN_FLIGHT.includes(String(status || '').toLowerCase());

export function DeployPill({ status, label, className }) {
  return (
    <StatusPill status={status} tone={deployTone(status)}
      label={label ?? String(status || 'unknown').replace(/_/g, ' ')} className={className} />
  );
}

export function SyncBadge({ state }) {
  const key = String(state || 'synced').toLowerCase();
  const copy = {
    synced: 'in sync', syncing: 'syncing', out_of_sync: 'drifted', paused: 'sync paused',
  }[key] || key.replace(/_/g, ' ');
  return <span className="sync-badge" data-state={key}><i />{copy}</span>;
}

/** Resolve every stage to done / active / failed / skipped / pending for a given status. */
export function stageStates(phase, status) {
  const s = String(status || '').toLowerCase();
  const index = Math.max(0, STAGES.findIndex((p) => p.key === phase));
  return STAGES.map((stage, i) => {
    if (s === 'success') return { ...stage, state: 'done' };
    if (s === 'failed') {
      if (i < index) return { ...stage, state: 'done' };
      if (i === index) return { ...stage, state: 'failed' };
      return { ...stage, state: 'skipped' };
    }
    if (s === 'cancelled' || s === 'rolled_back') {
      if (i < index) return { ...stage, state: 'done' };
      return { ...stage, state: 'skipped' };
    }
    if (i < index) return { ...stage, state: 'done' };
    if (i === index) return { ...stage, state: s === 'paused' ? 'skipped' : 'active' };
    return { ...stage, state: 'pending' };
  });
}

const STATE_MARK = { done: '✓', failed: '✕', active: '', skipped: '·', pending: '' };

export function StageTimeline({ phase, status }) {
  const rows = stageStates(phase, status);
  return (
    <div className="stage-list">
      {rows.map((stage, i) => (
        <div className="stage-row" key={stage.key} data-state={stage.state}>
          <span className="stage-dot">{STATE_MARK[stage.state] || i + 1}</span>
          <span className="stage-name truncate">{stage.label}</span>
          <span className="stage-note">{stage.progress}%</span>
        </div>
      ))}
    </div>
  );
}

/**
 * @param deploymentId  deployment to watch (renders an empty state when absent)
 * @param variant       'full' (default) or 'compact' for the IDE rail
 * @param pollMs        poll interval; ~4s keeps the bar moving without hammering the API
 * @param onOpen        optional "open deployment" callback rendered as a link button
 */
export default function IDEDeploymentStatus({
  deploymentId, variant = 'full', pollMs = 4000, onOpen, fallbackStatus, title,
}) {
  const { data, loading, error, reload } = usePolledApi(
    deploymentId ? `deployments/${deploymentId}/status` : null,
    pollMs,
    { skip: !deploymentId },
  );
  const compact = variant === 'compact';

  if (!deploymentId) {
    return compact ? (
      <div className="status-compact">
        <div className="tiny faint">No deployment selected.</div>
        <div className="small dim mt-1">Pick a run to watch its pipeline live.</div>
      </div>
    ) : (
      <EmptyState icon="▲" title="Nothing deploying yet"
        message="Start a deployment and the pipeline, progress and health checks stream in here." />
    );
  }

  // Only show the skeleton on the very first load — polling must not flicker the panel.
  if (loading && !data) return <Skeleton rows={compact ? 3 : 6} height={compact ? 12 : 20} />;
  if (error && !data) return <ErrorState error={error} onRetry={reload} />;

  const status = data?.status || fallbackStatus || 'queued';
  const phase = data?.phase || 'resolve_commit';
  const percent = Number(data?.progress_percent ?? 0);
  const live = isInFlight(status);
  const failed = status === 'failed';
  const barTone = failed ? 'red' : status === 'success' ? 'green'
    : live ? 'live' : status === 'paused' ? 'amber' : '';

  const header = (
    <div className="between mb-1" style={{ flexWrap: 'wrap', gap: 8 }}>
      <span className="row" style={{ gap: 8, flexWrap: 'wrap' }}>
        <DeployPill status={status} />
        {data?.sync_state && !compact && <SyncBadge state={data.sync_state} />}
      </span>
      {onOpen && (
        <button type="button" className="linklike tiny" onClick={onOpen}>Open deployment →</button>
      )}
    </div>
  );

  const body = (
    <>
      {title && !compact && <div className="small bold mb-1">{title}</div>}
      {header}

      <div className="progress-meta">
        <span className="truncate">{data?.phase_label || 'Resolving commit'}</span>
        <b>{percent}%</b>
      </div>
      <Bar value={percent} tone={barTone} />

      <div className={compact ? 'mt-1' : 'mt-2'}>
        <StageTimeline phase={phase} status={status} />
      </div>

      {failed && (
        <div className="mt-1">
          <Banner tone="error" title="Deployment failed">
            {data?.message || 'The build stopped before the health checks passed.'}
            {' '}The previously live release is still serving traffic.
          </Banner>
        </div>
      )}

      {!failed && data?.message && (
        <div className={`tiny ${compact ? 'faint' : 'dim'} mt-1 truncate`} title={data.message}>
          {data.message}
        </div>
      )}

      {data?.is_paused && !failed && (
        <div className="mt-1">
          <Banner tone="warn" title="Paused">
            Sync is paused — resume it to continue from the last acknowledged chunk.
          </Banner>
        </div>
      )}

      {!compact && (
        <div className="row row-wrap mt-2">
          <Tag>{deploymentId}</Tag>
          <span className="tiny faint">updated {data?.updated_at || '—'}</span>
          {error && <span className="tiny bad">reconnecting…</span>}
        </div>
      )}
    </>
  );

  return compact ? <div className="status-compact">{body}</div> : <div>{body}</div>;
}
