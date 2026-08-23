// Team & Roles — members, role changes and the permission matrix for the active project,
// plus share-level role assignment for the code-share flow.
import { useCallback, useMemo, useState } from 'react';
import { api } from '../lib/api.js';
import { useApi, useApp } from '../lib/hooks.jsx';
import { navigate } from '../lib/router.jsx';
import RoleAssignmentUI, { roleRank } from '../components/RoleAssignmentUI.jsx';
import ContextualHelpPanel from '../components/ContextualHelpPanel.jsx';
import HelpTip from '../components/HelpTip.jsx';
import {
  Async, Banner, Card, ConfirmModal, DataTable, EmptyState, Modal, PageHeader, SelectField,
  Skeleton, StatusPill, Tag, TextField, Tooltip, fmtDate, initials, useToast,
} from '../lib/ui.jsx';

const MEMBER_ROLES = [
  { value: 'viewer', label: 'Viewer' },
  { value: 'deployer', label: 'Deployer' },
  { value: 'admin', label: 'Admin' },
];

// Fallback copy so a role dropdown always explains itself, even before GET roles lands.
const ROLE_HELP = {
  viewer: 'Read-only: sees deployments, logs and configuration but changes nothing.',
  deployer: 'Ships releases and edits environment configuration. Cannot manage members or billing.',
  editor: 'Same rank as deployer: edits configuration and ships releases.',
  admin: 'Full control: members, roles, billing, integrations and destructive actions.',
};

const ROLE_TONE = { admin: 'violet', deployer: 'cyan', editor: 'cyan', viewer: 'gray' };
const EMAIL_RE = /^[^\s@]+@[^\s@]+\.[^\s@]+$/;

export default function Team() {
  const toast = useToast();
  const { project, loading: projectsLoading } = useApp();
  const projectId = project?.id || '';
  const members = useApi(`projects/${projectId}/members`, { skip: !projectId });
  const roles = useApi('roles');
  // Optional enhancement owned by another module — the roles catalogue below is the
  // source of truth, so a 404 here just means the richer matrix is not published yet.
  const matrix = useApi('permissions/matrix');

  const [invite, setInvite] = useState(null);      // { email, role, error }
  const [removing, setRemoving] = useState(null);  // member row
  const [busy, setBusy] = useState(false);
  const [rowError, setRowError] = useState('');

  const isAdmin = roleRank(project?.role) >= roleRank('admin');
  const rows = useMemo(
    () => (Array.isArray(members.data) ? members.data : members.data?.items || []),
    [members.data],
  );

  const roleList = useMemo(
    () => (Array.isArray(roles.data) ? roles.data : roles.data?.items || []),
    [roles.data],
  );
  const describe = useCallback((key) => {
    const found = roleList.find((r) => r.key === key || r.key === (key === 'deployer' ? 'editor' : key));
    return found?.description || ROLE_HELP[key] || `The ${key} role.`;
  }, [roleList]);

  const openInvite = () => setInvite({ email: '', role: 'viewer', error: '' });

  const submitInvite = async () => {
    const email = (invite?.email || '').trim().toLowerCase();
    if (!EMAIL_RE.test(email)) {
      setInvite((i) => ({ ...i, error: 'Enter a valid email address.' }));
      return;
    }
    setBusy(true);
    try {
      await api(`projects/${projectId}/members`, {
        method: 'POST', body: { email, role: invite.role },
      });
      members.reload();
      setInvite(null);
      toast.success(`${email} invited as ${invite.role}`);
    } catch (err) {
      setInvite((i) => ({ ...i, error: err.message }));
      toast.error('Invite failed');
    } finally {
      setBusy(false);
    }
  };

  const changeRole = async (member, role) => {
    setRowError('');
    try {
      await api(`projects/${projectId}/members/${member.user_id}`, {
        method: 'PUT', body: { role },
      });
      members.reload();
      toast.success(`${member.email} is now ${role}`);
    } catch (err) {
      setRowError(err.message);
      toast.error(err.message);
    }
  };

  const removeMember = async () => {
    setBusy(true);
    setRowError('');
    try {
      await api(`projects/${projectId}/members/${removing.user_id}`, { method: 'DELETE' });
      members.reload();
      toast.success(`${removing.email} removed from ${project.name}`);
      setRemoving(null);
    } catch (err) {
      setRowError(err.message);
      toast.error(err.message);
      setRemoving(null);
    } finally {
      setBusy(false);
    }
  };

  const columns = [
    {
      key: 'name',
      header: 'Member',
      render: (m) => (
        <div className="row" style={{ gap: 10 }}>
          <span className="avatar">{initials(m.name || m.email)}</span>
          <div style={{ minWidth: 0 }}>
            <div className="small bold truncate">{m.name || m.email}</div>
            <div className="tiny faint truncate">{m.email}</div>
          </div>
        </div>
      ),
    },
    {
      key: 'role',
      header: (
        <span className="row" style={{ gap: 6 }}>
          Role
          <Tooltip text="Roles are cumulative: viewer < deployer < admin." />
        </span>
      ),
      width: 170,
      render: (m) => (
        <span className="row" style={{ gap: 6 }}>
          <StatusPill status={m.role} label={m.role} tone={ROLE_TONE[m.role] || 'gray'} />
          <Tooltip text={describe(m.role)} />
          {m.is_owner && <Tag>owner</Tag>}
        </span>
      ),
    },
    {
      key: 'created_at',
      header: 'Joined',
      width: 170,
      render: (m) => <span className="small dim">{fmtDate(m.created_at)}</span>,
    },
    {
      key: 'actions',
      header: 'Manage',
      width: 260,
      render: (m) => {
        if (m.is_owner) {
          return (
            <span className="row" style={{ gap: 6 }}>
              <span className="tiny faint">Permanent admin</span>
              <Tooltip text="Ownership must be transferred before the owner's role can change." />
            </span>
          );
        }
        if (!isAdmin) return <span className="tiny faint">Admin only</span>;
        return (
          <div className="row" style={{ gap: 8 }}>
            <select value={m.role === 'editor' ? 'deployer' : m.role} aria-label={`Role for ${m.email}`}
              style={{ maxWidth: 130 }}
              title={describe(m.role)}
              onChange={(e) => changeRole(m, e.target.value)}>
              {MEMBER_ROLES.map((r) => (
                <option key={r.value} value={r.value} title={describe(r.value)}>{r.label}</option>
              ))}
            </select>
            <Tooltip text={describe(m.role === 'editor' ? 'deployer' : m.role)} />
            <button type="button" className="btn btn-sm btn-danger"
              onClick={() => setRemoving(m)}>Remove</button>
          </div>
        );
      },
    },
  ];

  if (!projectsLoading && !project) {
    return (
      <>
        <PageHeader title="Team & Roles" subtitle="Members and permissions are scoped to a project." />
        <Card>
          <EmptyState icon="⚇" title="No project selected"
            message="Team management needs an active project. Create one, then pick it in the project switcher."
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
      <PageHeader
        title="Team & Roles"
        crumb={project?.name}
        subtitle="Who can see, deploy and administer this project — and what each role actually allows."
        actions={(
          <>
            <HelpTip contextKey="roles" label="Role model" />
            <button type="button" className="btn btn-primary" onClick={openInvite} disabled={!isAdmin}>
              Invite a teammate
            </button>
          </>
        )} />

      {!isAdmin && (
        <Banner tone="info" title={`You are ${project?.role || 'a viewer'} on ${project?.name || 'this project'}`}>
          Roles are read-only for you. Ask an admin to change membership.
        </Banner>
      )}
      {rowError && <Banner tone="error" title="That change was rejected">{rowError}</Banner>}

      <Card title="Members" subtitle={`${rows.length} with access to ${project?.name || 'this project'}`}
        actions={<button type="button" className="btn btn-sm" onClick={members.reload}>Refresh</button>}>
        <Async loading={members.loading || projectsLoading} error={members.error}
          onRetry={members.reload} skeleton={<Skeleton rows={5} height={44} />}>
          <DataTable columns={columns} rows={rows} keyField="user_id"
            empty={(
              <EmptyState icon="⚇" title="No members yet"
                message="This project is a solo effort so far. Invite someone and pick the role they need."
                action={(
                  <button type="button" className="btn btn-primary" onClick={openInvite}
                    disabled={!isAdmin}>Invite a teammate</button>
                )} />
            )} />
        </Async>
      </Card>

      <div className="grid grid-2 mt-2">
        <RolesReference state={roles} matrix={matrix} />
        <div className="col">
          <RoleAssignmentUI projectId={projectId} />
          <ContextualHelpPanel contextKey="roles" title="Choosing a role" />
        </div>
      </div>

      <Modal open={!!invite} title="Invite a teammate" onClose={() => setInvite(null)}
        footer={(
          <>
            <button type="button" className="btn" onClick={() => setInvite(null)} disabled={busy}>
              Cancel
            </button>
            <button type="button" className="btn btn-primary" onClick={submitInvite} disabled={busy}>
              {busy ? 'Inviting…' : 'Send invite'}
            </button>
          </>
        )}>
        {invite?.error && <Banner tone="error" title="Invite rejected">{invite.error}</Banner>}
        <TextField label="Email" type="email" value={invite?.email || ''} autoComplete="off"
          placeholder="maya@example.com"
          hint="Unknown addresses get a placeholder account that activates when they set a password."
          onChange={(e) => setInvite((i) => ({ ...i, email: e.target.value, error: '' }))} />
        <SelectField label="Role" value={invite?.role || 'viewer'} options={MEMBER_ROLES}
          hint="Deployer is stored as the editor rank — same capabilities, either name works."
          onChange={(e) => setInvite((i) => ({ ...i, role: e.target.value }))} />
      </Modal>

      <ConfirmModal open={!!removing} title="Remove member?" tone="danger" busy={busy}
        confirmLabel="Remove access"
        message={removing
          ? `${removing.email} loses all access to ${project?.name || 'this project'} immediately. Code shares granted to them directly are unaffected.`
          : ''}
        onConfirm={removeMember} onClose={() => setRemoving(null)} />
    </>
  );
}

/* ------------------------------------------------------------------ role matrix */

const META_CAPABILITY = /^everything a .* can do$/i;

/** Build a real permission matrix from GET /api/roles: a capability introduced at rank N
 *  is held by every role of rank >= N, which is exactly how the backend ranks roles. */
function buildMatrix(roleList) {
  const groups = [];
  roleList.forEach((role) => {
    const group = groups.find((g) => g.rank === role.rank);
    if (group) group.keys.push(role.key);
    else groups.push({ rank: role.rank, keys: [role.key], description: role.description });
  });
  groups.sort((a, b) => a.rank - b.rank);

  const minRank = new Map();
  roleList.forEach((role) => {
    (role.capabilities || []).forEach((capability) => {
      if (META_CAPABILITY.test(capability)) return;
      const current = minRank.get(capability);
      if (current == null || role.rank < current) minRank.set(capability, role.rank);
    });
  });
  const capabilities = [...minRank.entries()]
    .map(([capability, rank]) => ({ capability, rank }))
    .sort((a, b) => a.rank - b.rank || a.capability.localeCompare(b.capability));

  return { groups, capabilities };
}

/** Normalise the optional GET permissions/matrix payload. Its shape is owned by another
 *  module, so anything unrecognised returns null and the roles-derived matrix is used. */
function normaliseMatrix(data) {
  if (!data || typeof data !== 'object') return null;
  const rawRows = data.actions || data.permissions || data.matrix || data.items;
  if (!Array.isArray(rawRows) || !rawRows.length) return null;

  const rows = rawRows.map((r) => {
    if (!r || typeof r !== 'object') return null;
    const label = r.label || r.action || r.capability || r.name || r.key;
    const allowed = Array.isArray(r.allowed_roles) ? r.allowed_roles
      : Array.isArray(r.allowed) ? r.allowed
        : Array.isArray(r.roles) ? r.roles
          : Object.entries(r.roles || {}).filter(([, v]) => v).map(([k]) => k);
    return label
      ? {
        label: String(label),
        description: r.description || '',
        minRole: r.min_role || '',
        allowed: allowed.map(String),
      }
      : null;
  }).filter(Boolean);
  if (!rows.length) return null;

  const declared = Array.isArray(data.roles)
    ? data.roles.map((r) => (typeof r === 'string' ? r : r.role || r.key || r.name))
    : Object.keys(data.roles || data.role_ranks || {});
  const cols = [...new Set((declared.filter(Boolean).length
    ? declared.filter(Boolean)
    : rows.flatMap((r) => r.allowed)).map(String))];
  return cols.length ? { cols, rows } : null;
}

function RolesReference({ state, matrix }) {
  const roleList = Array.isArray(state.data) ? state.data : state.data?.items || [];
  const { groups, capabilities } = useMemo(() => buildMatrix(roleList), [roleList]);
  const published = useMemo(() => normaliseMatrix(matrix?.data), [matrix?.data]);

  return (
    <Card title="Permission matrix"
      subtitle={published
        ? 'Published action × role matrix, cross-checked against the role catalogue.'
        : 'Straight from the backend role catalogue — ranks are cumulative.'}>
      <Async loading={state.loading} error={state.error} onRetry={state.reload}
        skeleton={<Skeleton rows={6} height={26} />}
        empty={capabilities.length || published ? null : (
          <EmptyState icon="⚿" title="No roles published"
            message="The role catalogue is empty, so permissions cannot be explained yet." />
        )}>
        {published && (
          <div className="table-wrap mb-2">
            <table className="tbl">
              <thead>
                <tr>
                  <th>Action</th>
                  {published.cols.map((c) => (
                    <th key={c} style={{ width: 110, textAlign: 'center' }}>{c}</th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {published.rows.map((row) => (
                  <tr key={row.label}>
                    <td>
                      <span className="row" style={{ gap: 6 }}>
                        {row.label}
                        {row.description && <Tooltip text={row.description} />}
                      </span>
                      {row.minRole && (
                        <div className="tiny faint">requires {row.minRole}+</div>
                      )}
                    </td>
                    {published.cols.map((c) => (
                      <td key={c} style={{ textAlign: 'center' }}>
                        {row.allowed.includes(c)
                          ? <span className="ok bold">✓</span>
                          : <span className="faint">—</span>}
                      </td>
                    ))}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
        {published && (
          <div className="small bold mb-1">Capabilities by rank</div>
        )}
        <div className="table-wrap">
          <table className="tbl">
            <thead>
              <tr>
                <th>Capability</th>
                {groups.map((g) => (
                  <th key={g.rank} style={{ width: 110, textAlign: 'center' }}>
                    {g.keys.join(' / ')}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {capabilities.map((row) => (
                <tr key={row.capability}>
                  <td>{row.capability}</td>
                  {groups.map((g) => (
                    <td key={g.rank} style={{ textAlign: 'center' }}>
                      {g.rank >= row.rank
                        ? <span className="ok bold">✓</span>
                        : <span className="faint">—</span>}
                    </td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
        <div className="mt-2">
          {groups.map((g) => (
            <div className="list-row" key={g.rank}>
              <StatusPill status={g.keys[0]} label={g.keys.join(' / ')}
                tone={ROLE_TONE[g.keys[0]] || 'gray'} />
              <span className="small dim" style={{ flex: 1 }}>{g.description}</span>
            </div>
          ))}
        </div>
      </Async>
    </Card>
  );
}
