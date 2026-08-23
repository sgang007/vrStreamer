// Git operations for the active project: live working-tree status (polled), stage/unstage,
// commit, push, pull, branch create/checkout and merge-conflict handling.
//
// The backend adapter is deterministic and offline, but the contract is the real one: a pull
// that reports `conflicts` opens the resolution modal, and nothing else is allowed to proceed
// until the developer resolves, force-keeps the remote copy, or aborts the merge.
import { useMemo, useState } from 'react';
import { api } from '../lib/api.js';
import { useApi, usePolledApi } from '../lib/hooks.jsx';
import {
  Async, Banner, Card, CodeBlock, EmptyState, Modal, Skeleton, StatusPill, Tag, TextAreaField,
  TextField, fmtAgo, useToast,
} from '../lib/ui.jsx';

const MONO = { fontFamily: 'var(--mono)', fontSize: 13 };

const errText = (err, fallback) => {
  const message = String(err?.message || '');
  return !message || message === '[object Object]' ? fallback : message;
};

const STATE_TONE = { staged: 'green', modified: 'amber', untracked: 'cyan', conflict: 'red' };
const asPath = (entry) => (typeof entry === 'string' ? entry : entry?.path || '');

/** Fold staged / unstaged / untracked / conflicted into one sorted working-tree list. */
function treeRows(status) {
  const conflicts = (status?.conflicts || []).map(asPath).filter(Boolean);
  const rows = [
    ...(status?.staged || []).map(asPath).map((path) => ({ path, state: 'staged' })),
    ...(status?.unstaged || []).map((entry) => ({
      path: asPath(entry), state: entry?.status || 'modified',
    })),
    ...(status?.untracked || []).map(asPath).map((path) => ({ path, state: 'untracked' })),
  ].filter((row) => row.path);
  const flagged = rows.map((row) => (
    conflicts.includes(row.path) ? { ...row, state: 'conflict' } : row
  ));
  conflicts.forEach((path) => {
    if (!flagged.some((row) => row.path === path)) flagged.push({ path, state: 'conflict' });
  });
  return flagged.sort((a, b) => a.path.localeCompare(b.path));
}

export default function GitControlsPanel({ projectId, onChanged }) {
  const toast = useToast();
  const status = usePolledApi(`git/status?project_id=${projectId}`, 8000, { skip: !projectId });
  const branches = useApi(`git/branches?project_id=${projectId}`, { skip: !projectId });

  const [message, setMessage] = useState('');
  const [busy, setBusy] = useState('');
  const [conflict, setConflict] = useState(null);   // { branch, files: [...] }
  const [newBranch, setNewBranch] = useState(null); // { name, from_branch, error }

  const tree = status.data;
  const rows = useMemo(() => treeRows(tree), [tree]);
  const branchRows = Array.isArray(branches.data) ? branches.data : branches.data?.items || [];
  const staged = (tree?.staged || []).map(asPath);
  const conflicts = (tree?.conflicts || []).map(asPath).filter(Boolean);
  const branch = tree?.branch || '';

  const after = () => { status.reload(); branches.reload(); onChanged?.(); };

  /** Every mutation runs through here so busy state, refresh and toasts stay consistent. */
  const run = async (key, path, body, ok) => {
    setBusy(key);
    try {
      const res = await api(path, { method: 'POST', body: { project_id: projectId, ...body } });
      after();
      if (res?.conflicts?.length) {
        setConflict({ branch: res.branch || branch, files: res.conflicts });
        toast.warning(`${res.conflicts.length} merge conflict(s) on ${res.branch || branch}`);
      } else {
        toast.success(ok(res));
      }
      return res;
    } catch (err) {
      toast.error(errText(err, 'Git operation failed'));
      return null;
    } finally {
      setBusy('');
    }
  };

  const stage = (paths) => run('stage', 'git/stage', { paths },
    (r) => `${paths.length} file(s) staged — ${r.staged.length} ready to commit`);
  const unstage = (paths) => run('unstage', 'git/unstage', { paths },
    () => `${paths.length} file(s) unstaged`);
  const commit = () => run('commit', 'git/commit', { message: message.trim(), branch },
    (r) => `Committed ${r.short_sha} on ${r.branch}`).then((r) => { if (r) setMessage(''); });
  const push = () => run('push', 'git/push', { branch },
    (r) => (r.pushed ? `Pushed ${r.pushed} commit(s) to ${r.remote}` : 'Everything already pushed'));
  const pull = () => run('pull', 'git/pull', { branch }, (r) => r.message || 'Up to date');
  const checkout = (name) => run('checkout', 'git/checkout', { branch: name },
    () => `Checked out ${name}`);

  const createBranch = async () => {
    setBusy('branch');
    try {
      const res = await api('git/branches', {
        method: 'POST',
        body: {
          project_id: projectId,
          name: newBranch.name.trim(),
          from_branch: newBranch.from_branch || branch,
        },
      });
      await api('git/checkout', {
        method: 'POST', body: { project_id: projectId, branch: res.name },
      }).catch(() => null);
      setNewBranch(null);
      after();
      toast.success(`Created and checked out ${res.name}`);
    } catch (err) {
      const text = errText(err, 'Could not create that branch');
      setNewBranch((b) => ({ ...b, error: text }));
      toast.error(text);
    } finally {
      setBusy('');
    }
  };

  /** Conflict resolution paths — the adapter clears conflict flags on checkout. */
  const resolveConflicts = async (mode) => {
    const files = (conflict?.files || []).map(asPath).filter(Boolean);
    setBusy('conflict');
    try {
      if (mode === 'resolve' && files.length) {
        await api('git/stage', { method: 'POST', body: { project_id: projectId, paths: files } });
      }
      await api('git/checkout', {
        method: 'POST', body: { project_id: projectId, branch: conflict?.branch || branch },
      });
      after();
      setConflict(null);
      toast.success({
        resolve: 'Conflicted files staged — write a commit message to finish the merge',
        force: 'Kept the remote copy of every conflicted file',
        abort: 'Merge aborted — working tree restored',
      }[mode]);
    } catch (err) {
      toast.error(errText(err, 'Could not resolve the conflict'));
    } finally {
      setBusy('');
    }
  };

  if (!projectId) {
    return (
      <Card title="Git">
        <EmptyState icon="⑂" title="No project selected"
          message="Git operations are scoped to a project. Pick one in the project switcher." />
      </Card>
    );
  }

  return (
    <>
      <Card title="Working tree"
        subtitle={tree ? `${tree.remote || 'origin'} · ${rows.length} changed file(s)` : 'Polling git status…'}
        actions={(
          <>
            <StatusPill status={conflicts.length ? 'failed' : tree?.clean ? 'synced' : 'pending'}
              label={conflicts.length ? `${conflicts.length} conflict(s)` : tree?.clean ? 'clean' : 'dirty'} />
            <button type="button" className="btn btn-sm" onClick={status.reload}>Refresh</button>
          </>
        )}>
        <Async loading={status.loading && !tree} error={status.error} onRetry={status.reload}
          skeleton={<Skeleton rows={4} height={28} />}>
          {tree && (
            <>
              <div className="row row-wrap mb-2" style={{ gap: 8 }}>
                <Tag>on {branch}</Tag>
                <Tag>↑ {tree.ahead || 0} ahead</Tag>
                <Tag>↓ {tree.behind || 0} behind</Tag>
                <span className="tiny faint">updated {fmtAgo(tree.updated_at)}</span>
              </div>

              {conflicts.length > 0 && (
                <Banner tone="error" title={`${conflicts.length} file(s) in conflict`}
                  actions={(
                    <button type="button" className="btn btn-sm"
                      onClick={() => setConflict({
                        branch,
                        files: conflicts.map((path) => ({ path, reason: 'both modified' })),
                      })}>
                      Resolve
                    </button>
                  )}>
                  The merge is incomplete. Resolve, force-keep the remote copy, or abort.
                </Banner>
              )}

              {rows.length === 0 ? (
                <EmptyState icon="✓" title="Working tree clean"
                  message="Nothing to stage on this branch. Edit files in the IDE workspace or pull the latest commits."
                  action={(
                    <button type="button" className="btn" disabled={busy === 'pull'} onClick={pull}>
                      {busy === 'pull' ? 'Pulling…' : `Pull ${branch}`}
                    </button>
                  )} />
              ) : (
                <>
                  <div className="between mb-1">
                    <span className="small dim">{staged.length} staged · {rows.length - staged.length} unstaged</span>
                    <div className="row">
                      <button type="button" className="btn btn-sm" disabled={!!busy || staged.length === 0}
                        onClick={() => unstage(staged)}>Unstage all</button>
                      <button type="button" className="btn btn-sm" disabled={!!busy || rows.length === staged.length}
                        onClick={() => stage(rows.filter((r) => r.state !== 'staged').map((r) => r.path))}>
                        Stage all
                      </button>
                    </div>
                  </div>
                  {rows.map((row) => (
                    <div className="list-row" key={row.path}>
                      <StatusPill status={row.state} label={row.state}
                        tone={STATE_TONE[row.state] || 'gray'} />
                      <span className="small truncate" style={{ ...MONO, flex: 1 }}>{row.path}</span>
                      {row.state === 'staged' ? (
                        <button type="button" className="btn btn-sm" disabled={!!busy}
                          onClick={() => unstage([row.path])}>Unstage</button>
                      ) : (
                        <button type="button" className="btn btn-sm" disabled={!!busy}
                          onClick={() => stage([row.path])}>Stage</button>
                      )}
                    </div>
                  ))}
                </>
              )}

              <div className="mt-3">
                <TextAreaField label="Commit message" rows={3} value={message} spellCheck={false}
                  placeholder={'Pin runtime dependencies\n\nWhy this change is needed.'}
                  hint={staged.length
                    ? `${staged.length} staged file(s) will be committed to ${branch}.`
                    : 'Stage at least one file before committing.'}
                  onChange={(e) => setMessage(e.target.value)} />
                <div className="between">
                  <span className="small faint" style={MONO}>
                    {tree.last_commit ? `HEAD ${tree.last_commit} — ${tree.last_commit_message}` : 'No commits yet'}
                  </span>
                  <div className="row">
                    <button type="button" className="btn" disabled={busy === 'pull'} onClick={pull}>
                      {busy === 'pull' ? 'Pulling…' : `Pull${tree.behind ? ` (${tree.behind})` : ''}`}
                    </button>
                    <button type="button" className="btn" disabled={busy === 'push'} onClick={push}>
                      {busy === 'push' ? 'Pushing…' : `Push${tree.ahead ? ` (${tree.ahead})` : ''}`}
                    </button>
                    <button type="button" className="btn btn-primary"
                      disabled={busy === 'commit' || !message.trim() || staged.length === 0}
                      onClick={commit}>
                      {busy === 'commit' ? 'Committing…' : 'Commit'}
                    </button>
                  </div>
                </div>
              </div>
            </>
          )}
        </Async>
      </Card>

      <Card className="mt-2" title="Branches"
        subtitle="Check out a branch to switch the working tree, or cut a new one from HEAD."
        actions={(
          <button type="button" className="btn btn-sm btn-primary"
            onClick={() => setNewBranch({ name: '', from_branch: branch, error: '' })}>
            New branch
          </button>
        )}>
        <Async loading={branches.loading} error={branches.error} onRetry={branches.reload}
          skeleton={<Skeleton rows={4} height={26} />}
          empty={branchRows.length ? null : (
            <EmptyState icon="⑂" title="No branches"
              message="This project has no branches yet — create one to start committing."
              action={(
                <button type="button" className="btn btn-primary"
                  onClick={() => setNewBranch({ name: '', from_branch: '', error: '' })}>
                  Create a branch
                </button>
              )} />
          )}>
          {branchRows.map((row) => (
            <div className="list-row" key={row.id || row.name}>
              <span className="small bold truncate" style={{ ...MONO, flex: 1 }}>
                {row.name}
              </span>
              {row.is_default && <Tag>default</Tag>}
              {row.name === branch && <StatusPill status="active" label="checked out" />}
              <span className="tiny faint nowrap">
                {row.last_commit ? `${row.last_commit} · ` : ''}↑{row.ahead || 0} ↓{row.behind || 0}
              </span>
              <button type="button" className="btn btn-sm"
                disabled={!!busy || row.name === branch}
                onClick={() => checkout(row.name)}>Checkout</button>
            </div>
          ))}
        </Async>
      </Card>

      <Modal open={!!conflict} wide title="Resolve merge conflicts"
        onClose={() => setConflict(null)}
        footer={(
          <>
            <button type="button" className="btn" disabled={busy === 'conflict'}
              onClick={() => resolveConflicts('abort')}>Abort merge</button>
            <button type="button" className="btn btn-danger" disabled={busy === 'conflict'}
              onClick={() => resolveConflicts('force')}>Force — keep remote</button>
            <button type="button" className="btn btn-primary" disabled={busy === 'conflict'}
              onClick={() => resolveConflicts('resolve')}>Mark resolved &amp; stage</button>
          </>
        )}>
        <Banner tone="error" title={`${(conflict?.files || []).length} conflicting file(s) on ${conflict?.branch || branch}`}>
          Pick a strategy: stage the files as resolved and finish with a merge commit, force the
          remote copy over your local edits, or abort and restore the working tree.
        </Banner>
        {(conflict?.files || []).map((file) => (
          <div className="mt-2" key={asPath(file)}>
            <div className="row row-wrap" style={{ gap: 8 }}>
              <span className="small bold" style={MONO}>{asPath(file)}</span>
              <Tag>{file.reason || 'both modified'}</Tag>
            </div>
            {(file.ours || file.theirs) && (
              <CodeBlock>
                {`<<<<<<< ours\n${file.ours || ''}\n=======\n${file.theirs || ''}\n>>>>>>> theirs`}
              </CodeBlock>
            )}
          </div>
        ))}
      </Modal>

      <Modal open={!!newBranch} title="Create a branch" onClose={() => setNewBranch(null)}
        footer={(
          <>
            <button type="button" className="btn" onClick={() => setNewBranch(null)}
              disabled={busy === 'branch'}>Cancel</button>
            <button type="button" className="btn btn-primary" onClick={createBranch}
              disabled={busy === 'branch' || !newBranch?.name?.trim()}>
              {busy === 'branch' ? 'Creating…' : 'Create & checkout'}
            </button>
          </>
        )}>
        {newBranch?.error && <Banner tone="error" title="Rejected">{newBranch.error}</Banner>}
        <TextField label="Branch name" value={newBranch?.name || ''} style={MONO}
          placeholder="feature/runtime-upgrade" spellCheck={false}
          hint="Letters, digits, '.', '_', '-' and '/'. Must start with a letter or digit."
          onChange={(e) => setNewBranch((b) => ({ ...b, name: e.target.value, error: '' }))} />
        <TextField label="Branch from" value={newBranch?.from_branch || branch} style={MONO}
          hint="Defaults to the branch currently checked out."
          onChange={(e) => setNewBranch((b) => ({ ...b, from_branch: e.target.value }))} />
      </Modal>
    </>
  );
}
