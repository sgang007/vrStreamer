// Deployments — the filterable history plus the one-click deploy the whole product is built
// around. The New-deployment modal doubles as a config surface: the AI tutor annotates the
// fields inline and the manifest is linted before a build agent ever sees it.
import { useEffect, useMemo, useState } from 'react';
import { api } from '../lib/api.js';
import { useApi, useApp } from '../lib/hooks.jsx';
import { navigate, query } from '../lib/router.jsx';
import {
  Async, Banner, CodeEditor, DataTable, EmptyState, Modal, PageHeader, Pagination,
  SelectField, Skeleton, Tag, TextField, Toggle, fmtAgo, fmtDate, useToast,
} from '../lib/ui.jsx';
import TutorSuggestions from '../components/TutorSuggestions.jsx';
import { DeployPill, SyncBadge } from '../components/IDEDeploymentStatus.jsx';

const PAGE_SIZE = 12;

const STATUS_OPTIONS = [
  { value: '', label: 'All statuses' },
  { value: 'success', label: 'Success' },
  { value: 'failed', label: 'Failed' },
  { value: 'building', label: 'Building' },
  { value: 'deploying', label: 'Deploying' },
  { value: 'queued', label: 'Queued' },
  { value: 'paused', label: 'Paused' },
  { value: 'rolled_back', label: 'Rolled back' },
  { value: 'cancelled', label: 'Cancelled' },
];

const TRIGGER_OPTIONS = [
  { value: 'manual', label: 'Manual — I clicked deploy' },
  { value: 'git_push', label: 'Git push — branch head moved' },
  { value: 'webhook', label: 'Webhook — external CI' },
];

const REGIONS = ['us-east-1', 'us-west-2', 'eu-west-1', 'eu-central-1', 'ap-southeast-1'];

const MANIFEST_TEMPLATE = `name: web
runtime: node-20
build:
  command: npm ci && npm run build
run:
  command: npm start
  port: 3000
health_check:
  path: /healthz
  timeout_seconds: 10
resources:
  cpu: 0.5
  memory: 512Mi
`;

const emptyDraft = (project) => ({
  project_id: project?.id || '',
  branch: project?.branch || 'main',
  environment_id: '',
  commit_message: '',
  trigger: 'manual',
  simulate_failure: false,
});

export default function Deployments() {
  const toast = useToast();
  const { projects, project } = useApp();
  const [projectFilter, setProjectFilter] = useState('');
  const [status, setStatus] = useState(() => query().status || '');
  const [search, setSearch] = useState('');
  const [page, setPage] = useState(1);
  const [open, setOpen] = useState(() => query().new === '1');

  const scope = projectFilter ? `&project_id=${encodeURIComponent(projectFilter)}` : '';
  const list = useApi(`deployments?page_size=200${scope}`);

  const rows = useMemo(
    () => (Array.isArray(list.data) ? list.data : list.data?.items || []),
    [list.data],
  );

  const filtered = useMemo(() => {
    const q = search.trim().toLowerCase();
    return rows.filter((d) => {
      if (status && d.status !== status) return false;
      if (!q) return true;
      return [d.commit_sha, d.commit_message, d.branch, d.project_name, d.author, d.region]
        .some((v) => String(v || '').toLowerCase().includes(q));
    });
  }, [rows, status, search]);

  const pages = Math.max(1, Math.ceil(filtered.length / PAGE_SIZE));
  const pageRows = filtered.slice((page - 1) * PAGE_SIZE, page * PAGE_SIZE);

  useEffect(() => { setPage(1); }, [status, search, projectFilter]);

  const counts = useMemo(() => rows.reduce((acc, d) => {
    acc[d.status] = (acc[d.status] || 0) + 1;
    return acc;
  }, {}), [rows]);

  const columns = [
    { key: 'status', header: 'Status', width: 132, render: (d) => <DeployPill status={d.status} /> },
    {
      key: 'commit',
      header: 'Commit',
      render: (d) => (
        <div style={{ minWidth: 0 }}>
          <div className="mono-sha">{(d.commit_sha || '').slice(0, 7) || '—'}</div>
          <div className="tiny faint truncate" style={{ maxWidth: 300 }}>
            {d.commit_message || 'no commit message'}
          </div>
        </div>
      ),
    },
    { key: 'branch', header: 'Branch', render: (d) => <Tag>{d.branch || 'main'}</Tag> },
    { key: 'project_name', header: 'Project', render: (d) => d.project_name || '—' },
    { key: 'sync', header: 'Sync', render: (d) => <SyncBadge state={d.sync_state} /> },
    {
      key: 'trigger',
      header: 'Trigger',
      render: (d) => (
        <span className="small dim">{String(d.trigger || 'manual').replace(/_/g, ' ')}</span>
      ),
    },
    {
      key: 'duration',
      header: 'Duration',
      render: (d) => (
        <span className="mono-sha">{d.duration_seconds ? `${d.duration_seconds}s` : '—'}</span>
      ),
    },
    {
      key: 'started_at',
      header: 'Started',
      render: (d) => (
        <span className="small dim nowrap" title={fmtDate(d.started_at)}>{fmtAgo(d.started_at)}</span>
      ),
    },
  ];

  const clearFilters = () => { setStatus(''); setSearch(''); setProjectFilter(''); };

  return (
    <>
      <PageHeader
        title="Deployments"
        subtitle="Every build this workspace has run — filter it, read it, re-run it."
        actions={(
          <>
            <button type="button" className="btn" onClick={list.reload}>Refresh</button>
            <button type="button" className="btn btn-primary" onClick={() => setOpen(true)}>
              New deployment
            </button>
          </>
        )}
      />

      <div className="filter-bar">
        <div className="field filter-grow">
          <input value={search} onChange={(e) => setSearch(e.target.value)}
            placeholder="Search commit, message, branch, author…" aria-label="Search deployments" />
        </div>
        <div className="field">
          <select value={status} onChange={(e) => setStatus(e.target.value)}
            aria-label="Filter by status">
            {STATUS_OPTIONS.map((o) => (
              <option key={o.value} value={o.value}>
                {o.label}{o.value && counts[o.value] ? ` (${counts[o.value]})` : ''}
              </option>
            ))}
          </select>
        </div>
        <div className="field">
          <select value={projectFilter} onChange={(e) => setProjectFilter(e.target.value)}
            aria-label="Filter by project">
            <option value="">All projects</option>
            {projects.map((p) => <option key={p.id} value={p.id}>{p.name}</option>)}
          </select>
        </div>
        <span className="small faint nowrap">{filtered.length} of {rows.length} runs</span>
        {(status || search || projectFilter) && (
          <button type="button" className="btn btn-sm btn-ghost" onClick={clearFilters}>
            Clear filters
          </button>
        )}
      </div>

      <Async
        loading={list.loading && !list.data}
        error={list.error}
        onRetry={list.reload}
        skeleton={<Skeleton rows={7} height={40} />}
        empty={rows.length ? null : (
          <EmptyState icon="▲" title="No deployments yet"
            message="Point CloudLaunch at a branch and it builds, deploys and health-checks it for you — keeping the last good release warm as a rollback target."
            action={(
              <button type="button" className="btn btn-primary" onClick={() => setOpen(true)}>
                Deploy your first commit
              </button>
            )} />
        )}
      >
        <DataTable
          columns={columns}
          rows={pageRows}
          onRowClick={(d) => navigate(`/app/deployments/${d.id}`)}
          empty={(
            <EmptyState icon="⌕" title="Nothing matches those filters"
              message="Widen the status filter or clear the search to see the rest of the history."
              action={(
                <button type="button" className="btn" onClick={clearFilters}>Clear filters</button>
              )} />
          )}
        />
        <Pagination page={page} pages={pages} onPage={setPage} />
      </Async>

      <NewDeploymentModal
        open={open}
        onClose={() => setOpen(false)}
        projects={projects}
        defaultProject={projects.find((p) => p.id === projectFilter) || project}
        onCreated={(dep) => {
          toast.success(`Deploying ${(dep.commit_sha || '').slice(0, 7)} on ${dep.branch || 'main'}`);
          list.reload();
          setOpen(false);
          navigate(`/app/deployments/${dep.id}`);
        }}
        onError={(msg) => toast.error(msg)}
      />
    </>
  );
}

/* ------------------------------------------------------------------ create */

function NewDeploymentModal({ open, onClose, projects, defaultProject, onCreated, onError }) {
  const [draft, setDraft] = useState(() => emptyDraft(defaultProject));
  const [errors, setErrors] = useState({});
  const [busy, setBusy] = useState(false);
  const [showManifest, setShowManifest] = useState(false);
  const [manifest, setManifest] = useState(MANIFEST_TEMPLATE);
  const [lint, setLint] = useState(null);
  const [linting, setLinting] = useState(false);

  // Re-seed the form each time the modal opens so it never shows a stale project.
  useEffect(() => {
    if (open) { setDraft(emptyDraft(defaultProject)); setErrors({}); setLint(null); }
  }, [open, defaultProject]);

  const selected = projects.find((p) => p.id === draft.project_id) || null;
  const envs = useApi(
    open && draft.project_id ? `environments?project_id=${encodeURIComponent(draft.project_id)}` : null,
    { skip: !open || !draft.project_id },
  );
  const envItems = Array.isArray(envs.data) ? envs.data : envs.data?.items || [];

  const patch = (changes) => setDraft((d) => ({ ...d, ...changes }));

  // Lint findings become tutor-grade alerts with real severity.
  const lintAlerts = useMemo(() => {
    if (!lint) return [];
    const map = (arr, severity) => (arr || []).map((f, i) => ({
      id: `lint-${severity}-${f.code || i}`,
      title: `${String(f.code || severity).replace(/_/g, ' ')}${f.line ? ` · line ${f.line}` : ''}`,
      message: [f.message, f.suggestion].filter(Boolean).join(' '),
      severity,
    }));
    return [
      ...map(lint.errors, 'error'),
      ...map(lint.warnings, 'warning'),
      ...map(lint.suggestions, 'info'),
    ];
  }, [lint]);

  const runLint = async () => {
    setLinting(true);
    try {
      setLint(await api('deployments/validate-config', {
        method: 'POST',
        body: { content: manifest, format: 'auto', project_id: draft.project_id || '' },
      }));
    } catch (err) {
      onError(err.message || 'Could not lint that manifest');
    } finally {
      setLinting(false);
    }
  };

  const submit = async () => {
    const next = {};
    if (!draft.project_id) next.project_id = 'Pick the project you are deploying.';
    if (!String(draft.branch || '').trim()) next.branch = 'A branch is required — usually main.';
    setErrors(next);
    if (Object.keys(next).length) return;

    setBusy(true);
    try {
      const dep = await api('deployments', {
        method: 'POST',
        body: {
          project_id: draft.project_id,
          branch: draft.branch.trim(),
          commit_message: draft.commit_message.trim(),
          environment_id: draft.environment_id || '',
          trigger: draft.trigger,
          simulate_failure: !!draft.simulate_failure,
        },
      });
      onCreated(dep);
    } catch (err) {
      onError(err.message || 'The deployment could not be queued');
    } finally {
      setBusy(false);
    }
  };

  return (
    <Modal
      open={open}
      wide
      title="New deployment"
      onClose={busy ? undefined : onClose}
      footer={(
        <>
          <button type="button" className="btn" onClick={onClose} disabled={busy}>Cancel</button>
          <button type="button" className="btn btn-primary" onClick={submit}
            disabled={busy || !projects.length}>
            {busy ? 'Queuing…' : 'Deploy'}
          </button>
        </>
      )}
    >
      {!projects.length ? (
        <EmptyState icon="◈" title="No project to deploy"
          message="Connect a repository in onboarding first — a deployment always belongs to a project."
          action={(
            <button type="button" className="btn btn-primary"
              onClick={() => navigate('/app/onboarding')}>
              Connect a repository
            </button>
          )} />
      ) : (
        <>
          <div className="grid grid-2">
            <SelectField
              label="Project"
              value={draft.project_id}
              error={errors.project_id}
              options={[{ value: '', label: 'Choose a project…' },
                ...projects.map((p) => ({ value: p.id, label: p.name }))]}
              onChange={(e) => patch({
                project_id: e.target.value,
                branch: projects.find((p) => p.id === e.target.value)?.branch || 'main',
                environment_id: '',
              })}
            />
            <TextField
              label="Repository"
              value={selected?.repo_url || ''}
              readOnly
              placeholder="Connect a repo in onboarding"
              hint="Read-only — the repo belongs to the project."
            />
          </div>

          <div className="grid grid-2">
            <TextField
              label={(
                <span className="field-label-row">
                  Branch
                  <TutorSuggestions variant="tooltip" context="deployment_config" field="branch" />
                </span>
              )}
              value={draft.branch}
              error={errors.branch}
              placeholder="main"
              hint="The branch head is resolved to a commit when the build starts."
              onChange={(e) => patch({ branch: e.target.value })}
            />
            <SelectField
              label={(
                <span className="field-label-row">
                  Environment
                  <TutorSuggestions variant="tooltip" context="deployment_config" field="environment" />
                </span>
              )}
              value={draft.environment_id}
              hint={envs.loading ? 'Loading environments…'
                : envItems.length ? 'Its runtime, secrets and version are pinned into this run.'
                  : 'None configured — the project default is used.'}
              options={[{ value: '', label: 'Project default' },
                ...envItems.map((e) => {
                  const runtime = e.runtime_label || e.base_runtime_id || e.runtime;
                  return {
                    value: e.id,
                    label: `${e.name || 'environment'}${runtime ? ` · ${runtime}` : ''}`,
                  };
                })]}
              onChange={(e) => patch({ environment_id: e.target.value })}
            />
          </div>

          <div className="grid grid-2">
            <SelectField
              label="Region"
              value={selected?.region || REGIONS[0]}
              disabled
              options={REGIONS}
              hint="Inherited from the project — change it in project settings before deploying."
              onChange={() => {}}
            />
            <SelectField
              label="Trigger"
              value={draft.trigger}
              options={TRIGGER_OPTIONS}
              hint="Recorded on the run so the audit trail explains why it happened."
              onChange={(e) => patch({ trigger: e.target.value })}
            />
          </div>

          <TextField
            label="Commit message (optional)"
            value={draft.commit_message}
            placeholder="fix: pin the node runtime"
            hint="Left blank, CloudLaunch reads it from the resolved commit."
            onChange={(e) => patch({ commit_message: e.target.value })}
          />

          <div className="between mb-2">
            <div>
              <div className="small bold">Simulate a failing build</div>
              <div className="tiny dim">
                Runs the same pipeline but stops at the build phase — the fastest way to see
                retry, rollback and the tutor&apos;s error explanation end to end.
              </div>
            </div>
            <Toggle checked={!!draft.simulate_failure}
              onChange={(v) => patch({ simulate_failure: v })} />
          </div>

          <hr className="hr" />

          <div className="between mb-1">
            <div>
              <div className="small bold field-label-row">
                Pre-flight manifest lint
                <TutorSuggestions variant="tooltip" context="deployment_config" field="config" />
              </div>
              <div className="tiny dim">
                Optional. Linted here only — the manifest is not uploaded with this run.
              </div>
            </div>
            <button type="button" className="btn btn-sm" onClick={() => setShowManifest((s) => !s)}>
              {showManifest ? 'Hide editor' : 'Open editor'}
            </button>
          </div>

          {showManifest && (
            <>
              <CodeEditor
                value={manifest}
                onChange={setManifest}
                language="yaml"
                filename="cloudlaunch.yaml"
                minHeight={180}
                actions={(
                  <button type="button" className="btn btn-sm" onClick={runLint} disabled={linting}>
                    {linting ? 'Linting…' : 'Validate'}
                  </button>
                )}
              />
              {lint && (
                <div className="mt-1">
                  <Banner tone={lint.valid ? 'success' : 'error'}
                    title={lint.valid ? 'Manifest looks deployable' : 'Manifest has blocking errors'}>
                    {lint.summary || `Config score ${lint.score ?? '—'}/100.`}
                  </Banner>
                </div>
              )}
            </>
          )}

          <TutorSuggestions
            className="mt-2"
            context="deployment_config"
            heading="Tutor · deployment config"
            alerts={lintAlerts}
            max={5}
          />
        </>
      )}
    </Modal>
  );
}
