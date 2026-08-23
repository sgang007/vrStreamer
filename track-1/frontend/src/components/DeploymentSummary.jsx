// Post-deployment debrief: the headline, what the run taught you, the config it ran with
// and the next thing worth doing — each section collapsible so the page stays scannable.
import { useState } from 'react';
import { useApi, useLocalState } from '../lib/hooks.jsx';
import { navigate } from '../lib/router.jsx';
import {
  Async, Banner, EmptyState, Skeleton, Stat, Tag,
} from '../lib/ui.jsx';
import { DeployPill } from './IDEDeploymentStatus.jsx';

function Section({ id, title, count, open, onToggle, children }) {
  return (
    <div className="summary-section">
      <button type="button" className="summary-head" aria-expanded={open}
        aria-controls={`${id}-body`} onClick={onToggle}>
        <span className="caret" aria-hidden="true">▶</span>
        <span className="summary-title">{title}</span>
        {count != null && <Tag>{count}</Tag>}
      </button>
      {open && <div className="summary-body" id={`${id}-body`}>{children}</div>}
    </div>
  );
}

/**
 * @param deploymentId  run to summarise
 * @param onAction      (key) => void for 'retry' | 'rollback' — wired to the page's actions
 * @param onOpenTab     (key) => void for 'logs' | 'events' | 'metrics'
 * @param url           live URL, when the run succeeded
 */
export default function DeploymentSummary({ deploymentId, onAction, onOpenTab, url }) {
  const { data, loading, error, reload } = useApi(
    deploymentId ? `deployments/${deploymentId}/summary` : null, { skip: !deploymentId },
  );
  const [openMap, setOpenMap] = useLocalState('cl_summary_sections', {
    learnings: true, config: false, next: true,
  });
  const [copied, setCopied] = useState(false);

  const toggle = (key) => setOpenMap((m) => ({ ...m, [key]: !m[key] }));

  const learnings = data?.key_learnings || [];
  const highlights = data?.config_highlights || [];
  const nextSteps = data?.next_steps || [];
  const status = data?.status || '';

  const copySummary = async () => {
    const text = [data?.headline, '', ...learnings.map((l) => `- ${l}`), '',
      'Next steps:', ...nextSteps.map((s) => `- ${s}`)].join('\n');
    try {
      await navigator.clipboard.writeText(text);
      setCopied(true);
      setTimeout(() => setCopied(false), 1800);
    } catch { /* clipboard blocked in the preview frame — ignore */ }
  };

  const actions = [];
  if (status === 'failed') {
    actions.push({ key: 'logs', label: 'Read the error log', run: () => onOpenTab?.('logs') });
    if (onAction) actions.push({ key: 'retry', label: 'Retry this commit', primary: true, run: () => onAction('retry') });
    if (onAction) actions.push({ key: 'rollback', label: 'Roll back', danger: true, run: () => onAction('rollback') });
  } else if (status === 'success') {
    if (url) actions.push({ key: 'open', label: 'Open the live URL', primary: true, run: () => window.open(url, '_blank', 'noopener') });
    actions.push({ key: 'metrics', label: 'Watch metrics', run: () => onOpenTab?.('metrics') });
    actions.push({ key: 'deployments', label: 'Deploy again', run: () => navigate('/app/deployments') });
  } else if (status === 'cancelled') {
    if (onAction) actions.push({ key: 'retry', label: 'Re-run the deploy', primary: true, run: () => onAction('retry') });
    actions.push({ key: 'events', label: 'Check the event trail', run: () => onOpenTab?.('events') });
  } else if (status === 'rolled_back') {
    actions.push({ key: 'metrics', label: 'Confirm the restored release', primary: true, run: () => onOpenTab?.('metrics') });
    actions.push({ key: 'logs', label: 'Read the rollback log', run: () => onOpenTab?.('logs') });
  } else {
    actions.push({ key: 'logs', label: 'Follow the log stream', run: () => onOpenTab?.('logs') });
  }
  actions.push({ key: 'docs', label: 'Deployment docs', run: () => navigate('/app/docs') });

  return (
    <Async
      loading={loading && !data}
      error={error}
      onRetry={reload}
      skeleton={<Skeleton rows={6} height={30} />}
      empty={!deploymentId ? (
        <EmptyState icon="◍" title="No summary yet"
          message="Summaries are generated once a deployment reaches a terminal state." />
      ) : null}
    >
      {data && (
        <>
          <div className="between mb-2" style={{ flexWrap: 'wrap', gap: 10 }}>
            <div style={{ minWidth: 0 }}>
              <div className="row row-wrap mb-1" style={{ gap: 8 }}>
                <DeployPill status={status} />
                {data.duration_seconds != null && <Tag>{data.duration_seconds}s</Tag>}
              </div>
              <div className="bold" style={{ fontSize: 15 }}>{data.headline}</div>
            </div>
            <button type="button" className="btn btn-sm" onClick={copySummary}>
              {copied ? 'Copied ✓' : 'Copy debrief'}
            </button>
          </div>

          <div className="grid grid-3 mb-2">
            <Stat label="Key learnings" value={learnings.length} />
            <Stat label="Warnings" value={data.warning_count ?? 0}
              tone={data.warning_count ? 'warn' : ''} />
            <Stat label="Errors" value={data.error_count ?? 0}
              tone={data.error_count ? 'bad' : ''} />
          </div>

          {status === 'failed' && (
            <Banner tone="error" title="Read this before you redeploy">
              Nothing shipped — the previous release is still live. Fix the cause, then retry the
              same commit so the diff stays honest.
            </Banner>
          )}

          <Section id="learnings" title="What this run taught you" count={learnings.length}
            open={!!openMap.learnings} onToggle={() => toggle('learnings')}>
            {learnings.length ? learnings.map((line, i) => (
              <div className="learn-item" key={i}>
                <span className="learn-idx">{i + 1}</span>
                <span>{line}</span>
              </div>
            )) : <div className="small faint">No learnings recorded for this run.</div>}
          </Section>

          <Section id="config" title="Config it ran with" count={highlights.length}
            open={!!openMap.config} onToggle={() => toggle('config')}>
            {highlights.length ? (
              <dl className="kv">
                {highlights.map((h) => (
                  <div key={h.label} style={{ display: 'contents' }}>
                    <dt>{h.label}</dt>
                    <dd>{String(h.value || '—')}</dd>
                  </div>
                ))}
              </dl>
            ) : <div className="small faint">No config captured.</div>}
          </Section>

          <Section id="next" title="Next steps" count={nextSteps.length}
            open={!!openMap.next} onToggle={() => toggle('next')}>
            {nextSteps.length ? nextSteps.map((step, i) => (
              <div className="learn-item" key={i}>
                <span className="learn-idx">→</span>
                <span>{step}</span>
              </div>
            )) : <div className="small faint">Nothing queued up — you are done here.</div>}
            <div className="row row-wrap mt-2">
              {actions.map((a) => (
                <button type="button" key={a.key} onClick={a.run}
                  className={`btn btn-sm ${a.primary ? 'btn-primary' : a.danger ? 'btn-danger' : ''}`}>
                  {a.label}
                </button>
              ))}
            </div>
          </Section>
        </>
      )}
    </Async>
  );
}
