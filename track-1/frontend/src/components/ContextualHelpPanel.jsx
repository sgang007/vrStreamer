// Contextual documentation, embeddable next to whatever the user is looking at.
//
// Resolution order: GET docs/context/{contextKey} (short inline help + related links) and,
// when that key is unknown or no key was given, GET docs/{topic} (the full article, which
// also resolves by `topic` server-side). Both failing renders an honest error with a link
// into the documentation library rather than an empty box.
import { useMemo } from 'react';
import { useApi } from '../lib/hooks.jsx';
import { Link } from '../lib/router.jsx';
import {
  Async, Card, CodeBlock, EmptyState, Skeleton, Tag,
} from '../lib/ui.jsx';

/* ------------------------------------------------------------------ markdown-lite */

// Docs ship as small markdown documents. Rendering them needs headings, fenced code,
// lists and tables — that is the whole vocabulary the seeded corpus uses, so a dependency
// would be dead weight here.
const INLINE_RE = /(`[^`]+`|\*\*[^*]+\*\*)/g;

function inline(text, keyPrefix = 'i') {
  return String(text).split(INLINE_RE).filter(Boolean).map((part, i) => {
    const key = `${keyPrefix}-${i}`;
    if (part.startsWith('`') && part.endsWith('`') && part.length > 1) {
      return (
        <code key={key} className="mono"
          style={{
            background: 'var(--surface-2)', border: '1px solid var(--border)',
            borderRadius: 5, padding: '1px 5px', fontSize: '.9em',
          }}>
          {part.slice(1, -1)}
        </code>
      );
    }
    if (part.startsWith('**') && part.endsWith('**')) {
      return <strong key={key}>{part.slice(2, -2)}</strong>;
    }
    return <span key={key}>{part}</span>;
  });
}

const isTableRow = (line) => line.trim().startsWith('|');
const isDivider = (line) => /^\s*\|?[\s:|-]+\|[\s:|-]*$/.test(line) && line.includes('-');
const cells = (line) => line.trim().replace(/^\||\|$/g, '').split('|').map((c) => c.trim());

/** Parse markdown into a flat block list. Deliberately forgiving: anything unrecognised
 *  falls through to a paragraph, so a doc never renders as a blank panel. */
export function parseDoc(markdown) {
  const lines = String(markdown || '').replace(/\r\n/g, '\n').split('\n');
  const blocks = [];
  let i = 0;

  while (i < lines.length) {
    const line = lines[i];

    if (line.trim().startsWith('```')) {
      const lang = line.trim().slice(3).trim();
      const body = [];
      i += 1;
      while (i < lines.length && !lines[i].trim().startsWith('```')) {
        body.push(lines[i]);
        i += 1;
      }
      i += 1; // closing fence
      blocks.push({ type: 'code', lang, text: body.join('\n') });
      continue;
    }

    const heading = line.match(/^(#{1,6})\s+(.*)$/);
    if (heading) {
      blocks.push({ type: 'heading', level: heading[1].length, text: heading[2] });
      i += 1;
      continue;
    }

    if (isTableRow(line)) {
      const rows = [];
      while (i < lines.length && isTableRow(lines[i])) {
        if (!isDivider(lines[i])) rows.push(cells(lines[i]));
        i += 1;
      }
      if (rows.length) blocks.push({ type: 'table', head: rows[0], rows: rows.slice(1) });
      continue;
    }

    if (/^\s*[-*]\s+/.test(line)) {
      const items = [];
      while (i < lines.length && /^\s*[-*]\s+/.test(lines[i])) {
        items.push(lines[i].replace(/^\s*[-*]\s+/, ''));
        i += 1;
      }
      blocks.push({ type: 'list', ordered: false, items });
      continue;
    }

    if (/^\s*\d+[.)]\s+/.test(line)) {
      const items = [];
      while (i < lines.length && /^\s*\d+[.)]\s+/.test(lines[i])) {
        items.push(lines[i].replace(/^\s*\d+[.)]\s+/, ''));
        i += 1;
      }
      blocks.push({ type: 'list', ordered: true, items });
      continue;
    }

    if (!line.trim()) { i += 1; continue; }

    const para = [];
    while (i < lines.length && lines[i].trim() && !/^(#{1,6})\s+/.test(lines[i])
      && !lines[i].trim().startsWith('```') && !isTableRow(lines[i])
      && !/^\s*([-*]|\d+[.)])\s+/.test(lines[i])) {
      para.push(lines[i].trim());
      i += 1;
    }
    blocks.push({ type: 'para', text: para.join(' ') });
  }

  return blocks;
}

const HEADING_SIZE = { 1: 19, 2: 16, 3: 14.5, 4: 13.5, 5: 13, 6: 12.5 };

/** Renders a markdown doc body with the studio's typography (mono for code + logs). */
export function DocBody({ content, className = '' }) {
  const blocks = useMemo(() => parseDoc(content), [content]);
  if (!blocks.length) return <p className="small dim">This page has no content yet.</p>;

  return (
    <div className={`doc-body ${className}`} style={{ display: 'grid', gap: 12 }}>
      {blocks.map((b, idx) => {
        const key = `${b.type}-${idx}`;
        if (b.type === 'code') {
          return (
            <div key={key}>
              {b.lang && <div className="tiny faint mono mb-1">{b.lang}</div>}
              <CodeBlock>{b.text}</CodeBlock>
            </div>
          );
        }
        if (b.type === 'heading') {
          const Tag_ = `h${Math.min(6, b.level + 2)}`;
          return (
            <Tag_ key={key} style={{
              fontSize: HEADING_SIZE[b.level] || 13,
              marginTop: idx === 0 ? 0 : 6,
              color: b.level <= 1 ? 'var(--text)' : 'var(--text)',
            }}>
              {b.text}
            </Tag_>
          );
        }
        if (b.type === 'list') {
          const List = b.ordered ? 'ol' : 'ul';
          return (
            <List key={key} style={{
              margin: 0, paddingLeft: 20, display: 'grid', gap: 6,
              fontSize: 13.5, color: 'var(--text-dim)',
            }}>
              {b.items.map((it, j) => <li key={j}>{inline(it, `${key}-${j}`)}</li>)}
            </List>
          );
        }
        if (b.type === 'table') {
          return (
            <div className="table-wrap" key={key}>
              <table className="tbl">
                <thead>
                  <tr>{b.head.map((h, j) => <th key={j}>{inline(h, `${key}-h${j}`)}</th>)}</tr>
                </thead>
                <tbody>
                  {b.rows.map((r, j) => (
                    <tr key={j}>
                      {r.map((c, k) => <td key={k}>{inline(c, `${key}-${j}-${k}`)}</td>)}
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          );
        }
        return (
          <p key={key} style={{ fontSize: 13.5, color: 'var(--text-dim)', lineHeight: 1.65 }}>
            {inline(b.text, key)}
          </p>
        );
      })}
    </div>
  );
}

/* ------------------------------------------------------------------ panel */

export default function ContextualHelpPanel({
  contextKey = '', topic = '', title, compact = false, className = '', showLinks = true,
}) {
  const ctx = useApi(contextKey ? `docs/context/${contextKey}` : null, { skip: !contextKey });
  // Fall back to the full article when there is no context entry for this surface.
  const slug = topic || contextKey;
  const needDoc = !contextKey || !!ctx.error;
  const doc = useApi(needDoc && slug ? `docs/${slug}` : null, { skip: !needDoc || !slug });

  const loading = ctx.loading || doc.loading;
  const failed = (!contextKey || ctx.error) && (doc.error || !slug);

  const view = useMemo(() => {
    if (ctx.data) {
      return {
        title: ctx.data.title || title || 'Help',
        body: ctx.data.body || '',
        links: ctx.data.links || [],
        primary: (ctx.data.links || [])[0]?.slug || slug,
        source: 'context',
      };
    }
    if (doc.data) {
      return {
        title: doc.data.title || title || 'Help',
        body: doc.data.content || doc.data.summary || '',
        links: (doc.data.related_docs || []).map((r) => ({ title: r.title, slug: r.slug })),
        primary: doc.data.slug || slug,
        source: 'doc',
        category: doc.data.category,
      };
    }
    return null;
  }, [ctx.data, doc.data, title, slug]);

  const body = (
    <Async loading={loading} error={failed ? (doc.error || ctx.error) : null}
      onRetry={needDoc ? doc.reload : ctx.reload}
      skeleton={<Skeleton rows={3} height={13} />}
      empty={!loading && !failed && !view ? (
        <EmptyState icon="❍" title="No help for this screen yet"
          message="Nothing is indexed under this context key."
          action={<Link to="/app/docs" className="btn btn-sm">Browse all docs</Link>} />
      ) : null}>
      {view && (
        <>
          <DocBody content={view.body} />
          {showLinks && (
            <div className="row row-wrap mt-2" style={{ gap: 8 }}>
              {(view.links || []).slice(0, 4).map((l) => (
                <Link key={l.slug} to={`/app/docs/${l.slug}`} className="btn btn-sm">
                  {l.title} →
                </Link>
              ))}
              {!view.links?.length && view.primary && (
                <Link to={`/app/docs/${view.primary}`} className="btn btn-sm">
                  Read the full doc →
                </Link>
              )}
            </div>
          )}
        </>
      )}
    </Async>
  );

  if (compact) {
    return (
      <div className={className}>
        {view && (
          <div className="row row-wrap between mb-1">
            <span className="bold small">{view.title}</span>
            {view.category && <Tag>{view.category}</Tag>}
          </div>
        )}
        {body}
      </div>
    );
  }

  return (
    <Card className={className} title={view?.title || title || 'Help'}
      subtitle={contextKey ? `context: ${contextKey}` : `doc: ${slug}`}
      actions={<Link to="/app/docs" className="btn btn-sm">All docs</Link>}>
      {body}
    </Card>
  );
}
