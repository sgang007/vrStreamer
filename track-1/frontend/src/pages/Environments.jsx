// Environments — every runtime configuration a project can deploy onto, plus the starter
// template gallery and the "new environment" flow. Rows link into EnvironmentDetail.
import { useMemo, useState } from 'react';
import { api } from '../lib/api.js';
import { useApi, useApp } from '../lib/hooks.jsx';
import { Link, navigate } from '../lib/router.jsx';
import {
  Async, Banner, Card, DataTable, EmptyState, Modal, PageHeader, SelectField, Skeleton, Stat,
  StatusPill, Tabs, Tag, TextField, fmtAgo, useToast,
} from '../lib/ui.jsx';

const MONO = { fontFamily: 'var(--mono)', fontSize: 13 };
const CONFIG_TONE = { in_sync: 'green', out_of_sync: 'amber', not_synced: 'gray' };

const errText = (err, fallback) => {
  const message = String(err?.message || '');
  return !message || message === '[object Object]' ? fallback : message;
};

const blank = { name: '', template_id: '', base_runtime_id: '', status: 'active', error: '' };

export default function Environments() {
  const toast = useToast();
  const { project, loading: projectsLoading } = useApp();
  const projectId = project?.id || '';

  const envs = useApi(`environments?project_id=${projectId}`, { skip: !projectId });
  const templates = useApi('environment-templates');
  const runtimes = useApi('runtimes');

  const [tab, setTab] = useState('all');
  const [form, setForm] = useState(null);
  const [busy, setBusy] = useState(false);

  const rows = useMemo(
    () => (Array.isArray(envs.data) ? envs.data : envs.data?.items || []),
    [envs.data],
  );
  const templateRows = Array.isArray(templates.data) ? templates.data : templates.data?.items || [];
  const runtimeRows = Array.isArray(runtimes.data) ? runtimes.data : runtimes.data?.items || [];
  const shown = tab === 'all' ? rows : rows.filter((e) => (e.status || 'active') === tab);

  const openForm = (templateId = '') => {
    const template = templateRows.find((t) => t.id === templateId);
    setForm({
      ...blank,
      template_id: templateId,
      name: template ? `${template.name.toLowerCase().replace(/\s+/g, '-')}-staging` : '',
      base_runtime_id: template?.base_runtime_id || '',
    });
  };

  const pickTemplate = (templateId) => {
    const template = templateRows.find((t) => t.id === templateId);
    setForm((f) => ({
      ...f,
      template_id: templateId,
      base_runtime_id: template?.base_runtime_id || f.base_runtime_id,
      error: '',
    }));
  };

  const create = async () => {
    if (!form.name.trim()) {
      setForm((f) => ({ ...f, error: 'Give the environment a name, e.g. staging.' }));
      return;
    }
    setBusy(true);
    try {
      const res = await api('environments', {
        method: 'POST',
        body: {
          project_id: projectId,
          name: form.name.trim(),
          template_id: form.template_id,
          base_runtime_id: form.base_runtime_id,
          status: form.status,
        },
      });
      setForm(null);
      envs.reload();
      toast.success(`${res.name} created on ${res.runtime_label || res.base_runtime_id}`);
      navigate(`/app/environments/${res.id}`);
    } catch (err) {
      const message = errText(
        err, 'The configuration failed validation — pick a base runtime and try again.',
      );
      setForm((f) => ({ ...f, error: message }));
      toast.error(message);
    } finally {
      setBusy(false);
    }
  };

  const columns = [
    {
      key: 'name',
      header: 'Environment',
      render: (env) => (
        <div style={{ minWidth: 0 }}>
          <div className="small bold truncate">{env.name}</div>
          <div className="tiny faint truncate" style={MONO}>
            {env.base_runtime_id || 'no runtime'} · {env.service_type || 'container'}
          </div>
        </div>
      ),
    },
    {
      key: 'status',
      header: 'Status',
      width: 120,
      render: (env) => <StatusPill status={env.status || 'draft'} />,
    },
    {
      key: 'runtime_label',
      header: 'Runtime',
      width: 170,
      render: (env) => <span className="small">{env.runtime_label || '—'}</span>,
    },
    {
      key: 'region',
      header: 'Region',
      width: 140,
      render: () => <span className="small dim" style={MONO}>{project?.region || 'us-east-1'}</span>,
    },
    {
      key: 'config_status',
      header: 'Config',
      width: 150,
      render: (env) => (
        <StatusPill status={env.config_status} tone={CONFIG_TONE[env.config_status] || 'gray'}
          label={(env.config_status || 'not_synced').replace(/_/g, ' ')} />
      ),
    },
    {
      key: 'library_count',
      header: 'Contents',
      width: 160,
      render: (env) => (
        <span className="tiny faint">
          {env.library_count || 0} lib · {env.env_var_count || 0} var · {env.secret_count || 0} secret
        </span>
      ),
    },
    {
      key: 'updated_at',
      header: 'Updated',
      width: 110,
      render: (env) => <span className="small dim">{fmtAgo(env.updated_at || env.created_at)}</span>,
    },
  ];

  if (!projectsLoading && !project) {
    return (
      <>
        <PageHeader title="Environments" subtitle="Runtime configurations are scoped to a project." />
        <Card>
          <EmptyState icon="❏" title="No project selected"
            message="Environments belong to a project. Create or pick one to configure a runtime."
            action={(
              <button type="button" className="btn btn-primary" onClick={() => navigate('/app')}>
                Go to the dashboard
              </button>
            )} />
        </Card>
      </>
    );
  }

  return (
    <>
      <PageHeader title="Environments" crumb={project?.name}
        subtitle="Base runtime, dependencies and variables — versioned, validated and reproducible."
        actions={(
          <>
            <button type="button" className="btn" onClick={envs.reload}>Refresh</button>
            <button type="button" className="btn btn-primary" onClick={() => openForm()}>
              New environment
            </button>
          </>
        )} />

      <div className="grid grid-4 mb-2">
        <Stat label="Environments" value={rows.length} />
        <Stat label="Active" tone="ok" value={rows.filter((e) => e.status === 'active').length} />
        <Stat label="Out of sync" tone="warn"
          value={rows.filter((e) => e.config_status !== 'in_sync').length} />
        <Stat label="Secrets stored"
          value={rows.reduce((sum, e) => sum + (e.secret_count || 0), 0)} />
      </div>

      <Card title="Configured environments"
        subtitle={`${project?.name || 'This project'} · region ${project?.region || 'us-east-1'}`}
        actions={(
          <Tabs value={tab} onChange={setTab}
            tabs={[
              { key: 'all', label: 'All', count: rows.length },
              { key: 'active', label: 'Active', count: rows.filter((e) => e.status === 'active').length },
              { key: 'draft', label: 'Draft', count: rows.filter((e) => e.status === 'draft').length },
              { key: 'archived', label: 'Archived', count: rows.filter((e) => e.status === 'archived').length },
            ]} />
        )}>
        <Async loading={envs.loading || projectsLoading} error={envs.error} onRetry={envs.reload}
          skeleton={<Skeleton rows={5} height={44} />}>
          <DataTable columns={columns} rows={shown}
            onRowClick={(env) => navigate(`/app/environments/${env.id}`)}
            empty={(
              <EmptyState icon="❏"
                title={rows.length ? 'Nothing matches this filter' : 'No environments yet'}
                message={rows.length
                  ? 'Switch back to “All” to see every environment on this project.'
                  : 'An environment pins the runtime, dependencies and variables a deploy runs on. Start from a template or build one from scratch.'}
                action={(
                  <button type="button" className="btn btn-primary" onClick={() => openForm()}>
                    New environment
                  </button>
                )} />
            )} />
        </Async>
      </Card>

      <Card className="mt-2" title="Start from a template"
        subtitle="Opinionated runtime + library sets, ready to fork into your project.">
        <Async loading={templates.loading} error={templates.error} onRetry={templates.reload}
          skeleton={<Skeleton rows={3} height={60} />}
          empty={templateRows.length ? null : (
            <EmptyState icon="◫" title="No templates published"
              message="The template catalogue is empty — build an environment from a base runtime instead."
              action={(
                <button type="button" className="btn btn-primary" onClick={() => openForm()}>
                  Build from scratch
                </button>
              )} />
          )}>
          <div className="grid grid-3">
            {templateRows.slice(0, 6).map((template) => (
              <div className="card card-tight" key={template.id}>
                <div className="row row-wrap" style={{ gap: 8 }}>
                  <span className="bold small">
                    {template.icon ? `${template.icon} ` : ''}{template.name}
                  </span>
                  <Tag>{template.language}</Tag>
                </div>
                <p className="small dim mt-1">{template.description}</p>
                <div className="row row-wrap mt-1" style={{ gap: 6 }}>
                  <Tag>{template.base_runtime_id}</Tag>
                  <Tag>{(template.libraries || []).length} librar(ies)</Tag>
                </div>
                <button type="button" className="btn btn-sm btn-block mt-2"
                  onClick={() => openForm(template.id)}>
                  Use this template
                </button>
              </div>
            ))}
          </div>
        </Async>
      </Card>

      <Modal open={!!form} title="New environment" onClose={() => setForm(null)}
        footer={(
          <>
            <button type="button" className="btn" onClick={() => setForm(null)} disabled={busy}>
              Cancel
            </button>
            <button type="button" className="btn btn-primary" onClick={create} disabled={busy}>
              {busy ? 'Creating…' : 'Create environment'}
            </button>
          </>
        )}>
        {form?.error && <Banner tone="error" title="Creation rejected">{form.error}</Banner>}
        <TextField label="Name" value={form?.name || ''} placeholder="staging" autoComplete="off"
          hint="Unique within the project — staging, production, preview."
          onChange={(e) => setForm((f) => ({ ...f, name: e.target.value, error: '' }))} />
        <SelectField label="Template" value={form?.template_id || ''}
          hint="Optional — pre-fills the runtime, libraries and variables."
          options={[
            { value: '', label: 'No template — configure manually' },
            ...templateRows.map((t) => ({ value: t.id, label: `${t.name} · ${t.language}` })),
          ]}
          onChange={(e) => pickTemplate(e.target.value)} />
        <SelectField label="Base runtime" value={form?.base_runtime_id || ''}
          hint="The image every build starts from. Required unless a template supplies one."
          options={[
            { value: '', label: 'Select a runtime…' },
            ...runtimeRows.map((r) => ({
              value: r.id,
              label: `${r.label}${r.recommended ? ' — recommended' : ''}${r.is_eol ? ' (EOL)' : ''}`,
            })),
          ]}
          onChange={(e) => setForm((f) => ({ ...f, base_runtime_id: e.target.value, error: '' }))} />
        <SelectField label="Status" value={form?.status || 'active'}
          options={[
            { value: 'active', label: 'Active — deployable' },
            { value: 'draft', label: 'Draft — not deployable yet' },
          ]}
          onChange={(e) => setForm((f) => ({ ...f, status: e.target.value }))} />
        <p className="tiny faint mt-1">
          Build and start commands are pre-filled from the runtime, then validated before the
          environment is saved. Refine everything in the configuration tab.
        </p>
      </Modal>

      <div className="small faint mt-2">
        Looking for release history? <Link to="/app/deployments">Deployments</Link> shows which
        environment version each release shipped.
      </div>
    </>
  );
}
