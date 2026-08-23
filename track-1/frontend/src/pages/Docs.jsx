// Documentation library — category sidebar, ranked search and the article reader.
// /app/docs lists the index; /app/docs/:slug renders one article (the router passes
// `slug` in as a prop).
import { useEffect, useMemo, useState } from 'react';
import { useApi } from '../lib/hooks.jsx';
import { Link, navigate } from '../lib/router.jsx';
import ContextualHelpPanel, { DocBody } from '../components/ContextualHelpPanel.jsx';
import HelpTip from '../components/HelpTip.jsx';
import {
  Async, Card, EmptyState, PageHeader, Skeleton, Tag, fmtDate,
} from '../lib/ui.jsx';

// The context keys the backend publishes inline help for — the demo panel walks them.
const CONTEXT_KEYS = [
  'deployments', 'deployment_config', 'logs', 'rollbacks', 'environment',
  'environment_versions', 'git', 'code_share', 'roles', 'audit', 'billing', 'runtime',
];

const pretty = (s) => String(s || '').replace(/[-_]/g, ' ');

export default function Docs({ slug = '' }) {
  const [q, setQ] = useState('');
  const [debounced, setDebounced] = useState('');
  const [category, setCategory] = useState('');
  const [demoKey, setDemoKey] = useState('deployments');

  useEffect(() => {
    const id = setTimeout(() => setDebounced(q.trim()), 250);
    return () => clearTimeout(id);
  }, [q]);

  const index = useApi('docs');
  const searching = debounced.length >= 2;
  const search = useApi(searching ? `docs/search?q=${encodeURIComponent(debounced)}` : null,
    { skip: !searching });
  const article = useApi(slug ? `docs/${slug}` : null, { skip: !slug });

  const all = index.data?.items || [];
  const categories = index.data?.categories || [];
  const results = search.data?.results || [];

  const listed = useMemo(() => {
    const base = searching ? results : all;
    return category ? base.filter((d) => d.category === category) : base;
  }, [searching, results, all, category]);

  return (
    <>
      <PageHeader title="Docs" crumb={slug ? 'Documentation' : undefined}
        subtitle="Deployment, environments, access control and billing — the whole manual, searchable."
        actions={(
          <>
            <HelpTip contextKey="deployments" label="Start here" />
            {slug && (
              <button type="button" className="btn" onClick={() => navigate('/app/docs')}>
                ← All docs
              </button>
            )}
          </>
        )} />

      <div className="row" style={{ alignItems: 'flex-start', gap: 16, flexWrap: 'wrap' }}>
        {/* ------------------------------------------------------------ sidebar */}
        <aside style={{ flex: '1 1 220px', maxWidth: 260, minWidth: 200 }}>
          <Card tight>
            <div className="field" style={{ marginBottom: 10 }}>
              <label htmlFor="doc-search">Search</label>
              <input id="doc-search" value={q} placeholder="rollback, $PORT, SLA…"
                onChange={(e) => setQ(e.target.value)} />
              {searching && (
                <div className="hint">
                  {search.loading ? 'Searching…' : `${search.data?.total ?? 0} match(es)`}
                </div>
              )}
            </div>

            <div className="small bold mb-1">Categories</div>
            <button type="button" className="nav-item" data-active={!category}
              style={{ width: '100%' }} onClick={() => setCategory('')}>
              <span className="nav-icon">◍</span>
              <span>All</span>
              <span className="spacer" />
              <span className="tiny faint">{all.length}</span>
            </button>
            {categories.map((c) => (
              <button key={c} type="button" className="nav-item" data-active={category === c}
                style={{ width: '100%' }}
                onClick={() => setCategory(category === c ? '' : c)}>
                <span className="nav-icon">❍</span>
                <span className="truncate">{pretty(c)}</span>
                <span className="spacer" />
                <span className="tiny faint">
                  {all.filter((d) => d.category === c).length}
                </span>
              </button>
            ))}
          </Card>

          <Card tight className="mt-2" title="Contextual help">
            <p className="small dim mb-1">
              Every screen can embed the same docs inline. Pick a surface to preview what its
              help panel renders.
            </p>
            <select value={demoKey} aria-label="Context key"
              onChange={(e) => setDemoKey(e.target.value)}>
              {CONTEXT_KEYS.map((k) => <option key={k} value={k}>{pretty(k)}</option>)}
            </select>
            <div className="row mt-1" style={{ gap: 8 }}>
              <HelpTip contextKey={demoKey} label="Inline tip" />
            </div>
          </Card>
        </aside>

        {/* ------------------------------------------------------------ main */}
        <div style={{ flex: '3 1 460px', minWidth: 0 }}>
          {slug ? (
            <Card title={article.data?.title || 'Loading…'}
              subtitle={article.data
                ? `${pretty(article.data.category)} · updated ${fmtDate(article.data.updated_at)}`
                : undefined}
              actions={<Link to="/app/docs" className="btn btn-sm">Back to index</Link>}>
              <Async loading={article.loading} error={article.error} onRetry={article.reload}
                skeleton={<Skeleton rows={8} height={14} />}
                empty={article.data ? null : (
                  <EmptyState icon="❍" title="Article not found"
                    message={`Nothing is published under "${slug}".`}
                    action={<Link to="/app/docs" className="btn btn-primary">Browse the library</Link>} />
                )}>
                {article.data && (
                  <>
                    <div className="row row-wrap mb-2" style={{ gap: 6 }}>
                      {(article.data.tags || []).map((t) => <Tag key={t}>{t}</Tag>)}
                    </div>
                    <DocBody content={article.data.content} />
                    {!!(article.data.related_docs || []).length && (
                      <>
                        <div className="small bold mt-3 mb-1">Related</div>
                        <div className="row row-wrap" style={{ gap: 8 }}>
                          {article.data.related_docs.map((r) => (
                            <Link key={r.slug} to={`/app/docs/${r.slug}`} className="btn btn-sm">
                              {r.title} →
                            </Link>
                          ))}
                        </div>
                      </>
                    )}
                  </>
                )}
              </Async>
            </Card>
          ) : (
            <Card title={searching ? `Results for “${debounced}”` : 'All documentation'}
              subtitle={category ? `Filtered to ${pretty(category)}` : `${all.length} articles`}
              actions={<button type="button" className="btn btn-sm" onClick={index.reload}>Refresh</button>}>
              <Async loading={index.loading || search.loading}
                error={index.error || search.error}
                onRetry={() => { index.reload(); search.reload(); }}
                skeleton={<Skeleton rows={6} height={40} />}
                empty={listed.length ? null : (
                  <EmptyState icon="❍"
                    title={searching ? 'No article matches that search' : 'The library is empty'}
                    message={searching
                      ? 'Try a shorter term — search covers titles, tags, summaries and body text.'
                      : 'No documentation has been published for this workspace yet.'}
                    action={(
                      <button type="button" className="btn btn-primary"
                        onClick={() => { setQ(''); setCategory(''); }}>
                        {searching || category ? 'Clear search and filters' : 'Reload the library'}
                      </button>
                    )} />
                )}>
                {listed.map((d) => (
                  <Link key={d.slug} to={`/app/docs/${d.slug}`} className="list-row"
                    style={{ color: 'inherit', textDecoration: 'none', alignItems: 'flex-start' }}>
                    <div style={{ flex: 1, minWidth: 0 }}>
                      <div className="row row-wrap" style={{ gap: 8 }}>
                        <span className="bold small">{d.title}</span>
                        <Tag>{pretty(d.category)}</Tag>
                        {d.score != null && <span className="tiny faint">score {d.score}</span>}
                      </div>
                      <div className="small dim">{d.excerpt || d.summary}</div>
                      <div className="row row-wrap mt-1" style={{ gap: 5 }}>
                        {(d.tags || []).slice(0, 4).map((t) => (
                          <span className="tiny faint mono" key={t}>#{t}</span>
                        ))}
                      </div>
                    </div>
                    <span className="tiny faint nowrap">{fmtDate(d.updated_at)}</span>
                  </Link>
                ))}
              </Async>
            </Card>
          )}

          <ContextualHelpPanel className="mt-2" contextKey={demoKey}
            title={`Inline help · ${pretty(demoKey)}`} />
        </div>
      </div>
    </>
  );
}
