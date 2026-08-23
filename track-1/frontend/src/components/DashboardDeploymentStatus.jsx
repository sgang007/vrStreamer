// Dashboard widget: every recent deployment with its sync state, an embedded log tail for
// the selected run, and the two recovery actions a developer reaches for first.
import { useEffect, useMemo, useState } from 'react';
import { api } from '../lib/api.js';
import { useApi, usePolledApi } from '../lib/hooks.jsx';
import { navigate } from '../lib/router.jsx';
import {
  Async, Banner, Card, ConfirmModal, EmptyState, LogFeed, Skeleton, Tag, fmtAgo, useToast,
} from '../lib/ui.jsx';
import { DeployPill, SyncBadge, isInFlight } from './IDEDeploymentStatus.jsx';

const LEVELS = ['all', 'error', 'warn', 'info'];

export default function DashboardDeploymentStatus({ projectId = '', limit = 6 }) {
  const toast = useToast();
  const query = `deployments?page_size=${limit}${projectId ? `&project_id=${encodeURIComponent(projectId)}` : ''}`;
  const list = usePolledApi(query, 10000);
  const [selected, setSelected] = useState('');
  const [level, setLevel] = useState('all');
  const [busy, setBusy] = useState('');
  const [confirmRollback, setConfirmRollback] = useState(null);

  const items = useMemo(
    () => (Array.isArray(list.data) ? list.data : list.data?.items || []),
    [list.data],
  );

  // Keep a valid selection as the polled list churns.
  useEffect(() => {
    if (!items.length) { setSelected(''); return; }
    if (!items.some((d) => d.id === selected)) setSelected(items[0].id);
  }, [items, selected]);

  const current = items.find((d) => d.id === selected) || null;
  const logs = usePolledApi(
    selected ? `deployments/${selected}/logs${level === 'all' ? '' : `?level=${level}`}` : null,
    5000,
    { skip: !selected },
  );
  const sync = usePolledApi(
    selected ? `deployments/${selected}/sync-status` : null, 15000, { skip: !selected },
  );

  const logLines = Array.isArray(logs.data) ? logs.data : logs.data?.items || [];

  const act = async (id, action, body) => {
    setBusy(`${id}:${action}`);
    try {
      const res = await api(`deployments/${id}/${action}`, { method: 'POST', body });
      toast.success(action === 'retry'
        ? `Retry queued as ${res?.id || 'a new run'} — same commit, fresh build agent.`
        : 'Rolled back to the last stable release.');
      list.reload();
      if (action === 'retry' && res?.id) setSelected(res.id);
    } catch (err) {
      toast.error(err.message || `Could not ${action} this deployment`);
    } finally {
      setBusy('');
      setConfirmRollback(null);
    }
  };

  return (
    <Card
      title="Deployment status"
      subtitle="Sync state, live logs and one-click recovery for your most recent runs."
      actions={(
        <>
          <button type="button" className="btn btn-sm" onClick={list.reload}>Refresh</button>
          <button type="button" className="btn btn-sm" onClick={() => navigate('/app/deployments')}>
            All deployments
          </button>
        </>
      )}
    >
      <Async
        loading={list.loading && !list.data}
        error={list.error}
        onRetry={list.reload}
        skeleton={<Skeleton rows={4} height={46} />}
        empty={items.length ? null : (
          <EmptyState icon="▲" title="No deployments yet"
            message="Deploy a commit and this widget starts streaming its pipeline, logs and sync state."
            action={(
              <button type="button" className="btn btn-primary"
                onClick={() => navigate('/app/deployments')}>
                Start a deployment
              </button>
            )} />
        )}
      >
        <div className="scroll-y">
          {items.map((d) => (
            <button type="button" key={d.id} className="deploy-row"
              data-selected={d.id === selected} onClick={() => setSelected(d.id)}
              aria-pressed={d.id === selected}>
              <DeployPill status={d.status} />
              <span style={{ flex: 1, minWidth: 0 }}>
                <span className="mono-sha truncate" style={{ display: 'block' }}>
                  {(d.commit_sha || '').slice(0, 7) || '—'} · {d.branch || 'main'}
                </span>
                <span className="tiny faint truncate" style={{ display: 'block' }}>
                  {d.project_name || 'project'} · {d.commit_message || 'no commit message'}
                </span>
              </span>
              <SyncBadge state={d.sync_state} />
              <span className="tiny faint nowrap">{fmtAgo(d.started_at)}</span>
            </button>
          ))}
        </div>

        {current && (
          <>
            <hr className="hr" />
            <div className="between mb-1" style={{ flexWrap: 'wrap', gap: 8 }}>
              <span className="row row-wrap" style={{ gap: 8 }}>
                <span className="small bold mono-sha">{(current.commit_sha || '').slice(0, 7)}</span>
                <DeployPill status={current.status} />
                {current.retry_count > 0 && <Tag>retry #{current.retry_count}</Tag>}
                {isInFlight(current.status) && <span className="tiny accent">streaming…</span>}
              </span>
              <span className="row row-wrap" style={{ gap: 6 }}>
                <button type="button" className="btn btn-sm"
                  onClick={() => navigate(`/app/deployments/${current.id}`)}>Details</button>
                <button type="button" className="btn btn-sm" disabled={!!busy}
                  onClick={() => act(current.id, 'retry')}>
                  {busy === `${current.id}:retry` ? 'Retrying…' : 'Retry'}
                </button>
                <button type="button" className="btn btn-sm btn-danger" disabled={!!busy}
                  onClick={() => setConfirmRollback(current)}>Roll back</button>
              </span>
            </div>

            {current.status === 'failed' && (
              <Banner tone="error" title="This run failed">
                {current.error_message || 'The pipeline stopped before health checks passed.'}
                {' '}Retry re-runs the same commit; roll back restores the last stable release.
              </Banner>
            )}

            {sync.data?.drift_detected && (
              <Banner tone="warn" title="Drift detected">
                {(sync.data.drift || []).map((d) => d.detail).filter(Boolean).join(' · ')
                  || 'The deployed commit no longer matches the branch head.'}
              </Banner>
            )}

            <div className="between mt-2 mb-1">
              <span className="tiny faint bold" style={{ letterSpacing: '.06em', textTransform: 'uppercase' }}>
                Log tail
              </span>
              <span className="chip-row">
                {LEVELS.map((l) => (
                  <button type="button" key={l} className="chip" data-active={level === l}
                    onClick={() => setLevel(l)}>{l}</button>
                ))}
              </span>
            </div>

            {logs.error && !logs.data ? (
              <Banner tone="error" title="Log stream unavailable">
                {logs.error.message} — <button type="button" className="linklike tiny"
                  onClick={logs.reload}>retry</button>
              </Banner>
            ) : logs.loading && !logs.data ? (
              <Skeleton rows={4} height={12} />
            ) : (
              <LogFeed lines={logLines}
                emptyText={level === 'all'
                  ? 'No log output yet — lines appear as each phase runs.'
                  : `No ${level} lines in this run.`} />
            )}
          </>
        )}
      </Async>

      <ConfirmModal
        open={!!confirmRollback}
        title="Roll back to the last stable release?"
        tone="danger"
        confirmLabel="Roll back"
        busy={!!busy}
        message={`${(confirmRollback?.commit_sha || '').slice(0, 7)} stops serving and the previous stable release is restored. The rollback is recorded in the audit log.`}
        onConfirm={() => confirmRollback && act(confirmRollback.id, 'rollback', {
          reason: 'rolled back from the dashboard widget',
        })}
        onClose={() => setConfirmRollback(null)}
      />
    </Card>
  );
}
