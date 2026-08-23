// Audit trail viewer — filters, sorting, expandable detail and CSV/JSON export.
//
// Reads 'projects/{projectId}/audit-logs' when a projectId is supplied (that route needs
// project admin and 403s otherwise, which this component renders as an explicit
// admin-only state) and the account-wide 'audit-logs' otherwise. Both return the same
// paginated envelope: { items, total, page, page_size, pages }.
import { useCallback, useMemo, useState } from 'react';
import { apiUrl } from '../lib/api.js';
import { getToken } from '../lib/auth.js';
import { useApi } from '../lib/hooks.jsx';
import {
  Async, Banner, Card, CodeBlock, EmptyState, Pagination, Skeleton, StatusPill, Tag,
  fmtAgo, fmtDate, toneFor, useToast,
} from '../lib/ui.jsx';
import HelpTip from './HelpTip.jsx';

const PAGE_SIZES = [25, 50, 100];

const BLANK = { q: '', event_type: '', category: '', user_id: '', start: '', end: '' };

// The API answers a role failure with "your role (viewer) cannot perform this action —
// admin required", so match the phrasing rather than a status code we never see.
export const isForbidden = (err) => /\b403\b|forbidden|cannot (perform|read|access)|\b(admin|deployer|editor|viewer) required\b/i
  .test(String(err?.message || err || ''));

// The API filters `event_type` as an action prefix ("deployment" matches deployment.*).
const eventTypesFrom = (actions = []) =>
  [...new Set(actions.map((a) => String(a).split('.')[0]).filter(Boolean))].sort();

const toneForAction = (action = '') => {
  const a = String(action).toLowerCase();
  if (/(fail|denied|revoked|deleted|removed|breach|rejected)/.test(a)) return 'red';
  if (/(rollback|rolled_back|disabled|expired|downgrade|warning)/.test(a)) return 'amber';
  if (/(created|succeeded|success|completed|connected|invited|granted|enabled)/.test(a)) return 'green';
  return 'cyan';
};

const SORTS = {
  timestamp: (r) => r.timestamp || 0,
  action: (r) => String(r.action || ''),
  actor: (r) => String(r.actor_email || r.actor_name || ''),
  category: (r) => String(r.category || ''),
  resource: (r) => `${r.resource_type || ''}${r.resource_id || ''}`,
};

export default function AuditLogViewer({ projectId = '', title = 'Audit trail', className = '' }) {
  const toast = useToast();
  const [filters, setFilters] = useState(BLANK);
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(25);
  const [sort, setSort] = useState({ key: 'timestamp', dir: 'desc' });
  const [openRow, setOpenRow] = useState('');
  const [exporting, setExporting] = useState(false);

  const base = projectId ? `projects/${projectId}/audit-logs` : 'audit-logs';

  const queryString = useMemo(() => {
    const params = new URLSearchParams();
    Object.entries(filters).forEach(([k, v]) => { if (v) params.set(k, v); });
    return params.toString();
  }, [filters]);

  const logs = useApi(
    `${base}?${queryString}${queryString ? '&' : ''}page=${page}&page_size=${pageSize}`,
  );
  const meta = useApi('audit-logs/filters');

  const rows = useMemo(() => {
    const items = Array.isArray(logs.data) ? logs.data : logs.data?.items || [];
    const pick = SORTS[sort.key] || SORTS.timestamp;
    const sorted = [...items].sort((a, b) => {
      const va = pick(a);
      const vb = pick(b);
      if (va === vb) return 0;
      return (va > vb ? 1 : -1) * (sort.dir === 'asc' ? 1 : -1);
    });
    return sorted;
  }, [logs.data, sort]);

  const pages = logs.data?.pages || 1;
  const total = logs.data?.total ?? rows.length;
  const options = meta.data || {};
  const eventTypes = useMemo(() => eventTypesFrom(options.actions), [options.actions]);
  const activeFilters = Object.entries(filters).filter(([, v]) => v);

  const setFilter = useCallback((key, value) => {
    setPage(1);
    setOpenRow('');
    setFilters((f) => ({ ...f, [key]: value }));
  }, []);

  const toggleSort = (key) => {
    setSort((s) => (s.key === key
      ? { key, dir: s.dir === 'asc' ? 'desc' : 'asc' }
      : { key, dir: key === 'timestamp' ? 'desc' : 'asc' }));
  };

  // The export endpoint streams a file, not JSON — so it is fetched directly with the
  // session token and handed to the browser as a blob download.
  const exportLogs = async (format) => {
    setExporting(true);
    try {
      const params = new URLSearchParams(queryString);
      params.set('format', format);
      if (projectId) params.set('project_id', projectId);
      const token = getToken();
      const res = await fetch(apiUrl(`audit-logs/export?${params.toString()}`), {
        headers: token ? { Authorization: `Bearer ${token}` } : {},
      });
      if (!res.ok) {
        const detail = await res.json().then((d) => d.error || d.detail).catch(() => null);
        throw new Error(detail || `export failed (${res.status})`);
      }
      const blob = await res.blob();
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = `audit-logs-${Date.now()}.${format}`;
      document.body.appendChild(a);
      a.click();
      a.remove();
      URL.revokeObjectURL(url);
      toast.success(`${total} row(s) exported as ${format.toUpperCase()}`);
    } catch (err) {
      toast.error(err.message || 'Export failed');
    } finally {
      setExporting(false);
    }
  };

  if (logs.error && isForbidden(logs.error)) {
    return (
      <Card className={className} title={title}>
        <Banner tone="warn" title="Admin access required">
          {String(logs.error.message)}
        </Banner>
        <EmptyState icon="⛨" title="This trail is admin-only"
          message="Reading another team's audit trail needs the admin role on that project. Ask a project admin to grant it, or open your own account-wide trail."
          action={(
            <button type="button" className="btn btn-primary" onClick={logs.reload}>
              Try again
            </button>
          )} />
      </Card>
    );
  }

  const headCell = (key, label, width) => (
    <th key={key} style={{ width, cursor: 'pointer', whiteSpace: 'nowrap' }}
      onClick={() => toggleSort(key)}
      title={`Sort by ${label.toLowerCase()}`}>
      {label}
      <span className="tiny faint" style={{ marginLeft: 5 }}>
        {sort.key === key ? (sort.dir === 'asc' ? '▲' : '▼') : '↕'}
      </span>
    </th>
  );

  return (
    <div className={className}>
      <Card title={(
        <span className="row" style={{ gap: 8 }}>
          {title}
          <HelpTip contextKey="audit" label="" />
        </span>
      )}
        subtitle={projectId
          ? `Every privileged action recorded for this project · ${total} row(s)`
          : `Append-only record of who did what, when and from where · ${total} row(s)`}
        actions={(
          <>
            <button type="button" className="btn btn-sm" onClick={() => { logs.reload(); meta.reload(); }}>
              Refresh
            </button>
            <button type="button" className="btn btn-sm" disabled={exporting || !total}
              onClick={() => exportLogs('json')}>JSON</button>
            <button type="button" className="btn btn-sm btn-primary" disabled={exporting || !total}
              onClick={() => exportLogs('csv')}>
              {exporting ? 'Exporting…' : 'Export CSV'}
            </button>
          </>
        )}>

        <div className="grid grid-3" style={{ gap: 12, marginBottom: 4 }}>
          <div className="field" style={{ marginBottom: 0 }}>
            <label htmlFor="audit-q">Search</label>
            <input id="audit-q" value={filters.q} placeholder="action, actor, resource id…"
              onChange={(e) => setFilter('q', e.target.value)} />
          </div>
          <div className="field" style={{ marginBottom: 0 }}>
            <label htmlFor="audit-event">Event type</label>
            <select id="audit-event" value={filters.event_type}
              onChange={(e) => setFilter('event_type', e.target.value)}>
              <option value="">All events</option>
              {eventTypes.map((t) => <option key={t} value={t}>{t}</option>)}
            </select>
          </div>
          <div className="field" style={{ marginBottom: 0 }}>
            <label htmlFor="audit-category">Category</label>
            <select id="audit-category" value={filters.category}
              onChange={(e) => setFilter('category', e.target.value)}>
              <option value="">All categories</option>
              {(options.categories || []).map((c) => <option key={c} value={c}>{c}</option>)}
            </select>
          </div>
          <div className="field" style={{ marginBottom: 0 }}>
            <label htmlFor="audit-user">User</label>
            <select id="audit-user" value={filters.user_id}
              onChange={(e) => setFilter('user_id', e.target.value)}>
              <option value="">Everyone</option>
              {(options.users || []).map((u) => (
                <option key={u.id} value={u.id}>{u.name || u.email || u.id}</option>
              ))}
            </select>
          </div>
          <div className="field" style={{ marginBottom: 0 }}>
            <label htmlFor="audit-start">From</label>
            <input id="audit-start" type="date" value={filters.start}
              onChange={(e) => setFilter('start', e.target.value)} />
          </div>
          <div className="field" style={{ marginBottom: 0 }}>
            <label htmlFor="audit-end">To</label>
            <input id="audit-end" type="date" value={filters.end}
              onChange={(e) => setFilter('end', e.target.value)} />
          </div>
        </div>

        <div className="between row-wrap mt-2 mb-1" style={{ gap: 10 }}>
          <div className="row row-wrap" style={{ gap: 6 }}>
            {activeFilters.length === 0
              ? <span className="tiny faint">No filters applied — newest first.</span>
              : activeFilters.map(([k, v]) => (
                <button key={k} type="button" className="tag" style={{ cursor: 'pointer' }}
                  onClick={() => setFilter(k, '')} title="Remove this filter">
                  {k.replace('_', ' ')}: {v} ✕
                </button>
              ))}
            {activeFilters.length > 1 && (
              <button type="button" className="linklike tiny"
                onClick={() => { setFilters(BLANK); setPage(1); }}>Clear all</button>
            )}
          </div>
          <label className="row tiny faint" style={{ gap: 6 }}>
            Rows
            <select value={pageSize} style={{ width: 78 }}
              onChange={(e) => { setPageSize(Number(e.target.value)); setPage(1); }}>
              {PAGE_SIZES.map((n) => <option key={n} value={n}>{n}</option>)}
            </select>
          </label>
        </div>

        <Async loading={logs.loading} error={logs.error} onRetry={logs.reload}
          skeleton={<Skeleton rows={6} height={34} />}
          empty={rows.length ? null : (
            <EmptyState icon="☰" title="No audit entries match"
              message={activeFilters.length
                ? 'Every row was filtered out. Widen the date range or clear a filter.'
                : 'Nothing has been recorded yet. Deploy, invite a teammate or change a role and the trail starts filling immediately.'}
              action={activeFilters.length ? (
                <button type="button" className="btn btn-primary"
                  onClick={() => { setFilters(BLANK); setPage(1); }}>Clear filters</button>
              ) : (
                <button type="button" className="btn btn-primary" onClick={logs.reload}>
                  Refresh the trail
                </button>
              )} />
          )}>
          <div className="table-wrap">
            <table className="tbl">
              <thead>
                <tr>
                  <th style={{ width: 34 }} aria-label="Expand" />
                  {headCell('timestamp', 'When', 170)}
                  {headCell('actor', 'Actor', 200)}
                  {headCell('action', 'Action')}
                  {headCell('category', 'Category', 130)}
                  {headCell('resource', 'Resource', 220)}
                </tr>
              </thead>
              <tbody>
                {rows.map((r) => {
                  const open = openRow === r.id;
                  return (
                    <ExpandableRow key={r.id} row={r} open={open}
                      onToggle={() => setOpenRow(open ? '' : r.id)} />
                  );
                })}
              </tbody>
            </table>
          </div>
          <Pagination page={logs.data?.page || page} pages={pages} onPage={(p) => {
            setPage(p);
            setOpenRow('');
          }} />
        </Async>
      </Card>
    </div>
  );
}

/* ------------------------------------------------------------------ row + detail */

function ExpandableRow({ row, open, onToggle }) {
  const changes = row.changes && Object.keys(row.changes).length ? row.changes : null;
  return (
    <>
      <tr className="clickable" onClick={onToggle}>
        <td style={{ color: 'var(--text-faint)' }}>{open ? '▾' : '▸'}</td>
        <td>
          <div className="small mono nowrap">{fmtDate(row.timestamp)}</div>
          <div className="tiny faint">{fmtAgo(row.timestamp)}</div>
        </td>
        <td>
          <div className="small truncate">{row.actor_name || 'system'}</div>
          <div className="tiny faint mono truncate">{row.actor_email || '—'}</div>
        </td>
        <td>
          <StatusPill status={row.action} label={row.action} tone={toneForAction(row.action)} />
        </td>
        <td><span className="small dim">{row.category || '—'}</span></td>
        <td>
          <div className="small truncate">{row.resource_type || '—'}</div>
          <div className="tiny faint mono truncate">{row.resource_id || ''}</div>
        </td>
      </tr>
      {open && (
        <tr>
          <td colSpan={6} style={{ background: 'var(--bg-deep)' }}>
            <div className="grid grid-2" style={{ gap: 16 }}>
              <div>
                <div className="small bold mb-1">Entry</div>
                <dl className="kv">
                  <dt>Log id</dt><dd>{row.id}</dd>
                  <dt>Action</dt><dd>{row.action || '—'}</dd>
                  <dt>Category</dt><dd>{row.category || '—'}</dd>
                  <dt>Resource</dt>
                  <dd>{row.resource_type || '—'}{row.resource_id ? ` · ${row.resource_id}` : ''}</dd>
                  <dt>Project</dt>
                  <dd>{row.project_name || row.project_id || 'account-wide'}</dd>
                  <dt>Actor</dt><dd>{row.actor_email || row.user_id || 'system'}</dd>
                  <dt>IP address</dt><dd>{row.ip_address || 'unrecorded'}</dd>
                  <dt>User agent</dt>
                  <dd className="truncate" title={row.user_agent}>{row.user_agent || '—'}</dd>
                  <dt>Timestamp</dt>
                  <dd>{row.created_at || fmtDate(row.timestamp)}</dd>
                </dl>
              </div>
              <div>
                <div className="between mb-1">
                  <span className="small bold">Changes</span>
                  {row.status && <Tag>{row.status}</Tag>}
                </div>
                {changes
                  ? <CodeBlock>{JSON.stringify(changes, null, 2)}</CodeBlock>
                  : <p className="small faint">This action recorded no structured payload.</p>}
                {row.severity && (
                  <div className="mt-1">
                    <StatusPill status={row.severity} tone={toneFor(row.severity)} />
                  </div>
                )}
              </div>
            </div>
          </td>
        </tr>
      )}
    </>
  );
}
