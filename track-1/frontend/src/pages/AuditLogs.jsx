// Audit & compliance — the account-wide trail at /app/audit, or one project's trail at
// /app/projects/:projectId/audit-logs (the router hands `projectId` in as a prop).
import { useMemo } from 'react';
import { useApi, useApp } from '../lib/hooks.jsx';
import { Link, navigate } from '../lib/router.jsx';
import AuditLogViewer from '../components/AuditLogViewer.jsx';
import ContextualHelpPanel from '../components/ContextualHelpPanel.jsx';
import HelpTip from '../components/HelpTip.jsx';
import {
  Banner, Card, EmptyState, PageHeader, Skeleton, Stat, Timeline, fmtAgo,
} from '../lib/ui.jsx';

const TONES = new Set(['success', 'warning', 'error', 'info']);

export default function AuditLogs({ projectId = '' }) {
  const { project, projects } = useApp();
  const meta = useApi('audit-logs/filters');
  const timeline = useApi('activity-timeline?limit=12');

  const scoped = !!projectId;
  const scopedProject = useMemo(
    () => projects.find((p) => p.id === projectId) || null,
    [projects, projectId],
  );

  const stats = meta.data || {};
  const feed = useMemo(() => {
    const items = Array.isArray(timeline.data) ? timeline.data : timeline.data?.items || [];
    return items.slice(0, 10).map((e, i) => ({
      id: e.id || i,
      title: e.title || e.action || 'activity',
      description: e.description || e.actor || '',
      timestamp: e.timestamp,
      tone: TONES.has(e.tone) ? e.tone : 'info',
    }));
  }, [timeline.data]);

  return (
    <>
      <PageHeader
        title="Audit Logs"
        crumb={scoped ? (scopedProject?.name || projectId) : 'Compliance'}
        subtitle={scoped
          ? 'Every privileged action recorded against this project, newest first.'
          : 'One immutable trail across deployments, access changes, integrations and billing.'}
        actions={(
          <>
            <HelpTip contextKey="audit" label="How the trail works" />
            {scoped ? (
              <button type="button" className="btn" onClick={() => navigate('/app/audit')}>
                All projects
              </button>
            ) : project && (
              <button type="button" className="btn"
                onClick={() => navigate(`/app/projects/${project.id}/audit-logs`)}>
                Scope to {project.name}
              </button>
            )}
          </>
        )} />

      {scoped && (
        <Banner tone="info" title={`Scoped to ${scopedProject?.name || projectId}`}>
          Project trails require the admin role on that project. The account-wide view lists
          everything you can see across every project you belong to.
        </Banner>
      )}

      {!scoped && (
        <div className="grid grid-4 mb-2">
          <Stat label="Visible entries" value={stats.total ?? '—'} />
          <Stat label="Actions tracked" value={(stats.actions || []).length || '—'} />
          <Stat label="Categories" value={(stats.categories || []).length || '—'} />
          <Stat label="Actors" value={(stats.users || []).length || '—'} />
        </div>
      )}

      <AuditLogViewer projectId={projectId}
        title={scoped
          ? `${scopedProject?.name || 'Project'} audit trail`
          : 'Account audit trail'} />

      <div className="grid grid-2 mt-2">
        <Card title="Recent activity"
          subtitle="Audit, authentication and deployment events merged into one feed."
          actions={<button type="button" className="btn btn-sm" onClick={timeline.reload}>Refresh</button>}>
          {timeline.loading && <Skeleton rows={5} height={26} />}
          {!timeline.loading && !feed.length && (
            <EmptyState icon="◷" title="No recent activity"
              message="The merged feed fills as soon as something happens in the workspace."
              action={(
                <Link to="/app/deployments" className="btn btn-primary">
                  Start a deployment
                </Link>
              )} />
          )}
          {!timeline.loading && !!feed.length && (
            <>
              <Timeline items={feed} />
              <div className="tiny faint">Latest event {fmtAgo(feed[0].timestamp)}.</div>
            </>
          )}
        </Card>

        <ContextualHelpPanel contextKey="audit" title="Reading the audit log" />
      </div>
    </>
  );
}
