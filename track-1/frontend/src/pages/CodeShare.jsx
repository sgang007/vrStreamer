// Secure code share — the list + create flow, and the per-share detail screen with the
// validation report, the recipient permission matrix, the sync-to-Git action and the
// access audit trail. The route is '/app/code-share' and '/app/code-share/:id'.
import { useEffect, useMemo, useState } from 'react';
import { api } from '../lib/api.js';
import { useApi, useApp } from '../lib/hooks.jsx';
import { Link, navigate } from '../lib/router.jsx';
import ValidationResultsDisplay from '../components/ValidationResultsDisplay.jsx';
import {
  Async, Banner, Card, CodeEditor, ConfirmModal, DataTable, EmptyState, LANGUAGES, Modal,
  PageHeader, Pagination, SelectField, Skeleton, Stat, StatusPill, Tabs, Tag, TextAreaField,
  TextField, fmtAgo, fmtDate, languageLabel, useToast,
} from '../lib/ui.jsx';

const MONO = { fontFamily: 'var(--mono)', fontSize: 13 };
const EMAIL_RE = /^[^\s@]+@[^\s@]+\.[^\s@]+$/;
const SHARE_ROLES = [
  { value: 'viewer', label: 'Viewer — read the snippet and its report' },
  { value: 'editor', label: 'Editor — edit and re-share' },
  { value: 'admin', label: 'Admin — full control, can re-grant' },
];
const VISIBILITIES = [
  { value: 'private', label: 'Private — only explicit recipients' },
  { value: 'team', label: 'Team — everyone on the project' },
  { value: 'link', label: 'Link — anyone with the token, expires in 30 days' },
];
const ACTION_TONE = {
  create: 'green', view: 'gray', edit: 'amber', validate: 'cyan', sync: 'violet',
  permission_change: 'amber', share: 'cyan', delete: 'red', download: 'gray',
};

const errText = (err, fallback) => {
  const message = String(err?.message || '');
  return !message || message === '[object Object]' ? fallback : message;
};

const STARTER = `# Paste the snippet you want reviewed.
# CloudLaunch scans it for secrets, insecure patterns and vulnerable dependencies
# before anyone else can open it.
`;

export default function CodeShare({ id }) {
  return id ? <ShareDetail shareId={id} /> : <ShareList />;
}

/* ------------------------------------------------------------------ list + create */

function ShareList() {
  const toast = useToast();
  const { project, loading: projectsLoading } = useApp();
  const projectId = project?.id || '';
  const shares = useApi(`code-shares?project_id=${projectId}`, { skip: !projectId });

  const [tab, setTab] = useState('all');
  const [form, setForm] = useState(null);
  const [busy, setBusy] = useState(false);

  const rows = useMemo(
    () => (Array.isArray(shares.data) ? shares.data : shares.data?.items || []),
    [shares.data],
  );
  const shown = tab === 'all' ? rows : rows.filter((s) => s.status === tab);

  const openForm = () => setForm({
    title: '', description: '', filename: '', language: 'python', code: STARTER,
    visibility: 'team', expires_in_days: '', error: '',
  });

  const create = async () => {
    if (!form.title.trim()) {
      setForm((f) => ({ ...f, error: 'Give the share a title so recipients recognise it.' }));
      return;
    }
    if (!form.code.trim()) {
      setForm((f) => ({ ...f, error: 'Paste a snippet — the validator needs something to analyse.' }));
      return;
    }
    setBusy(true);
    try {
      const res = await api('code-shares', {
        method: 'POST',
        body: {
          project_id: projectId,
          title: form.title.trim(),
          description: form.description.trim(),
          filename: form.filename.trim(),
          language: form.language,
          code: form.code,
          visibility: form.visibility,
          expires_in_days: form.expires_in_days ? Number(form.expires_in_days) : null,
        },
      });
      setForm(null);
      shares.reload();
      toast[res.status === 'blocked' ? 'warning' : 'success'](
        res.status === 'blocked'
          ? `${res.title} is blocked — ${res.validation?.issue_counts?.critical || 0} critical finding(s)`
          : `${res.title} validated with score ${res.security_score}/100`,
      );
      navigate(`/app/code-share/${res.id}`);
    } catch (err) {
      const message = errText(err, 'The snippet was rejected');
      setForm((f) => ({ ...f, error: message }));
      toast.error(message);
    } finally {
      setBusy(false);
    }
  };

  if (!projectsLoading && !project) {
    return (
      <>
        <PageHeader title="Code Share" subtitle="Shares belong to a project." />
        <Card>
          <EmptyState icon="⧉" title="No project selected"
            message="Pick a project in the switcher to see the snippets shared with you."
            action={(
              <button type="button" className="btn btn-primary" onClick={() => navigate('/app')}>
                Go to the dashboard
              </button>
            )} />
        </Card>
      </>
    );
  }

  const columns = [
    {
      key: 'title',
      header: 'Snippet',
      render: (s) => (
        <div style={{ minWidth: 0 }}>
          <div className="small bold truncate">{s.title}</div>
          <div className="tiny faint truncate" style={MONO}>
            {s.filename || `snippet.${(s.language || 'txt').slice(0, 3)}`}
          </div>
        </div>
      ),
    },
    { key: 'status', header: 'Status', width: 120, render: (s) => <StatusPill status={s.status} /> },
    {
      key: 'security_score',
      header: 'Score',
      width: 90,
      render: (s) => (
        <span className={`small bold ${s.security_score >= 80 ? 'ok' : s.security_score >= 50 ? 'warn' : 'bad'}`}>
          {s.security_score ?? '—'}
        </span>
      ),
    },
    {
      key: 'language',
      header: 'Language',
      width: 130,
      render: (s) => <Tag>{languageLabel(s.language)}</Tag>,
    },
    {
      key: 'visibility',
      header: 'Visibility',
      width: 110,
      render: (s) => <span className="small dim">{s.visibility}</span>,
    },
    {
      key: 'recipient_count',
      header: 'Access',
      width: 150,
      render: (s) => (
        <span className="tiny faint">
          {s.recipient_count || 0} recipient(s) · you are {s.role}
        </span>
      ),
    },
    {
      key: 'updated_at',
      header: 'Updated',
      width: 110,
      render: (s) => <span className="small dim">{fmtAgo(s.updated_at || s.created_at)}</span>,
    },
  ];

  return (
    <>
      <PageHeader title="Code Share" crumb={project?.name}
        subtitle="Share a snippet with a real static analysis attached — secrets, insecure patterns and vulnerable dependencies are caught before anyone opens it."
        actions={(
          <>
            <button type="button" className="btn" onClick={shares.reload}>Refresh</button>
            <button type="button" className="btn btn-primary" onClick={openForm}>New share</button>
          </>
        )} />

      <div className="grid grid-4 mb-2">
        <Stat label="Shares" value={rows.length} />
        <Stat label="Validated" tone="ok" value={rows.filter((s) => s.status === 'validated' || s.status === 'shared').length} />
        <Stat label="Blocked" tone="bad" value={rows.filter((s) => s.status === 'blocked').length} />
        <Stat label="Synced to Git" value={rows.filter((s) => s.synced_to_git).length} />
      </div>

      <Card title="Shared snippets"
        subtitle="Everything you own or have been granted access to on this project."
        actions={(
          <Tabs value={tab} onChange={setTab}
            tabs={[
              { key: 'all', label: 'All', count: rows.length },
              { key: 'validated', label: 'Validated', count: rows.filter((s) => s.status === 'validated').length },
              { key: 'shared', label: 'Shared', count: rows.filter((s) => s.status === 'shared').length },
              { key: 'blocked', label: 'Blocked', count: rows.filter((s) => s.status === 'blocked').length },
            ]} />
        )}>
        <Async loading={shares.loading || projectsLoading} error={shares.error}
          onRetry={shares.reload} skeleton={<Skeleton rows={5} height={44} />}>
          <DataTable columns={columns} rows={shown}
            onRowClick={(share) => navigate(`/app/code-share/${share.id}`)}
            empty={(
              <EmptyState icon="⧉"
                title={rows.length ? 'Nothing matches this filter' : 'No snippets shared yet'}
                message={rows.length
                  ? 'Switch back to “All” to see every share on this project.'
                  : 'Paste a snippet, pick who can see it, and CloudLaunch validates it before the first recipient opens it.'}
                action={(
                  <button type="button" className="btn btn-primary" onClick={openForm}>
                    Create the first share
                  </button>
                )} />
            )} />
        </Async>
      </Card>

      <Modal open={!!form} wide title="New code share" onClose={() => setForm(null)}
        footer={(
          <>
            <button type="button" className="btn" onClick={() => setForm(null)} disabled={busy}>
              Cancel
            </button>
            <button type="button" className="btn btn-primary" onClick={create} disabled={busy}>
              {busy ? 'Validating…' : 'Create & validate'}
            </button>
          </>
        )}>
        {form?.error && <Banner tone="error" title="Share rejected">{form.error}</Banner>}
        <div className="grid grid-2">
          <TextField label="Title" value={form?.title || ''} autoComplete="off"
            placeholder="Rate limiter middleware"
            onChange={(e) => setForm((f) => ({ ...f, title: e.target.value, error: '' }))} />
          <TextField label="Filename" value={form?.filename || ''} style={MONO} spellCheck={false}
            placeholder="app/middleware/rate_limit.py"
            hint="Drives the analyser — requirements.txt and package.json unlock advisories."
            onChange={(e) => setForm((f) => ({ ...f, filename: e.target.value }))} />
        </div>
        <TextAreaField label="Description" rows={2} value={form?.description || ''}
          placeholder="What should reviewers look at?"
          onChange={(e) => setForm((f) => ({ ...f, description: e.target.value }))} />
        <div className="grid grid-3">
          <SelectField label="Language" value={form?.language || 'python'}
            options={LANGUAGES.map((l) => ({ value: l, label: languageLabel(l) }))}
            onChange={(e) => setForm((f) => ({ ...f, language: e.target.value }))} />
          <SelectField label="Visibility" value={form?.visibility || 'team'} options={VISIBILITIES}
            onChange={(e) => setForm((f) => ({ ...f, visibility: e.target.value }))} />
          <TextField label="Expires in (days)" type="number" min="1" value={form?.expires_in_days || ''}
            placeholder="30" hint="Leave blank for no expiry (link shares default to 30 days)."
            onChange={(e) => setForm((f) => ({ ...f, expires_in_days: e.target.value }))} />
        </div>
        <CodeEditor value={form?.code || ''} language={form?.language || 'python'}
          filename={form?.filename || 'snippet'} minHeight={220}
          onChange={(code) => setForm((f) => ({ ...f, code, error: '' }))} />
        <p className="tiny faint mt-1">
          The snippet is scanned on save. Critical findings block the share from being synced to
          Git until they are resolved.
        </p>
      </Modal>
    </>
  );
}

/* ------------------------------------------------------------------ detail */

function ShareDetail({ shareId }) {
  const toast = useToast();
  const share = useApi(`code-shares/${shareId}`, { skip: !shareId });
  const permissions = useApi(`code-shares/${shareId}/permissions`, { skip: !shareId });
  const [tab, setTab] = useState('snippet');
  const [auditPage, setAuditPage] = useState(1);
  const audit = useApi(`shared-code/${shareId}/audit?page=${auditPage}&page_size=15`,
    { skip: !shareId || tab !== 'audit' });

  const [code, setCode] = useState('');
  const [editing, setEditing] = useState(false);
  const [busy, setBusy] = useState('');
  const [invite, setInvite] = useState(null);
  const [syncForm, setSyncForm] = useState(null);
  const [confirmDelete, setConfirmDelete] = useState(false);

  const data = share.data;
  useEffect(() => { if (data?.code != null) setCode(data.code); }, [data?.code]);

  const recipients = permissions.data?.recipients || [];
  const owner = permissions.data?.owner;
  const auditRows = audit.data?.items || [];

  const saveCode = async () => {
    setBusy('save');
    try {
      const res = await api(`code-shares/${shareId}`, { method: 'PUT', body: { code } });
      setEditing(false);
      share.reload();
      toast[res.status === 'blocked' ? 'warning' : 'success'](
        res.status === 'blocked'
          ? 'Saved — but the re-scan flagged critical findings'
          : `Saved and revalidated — score ${res.security_score}/100`,
      );
    } catch (err) {
      toast.error(errText(err, 'Could not save the snippet'));
    } finally {
      setBusy('');
    }
  };

  const grant = async () => {
    const email = (invite?.email || '').trim().toLowerCase();
    if (!EMAIL_RE.test(email)) {
      setInvite((i) => ({ ...i, error: 'Enter a valid email address.' }));
      return;
    }
    setBusy('grant');
    try {
      await api('share/assign-roles', {
        method: 'POST',
        body: { share_id: shareId, recipients: [{ email, role: invite.role }] },
      });
      setInvite(null);
      permissions.reload();
      share.reload();
      toast.success(`${email} is now ${invite.role} on this share`);
    } catch (err) {
      const message = errText(err, 'Could not grant access');
      setInvite((i) => ({ ...i, error: message }));
      toast.error(message);
    } finally {
      setBusy('');
    }
  };

  const changeRole = async (row, role) => {
    try {
      await api(`code-shares/${shareId}/permissions/${row.user_id}`, {
        method: 'PUT', body: { role },
      });
      permissions.reload();
      toast.success(`${row.email} is now ${role}`);
    } catch (err) {
      toast.error(errText(err, 'Could not change that role'));
    }
  };

  const revoke = async (row) => {
    try {
      await api(`code-shares/${shareId}/permissions/${row.user_id}`, { method: 'DELETE' });
      permissions.reload();
      share.reload();
      toast.success(`${row.email} no longer has access`);
    } catch (err) {
      toast.error(errText(err, 'Could not revoke access'));
    }
  };

  const syncToGit = async () => {
    setBusy('sync');
    try {
      const res = await api(`code-shares/${shareId}/sync-to-git`, {
        method: 'POST',
        body: { branch: syncForm.branch.trim(), commit_message: syncForm.commit_message.trim() },
      });
      setSyncForm(null);
      share.reload();
      toast.success(`Landed on ${res.branch} as ${res.short_sha} — pipeline triggered`);
    } catch (err) {
      const message = errText(err, 'Sync to Git failed');
      setSyncForm((f) => ({ ...f, error: message }));
      toast.error(message);
    } finally {
      setBusy('');
    }
  };

  const remove = async () => {
    setBusy('delete');
    try {
      await api(`code-shares/${shareId}`, { method: 'DELETE' });
      toast.success('Share deleted');
      navigate('/app/code-share');
    } catch (err) {
      toast.error(errText(err, 'Deleting a share needs the admin role.'));
      setConfirmDelete(false);
    } finally {
      setBusy('');
    }
  };

  return (
    <>
      <PageHeader title={data?.title || 'Code share'}
        crumb={<Link to="/app/code-share">← All shares</Link>}
        subtitle={data
          ? `${data.filename || languageLabel(data.language)} · owned by ${data.owner_email || 'unknown'} · ${data.view_count || 0} view(s)`
          : 'Loading share…'}
        actions={(
          <>
            <button type="button" className="btn" onClick={share.reload}>Refresh</button>
            <button type="button" className="btn btn-primary" disabled={!data?.can_edit}
              onClick={() => setSyncForm({
                branch: data?.git_branch || 'main',
                commit_message: `Add ${data?.title || 'shared snippet'} from CloudLaunch code share`,
                error: '',
              })}>
              Sync to Git
            </button>
          </>
        )} />

      <Async loading={share.loading} error={share.error} onRetry={share.reload}
        skeleton={<Skeleton rows={6} height={32} />}>
        {data && (
          <>
            <div className="row row-wrap mb-2" style={{ gap: 8 }}>
              <StatusPill status={data.status} />
              <Tag>{languageLabel(data.language)}</Tag>
              <Tag>{data.visibility}</Tag>
              <Tag>score {data.security_score ?? '—'}/100</Tag>
              <Tag>your role: {data.role}</Tag>
              {data.synced_to_git && <StatusPill status="synced" label={`on ${data.git_branch}`} />}
              <span className="tiny faint">updated {fmtAgo(data.updated_at || data.created_at)}</span>
            </div>

            {data.expired && (
              <Banner tone="warn" title="This share has expired">
                Recipients can no longer open the link. Update the expiry to restore access.
              </Banner>
            )}
            {data.status === 'blocked' && (
              <Banner tone="error" title="Blocked by the validator"
                actions={(
                  <button type="button" className="btn btn-sm" onClick={() => setTab('validation')}>
                    Review findings
                  </button>
                )}>
                Critical findings must be resolved before this snippet can be synced to Git.
              </Banner>
            )}
            {data.description && <p className="small dim mb-2">{data.description}</p>}

            <Tabs value={tab} onChange={setTab}
              tabs={[
                { key: 'snippet', label: 'Snippet' },
                { key: 'validation', label: 'Validation' },
                { key: 'access', label: 'Access', count: recipients.length },
                { key: 'audit', label: 'Audit trail' },
              ]} />

            <div className="mt-2">
              {tab === 'snippet' && (
                <Card title="Snippet"
                  subtitle={data.filename || `snippet.${(data.language || 'txt').slice(0, 3)}`}
                  actions={editing ? (
                    <>
                      <button type="button" className="btn btn-sm" disabled={busy === 'save'}
                        onClick={() => { setCode(data.code || ''); setEditing(false); }}>
                        Cancel
                      </button>
                      <button type="button" className="btn btn-sm btn-primary" disabled={busy === 'save'}
                        onClick={saveCode}>
                        {busy === 'save' ? 'Saving…' : 'Save & revalidate'}
                      </button>
                    </>
                  ) : (
                    <button type="button" className="btn btn-sm" disabled={!data.can_edit}
                      onClick={() => setEditing(true)}>
                      Edit snippet
                    </button>
                  )}>
                  {!data.can_edit && (
                    <Banner tone="info" title={`You are ${data.role} on this share`}>
                      Editing requires the editor role. Every save triggers a fresh security scan.
                    </Banner>
                  )}
                  <CodeEditor value={editing ? code : data.code || ''} readOnly={!editing}
                    language={data.language || 'text'} minHeight={320}
                    filename={data.filename || data.title}
                    onChange={setCode} />
                  <dl className="kv mt-2">
                    <dt>Created</dt>
                    <dd>{fmtDate(data.created_at)}</dd>
                    <dt>Expires</dt>
                    <dd>{data.expires_at ? fmtDate(data.expires_at) : 'never'}</dd>
                    <dt>Git branch</dt>
                    <dd>{data.git_branch || 'not synced'}</dd>
                    <dt>Commit</dt>
                    <dd>{data.git_commit_sha ? String(data.git_commit_sha).slice(0, 7) : '—'}</dd>
                  </dl>
                </Card>
              )}

              {tab === 'validation' && (
                <ValidationResultsDisplay shareId={shareId} canRevalidate={!!data.can_edit}
                  onValidated={() => share.reload()} />
              )}

              {tab === 'access' && (
                <Card title="Who can open this share"
                  subtitle="Share roles stack on top of project roles — the highest of the two wins."
                  actions={(
                    <button type="button" className="btn btn-sm btn-primary"
                      disabled={!data.can_manage_permissions}
                      onClick={() => setInvite({ email: '', role: 'viewer', error: '' })}>
                      Grant access
                    </button>
                  )}>
                  <Async loading={permissions.loading} error={permissions.error}
                    onRetry={permissions.reload} skeleton={<Skeleton rows={4} height={34} />}>
                    {owner && (
                      <div className="list-row">
                        <StatusPill status="active" label="owner" tone="violet" />
                        <div style={{ flex: 1, minWidth: 0 }}>
                          <div className="small bold truncate">{owner.name || owner.email}</div>
                          <div className="tiny faint truncate">{owner.email}</div>
                        </div>
                        <span className="tiny faint nowrap">permanent admin</span>
                      </div>
                    )}
                    <DataTable keyField="user_id" rows={recipients}
                      columns={[
                        { key: 'email', header: 'Recipient', render: (r) => (
                          <div style={{ minWidth: 0 }}>
                            <div className="small bold truncate">{r.name || r.email}</div>
                            <div className="tiny faint truncate">{r.email}</div>
                          </div>
                        ) },
                        { key: 'role', header: 'Role', width: 110,
                          render: (r) => <StatusPill status={r.role} label={r.role} /> },
                        { key: 'caps', header: 'Permissions', render: (r) => (
                          <span className="tiny faint">
                            {['can_view', 'can_edit', 'can_share', 'can_delete']
                              .filter((flag) => r[flag])
                              .map((flag) => flag.replace('can_', ''))
                              .join(' · ')}
                          </span>
                        ) },
                        { key: 'created_at', header: 'Granted', width: 150,
                          render: (r) => <span className="small dim">{fmtDate(r.created_at)}</span> },
                        { key: 'actions', header: 'Manage', width: 220, render: (r) => (
                          data.can_manage_permissions ? (
                            <div className="row" style={{ gap: 8 }}>
                              <select value={r.role} aria-label={`Role for ${r.email}`}
                                style={{ maxWidth: 110 }}
                                onChange={(e) => changeRole(r, e.target.value)}>
                                {SHARE_ROLES.map((role) => (
                                  <option key={role.value} value={role.value}>{role.value}</option>
                                ))}
                              </select>
                              <button type="button" className="btn btn-sm btn-danger"
                                onClick={() => revoke(r)}>Revoke</button>
                            </div>
                          ) : <span className="tiny faint">Admin only</span>
                        ) },
                      ]}
                      empty={(
                        <EmptyState icon="⚇" title="No recipients yet"
                          message="Only the owner and project members can open this snippet. Grant someone a share-level role to widen access without touching project membership."
                          action={(
                            <button type="button" className="btn btn-primary"
                              disabled={!data.can_manage_permissions}
                              onClick={() => setInvite({ email: '', role: 'viewer', error: '' })}>
                              Grant access
                            </button>
                          )} />
                      )} />
                  </Async>
                </Card>
              )}

              {tab === 'audit' && (
                <Card title="Access trail"
                  subtitle="Every view, edit, validation, permission change and sync on this share."
                  actions={<button type="button" className="btn btn-sm" onClick={audit.reload}>Refresh</button>}>
                  <Async loading={audit.loading} error={audit.error} onRetry={audit.reload}
                    skeleton={<Skeleton rows={5} height={30} />}>
                    <DataTable keyField="id" rows={auditRows}
                      columns={[
                        { key: 'action', header: 'Action', width: 150, render: (r) => (
                          <StatusPill status={r.action} label={r.action.replace(/_/g, ' ')}
                            tone={ACTION_TONE[r.action] || 'gray'} />
                        ) },
                        { key: 'actor_email', header: 'Actor', width: 200, render: (r) => (
                          <span className="small truncate">{r.actor_email || 'system'}</span>
                        ) },
                        { key: 'detail', header: 'Detail', render: (r) => (
                          <span className="small dim">{r.detail}</span>
                        ) },
                        { key: 'ip_address', header: 'IP', width: 120, render: (r) => (
                          <span className="tiny faint" style={MONO}>{r.ip_address}</span>
                        ) },
                        { key: 'timestamp', header: 'When', width: 160, render: (r) => (
                          <span className="small dim">{fmtDate(r.timestamp)}</span>
                        ) },
                      ]}
                      empty={(
                        <EmptyState icon="☰" title="No activity recorded"
                          message="Views, edits and permission changes appear here as soon as someone touches this share." />
                      )} />
                    <Pagination page={audit.data?.page || 1} pages={audit.data?.pages || 1}
                      onPage={setAuditPage} />
                  </Async>
                </Card>
              )}
            </div>

            <div className="between mt-3">
              <span className="small faint">
                Created {fmtDate(data.created_at)} · link token rotates on every visibility change.
              </span>
              <button type="button" className="btn btn-danger btn-sm" disabled={!data.can_delete}
                onClick={() => setConfirmDelete(true)}>Delete share</button>
            </div>
          </>
        )}
      </Async>

      <Modal open={!!invite} title="Grant share access" onClose={() => setInvite(null)}
        footer={(
          <>
            <button type="button" className="btn" onClick={() => setInvite(null)} disabled={busy === 'grant'}>
              Cancel
            </button>
            <button type="button" className="btn btn-primary" onClick={grant} disabled={busy === 'grant'}>
              {busy === 'grant' ? 'Granting…' : 'Grant access'}
            </button>
          </>
        )}>
        {invite?.error && <Banner tone="error" title="Rejected">{invite.error}</Banner>}
        <TextField label="Recipient email" type="email" value={invite?.email || ''}
          autoComplete="off" placeholder="maya@example.com"
          hint="Unknown addresses get a placeholder account and an in-app invitation."
          onChange={(e) => setInvite((i) => ({ ...i, email: e.target.value, error: '' }))} />
        <SelectField label="Role" value={invite?.role || 'viewer'} options={SHARE_ROLES}
          hint="You can never grant a role above your own."
          onChange={(e) => setInvite((i) => ({ ...i, role: e.target.value }))} />
      </Modal>

      <Modal open={!!syncForm} title="Sync this share to Git" onClose={() => setSyncForm(null)}
        footer={(
          <>
            <button type="button" className="btn" onClick={() => setSyncForm(null)} disabled={busy === 'sync'}>
              Cancel
            </button>
            <button type="button" className="btn btn-primary" onClick={syncToGit} disabled={busy === 'sync'}>
              {busy === 'sync' ? 'Syncing…' : 'Commit & push'}
            </button>
          </>
        )}>
        {syncForm?.error && <Banner tone="error" title="Sync rejected">{syncForm.error}</Banner>}
        <p className="dim small">
          The snippet is committed and pushed to the branch below, which triggers the deploy
          pipeline. Blocked shares are refused until their critical findings are resolved.
        </p>
        <TextField label="Branch" value={syncForm?.branch || ''} style={MONO} spellCheck={false}
          placeholder="main"
          onChange={(e) => setSyncForm((f) => ({ ...f, branch: e.target.value, error: '' }))} />
        <TextAreaField label="Commit message" rows={3} value={syncForm?.commit_message || ''}
          onChange={(e) => setSyncForm((f) => ({ ...f, commit_message: e.target.value }))} />
      </Modal>

      <ConfirmModal open={confirmDelete} title="Delete this share?" tone="danger"
        busy={busy === 'delete'} confirmLabel="Delete permanently"
        message={`“${data?.title || 'This share'}” is removed and every recipient loses access immediately. The audit trail is retained.`}
        onConfirm={remove} onClose={() => setConfirmDelete(false)} />
    </>
  );
}
