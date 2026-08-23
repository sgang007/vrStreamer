// Version history for an environment: an annotated timeline of immutable snapshots with
// per-entry diffs, create/update forms, rollback, and the Git link section that binds a
// version to an exact branch + commit so a deploy can be reproduced byte for byte.
//
// Create/update/rollback prefer the dedicated version endpoints; when a backend does not
// expose them yet the calls fall back (rollback) or surface a toast instead of breaking.
import { useMemo, useState } from 'react';
import { api } from '../lib/api.js';
import { useApi } from '../lib/hooks.jsx';
import {
  Async, Banner, Card, ConfirmModal, DataTable, EmptyState, Modal, SelectField, Skeleton,
  StatusPill, Tag, TextAreaField, TextField, fmtAgo, fmtDate, useToast,
} from '../lib/ui.jsx';

const MONO = { fontFamily: 'var(--mono)', fontSize: 13 };
const SHA_RE = /^[0-9a-fA-F]{7,40}$/;

const errText = (err, fallback) => {
  const message = String(err?.message || '');
  return !message || message === '[object Object]' ? fallback : message;
};

const KIND_LABEL = { library: 'package', env_var: 'variable', runtime: 'runtime', command: 'command' };

/** Compact added/removed/changed rendering for one version's diff payload. */
function DiffSummary({ diff }) {
  const groups = [
    ['added', 'added', 'ok'],
    ['removed', 'removed', 'bad'],
    ['changed', 'changed', 'warn'],
  ].filter(([key]) => (diff?.[key] || []).length);
  if (!groups.length) return <div className="tiny faint">No configuration delta.</div>;
  return (
    <div className="row row-wrap mt-1" style={{ gap: 6 }}>
      {groups.map(([key, label, tone]) => (diff[key] || []).slice(0, 6).map((entry) => (
        <span className="tag" key={`${key}-${entry.kind}-${entry.name}`}>
          <span className={tone}>{label}</span>
          &nbsp;{KIND_LABEL[entry.kind] || entry.kind} {entry.name}
          {entry.to && key !== 'removed' ? ` → ${entry.to}` : ''}
        </span>
      )))}
    </div>
  );
}

export default function EnvironmentVersions({ envId, projectId, onChanged }) {
  const toast = useToast();
  const history = useApi(`environments/${envId}/versions`, { skip: !envId });
  const links = useApi(`environments/${envId}/git-links`, { skip: !envId });
  const branches = useApi(`projects/${projectId}/git-branches`, { skip: !projectId });

  const [creating, setCreating] = useState(null);   // { label, change_summary }
  const [editing, setEditing] = useState(null);     // version row + label/summary
  const [rollingBack, setRollingBack] = useState(null);
  const [busy, setBusy] = useState(false);
  const [link, setLink] = useState({ version_id: '', git_branch: '', git_commit_hash: '' });
  const [linkError, setLinkError] = useState('');

  const versions = useMemo(() => history.data?.versions || [], [history.data]);
  const currentId = history.data?.current_version_id || '';
  const branchRows = branches.data?.branches || [];
  const linkRows = Array.isArray(links.data) ? links.data : links.data?.items || [];

  const refresh = () => { history.reload(); links.reload(); onChanged?.(); };

  const createVersion = async () => {
    setBusy(true);
    try {
      await api('environments/versions', {
        method: 'POST',
        body: {
          environment_id: envId,
          label: creating.label.trim(),
          change_summary: creating.change_summary.trim(),
        },
      });
      setCreating(null);
      refresh();
      toast.success('Snapshot recorded');
    } catch (err) {
      toast.error(errText(err, 'Could not create a version — save a configuration change instead.'));
    } finally {
      setBusy(false);
    }
  };

  const updateVersion = async () => {
    setBusy(true);
    try {
      await api(`environments/versions/${editing.id}`, {
        method: 'PUT',
        body: { label: editing.label.trim(), change_summary: editing.change_summary.trim() },
      });
      setEditing(null);
      refresh();
      toast.success('Version metadata updated');
    } catch (err) {
      toast.error(errText(err, 'Version metadata is read-only on this backend.'));
    } finally {
      setBusy(false);
    }
  };

  const rollback = async () => {
    setBusy(true);
    const target = rollingBack;
    const why = `Restored ${target.label} from the version timeline`;
    try {
      await api(`environments/versions/${target.id}/rollback`, {
        method: 'POST', body: { reason: why },
      });
    } catch {
      // Older backends only expose the environment-scoped rollback route.
      try {
        await api(`environments/${envId}/rollback`, {
          method: 'POST', body: { version_id: target.id, reason: why },
        });
      } catch (err) {
        toast.error(errText(err, 'Rollback failed'));
        setBusy(false);
        setRollingBack(null);
        return;
      }
    }
    setBusy(false);
    setRollingBack(null);
    refresh();
    toast.success(`Configuration restored from ${target.label}`);
  };

  const submitLink = async () => {
    const commit = link.git_commit_hash.trim();
    if (!link.version_id) { setLinkError('Pick the version this commit built.'); return; }
    if (!link.git_branch) { setLinkError('Pick a branch.'); return; }
    if (!SHA_RE.test(commit)) {
      setLinkError('Commit hash must be 7-40 hexadecimal characters, e.g. 9f3c1ab.');
      return;
    }
    setBusy(true);
    setLinkError('');
    try {
      await api('environments/versions/link-git', {
        method: 'POST',
        body: { version_id: link.version_id, git_branch: link.git_branch, git_commit_hash: commit },
      });
      setLink({ version_id: '', git_branch: '', git_commit_hash: '' });
      refresh();
      toast.success(`Linked to ${link.git_branch}@${commit.slice(0, 7)}`);
    } catch (err) {
      const message = errText(err, 'Could not link that commit');
      setLinkError(message);
      toast.error(message);
    } finally {
      setBusy(false);
    }
  };

  const pickBranch = (name) => {
    const row = branchRows.find((b) => b.name === name);
    setLink((l) => ({
      ...l,
      git_branch: name,
      git_commit_hash: l.git_commit_hash || (row?.last_commit || '').slice(0, 7),
    }));
    setLinkError('');
  };

  return (
    <>
      <Card title="Version history"
        subtitle="Every accepted configuration change is an immutable snapshot you can restore."
        actions={(
          <>
            <button type="button" className="btn btn-sm" onClick={refresh}>Refresh</button>
            <button type="button" className="btn btn-sm btn-primary"
              onClick={() => setCreating({ label: '', change_summary: '' })}>
              New version
            </button>
          </>
        )}>
        <Async loading={history.loading} error={history.error} onRetry={history.reload}
          skeleton={<Skeleton rows={5} height={40} />}
          empty={versions.length ? null : (
            <EmptyState icon="❏" title="No versions recorded"
              message="Snapshots appear here as soon as the environment configuration changes."
              action={(
                <button type="button" className="btn btn-primary"
                  onClick={() => setCreating({ label: '', change_summary: '' })}>
                  Record the first version
                </button>
              )} />
          )}>
          <div className="timeline">
            {versions.map((version) => {
              const active = version.id === currentId || version.is_current;
              return (
                <div className="timeline-item" key={version.id}
                  data-tone={active ? 'success' : version.rolled_back_from ? 'warning' : 'info'}>
                  <div className="between row-wrap" style={{ gap: 8 }}>
                    <div className="row row-wrap" style={{ gap: 8 }}>
                      <span className="bold small" style={MONO}>{version.label}</span>
                      {active && <StatusPill status="active" label="active" />}
                      {version.rolled_back_from && <Tag>rollback</Tag>}
                      {version.git_link && (
                        <Tag>
                          {version.git_link.git_branch}@{version.git_link.short_commit
                            || (version.git_link.git_commit_hash || '').slice(0, 7)}
                        </Tag>
                      )}
                    </div>
                    <div className="row" style={{ gap: 6 }}>
                      <span className="tiny faint nowrap">
                        {fmtDate(version.created_at)} · {fmtAgo(version.created_at)}
                      </span>
                      <button type="button" className="btn btn-sm"
                        onClick={() => setEditing({
                          id: version.id,
                          label: version.label || '',
                          change_summary: version.change_summary || '',
                        })}>Edit</button>
                      <button type="button" className="btn btn-sm" disabled={active}
                        onClick={() => setRollingBack(version)}>
                        Roll back
                      </button>
                    </div>
                  </div>
                  <div className="small dim">
                    {version.change_summary || 'No change description recorded.'}
                  </div>
                  <div className="tiny faint">
                    {version.created_by_email || 'system'} · {version.runtime_label
                      || version.base_runtime_id || 'no runtime'} ·{' '}
                    {(version.libraries || []).length} librar(ies) ·{' '}
                    {(version.env_vars || []).length} variable(s)
                  </div>
                  <DiffSummary diff={version.diff} />
                </div>
              );
            })}
          </div>
        </Async>
      </Card>

      <Card className="mt-2" title="Git links"
        subtitle="Bind a version to the branch and commit it was built from — provisioning resolves deploys through these links."
        actions={<button type="button" className="btn btn-sm" onClick={links.reload}>Refresh</button>}>
        <div className="grid grid-3">
          <SelectField label="Environment version" value={link.version_id}
            options={[
              { value: '', label: 'Select a version…' },
              ...versions.map((v) => ({
                value: v.id,
                label: `${v.label}${v.id === currentId ? ' (active)' : ''} — ${fmtDate(v.created_at)}`,
              })),
            ]}
            onChange={(e) => { setLink((l) => ({ ...l, version_id: e.target.value })); setLinkError(''); }} />
          <SelectField label="Branch" value={link.git_branch}
            hint={branches.error ? 'Branch list unavailable — type a commit manually.' : `${branchRows.length} branch(es) on this repo`}
            options={[
              { value: '', label: 'Select a branch…' },
              ...branchRows.map((b) => ({
                value: b.name,
                label: `${b.name}${b.is_default ? ' (default)' : ''}`,
              })),
            ]}
            onChange={(e) => pickBranch(e.target.value)} />
          <TextField label="Commit hash" value={link.git_commit_hash} style={MONO}
            placeholder="9f3c1ab" spellCheck={false}
            hint="7-40 hex characters. Picking a branch pre-fills its head."
            onChange={(e) => { setLink((l) => ({ ...l, git_commit_hash: e.target.value })); setLinkError(''); }} />
        </div>
        {linkError && <Banner tone="error" title="Link rejected">{linkError}</Banner>}
        <div className="between mt-2">
          <span className="small faint">
            {branches.data?.repo_url || 'Deterministic offline Git adapter'}
          </span>
          <button type="button" className="btn btn-primary" disabled={busy} onClick={submitLink}>
            {busy ? 'Linking…' : 'Link commit to version'}
          </button>
        </div>

        <div className="small bold mt-3 mb-1">Existing links</div>
        <Async loading={links.loading} error={links.error} onRetry={links.reload}
          skeleton={<Skeleton rows={3} height={26} />}>
          <DataTable keyField="id" rows={linkRows}
            columns={[
              { key: 'version_label', header: 'Version', width: 120, render: (r) => (
                <span className="small bold" style={MONO}>{r.version_label || '—'}</span>
              ) },
              { key: 'git_branch', header: 'Branch', render: (r) => (
                <span className="small" style={MONO}>{r.git_branch}</span>
              ) },
              { key: 'git_commit_hash', header: 'Commit', width: 130, render: (r) => (
                <span className="small accent" style={MONO}>
                  {r.short_commit || (r.git_commit_hash || '').slice(0, 7)}
                </span>
              ) },
              { key: 'linked_by_email', header: 'Linked by', render: (r) => (
                <span className="small dim">{r.linked_by_email || 'system'}</span>
              ) },
              { key: 'linked_at', header: 'When', width: 160, render: (r) => (
                <span className="small dim">{fmtDate(r.linked_at)}</span>
              ) },
            ]}
            empty={(
              <EmptyState icon="⑂" title="No commits linked yet"
                message="Link a version to a commit so provisioning can resolve exactly which configuration a push should deploy." />
            )} />
        </Async>
      </Card>

      <Modal open={!!creating} title="Record a version" onClose={() => setCreating(null)}
        footer={(
          <>
            <button type="button" className="btn" onClick={() => setCreating(null)} disabled={busy}>
              Cancel
            </button>
            <button type="button" className="btn btn-primary" onClick={createVersion} disabled={busy}>
              {busy ? 'Recording…' : 'Record version'}
            </button>
          </>
        )}>
        <p className="dim small">
          Snapshots the current configuration under a label of your choice. Configuration edits
          already create versions automatically — use this to tag a milestone.
        </p>
        <TextField label="Label" value={creating?.label || ''} placeholder="v4 — rc candidate"
          onChange={(e) => setCreating((c) => ({ ...c, label: e.target.value }))} />
        <TextAreaField label="Change description" rows={3} value={creating?.change_summary || ''}
          placeholder="Bumped the base image and pinned every dependency."
          onChange={(e) => setCreating((c) => ({ ...c, change_summary: e.target.value }))} />
      </Modal>

      <Modal open={!!editing} title="Update version" onClose={() => setEditing(null)}
        footer={(
          <>
            <button type="button" className="btn" onClick={() => setEditing(null)} disabled={busy}>
              Cancel
            </button>
            <button type="button" className="btn btn-primary" onClick={updateVersion} disabled={busy}>
              {busy ? 'Saving…' : 'Save version'}
            </button>
          </>
        )}>
        <p className="dim small">
          The configuration payload of a version is immutable — only its label and change
          description can be corrected.
        </p>
        <TextField label="Label" value={editing?.label || ''}
          onChange={(e) => setEditing((c) => ({ ...c, label: e.target.value }))} />
        <TextAreaField label="Change description" rows={3} value={editing?.change_summary || ''}
          onChange={(e) => setEditing((c) => ({ ...c, change_summary: e.target.value }))} />
      </Modal>

      <ConfirmModal open={!!rollingBack} title="Roll back this environment?" tone="danger"
        busy={busy} confirmLabel="Restore this version"
        message={rollingBack
          ? `The live configuration is replaced by ${rollingBack.label} (${fmtDate(rollingBack.created_at)}). The restore itself is recorded as a new version, so nothing is lost.`
          : ''}
        onConfirm={rollback} onClose={() => setRollingBack(null)} />
    </>
  );
}
