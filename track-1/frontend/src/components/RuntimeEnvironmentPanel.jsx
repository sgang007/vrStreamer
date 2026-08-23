// Runtime configuration editor for one environment: base runtime selection, the dependency
// table (name + version) and the environment-variable table (key/value, secrets masked).
// Everything edits a local draft; `dirty` is a straight comparison against the server copy,
// so Save/Discard only light up when something actually changed. Saving PUTs the whole
// config back — the backend turns every accepted change into a new immutable version.
import { useMemo, useState } from 'react';
import { api } from '../lib/api.js';
import { useApi } from '../lib/hooks.jsx';
import {
  Async, Banner, Card, EmptyState, Field, SelectField, Skeleton, StatusPill, Tag, TextField,
  Toggle, Tooltip, fmtDate, useToast,
} from '../lib/ui.jsx';

const MONO = { fontFamily: 'var(--mono)', fontSize: 13 };
const MASK = '••••••••';
const RANK = { viewer: 1, editor: 2, deployer: 2, admin: 3 };
const canWrite = (role) => (RANK[role] || 0) >= RANK.editor;

const SEVERITY_TONE = { critical: 'red', warning: 'amber', info: 'cyan' };

const errText = (err, fallback) => {
  const message = String(err?.message || '');
  return !message || message === '[object Object]' ? fallback : message;
};

/** Pull the editable slice out of an environment document. */
const configOf = (env) => ({
  base_runtime_id: env?.base_runtime_id || '',
  build_command: env?.build_command || '',
  start_command: env?.start_command || '',
  libraries: (env?.libraries || []).map((l) => ({
    name: l.name || '', version: l.version || 'latest',
  })),
  env_vars: (env?.env_vars || []).map((v) => ({
    key: v.key || '', value: v.value || '', secret: !!v.secret, masked: !!v.masked,
  })),
});

/** Findings from the environment validator: {code, field, message, remediation, severity}. */
export function ConfigFindings({ report, emptyText = 'No findings.' }) {
  const rows = [...(report?.errors || []), ...(report?.warnings || []), ...(report?.info || [])];
  if (!rows.length) return <div className="small faint">{emptyText}</div>;
  return (
    <div>
      {rows.map((f) => (
        <div className="list-row" key={`${f.code}-${f.field}`} style={{ alignItems: 'flex-start' }}>
          <StatusPill status={f.severity} label={f.severity}
            tone={SEVERITY_TONE[f.severity] || 'gray'} />
          <div style={{ flex: 1, minWidth: 0 }}>
            <div className="small bold">{f.message}</div>
            <div className="tiny faint" style={MONO}>{f.code} · {f.field}</div>
            {f.remediation && (
              <div className="small dim mt-1">
                <span className="ok bold">Fix&nbsp;→&nbsp;</span>{f.remediation}
              </div>
            )}
          </div>
        </div>
      ))}
    </div>
  );
}

export default function RuntimeEnvironmentPanel({ envId, onSaved }) {
  const toast = useToast();
  const env = useApi(`environments/${envId}`, { skip: !envId });
  const runtimes = useApi('runtimes');
  const [edits, setEdits] = useState(null);
  const [summary, setSummary] = useState('');
  const [reveal, setReveal] = useState({});
  const [report, setReport] = useState(null);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState('');

  // The draft is the server copy until the developer touches something; clearing `edits`
  // (discard, or a successful save) snaps straight back to whatever the API last returned.
  const server = useMemo(() => (env.data ? configOf(env.data) : null), [env.data]);
  const draft = edits || server;
  const setDraft = setEdits;
  const dirty = !!edits && !!server && JSON.stringify(edits) !== JSON.stringify(server);
  const writable = canWrite(env.data?.role);
  const runtimeRows = Array.isArray(runtimes.data) ? runtimes.data : runtimes.data?.items || [];
  const runtimeVersions = useApi(
    `runtimes/versions?base_runtime_id=${encodeURIComponent(draft?.base_runtime_id || '')}`,
    { skip: !draft?.base_runtime_id },
  );
  const selectedRuntime = runtimeRows.find((r) => r.id === draft?.base_runtime_id);

  const patch = (fields) => setDraft((d) => ({ ...(d || server), ...fields }));
  const discard = () => { setDraft(null); setError(''); };
  const setLib = (index, fields) => patch({
    libraries: draft.libraries.map((l, i) => (i === index ? { ...l, ...fields } : l)),
  });
  const setVar = (index, fields) => patch({
    env_vars: draft.env_vars.map((v, i) => (i === index ? { ...v, ...fields } : v)),
  });

  const save = async () => {
    setSaving(true);
    setError('');
    try {
      const res = await api(`environments/${envId}`, {
        method: 'PUT',
        body: {
          base_runtime_id: draft.base_runtime_id,
          build_command: draft.build_command,
          start_command: draft.start_command,
          libraries: draft.libraries,
          env_vars: draft.env_vars.map(({ key, value, secret }) => ({ key, value, secret })),
          change_summary: summary.trim(),
        },
      });
      setReport(res.validation || null);
      setSummary('');
      setDraft(null);   // snap back onto the freshly-saved server copy
      env.reload();
      onSaved?.(res);
      toast.success(`Saved as ${res.version?.label || 'a new version'}`);
    } catch (err) {
      const message = errText(err, 'Validation blocked the save — fix the findings below.');
      setError(message);
      toast.error(message);
    } finally {
      setSaving(false);
    }
  };

  const validateSaved = async () => {
    try {
      const res = await api(`environments/${envId}/validate`, { method: 'POST' });
      setReport(res);
      toast[res.valid ? 'success' : 'warning'](res.valid
        ? 'Saved configuration is deploy-ready'
        : `${res.counts?.critical || 0} blocking problem(s) found`);
    } catch (err) {
      toast.error(errText(err, 'Validation failed'));
    }
  };

  const validateDraft = async () => {
    try {
      const res = await api('environments/validate', {
        method: 'POST',
        body: {
          project_id: env.data?.project_id || '',
          service_type: env.data?.service_type || '',
          base_runtime_id: draft.base_runtime_id,
          build_command: draft.build_command,
          start_command: draft.start_command,
          libraries: draft.libraries,
          env_vars: draft.env_vars.map(({ key, value, secret }) => ({ key, value, secret })),
        },
      });
      setReport(res);
      toast[res.valid ? 'success' : 'warning'](res.valid
        ? 'Draft is valid — safe to save'
        : `${res.counts?.critical || 0} blocking problem(s) in the draft`);
    } catch (err) {
      toast.error(errText(err, 'Draft validation failed'));
    }
  };

  return (
    <Async loading={env.loading} error={env.error} onRetry={env.reload}
      skeleton={<Skeleton rows={8} height={30} />}>
      {draft && (
        <>
          {!writable && (
            <Banner tone="info" title={`You are ${env.data?.role || 'a viewer'} on this project`}>
              Configuration is read-only and secret values are masked. Ask a deployer to make
              changes.
            </Banner>
          )}
          {error && <Banner tone="error" title="Save rejected">{error}</Banner>}
          {dirty && (
            <Banner tone="warn" title="Unsaved changes"
              actions={(
                <>
                  <button type="button" className="btn btn-sm"
                    onClick={discard}>Discard</button>
                  <button type="button" className="btn btn-sm btn-primary" disabled={saving}
                    onClick={save}>{saving ? 'Saving…' : 'Save changes'}</button>
                </>
              )}>
              Saving writes a new immutable version of this environment.
            </Banner>
          )}

          <div className="grid grid-2 mt-2">
            <Card title="Base runtime" subtitle="The image every build and deploy starts from."
              actions={selectedRuntime?.is_eol ? <StatusPill status="failed" label="end of life" /> : null}>
              <Async loading={runtimes.loading} error={runtimes.error} onRetry={runtimes.reload}
                skeleton={<Skeleton rows={3} height={24} />}>
                <SelectField label="Runtime version" value={draft.base_runtime_id} disabled={!writable}
                  options={[
                    { value: '', label: 'Select a runtime…' },
                    ...runtimeRows.map((r) => ({
                      value: r.id,
                      label: `${r.label}${r.recommended ? ' — recommended' : ''}${r.is_eol ? ' (EOL)' : ''}`,
                    })),
                  ]}
                  hint={selectedRuntime
                    ? `${selectedRuntime.image} · ${selectedRuntime.size_mb}MB · EOL ${selectedRuntime.eol_date}`
                    : 'Pick the language and version this service runs on.'}
                  onChange={(e) => patch({ base_runtime_id: e.target.value })} />

                {selectedRuntime?.is_eol && (
                  <Banner tone="warn" title={`${selectedRuntime.label} is past end of life`}>
                    It no longer receives security patches. Move to the recommended release for
                    this language.
                  </Banner>
                )}

                <div className="row row-wrap mt-1" style={{ gap: 8 }}>
                  <Tag>{env.data?.service_type || 'container'}</Tag>
                  <Tag>{draft.libraries.length} librar(ies)</Tag>
                  <Tag>{draft.env_vars.length} variable(s)</Tag>
                  <StatusPill status={env.data?.config_status === 'in_sync' ? 'synced' : 'out-of-sync'}
                    label={(env.data?.config_status || 'not_synced').replace(/_/g, ' ')} />
                </div>

                <div className="small bold mt-3 mb-1">Released versions of this base</div>
                {(runtimeVersions.data?.items || []).length === 0 ? (
                  <div className="small faint">No published release notes for this base image.</div>
                ) : (
                  (runtimeVersions.data.items || []).slice(0, 4).map((v) => (
                    <div className="list-row" key={v.id}>
                      <span className="small bold" style={MONO}>v{v.version_number}</span>
                      <span className="small dim truncate" style={{ flex: 1 }}>
                        {v.changelog || 'No changelog recorded.'}
                      </span>
                      {v.is_latest && <Tag>latest</Tag>}
                    </div>
                  ))
                )}
              </Async>
            </Card>

            <Card title="Commands" subtitle="How CloudLaunch builds and starts the service.">
              <TextField label="Build command" value={draft.build_command} disabled={!writable}
                style={MONO} placeholder="npm ci && npm run build" spellCheck={false}
                hint="Runs once per deploy, before the container starts."
                onChange={(e) => patch({ build_command: e.target.value })} />
              <TextField label="Start command" value={draft.start_command} disabled={!writable}
                style={MONO} placeholder="npm run start" spellCheck={false}
                hint="The process the container supervises. Required for web and worker services."
                onChange={(e) => patch({ start_command: e.target.value })} />
              <Field label="Change summary"
                hint="Written onto the version snapshot — leave blank to auto-generate a diff summary.">
                <input value={summary} disabled={!writable} placeholder="Pin fastapi to 0.115.0"
                  onChange={(e) => setSummary(e.target.value)} />
              </Field>
            </Card>
          </div>

          <Card className="mt-2" title="Runtime dependencies"
            subtitle="Packages installed into the image at build time. Pin exact versions for reproducible rollbacks."
            actions={(
              <button type="button" className="btn btn-sm" disabled={!writable}
                onClick={() => patch({ libraries: [...draft.libraries, { name: '', version: '' }] })}>
                + Add package
              </button>
            )}>
            {draft.libraries.length === 0 ? (
              <EmptyState icon="◫" title="No dependencies declared"
                message="This environment installs only the base image defaults. Add the packages your service imports."
                action={(
                  <button type="button" className="btn btn-primary" disabled={!writable}
                    onClick={() => patch({ libraries: [{ name: '', version: '' }] })}>
                    Add the first package
                  </button>
                )} />
            ) : (
              <div className="table-wrap">
                <table className="tbl">
                  <thead>
                    <tr>
                      <th>Package</th>
                      <th style={{ width: 200 }}>Version</th>
                      <th style={{ width: 90 }}>Remove</th>
                    </tr>
                  </thead>
                  <tbody>
                    {draft.libraries.map((lib, index) => (
                      // eslint-disable-next-line react/no-array-index-key
                      <tr key={`lib-${index}`}>
                        <td>
                          <input value={lib.name} style={MONO} disabled={!writable}
                            spellCheck={false} placeholder="fastapi"
                            aria-label={`Package name ${index + 1}`}
                            onChange={(e) => setLib(index, { name: e.target.value })} />
                        </td>
                        <td>
                          <input value={lib.version} style={MONO} disabled={!writable}
                            spellCheck={false} placeholder="0.115.0"
                            aria-label={`Package version ${index + 1}`}
                            onChange={(e) => setLib(index, { version: e.target.value })} />
                        </td>
                        <td>
                          <button type="button" className="btn btn-sm btn-danger" disabled={!writable}
                            onClick={() => patch({
                              libraries: draft.libraries.filter((_, i) => i !== index),
                            })}>Remove</button>
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </Card>

          <Card className="mt-2" title="Environment variables"
            subtitle="Injected into the container at boot. Secrets are encrypted at rest and never printed in build logs."
            actions={(
              <button type="button" className="btn btn-sm" disabled={!writable}
                onClick={() => patch({
                  env_vars: [...draft.env_vars, { key: '', value: '', secret: false }],
                })}>
                + Add variable
              </button>
            )}>
            {draft.env_vars.length === 0 ? (
              <EmptyState icon="⌗" title="No variables set"
                message="Nothing is injected into this container yet. Add DATABASE_URL, PORT or whatever your service reads at boot."
                action={(
                  <button type="button" className="btn btn-primary" disabled={!writable}
                    onClick={() => patch({ env_vars: [{ key: '', value: '', secret: false }] })}>
                    Add the first variable
                  </button>
                )} />
            ) : (
              <div className="table-wrap">
                <table className="tbl">
                  <thead>
                    <tr>
                      <th>Key</th>
                      <th>Value</th>
                      <th style={{ width: 120 }}>
                        <span className="row" style={{ gap: 6 }}>
                          Secret
                          <Tooltip text="Secret values are masked for viewers and stripped from generated config files." />
                        </span>
                      </th>
                      <th style={{ width: 90 }}>Remove</th>
                    </tr>
                  </thead>
                  <tbody>
                    {draft.env_vars.map((row, index) => {
                      const hidden = row.secret && !reveal[index];
                      return (
                        // eslint-disable-next-line react/no-array-index-key
                        <tr key={`var-${index}`}>
                          <td>
                            <input value={row.key} style={MONO} disabled={!writable}
                              spellCheck={false} placeholder="DATABASE_URL"
                              aria-label={`Variable name ${index + 1}`}
                              onChange={(e) => setVar(index, { key: e.target.value.toUpperCase() })} />
                          </td>
                          <td>
                            <div className="row" style={{ gap: 6 }}>
                              <input value={row.masked ? MASK : row.value} style={{ ...MONO, flex: 1 }}
                                type={hidden ? 'password' : 'text'} spellCheck={false}
                                disabled={!writable || row.masked}
                                placeholder={row.secret ? 'injected at deploy time' : 'value'}
                                aria-label={`Variable value ${index + 1}`}
                                onChange={(e) => setVar(index, { value: e.target.value })} />
                              {row.secret && !row.masked && (
                                <button type="button" className="btn btn-sm"
                                  onClick={() => setReveal((r) => ({ ...r, [index]: !r[index] }))}>
                                  {hidden ? 'Show' : 'Hide'}
                                </button>
                              )}
                            </div>
                          </td>
                          <td>
                            <Toggle checked={row.secret} disabled={!writable}
                              label={row.secret ? 'secret' : 'plain'}
                              onChange={(next) => setVar(index, { secret: next })} />
                          </td>
                          <td>
                            <button type="button" className="btn btn-sm btn-danger" disabled={!writable}
                              onClick={() => patch({
                                env_vars: draft.env_vars.filter((_, i) => i !== index),
                              })}>Remove</button>
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>
            )}
          </Card>

          <Card className="mt-2" title="Configuration validation"
            subtitle="The exact same checks the deploy gate runs."
            actions={(
              <>
                <button type="button" className="btn btn-sm" disabled={!dirty}
                  onClick={validateDraft}>Check draft</button>
                <button type="button" className="btn btn-sm btn-primary" onClick={validateSaved}>
                  Validate
                </button>
              </>
            )}>
            {dirty && (
              <div className="small faint mb-1">
                “Validate” checks the saved configuration; use “Check draft” to test your unsaved
                edits first.
              </div>
            )}
            {(report || env.data?.validation) ? (
              <>
                <Banner tone={(report || env.data.validation).valid ? 'success' : 'error'}
                  title={(report || env.data.validation).valid
                    ? 'Deploy-ready — no blocking problems'
                    : `${(report || env.data.validation).counts?.critical || 0} blocking problem(s)`}>
                  Last checked {fmtDate((report || env.data.validation).checked_at)}.
                </Banner>
                <div className="mt-2">
                  <ConfigFindings report={report || env.data.validation}
                    emptyText="Nothing to report — runtime, dependencies, variables and commands all check out." />
                </div>
              </>
            ) : (
              <EmptyState icon="◎" title="Not validated yet"
                message="Run the validator to see runtime compatibility, unpinned packages and missing variables."
                action={(
                  <button type="button" className="btn btn-primary" onClick={validateSaved}>
                    Validate configuration
                  </button>
                )} />
            )}
          </Card>

          <div className="between mt-2">
            <span className="small faint">
              {dirty ? 'Unsaved edits in this panel.' : 'In sync with the saved configuration.'}
            </span>
            <div className="row">
              <button type="button" className="btn" disabled={!dirty || saving}
                onClick={discard}>Discard</button>
              <button type="button" className="btn btn-primary" disabled={!dirty || saving || !writable}
                onClick={save}>{saving ? 'Saving…' : 'Save configuration'}</button>
            </div>
          </div>
        </>
      )}
    </Async>
  );
}
