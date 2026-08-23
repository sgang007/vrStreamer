// Git workspace — the unified code-to-cloud surface: working tree + branch operations
// (GitControlsPanel), the commit log for the project, and personal access tokens.
// Tokens are hashed server-side; this screen only ever shows the derived mask.
import { useMemo, useState } from 'react';
import { api } from '../lib/api.js';
import { useApi, useApp } from '../lib/hooks.jsx';
import { navigate } from '../lib/router.jsx';
import GitControlsPanel from '../components/GitControlsPanel.jsx';
import {
  Async, Banner, Card, ConfirmModal, DataTable, EmptyState, Modal, PageHeader, SelectField,
  Skeleton, StatusPill, Tag, TextField, fmtAgo, fmtDate, useToast,
} from '../lib/ui.jsx';

const MONO = { fontFamily: 'var(--mono)', fontSize: 13 };
const PROVIDERS = ['github', 'gitlab', 'bitbucket', 'gitea'];
const SCOPES = ['repo', 'read:user', 'write:packages', 'workflow'];

const errText = (err, fallback) => {
  const message = String(err?.message || '');
  return !message || message === '[object Object]' ? fallback : message;
};

export default function GitWorkspace() {
  const toast = useToast();
  const { project, loading: projectsLoading } = useApp();
  const projectId = project?.id || '';

  const commits = useApi(`git/commits?project_id=${projectId}&limit=50`, { skip: !projectId });
  const creds = useApi(`git/credentials?project_id=${projectId}`, { skip: !projectId });

  const [form, setForm] = useState(null);   // { provider, username, token, scopes, error }
  const [revoking, setRevoking] = useState(null);
  const [busy, setBusy] = useState(false);

  const commitRows = useMemo(
    () => (Array.isArray(commits.data) ? commits.data : commits.data?.items || []),
    [commits.data],
  );
  const credRows = Array.isArray(creds.data) ? creds.data : creds.data?.items || [];

  const connect = async () => {
    if (!form.username.trim() || !form.token.trim()) {
      setForm((f) => ({ ...f, error: 'Both the username and the personal access token are required.' }));
      return;
    }
    setBusy(true);
    try {
      const res = await api('git/credentials', {
        method: 'POST',
        body: {
          project_id: projectId,
          provider: form.provider,
          username: form.username.trim(),
          token: form.token.trim(),
          scopes: form.scopes,
        },
      });
      setForm(null);
      creds.reload();
      toast.success(`${res.provider} connected as ${res.username}`);
    } catch (err) {
      const message = errText(err, 'Could not store those credentials');
      setForm((f) => ({ ...f, error: message }));
      toast.error(message);
    } finally {
      setBusy(false);
    }
  };

  const revoke = async () => {
    setBusy(true);
    try {
      await api(`git/credentials/${revoking.id}`, { method: 'DELETE' });
      creds.reload();
      toast.success(`${revoking.provider} token revoked`);
    } catch (err) {
      toast.error(errText(err, 'Could not revoke that token'));
    } finally {
      setBusy(false);
      setRevoking(null);
    }
  };

  if (!projectsLoading && !project) {
    return (
      <>
        <PageHeader title="Git" subtitle="Git operations are scoped to a project." />
        <Card>
          <EmptyState icon="⑂" title="No project selected"
            message="Pick a project in the switcher to see its working tree, branches and commits."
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
      <PageHeader title="Git workspace" crumb={project?.name}
        subtitle="Stage, commit, push and branch — the same operations the deploy pipeline reacts to."
        actions={(
          <button type="button" className="btn" onClick={() => { commits.reload(); creds.reload(); }}>
            Refresh
          </button>
        )} />

      <GitControlsPanel projectId={projectId} onChanged={commits.reload} />

      <Card className="mt-2" title="Commit history"
        subtitle={`Newest first on ${project?.name || 'this project'} · ${commitRows.length} commit(s)`}
        actions={<button type="button" className="btn btn-sm" onClick={commits.reload}>Refresh</button>}>
        <Async loading={commits.loading} error={commits.error} onRetry={commits.reload}
          skeleton={<Skeleton rows={5} height={34} />}>
          <DataTable keyField="id" rows={commitRows}
            columns={[
              { key: 'short_sha', header: 'SHA', width: 100, render: (c) => (
                <span className="small accent bold" style={MONO}>
                  {c.short_sha || String(c.sha || '').slice(0, 7)}
                </span>
              ) },
              { key: 'message', header: 'Message', render: (c) => (
                <div style={{ minWidth: 0 }}>
                  <div className="small truncate">{c.message}</div>
                  <div className="tiny faint truncate">
                    {(c.files || []).slice(0, 3).join(', ')}
                    {(c.files || []).length > 3 ? ` +${c.files.length - 3} more` : ''}
                  </div>
                </div>
              ) },
              { key: 'branch', header: 'Branch', width: 170, render: (c) => (
                <span className="small" style={MONO}>{c.branch}</span>
              ) },
              { key: 'author', header: 'Author', width: 170, render: (c) => (
                <span className="small dim truncate">{c.author}</span>
              ) },
              { key: 'pushed', header: 'Remote', width: 110, render: (c) => (
                <StatusPill status={c.pushed ? 'synced' : 'pending'}
                  label={c.pushed ? 'pushed' : 'local'} />
              ) },
              { key: 'timestamp', header: 'When', width: 110, render: (c) => (
                <span className="small dim">{fmtAgo(c.timestamp)}</span>
              ) },
            ]}
            empty={(
              <EmptyState icon="◷" title="No commits yet"
                message="Stage a file and write your first commit message — the deploy pipeline triggers on every push to a tracked branch." />
            )} />
        </Async>
      </Card>

      <Card className="mt-2" title="Git credentials"
        subtitle="Personal access tokens are stored as a sha256 hash — the raw token never leaves this form."
        actions={(
          <button type="button" className="btn btn-sm btn-primary"
            onClick={() => setForm({
              provider: 'github', username: '', token: '', scopes: ['repo', 'read:user'], error: '',
            })}>
            Connect a token
          </button>
        )}>
        <Async loading={creds.loading} error={creds.error} onRetry={creds.reload}
          skeleton={<Skeleton rows={3} height={30} />}
          empty={credRows.length ? null : (
            <EmptyState icon="⚿" title="No credentials connected"
              message="Push and pull run against the offline adapter until you connect a provider token for this project."
              action={(
                <button type="button" className="btn btn-primary"
                  onClick={() => setForm({
                    provider: 'github', username: '', token: '', scopes: ['repo', 'read:user'], error: '',
                  })}>
                  Connect a token
                </button>
              )} />
          )}>
          {credRows.map((cred) => (
            <div className="list-row" key={cred.id}>
              <StatusPill status="connected" label={cred.provider} />
              <div style={{ flex: 1, minWidth: 0 }}>
                <div className="small bold truncate">{cred.username}</div>
                <div className="tiny faint truncate" style={MONO}>
                  {cred.masked_token} · fingerprint {cred.fingerprint}
                </div>
              </div>
              <div className="row row-wrap" style={{ gap: 6 }}>
                {(cred.scopes || []).map((scope) => <Tag key={scope}>{scope}</Tag>)}
              </div>
              <span className="tiny faint nowrap">
                {cred.last_used_at ? `used ${fmtAgo(cred.last_used_at)}` : `added ${fmtDate(cred.connected_at)}`}
              </span>
              <button type="button" className="btn btn-sm btn-danger"
                onClick={() => setRevoking(cred)}>Revoke</button>
            </div>
          ))}
        </Async>
      </Card>

      <Modal open={!!form} title="Connect Git credentials" onClose={() => setForm(null)}
        footer={(
          <>
            <button type="button" className="btn" onClick={() => setForm(null)} disabled={busy}>
              Cancel
            </button>
            <button type="button" className="btn btn-primary" onClick={connect} disabled={busy}>
              {busy ? 'Connecting…' : 'Connect'}
            </button>
          </>
        )}>
        {form?.error && <Banner tone="error" title="Rejected">{form.error}</Banner>}
        <SelectField label="Provider" value={form?.provider || 'github'} options={PROVIDERS}
          onChange={(e) => setForm((f) => ({ ...f, provider: e.target.value, error: '' }))} />
        <TextField label="Username" value={form?.username || ''} autoComplete="off"
          placeholder="maya-dev" style={MONO}
          onChange={(e) => setForm((f) => ({ ...f, username: e.target.value, error: '' }))} />
        <TextField label="Personal access token" type="password" value={form?.token || ''}
          autoComplete="off" placeholder="ghp_…" style={MONO}
          hint="Hashed immediately — CloudLaunch stores the digest, never the token."
          onChange={(e) => setForm((f) => ({ ...f, token: e.target.value, error: '' }))} />
        <div className="field">
          <label>Scopes</label>
          {SCOPES.map((scope) => (
            <label className="check-row" key={scope}>
              <input type="checkbox" checked={(form?.scopes || []).includes(scope)}
                onChange={(e) => setForm((f) => ({
                  ...f,
                  scopes: e.target.checked
                    ? [...f.scopes, scope]
                    : f.scopes.filter((s) => s !== scope),
                }))} />
              <span style={MONO}>{scope}</span>
            </label>
          ))}
        </div>
      </Modal>

      <ConfirmModal open={!!revoking} title="Revoke this token?" tone="danger" busy={busy}
        confirmLabel="Revoke token"
        message={revoking
          ? `The ${revoking.provider} token for ${revoking.username} is deleted. Push and pull fall back to the offline adapter until a new token is connected.`
          : ''}
        onConfirm={revoke} onClose={() => setRevoking(null)} />
    </>
  );
}
