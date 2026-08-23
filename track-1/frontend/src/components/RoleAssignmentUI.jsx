// Role assignment for the code-share flow: pick a share, preview it, then grant a
// recipient a share-level role. Roles and the granular permission checkboxes are two views
// of the same value — the backend derives can_view/can_edit/can_share/can_delete from the
// role, so ticking a box escalates the role that gets posted.
import { useMemo, useState } from 'react';
import { api } from '../lib/api.js';
import { useApi } from '../lib/hooks.jsx';
import { navigate } from '../lib/router.jsx';
import HelpTip from './HelpTip.jsx';
import {
  Async, Banner, Card, CodeEditor, EmptyState, Field, SelectField, Skeleton, StatusPill,
  Tag, TextField, Tooltip, useToast,
} from '../lib/ui.jsx';

export const SHARE_ROLES = ['viewer', 'editor', 'admin'];
export const roleRank = (role) => ({ viewer: 1, editor: 2, deployer: 2, admin: 3 }[role] || 0);

const ROLE_LABEL = {
  viewer: 'Viewer — read and comment',
  editor: 'Editor — edit and re-share',
  admin: 'Admin — full control, can re-grant',
};

// Hover copy for each share role — the same wording the permission matrix uses.
const ROLE_HELP = {
  viewer: 'Opens the snippet and its validation report. Cannot edit, re-share or delete.',
  editor: 'Everything a viewer can do, plus editing the snippet (which triggers a re-scan) and sharing the link onward.',
  admin: 'Full control of the share: edit, re-share, revoke recipients and delete it. Can grant any role up to admin.',
};

const PERMISSIONS = [
  ['can_view', 'View the snippet and its validation report', 'viewer'],
  ['can_edit', 'Edit the snippet (triggers a re-scan)', 'editor'],
  ['can_share', 'Share the link with other people', 'editor'],
  ['can_delete', 'Delete the share and revoke recipients', 'admin'],
];

const flagsFor = (role) => Object.fromEntries(
  PERMISSIONS.map(([flag, , minRole]) => [flag, roleRank(role) >= roleRank(minRole)]),
);

const EMAIL_RE = /^[^\s@]+@[^\s@]+\.[^\s@]+$/;

export default function RoleAssignmentUI({ projectId }) {
  const toast = useToast();
  const shares = useApi(`code-shares?project_id=${projectId}`, { skip: !projectId });
  const [shareId, setShareId] = useState('');
  const [email, setEmail] = useState('');
  const [role, setRole] = useState('viewer');
  const [emailError, setEmailError] = useState('');
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const [granted, setGranted] = useState(null);

  const items = useMemo(
    () => (Array.isArray(shares.data) ? shares.data : shares.data?.items || []),
    [shares.data],
  );
  const share = items.find((s) => s.id === shareId) || items[0] || null;
  const callerRole = share?.role || 'none';
  const canGrant = roleRank(callerRole) >= roleRank('admin');
  const flags = flagsFor(role);

  const setRoleCapped = (next) => {
    if (roleRank(next) > roleRank(callerRole)) {
      setError(`You are ${callerRole} on this share — you cannot grant ${next}.`);
      return;
    }
    setError('');
    setRole(next);
  };

  const togglePermission = (flag, checked) => {
    const minRole = PERMISSIONS.find(([f]) => f === flag)?.[2] || 'viewer';
    if (checked) {
      setRoleCapped(roleRank(role) >= roleRank(minRole) ? role : minRole);
      return;
    }
    // drop to the highest role that does NOT carry this permission
    const lower = [...SHARE_ROLES].reverse().find((r) => !flagsFor(r)[flag]);
    setRoleCapped(lower || 'viewer');
  };

  const assign = async () => {
    const address = email.trim().toLowerCase();
    setError('');
    setEmailError('');
    if (!EMAIL_RE.test(address)) {
      setEmailError('Enter a valid email address, e.g. maya@example.com');
      return;
    }
    if (!share) return;
    setBusy(true);
    try {
      const res = await api('share/assign-roles', {
        method: 'POST',
        body: { share_id: share.id, recipients: [{ email: address, role }] },
      });
      setGranted(res);
      setEmail('');
      shares.reload();
      toast.success(`${address} is now ${role} on “${share.title}”`);
    } catch (err) {
      setError(err.message);
      toast.error('Could not assign the role');
    } finally {
      setBusy(false);
    }
  };

  // Both sides are undefined when the project has no shares yet — guard, or the
  // `undefined === undefined` match dereferences a null `granted`.
  const recipients = granted && share && granted.share_id === share.id
    ? (granted.permissions || [])
    : [];

  return (
    <Card title="Share access"
      subtitle="Grant someone a role on a code share without adding them to the project."
      actions={(
        <>
          <HelpTip contextKey="code_share" label="" />
          {share ? <StatusPill status={share.status} /> : null}
        </>
      )}>
      <Async loading={shares.loading} error={shares.error} onRetry={shares.reload}
        skeleton={<Skeleton rows={4} height={30} />}
        empty={items.length ? null : (
          <EmptyState icon="⧉" title="No code shares in this project"
            message="Create a share first — validated snippets are what roles get granted against."
            action={(
              <button type="button" className="btn btn-primary"
                onClick={() => navigate('/app/code-share')}>Create a code share</button>
            )} />
        )}>
        <SelectField label="Code share" value={share?.id || ''}
          options={items.map((s) => ({
            value: s.id,
            label: `${s.title} · ${s.language || 'text'} · ${s.recipient_count || 0} recipient(s)`,
          }))}
          onChange={(e) => { setShareId(e.target.value); setError(''); setGranted(null); }} />

        {share && (
          <>
            <div className="row row-wrap mb-1">
              <Tag>your role: {callerRole}</Tag>
              <Tag>score {share.security_score ?? '—'}/100</Tag>
              {share.visibility && <Tag>{share.visibility}</Tag>}
            </div>
            <CodeEditor readOnly value={share.code || ''} language={share.language || 'text'}
              filename={share.filename || share.title} minHeight={150} />
          </>
        )}

        {!canGrant && share && (
          <Banner tone="warn" title="Read-only on this share">
            Granting access needs the admin role on the share (the owner always counts).
            You are {callerRole}.
          </Banner>
        )}

        {error && <Banner tone="error" title="Assignment rejected">{error}</Banner>}

        <div className="grid grid-2 mt-2">
          <TextField label="Recipient email" type="email" value={email} error={emailError}
            placeholder="maya@example.com" autoComplete="off" disabled={!canGrant}
            hint="Unknown addresses get a placeholder account and an in-app invitation."
            onChange={(e) => { setEmail(e.target.value); setEmailError(''); }} />
          <Field label={(
            <span className="row" style={{ gap: 6 }}>Role <Tooltip text={ROLE_HELP[role]} /></span>
          )}
            hint="You can never grant a role above your own — hover a role for what it allows.">
            <select value={role} disabled={!canGrant} aria-label="Role" title={ROLE_HELP[role]}
              onChange={(e) => setRoleCapped(e.target.value)}>
              {SHARE_ROLES.map((r) => (
                <option key={r} value={r} title={ROLE_HELP[r]}>
                  {roleRank(r) > roleRank(callerRole)
                    ? `${ROLE_LABEL[r]} (above your role)`
                    : ROLE_LABEL[r]}
                </option>
              ))}
            </select>
          </Field>
        </div>

        <Field label="Permissions granted"
          hint="These follow from the role — tick one and the role escalates to match.">
          {PERMISSIONS.map(([flag, label, minRole]) => (
            <label className="check-row" key={flag}>
              <input type="checkbox" checked={flags[flag]}
                disabled={!canGrant || flag === 'can_view'
                  || roleRank(minRole) > roleRank(callerRole)}
                onChange={(e) => togglePermission(flag, e.target.checked)} />
              <span>{label}</span>
              <span className="row tiny faint nowrap" style={{ marginLeft: 'auto', gap: 4 }}>
                {minRole}+
                <Tooltip text={`Introduced at the ${minRole} role. ${ROLE_HELP[minRole]}`} />
              </span>
            </label>
          ))}
        </Field>

        <div className="between mt-2">
          <span className="small faint">
            {share ? `Posting to share/assign-roles for “${share.title}”.` : ''}
          </span>
          <button type="button" className="btn btn-primary" disabled={busy || !canGrant || !share}
            onClick={assign}>
            {busy ? 'Assigning…' : `Grant ${role} access`}
          </button>
        </div>

        {recipients.length > 0 && (
          <>
            <div className="small bold mt-2 mb-1">Recipients on this share</div>
            {recipients.map((r) => (
              <div className="list-row" key={r.id || r.user_id}>
                <StatusPill status={r.role === 'admin' ? 'active' : 'info'} label={r.role} />
                <span className="small truncate" style={{ flex: 1 }}>{r.email}</span>
                <span className="tiny faint nowrap">
                  {PERMISSIONS.filter(([f]) => r[f]).map(([f]) => f.replace('can_', '')).join(' · ')}
                </span>
              </div>
            ))}
          </>
        )}
      </Async>
    </Card>
  );
}
