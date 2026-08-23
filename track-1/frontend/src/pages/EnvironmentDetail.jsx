// Environment detail — one runtime configuration, four tabs:
// Configuration (edit + validate), Versions (history, rollback, git links), Sync events
// (push the config to the build pipeline) and Provisioning history.
import { useMemo, useState } from 'react';
import { api } from '../lib/api.js';
import { useApi, useApp } from '../lib/hooks.jsx';
import { Link, navigate } from '../lib/router.jsx';
import RuntimeEnvironmentPanel from '../components/RuntimeEnvironmentPanel.jsx';
import EnvironmentVersions from '../components/EnvironmentVersions.jsx';
import {
  Async, Banner, Card, ConfirmModal, DataTable, EmptyState, PageHeader, Pagination, Skeleton,
  StatusPill, Tabs, Tag, fmtAgo, fmtDate, useToast,
} from '../lib/ui.jsx';

const MONO = { fontFamily: 'var(--mono)', fontSize: 13 };
const CONFIG_TONE = { in_sync: 'green', out_of_sync: 'amber', not_synced: 'gray' };

const errText = (err, fallback) => {
  const message = String(err?.message || '');
  return !message || message === '[object Object]' ? fallback : message;
};

const TABS = [
  { key: 'config', label: 'Configuration' },
  { key: 'versions', label: 'Versions' },
  { key: 'sync', label: 'Sync events' },
  { key: 'provisions', label: 'Provisioning' },
];

export default function EnvironmentDetail({ id }) {
  const toast = useToast();
  const { project } = useApp();
  const env = useApi(`environments/${id}`, { skip: !id });
  const [tab, setTab] = useState('config');
  const [syncPage, setSyncPage] = useState(1);
  const [provPage, setProvPage] = useState(1);
  const [busy, setBusy] = useState('');
  const [confirmDelete, setConfirmDelete] = useState(false);

  const sync = useApi(`environments/${id}/sync-events?page=${syncPage}&page_size=10`,
    { skip: !id || tab !== 'sync' });
  const provisions = useApi(`environments/${id}/provisions?page=${provPage}&page_size=10`,
    { skip: !id || tab !== 'provisions' });

  const data = env.data;
  const projectId = data?.project_id || project?.id || '';
  const validation = data?.validation;
  const syncRows = useMemo(() => sync.data?.items || [], [sync.data]);
  const provRows = useMemo(() => provisions.data?.items || [], [provisions.data]);

  const syncNow = async () => {
    setBusy('sync');
    try {
      const res = await api(`environments/${id}/sync-env`, { method: 'POST' });
      env.reload();
      sync.reload();
      toast.success(res.event?.detail || 'Configuration synced to the build pipeline');
    } catch (err) {
      env.reload();
      sync.reload();
      toast.error(errText(err, 'Sync blocked — the configuration has validation errors.'));
    } finally {
      setBusy('');
    }
  };

  const importConfig = async () => {
    setBusy('import');
    try {
      const res = await api(`environments/${id}/config/import`, {
        method: 'POST', body: { apply: true, git_branch: data?.git_branch || '' },
      });
      env.reload();
      toast.success(`${res.files?.length || 0} config file(s) imported from ${res.branch} — ${res.changes?.length || 0} change(s)`);
    } catch (err) {
      toast.error(errText(err, 'Config import failed'));
    } finally {
      setBusy('');
    }
  };

  const provisionNow = async () => {
    setBusy('provision');
    try {
      const res = await api('environments/provision', {
        method: 'POST', body: { project_id: projectId, environment_id: id },
      });
      provisions.reload();
      toast[res.status === 'succeeded' ? 'success' : 'error'](res.detail || 'Provision recorded');
    } catch (err) {
      toast.error(errText(err, 'Provisioning failed'));
    } finally {
      setBusy('');
    }
  };

  const remove = async () => {
    setBusy('delete');
    try {
      await api(`environments/${id}`, { method: 'DELETE' });
      toast.success(`${data?.name} deleted`);
      navigate('/app/environments');
    } catch (err) {
      toast.error(errText(err, 'Deleting an environment needs the admin role.'));
      setConfirmDelete(false);
    } finally {
      setBusy('');
    }
  };

  return (
    <>
      <PageHeader
        title={data?.name || 'Environment'}
        crumb={<Link to="/app/environments">← All environments</Link>}
        subtitle={data
          ? `${data.runtime_label || data.base_runtime_id || 'no runtime'} · ${data.service_type || 'container'} · ${project?.region || 'us-east-1'}`
          : 'Loading configuration…'}
        actions={(
          <>
            <button type="button" className="btn" onClick={env.reload}>Refresh</button>
            <button type="button" className="btn" disabled={busy === 'import'} onClick={importConfig}>
              {busy === 'import' ? 'Importing…' : 'Import config from Git'}
            </button>
            <button type="button" className="btn btn-primary" disabled={busy === 'sync'}
              onClick={syncNow}>
              {busy === 'sync' ? 'Syncing…' : 'Sync environment'}
            </button>
          </>
        )} />

      <Async loading={env.loading} error={env.error} onRetry={env.reload}
        skeleton={<Skeleton rows={6} height={32} />}>
        {data && (
          <>
            <div className="row row-wrap mb-2" style={{ gap: 8 }}>
              <StatusPill status={data.status || 'draft'} />
              <StatusPill status={data.config_status} tone={CONFIG_TONE[data.config_status] || 'gray'}
                label={(data.config_status || 'not_synced').replace(/_/g, ' ')} />
              <Tag>{data.version_count || 0} version(s)</Tag>
              <Tag>{data.library_count || 0} librar(ies)</Tag>
              <Tag>{data.env_var_count || 0} variable(s)</Tag>
              <Tag>{data.secret_count || 0} secret(s)</Tag>
              {data.git_branch && (
                <Tag>
                  {data.git_branch}
                  {data.git_commit_hash ? `@${String(data.git_commit_hash).slice(0, 7)}` : ''}
                </Tag>
              )}
              <span className="tiny faint">
                updated {fmtAgo(data.updated_at || data.created_at)}
              </span>
            </div>

            {validation && !validation.valid && (
              <Banner tone="error"
                title={`${validation.counts?.critical || 0} blocking problem(s) in this configuration`}
                actions={(
                  <button type="button" className="btn btn-sm" onClick={() => setTab('config')}>
                    Fix configuration
                  </button>
                )}>
                {validation.errors?.[0]?.message} Deploys are gated until this is resolved.
              </Banner>
            )}

            <Tabs value={tab} onChange={setTab}
              tabs={TABS.map((t) => (
                t.key === 'versions' ? { ...t, count: data.version_count || 0 } : t
              ))} />

            <div className="mt-2">
              {tab === 'config' && (
                <RuntimeEnvironmentPanel envId={id} onSaved={() => env.reload()} />
              )}

              {tab === 'versions' && (
                <EnvironmentVersions envId={id} projectId={projectId}
                  onChanged={() => env.reload()} />
              )}

              {tab === 'sync' && (
                <Card title="Sync events"
                  subtitle="Every push of this configuration to the build pipeline, newest first."
                  actions={(
                    <>
                      <button type="button" className="btn btn-sm" onClick={sync.reload}>Refresh</button>
                      <button type="button" className="btn btn-sm btn-primary" disabled={busy === 'sync'}
                        onClick={syncNow}>{busy === 'sync' ? 'Syncing…' : 'Sync now'}</button>
                    </>
                  )}>
                  {sync.data?.last_success_at && (
                    <Banner tone="success" title="Last successful sync">
                      {fmtDate(sync.data.last_success_at)} — the build pipeline is running this
                      configuration.
                    </Banner>
                  )}
                  <Async loading={sync.loading} error={sync.error} onRetry={sync.reload}
                    skeleton={<Skeleton rows={4} height={34} />}>
                    {syncRows.length === 0 ? (
                      <EmptyState icon="⇅" title="Never synced"
                        message="This configuration has not been pushed to the build pipeline yet. Syncing validates it first, then hands the runtime and variables to the builder."
                        action={(
                          <button type="button" className="btn btn-primary" disabled={busy === 'sync'}
                            onClick={syncNow}>
                            {busy === 'sync' ? 'Syncing…' : 'Run the first sync'}
                          </button>
                        )} />
                    ) : (
                      <>
                        <div className="timeline">
                          {syncRows.map((event) => (
                            <div className="timeline-item" key={event.id}
                              data-tone={event.status === 'success' ? 'success' : 'error'}>
                              <div className="row row-wrap" style={{ gap: 8 }}>
                                <StatusPill status={event.status} />
                                <span className="tiny faint">{fmtDate(event.timestamp)}</span>
                              </div>
                              <div className="small dim">{event.detail}</div>
                              {(event.changed_keys || []).length > 0 && (
                                <div className="row row-wrap mt-1" style={{ gap: 6 }}>
                                  {event.changed_keys.map((key) => <Tag key={key}>{key}</Tag>)}
                                </div>
                              )}
                              {(event.errors || []).length > 0 && (
                                <div className="tiny bad mt-1">
                                  {event.errors[0].message} — {event.errors[0].remediation}
                                </div>
                              )}
                            </div>
                          ))}
                        </div>
                        <Pagination page={sync.data?.page || 1} pages={sync.data?.pages || 1}
                          onPage={setSyncPage} />
                      </>
                    )}
                  </Async>
                </Card>
              )}

              {tab === 'provisions' && (
                <Card title="Provisioning history"
                  subtitle="Each time a deploy resolved this environment and installed its dependencies."
                  actions={(
                    <>
                      <button type="button" className="btn btn-sm" onClick={provisions.reload}>
                        Refresh
                      </button>
                      <button type="button" className="btn btn-sm btn-primary"
                        disabled={busy === 'provision'} onClick={provisionNow}>
                        {busy === 'provision' ? 'Provisioning…' : 'Provision now'}
                      </button>
                    </>
                  )}>
                  <Async loading={provisions.loading} error={provisions.error}
                    onRetry={provisions.reload} skeleton={<Skeleton rows={4} height={34} />}>
                    <DataTable keyField="id" rows={provRows}
                      columns={[
                        { key: 'status', header: 'Result', width: 120,
                          render: (p) => <StatusPill status={p.status} /> },
                        { key: 'version_label', header: 'Version', width: 110,
                          render: (p) => (
                            <span className="small bold" style={MONO}>{p.version_label || '—'}</span>
                          ) },
                        { key: 'git_commit_hash', header: 'Commit', width: 140,
                          render: (p) => (
                            <span className="small accent" style={MONO}>
                              {p.git_branch || 'main'}
                              {p.git_commit_hash ? `@${String(p.git_commit_hash).slice(0, 7)}` : ''}
                            </span>
                          ) },
                        { key: 'detail', header: 'Detail',
                          render: (p) => <span className="small dim">{p.detail}</span> },
                        { key: 'duration_seconds', header: 'Duration', width: 100,
                          render: (p) => (
                            <span className="small" style={MONO}>{p.duration_seconds}s</span>
                          ) },
                        { key: 'provisioned_at', header: 'When', width: 110,
                          render: (p) => (
                            <span className="small dim">{fmtAgo(p.provisioned_at)}</span>
                          ) },
                      ]}
                      empty={(
                        <EmptyState icon="▲" title="Never provisioned"
                          message="No deploy has installed this environment yet. Provision it manually to dry-run the dependency install and see the resolved version."
                          action={(
                            <button type="button" className="btn btn-primary"
                              disabled={busy === 'provision'} onClick={provisionNow}>
                              {busy === 'provision' ? 'Provisioning…' : 'Provision now'}
                            </button>
                          )} />
                      )} />
                    <Pagination page={provisions.data?.page || 1} pages={provisions.data?.pages || 1}
                      onPage={setProvPage} />
                  </Async>
                </Card>
              )}
            </div>

            <div className="between mt-3">
              <span className="small faint">
                Created {fmtDate(data.created_at)} by {data.created_by_email || 'the system'}.
              </span>
              <button type="button" className="btn btn-danger btn-sm"
                onClick={() => setConfirmDelete(true)}>Delete environment</button>
            </div>
          </>
        )}
      </Async>

      <ConfirmModal open={confirmDelete} title="Delete this environment?" tone="danger"
        busy={busy === 'delete'} confirmLabel="Delete permanently"
        message={`${data?.name || 'This environment'} and its versions, git links, config files, sync events and provisioning records are removed. Deployments already shipped are unaffected.`}
        onConfirm={remove} onClose={() => setConfirmDelete(false)} />
    </>
  );
}
