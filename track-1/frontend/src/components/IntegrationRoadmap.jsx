// Public integration roadmap: GET integrations/roadmap grouped into shipped / in progress
// / planned, with category + status filters and a vote button that updates the count
// optimistically and rolls back if the POST is rejected.
import { useMemo, useState } from 'react';
import { api } from '../lib/api.js';
import { useApi } from '../lib/hooks.jsx';
import {
  Async, Banner, Card, EmptyState, Skeleton, StatusPill, Tag, useToast,
} from '../lib/ui.jsx';

// The backend calls shipped items "available"; everything else maps straight through.
const GROUPS = [
  {
    key: 'completed',
    label: 'Shipped',
    tone: 'green',
    match: (s) => ['available', 'completed', 'shipped', 'released', 'done'].includes(s),
    blurb: 'Live today — connect it from the integrations grid.',
  },
  {
    key: 'in_progress',
    label: 'In progress',
    tone: 'amber',
    match: (s) => ['in_progress', 'in-progress', 'beta', 'building'].includes(s),
    blurb: 'Being built now. Votes decide which of these lands first.',
  },
  {
    key: 'planned',
    label: 'Planned',
    tone: 'cyan',
    match: (s) => !['available', 'completed', 'shipped', 'released', 'done', 'in_progress',
      'in-progress', 'beta', 'building'].includes(s),
    blurb: 'Accepted but unscheduled — vote to pull one forward.',
  },
];

const groupFor = (status) => GROUPS.find((g) => g.match(String(status || '').toLowerCase()))
  || GROUPS[2];

const pretty = (s) => String(s || '').replace(/[-_]/g, ' ');

export default function IntegrationRoadmap({ className = '', title = 'Integration roadmap' }) {
  const toast = useToast();
  const roadmap = useApi('integrations/roadmap?page_size=200');
  const [status, setStatus] = useState('');
  const [category, setCategory] = useState('');
  const [votes, setVotes] = useState({});   // id -> optimistic count
  const [voted, setVoted] = useState({});   // id -> true once this session
  const [error, setError] = useState('');

  const items = useMemo(
    () => (Array.isArray(roadmap.data) ? roadmap.data : roadmap.data?.items || []),
    [roadmap.data],
  );
  const categories = roadmap.data?.categories || [];

  const filtered = useMemo(() => items
    .filter((i) => !category || i.category === category)
    .filter((i) => !status || groupFor(i.status).key === status)
    .map((i) => ({ ...i, votes: votes[i.id] ?? i.votes ?? 0 }))
    .sort((a, b) => b.votes - a.votes), [items, category, status, votes]);

  const vote = async (item) => {
    const before = votes[item.id] ?? item.votes ?? 0;
    setError('');
    setVotes((v) => ({ ...v, [item.id]: before + 1 }));   // optimistic
    setVoted((v) => ({ ...v, [item.id]: true }));
    try {
      const res = await api(`integrations/roadmap/${item.id}/vote`, { method: 'POST' });
      setVotes((v) => ({ ...v, [item.id]: res.votes ?? before + 1 }));
      toast.success(`Vote counted for ${item.name}`);
    } catch (err) {
      setVotes((v) => ({ ...v, [item.id]: before }));     // roll back
      setVoted((v) => ({ ...v, [item.id]: false }));
      setError(err.message || 'Vote failed');
      toast.error(err.message || 'Vote failed');
    }
  };

  const counts = useMemo(() => Object.fromEntries(GROUPS.map((g) => [
    g.key, items.filter((i) => groupFor(i.status).key === g.key).length,
  ])), [items]);

  return (
    <Card className={className} title={title}
      subtitle="What is live, what is being built and what is queued — ordered by community votes."
      actions={<button type="button" className="btn btn-sm" onClick={roadmap.reload}>Refresh</button>}>

      <div className="row row-wrap mb-2" style={{ gap: 8 }}>
        <button type="button" className="btn btn-sm" data-active={!status}
          style={!status ? { borderColor: 'var(--accent)', color: 'var(--accent)' } : undefined}
          onClick={() => setStatus('')}>
          All ({items.length})
        </button>
        {GROUPS.map((g) => (
          <button key={g.key} type="button" className="btn btn-sm"
            style={status === g.key
              ? { borderColor: 'var(--accent)', color: 'var(--accent)' } : undefined}
            onClick={() => setStatus(status === g.key ? '' : g.key)}>
            {g.label} ({counts[g.key] || 0})
          </button>
        ))}
        <span className="spacer" />
        <select value={category} style={{ width: 200 }} aria-label="Category"
          onChange={(e) => setCategory(e.target.value)}>
          <option value="">All categories</option>
          {categories.map((c) => <option key={c} value={c}>{pretty(c)}</option>)}
        </select>
      </div>

      {error && <Banner tone="error" title="Vote rejected">{error}</Banner>}

      <Async loading={roadmap.loading} error={roadmap.error} onRetry={roadmap.reload}
        skeleton={<Skeleton rows={5} height={54} />}
        empty={filtered.length ? null : (
          <EmptyState icon="⚯" title="Nothing on the roadmap matches"
            message={items.length
              ? 'No item has that status and category combination. Clear the filters to see the full roadmap.'
              : 'The roadmap has not been published yet. Connected integrations still work from the grid above.'}
            action={(
              <button type="button" className="btn btn-primary"
                onClick={() => { setStatus(''); setCategory(''); }}>
                {items.length ? 'Clear filters' : 'Reload roadmap'}
              </button>
            )} />
        )}>
        <div className="timeline">
          {GROUPS.filter((g) => filtered.some((i) => groupFor(i.status).key === g.key))
            .map((g) => (
              <div className="timeline-item" key={g.key}
                data-tone={g.tone === 'green' ? 'success' : g.tone === 'amber' ? 'warning' : 'info'}>
                <div className="row row-wrap" style={{ gap: 8 }}>
                  <span className="bold">{g.label}</span>
                  <Tag>{filtered.filter((i) => groupFor(i.status).key === g.key).length}</Tag>
                </div>
                <div className="small dim mb-1">{g.blurb}</div>
                <div className="grid grid-3" style={{ gap: 12, marginBottom: 6 }}>
                  {filtered.filter((i) => groupFor(i.status).key === g.key).map((item) => (
                    <RoadmapCard key={item.id} item={item} group={g}
                      voted={!!voted[item.id]} onVote={() => vote(item)} />
                  ))}
                </div>
              </div>
            ))}
        </div>
      </Async>
    </Card>
  );
}

function RoadmapCard({ item, group, voted, onVote }) {
  return (
    <div className="card card-tight" style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
      <div className="between" style={{ alignItems: 'flex-start', gap: 8 }}>
        <div style={{ minWidth: 0 }}>
          <div className="bold small truncate">{item.name}</div>
          <div className="tiny faint mono">{pretty(item.category)}</div>
        </div>
        <StatusPill status={item.status} label={group.label} tone={group.tone} />
      </div>
      <p className="small dim" style={{ flex: 1 }}>{item.description}</p>
      <div className="between">
        <span className="tiny faint nowrap">
          ETA <span className="mono">{item.eta || 'unscheduled'}</span>
        </span>
        <button type="button" className={`btn btn-sm ${voted ? '' : 'btn-primary'}`}
          disabled={voted} onClick={onVote}
          title={voted ? 'You already voted for this in this session' : `Vote for ${item.name}`}>
          ▲ {item.votes}{voted ? ' · voted' : ''}
        </button>
      </div>
    </div>
  );
}
