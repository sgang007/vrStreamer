// Integrations — connected tools for the active project, the plugin catalogue they come
// from, and the public roadmap.
//
// Everything on this screen is project-scoped: integrations belong to a project, and the
// backend enforces editor/admin on every write, so failures are surfaced as toasts with
// the API's own message rather than being swallowed.
import { useEffect, useMemo, useState } from 'react';
import { api } from '../lib/api.js';
import { useApi, useApp } from '../lib/hooks.jsx';
import { navigate } from '../lib/router.jsx';
import ContextualHelpPanel from '../components/ContextualHelpPanel.jsx';
import HelpTip from '../components/HelpTip.jsx';
import IntegrationRoadmap from '../components/IntegrationRoadmap.jsx';
import {
  Async, Banner, Card, ConfirmModal, EmptyState, LogFeed, Modal, PageHeader, SelectField,
  Skeleton, Stat, StatusPill, Tabs, Tag, TextField, Toggle, fmtDate, useToast,
} from '../lib/ui.jsx';

const AUTH_METHODS = [
  { value: 'api_key', label: 'API key' },
  { value: 'oauth', label: 'OAuth' },
  { value: 'webhook', label: 'Webhook' },
];

const PLUGIN_TYPES = ['ci_cd', 'chatops', 'monitoring', 'security', 'vcs', 'ide'];
const pretty = (s) => String(s || '').replace(/_/g, ' ');
const MASKED = '••••••••';

/* ------------------------------------------------------------------ config form */

const fieldsOf = (plugin) => plugin?.config_schema?.fields || [];

function initialValues(fields, config = {}) {
  const out = {};
  fields.forEach((f) => {
    const current = config[f.name];
    if (f.type === 'boolean') out[f.name] = current === true;
    // Secrets come back redacted — never post the mask back, ask for the value again.
    else if (f.type === 'password') out[f.name] = '';
    else out[f.name] = current == null || current === MASKED ? '' : String(current);
  });
  return out;
}

function validate(fields, values) {
  const errors = {};
  fields.forEach((f) => {
    const raw = values[f.name];
    const empty = raw === '' || raw == null;
    if (f.required && f.type !== 'boolean' && empty) {
      errors[f.name] = `${f.label || f.name} is required by this plugin.`;
      return;
    }
    if (empty) return;
    if (f.type === 'number' && Number.isNaN(Number(raw))) {
      errors[f.name] = 'Enter a number.';
    }
    if (f.type === 'url' && !/^https?:\/\//i.test(String(raw))) {
      errors[f.name] = 'Must start with http:// or https://';
    }
    if (f.type === 'select' && (f.options || []).length
      && !(f.options || []).map(String).includes(String(raw))) {
      errors[f.name] = `Choose one of ${(f.options || []).join(', ')}.`;
    }
  });
  return errors;
}

function toPayload(fields, values) {
  const config = {};
  fields.forEach((f) => {
    const raw = values[f.name];
    if (f.type === 'boolean') { config[f.name] = !!raw; return; }
    if (raw === '' || raw == null) return;
    config[f.name] = f.type === 'number' ? Number(raw) : raw;
  });
  return config;
}

function ConfigModal({ open, plugin, integration, projectId, onClose, onSaved }) {
  const toast = useToast();
  const creating = !integration;
  const fields = useMemo(() => fieldsOf(plugin), [plugin]);
  const [values, setValues] = useState({});
  const [errors, setErrors] = useState({});
  const [name, setName] = useState('');
  const [account, setAccount] = useState('');
  const [authMethod, setAuthMethod] = useState('api_key');
  const [busy, setBusy] = useState(false);
  const [apiError, setApiError] = useState('');

  useEffect(() => {
    if (!open) return;
    setValues(initialValues(fields, integration?.config));
    setErrors({});
    setApiError('');
    setName(integration?.name || plugin?.name || '');
    setAccount(integration?.account || '');
    setAuthMethod(integration?.auth_method || 'api_key');
  }, [open, fields, integration, plugin]);

  const set = (key, value) => {
    setValues((v) => ({ ...v, [key]: value }));
    setErrors((e) => ({ ...e, [key]: '' }));
  };

  const submit = async () => {
    const found = validate(fields, values);
    if (!name.trim()) found.__name = 'Give this integration a name.';
    setErrors(found);
    if (Object.keys(found).length) return;

    setBusy(true);
    setApiError('');
    try {
      const config = toPayload(fields, values);
      const saved = creating
        ? await api('integrations', {
          method: 'POST',
          body: {
            project_id: projectId,
            plugin_id: plugin.id,
            name: name.trim(),
            auth_method: authMethod,
            account: account.trim(),
            config,
          },
        })
        : await api(`integrations/${integration.id}/configure`, {
          method: 'POST', body: { config },
        });
      toast.success(creating ? `${saved.name} connected` : `${saved.name} reconfigured`);
      onSaved?.(saved);
      onClose();
    } catch (err) {
      setApiError(err.message || 'The API rejected this configuration');
      toast.error(err.message || 'Configuration rejected');
    } finally {
      setBusy(false);
    }
  };

  return (
    <Modal open={open} wide
      title={creating ? `Connect ${plugin?.name || 'a plugin'}` : `Configure ${integration?.name}`}
      onClose={onClose}
      footer={(
        <>
          <button type="button" className="btn" onClick={onClose} disabled={busy}>Cancel</button>
          <button type="button" className="btn btn-primary" onClick={submit} disabled={busy}>
            {busy ? 'Saving…' : creating ? 'Connect' : 'Save configuration'}
          </button>
        </>
      )}>
      {apiError && <Banner tone="error" title="Configuration rejected">{apiError}</Banner>}

      {creating && (
        <div className="grid grid-2">
          <TextField label="Integration name" value={name} error={errors.__name}
            placeholder={plugin?.name} hint="Shown across deployments and the audit trail."
            onChange={(e) => { setName(e.target.value); setErrors((x) => ({ ...x, __name: '' })); }} />
          <SelectField label="Authentication" value={authMethod} options={AUTH_METHODS}
            hint="How CloudLaunch talks to the tool."
            onChange={(e) => setAuthMethod(e.target.value)} />
          <TextField label="Account or workspace" value={account} placeholder="acme-inc"
            hint="Optional — recorded so you can tell two installs apart."
            onChange={(e) => setAccount(e.target.value)} />
        </div>
      )}

      {!fields.length && (
        <Banner tone="info" title="No configuration needed">
          This plugin declares no config fields — connecting it is enough.
        </Banner>
      )}

      {fields.map((f) => {
        const key = f.name;
        const label = `${f.label || f.name}${f.required ? ' *' : ''}`;
        if (f.type === 'boolean') {
          return (
            <div className="field" key={key}>
              <label htmlFor={`cfg-${key}`}>{f.label || f.name}</label>
              <Toggle checked={!!values[key]} label={values[key] ? 'Enabled' : 'Disabled'}
                onChange={(next) => set(key, next)} />
            </div>
          );
        }
        if (f.type === 'select') {
          return (
            <SelectField key={key} label={label} value={values[key] || ''} error={errors[key]}
              options={['', ...(f.options || [])].map((o) => ({
                value: o, label: o || 'Choose…',
              }))}
              onChange={(e) => set(key, e.target.value)} />
          );
        }
        if (f.type === 'textarea') {
          return (
            <div className="field" key={key}>
              <label htmlFor={`cfg-${key}`}>{label}</label>
              <textarea id={`cfg-${key}`} value={values[key] || ''} rows={4}
                placeholder={f.placeholder || ''} onChange={(e) => set(key, e.target.value)} />
              {errors[key] && <div className="err">{errors[key]}</div>}
            </div>
          );
        }
        return (
          <TextField key={key} label={label} value={values[key] ?? ''} error={errors[key]}
            type={f.type === 'password' ? 'password' : f.type === 'number' ? 'number' : 'text'}
            placeholder={f.placeholder || ''} autoComplete="off"
            hint={f.type === 'password' && !creating
              ? 'Stored secrets are redacted — re-enter the value to keep it set.'
              : undefined}
            onChange={(e) => set(key, e.target.value)} />
        );
      })}
    </Modal>
  );
}

/* ------------------------------------------------------------------ logs drawer */

function LogsModal({ integration, onClose }) {
  const logs = useApi(integration ? `integrations/${integration.id}/logs?limit=50` : null,
    { skip: !integration });
  const rows = Array.isArray(logs.data) ? logs.data : logs.data?.items || [];
  const lines = rows.map((r) => ({
    id: r.id,
    timestamp: r.timestamp,
    level: r.status === 'success' ? 'success' : 'error',
    message: `${r.detail || r.error || r.status}${r.items_synced ? ` · ${r.items_synced} item(s)` : ''}`,
  }));

  return (
    <Modal open={!!integration} wide title={`${integration?.name || ''} — sync log`}
      onClose={onClose}
      footer={<button type="button" className="btn" onClick={onClose}>Close</button>}>
      <Async loading={logs.loading} error={logs.error} onRetry={logs.reload}
        skeleton={<Skeleton rows={6} height={16} />}
        empty={rows.length ? null : (
          <EmptyState icon="☰" title="No syncs recorded"
            message="Run a sync from the integration card and every attempt lands here."
            action={<button type="button" className="btn btn-primary" onClick={onClose}>Back to integrations</button>} />
        )}>
        <div className="row row-wrap mb-1" style={{ gap: 8 }}>
          <Tag>{rows.length} entries</Tag>
          <Tag>{rows.filter((r) => r.status === 'success').length} succeeded</Tag>
          <Tag>{rows.filter((r) => r.status !== 'success').length} failed</Tag>
        </div>
        <LogFeed lines={lines} />
      </Async>
    </Modal>
  );
}

/* ------------------------------------------------------------------ page */

export default function Integrations() {
  const toast = useToast();
  const { project, projects, loading: projectsLoading, user } = useApp();
  const projectId = project?.id || '';

  const [tab, setTab] = useState('connected');
  const [typeFilter, setTypeFilter] = useState('');
  const [configuring, setConfiguring] = useState(null); // { plugin, integration }
  const [logsFor, setLogsFor] = useState(null);
  const [removing, setRemoving] = useState(null);
  const [busyId, setBusyId] = useState('');
  const [tests, setTests] = useState({});               // integration id -> test result

  const integrations = useApi(projectId ? `integrations?project_id=${projectId}` : null,
    { skip: !projectId });
  const status = useApi(projectId ? `integrations/status?project_id=${projectId}` : null,
    { skip: !projectId });
  const plugins = useApi('plugins');

  const rows = useMemo(
    () => (Array.isArray(integrations.data) ? integrations.data : integrations.data?.items || []),
    [integrations.data],
  );
  const pluginRows = useMemo(
    () => (Array.isArray(plugins.data) ? plugins.data : plugins.data?.items || []),
    [plugins.data],
  );
  const visiblePlugins = pluginRows.filter((p) => !typeFilter || p.type === typeFilter);
  const summary = status.data || {};

  const refresh = () => { integrations.reload(); status.reload(); };

  const toggle = async (row, enabled) => {
    setBusyId(row.id);
    try {
      await api(`integrations/${row.id}/toggle`, { method: 'POST', body: { enabled } });
      toast.success(`${row.name} ${enabled ? 'enabled' : 'disabled'}`);
      refresh();
    } catch (err) {
      toast.error(err.message || 'Toggle failed');
    } finally {
      setBusyId('');
    }
  };

  const test = async (row) => {
    setBusyId(row.id);
    try {
      const res = await api(`integrations/${row.id}/test`, { method: 'POST' });
      setTests((t) => ({ ...t, [row.id]: res }));
      if (res.ok) toast.success(`${row.name}: ${res.message} (${res.latency_ms}ms)`);
      else toast.error(`${row.name}: ${res.message}`);
      refresh();
    } catch (err) {
      toast.error(err.message || 'Connection test failed');
    } finally {
      setBusyId('');
    }
  };

  const sync = async (row) => {
    setBusyId(row.id);
    try {
      const res = await api(`integrations/${row.id}/sync`, { method: 'POST' });
      if (res.status === 'success') toast.success(`${row.name}: ${res.detail || 'sync complete'}`);
      else toast.error(`${row.name}: ${res.error || 'sync failed'}`);
      refresh();
    } catch (err) {
      toast.error(err.message || 'Sync failed');
    } finally {
      setBusyId('');
    }
  };

  const disconnect = async () => {
    const row = removing;
    setBusyId(row.id);
    try {
      await api(`integrations/${row.id}`, { method: 'DELETE' });
      toast.success(`${row.name} disconnected`);
      setRemoving(null);
      refresh();
    } catch (err) {
      toast.error(err.message || 'Disconnect failed');
      setRemoving(null);
    } finally {
      setBusyId('');
    }
  };

  const connectPlugin = (plugin) => {
    if (!projectId) {
      toast.error('Pick a project first — integrations belong to a project.');
      return;
    }
    setConfiguring({ plugin, integration: null });
  };

  if (!projectsLoading && !project) {
    return (
      <>
        <PageHeader title="Integrations"
          subtitle="Connect CI, chat, monitoring and security tools to a project." />
        <Card>
          <EmptyState icon="⚯" title={projects.length ? 'No project selected' : 'No projects yet'}
            message="Integrations are wired per project. Create or pick one, then connect a plugin."
            action={(
              <button type="button" className="btn btn-primary" onClick={() => navigate('/app')}>
                Go to the dashboard
              </button>
            )} />
        </Card>
        <IntegrationRoadmap className="mt-2" />
      </>
    );
  }

  const tabs = [
    { key: 'connected', label: 'Connected', count: rows.length },
    { key: 'catalogue', label: 'Plugin manager', count: pluginRows.length },
    { key: 'roadmap', label: 'Roadmap' },
  ];

  return (
    <>
      <PageHeader title="Integrations" crumb={project?.name}
        subtitle="Every connected tool, the plugin catalogue behind it, and what is coming next."
        actions={(
          <>
            <HelpTip contextKey="git" label="How integrations work" />
            <button type="button" className="btn" onClick={refresh}>Refresh</button>
            <button type="button" className="btn btn-primary" onClick={() => setTab('catalogue')}>
              Connect a tool
            </button>
          </>
        )} />

      <div className="grid grid-4 mb-2">
        <Stat label="Connected" value={summary.connected ?? 0} tone="ok" />
        <Stat label="Errored" value={summary.errored ?? 0}
          tone={summary.errored ? 'bad' : ''} />
        <Stat label="Disabled" value={summary.disconnected ?? 0} />
        <Stat label="Last sync"
          value={summary.last_sync_at ? fmtDate(summary.last_sync_at) : '—'}
          delta={`${summary.total ?? 0} total installs`} />
      </div>

      <Tabs tabs={tabs} value={tab} onChange={setTab} />

      {tab === 'connected' && (
        <Async loading={integrations.loading} error={integrations.error} onRetry={refresh}
          skeleton={<Skeleton rows={4} height={90} />}
          empty={rows.length ? null : (
            <Card>
              <EmptyState icon="⚯" title="No tools connected to this project"
                message="Connect GitHub Actions, Slack, Sentry or any other plugin and CloudLaunch will drive it on every deploy."
                action={(
                  <button type="button" className="btn btn-primary"
                    onClick={() => setTab('catalogue')}>Browse the plugin catalogue</button>
                )} />
            </Card>
          )}>
          <div className="grid grid-2">
            {rows.map((row) => (
              <IntegrationCard key={row.id} row={row} busy={busyId === row.id}
                test={tests[row.id]}
                onToggle={(next) => toggle(row, next)}
                onTest={() => test(row)}
                onSync={() => sync(row)}
                onLogs={() => setLogsFor(row)}
                onConfigure={() => setConfiguring({
                  plugin: pluginRows.find((p) => p.id === row.plugin_id) || row.plugin,
                  integration: row,
                })}
                onDisconnect={() => setRemoving(row)} />
            ))}
          </div>
        </Async>
      )}

      {tab === 'catalogue' && (
        <Card title="Plugin manager"
          subtitle="The catalogue every integration is instantiated from."
          actions={(
            <select value={typeFilter} style={{ width: 190 }} aria-label="Plugin type"
              onChange={(e) => setTypeFilter(e.target.value)}>
              <option value="">All types</option>
              {PLUGIN_TYPES.map((t) => <option key={t} value={t}>{pretty(t)}</option>)}
            </select>
          )}>
          <Async loading={plugins.loading} error={plugins.error} onRetry={plugins.reload}
            skeleton={<Skeleton rows={4} height={70} />}
            empty={visiblePlugins.length ? null : (
              <EmptyState icon="⧉" title="No plugins in the registry"
                message={pluginRows.length
                  ? 'No plugin matches that type. Clear the filter to see the whole catalogue.'
                  : 'The plugin registry is empty — a platform admin has to register one first.'}
                action={(
                  <button type="button" className="btn btn-primary"
                    onClick={() => setTypeFilter('')}>Show all plugins</button>
                )} />
            )}>
            <div className="grid grid-3">
              {visiblePlugins.map((p) => {
                const installed = rows.filter((r) => r.plugin_id === p.id).length;
                return (
                  <div className="card card-tight" key={p.id}
                    style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
                    <div className="between" style={{ alignItems: 'flex-start' }}>
                      <div style={{ minWidth: 0 }}>
                        <div className="bold small truncate">{p.name}</div>
                        <div className="tiny faint mono">
                          {p.vendor || 'community'} · v{p.version}
                        </div>
                      </div>
                      <StatusPill status={p.enabled ? 'enabled' : 'disabled'} />
                    </div>
                    <p className="small dim" style={{ flex: 1 }}>{p.description}</p>
                    <div className="row row-wrap" style={{ gap: 6 }}>
                      <Tag>{pretty(p.type)}</Tag>
                      {p.verified && <Tag>verified</Tag>}
                      <Tag>{p.install_count ?? 0} installs</Tag>
                      {installed > 0 && <Tag>{installed} here</Tag>}
                    </div>
                    <div className="between">
                      <span className="tiny faint truncate">
                        {(p.hooks || []).slice(0, 2).join(' · ') || 'no hooks declared'}
                      </span>
                      <button type="button" className="btn btn-sm btn-primary"
                        disabled={!p.enabled} onClick={() => connectPlugin(p)}>
                        {installed ? 'Add another' : 'Connect'}
                      </button>
                    </div>
                  </div>
                );
              })}
            </div>
          </Async>
        </Card>
      )}

      {tab === 'roadmap' && (
        <>
          <IntegrationRoadmap />
          <ContextualHelpPanel className="mt-2" contextKey="git"
            title="Connecting a source provider" />
        </>
      )}

      {user && !user.is_admin && !user.is_demo && tab === 'catalogue' && (
        <Banner tone="info" title="Registry is read-only for you">
          Registering or editing plugins is a platform-admin action. You can still connect any
          published plugin to a project where you hold deployer or admin.
        </Banner>
      )}

      <ConfigModal open={!!configuring} plugin={configuring?.plugin}
        integration={configuring?.integration} projectId={projectId}
        onClose={() => setConfiguring(null)}
        onSaved={() => { refresh(); setTab('connected'); }} />

      <LogsModal integration={logsFor} onClose={() => setLogsFor(null)} />

      <ConfirmModal open={!!removing} title="Disconnect integration?" tone="danger"
        busy={!!busyId} confirmLabel="Disconnect"
        message={removing
          ? `${removing.name} stops receiving deployment hooks immediately and its sync history is deleted. Project admin is required.`
          : ''}
        onConfirm={disconnect} onClose={() => setRemoving(null)} />
    </>
  );
}

/* ------------------------------------------------------------------ card */

function IntegrationCard({
  row, busy, test, onToggle, onTest, onSync, onLogs, onConfigure, onDisconnect,
}) {
  const plugin = row.plugin || {};
  const failing = row.status === 'error' || row.last_sync_status === 'failure';
  return (
    <Card tight className="col" style={{ gap: 10 }}>
      <div className="between" style={{ alignItems: 'flex-start', gap: 10 }}>
        <div style={{ minWidth: 0 }}>
          <div className="row" style={{ gap: 8 }}>
            <span className="bold truncate">{row.name}</span>
            {plugin.verified && <Tag>verified</Tag>}
          </div>
          <div className="tiny faint mono truncate">
            {plugin.name} · v{plugin.version || '—'} · {row.auth_method}
          </div>
        </div>
        <div className="row" style={{ gap: 8 }}>
          <StatusPill status={row.status} />
          <Toggle checked={!!row.enabled} disabled={busy}
            label={row.enabled ? 'on' : 'off'} onChange={onToggle} />
        </div>
      </div>

      <div className="row row-wrap" style={{ gap: 6 }}>
        <Tag>{pretty(row.type)}</Tag>
        {row.account && <Tag>{row.account}</Tag>}
        <Tag>{row.sync_count ?? 0} syncs</Tag>
        <span className="tiny faint">
          last sync {row.last_sync_at ? fmtDate(row.last_sync_at) : 'never'}
        </span>
      </div>

      {failing && (row.last_error || test?.message) && (
        <Banner tone="error" title="Connection problem">
          {row.last_error || test?.message}
        </Banner>
      )}
      {test && test.ok && (
        <Banner tone="success" title="Connection test passed">
          {test.message} · {test.latency_ms}ms
        </Banner>
      )}

      <div className="row row-wrap" style={{ gap: 8 }}>
        <button type="button" className="btn btn-sm" disabled={busy} onClick={onTest}>
          {busy ? 'Working…' : 'Test connection'}
        </button>
        <button type="button" className="btn btn-sm" disabled={busy} onClick={onSync}>Sync now</button>
        <button type="button" className="btn btn-sm" onClick={onConfigure}>Configure</button>
        <button type="button" className="btn btn-sm" onClick={onLogs}>Logs</button>
        <span className="spacer" />
        <button type="button" className="btn btn-sm btn-danger" onClick={onDisconnect}>
          Disconnect
        </button>
      </div>
    </Card>
  );
}
