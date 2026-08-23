// Shared UI kit — every screen composes these so the dark developer-tool look stays
// consistent. Styling lives in styles.css; these components only apply the class names.
import {
  createContext, useCallback, useContext, useEffect, useMemo, useRef, useState,
} from 'react';

/* ------------------------------------------------------------------ formatting */

export const fmtDate = (ts) => {
  if (!ts && ts !== 0) return '—';
  const d = typeof ts === 'number' ? new Date(ts * (ts > 1e11 ? 1 : 1000)) : new Date(ts);
  if (Number.isNaN(d.getTime())) return String(ts);
  return d.toLocaleString(undefined, {
    month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit',
  });
};

export const fmtTime = (ts) => {
  if (!ts && ts !== 0) return '—';
  const d = typeof ts === 'number' ? new Date(ts * (ts > 1e11 ? 1 : 1000)) : new Date(ts);
  if (Number.isNaN(d.getTime())) return String(ts);
  return d.toLocaleTimeString(undefined, { hour: '2-digit', minute: '2-digit', second: '2-digit' });
};

export const fmtAgo = (ts) => {
  if (!ts && ts !== 0) return '—';
  const secs = Math.max(0, Math.floor(Date.now() / 1000) - (ts > 1e11 ? ts / 1000 : ts));
  if (secs < 60) return `${secs}s ago`;
  if (secs < 3600) return `${Math.floor(secs / 60)}m ago`;
  if (secs < 86400) return `${Math.floor(secs / 3600)}h ago`;
  return `${Math.floor(secs / 86400)}d ago`;
};

export const fmtMoney = (n) => (n === 0 ? 'Free' : `$${Number(n || 0).toFixed(2).replace(/\.00$/, '')}`);
export const fmtPct = (n, digits = 2) => `${Number(n || 0).toFixed(digits)}%`;
export const initials = (s = '') => s.trim().split(/[\s@.]+/).filter(Boolean).slice(0, 2)
  .map((w) => w[0]?.toUpperCase()).join('') || '?';

/* ------------------------------------------------------------------ status */

const TONE_BY_STATUS = {
  success: 'green', succeeded: 'green', deployed: 'green', healthy: 'green', active: 'green',
  passed: 'green', available: 'green', connected: 'green', online: 'green', resolved: 'green',
  synced: 'green', completed: 'green', ok: 'green', enabled: 'green', paid: 'green',
  pending: 'amber', queued: 'amber', running: 'amber', building: 'amber', syncing: 'amber',
  warning: 'amber', degraded: 'amber', in_progress: 'amber', paused: 'amber', retrying: 'amber',
  planned: 'amber', trialing: 'amber', partial: 'amber', 'out-of-sync': 'amber',
  failed: 'red', error: 'red', failure: 'red', critical: 'red', down: 'red', cancelled: 'red',
  canceled: 'red', blocked: 'red', rejected: 'red', breached: 'red', disabled: 'red',
  rolled_back: 'violet', rollback: 'violet', info: 'cyan', draft: 'gray', unknown: 'gray',
};

export const toneFor = (status) => TONE_BY_STATUS[String(status || '').toLowerCase()] || 'gray';

export function StatusPill({ status, label, tone, className = '' }) {
  const t = tone || toneFor(status);
  return (
    <span className={`pill pill-${t} ${className}`}>
      <span className="dot" />
      {(label ?? String(status ?? 'unknown')).replace(/_/g, ' ')}
    </span>
  );
}

export const Tag = ({ children, className = '' }) => (
  <span className={`tag ${className}`}>{children}</span>
);

/* ------------------------------------------------------------------ layout */

export function Card({ title, subtitle, actions, children, className = '', tight = false, ...rest }) {
  return (
    <section className={`card ${tight ? 'card-tight' : ''} ${className}`} {...rest}>
      {(title || actions) && (
        <div className="card-head">
          <div>
            {title && <h3>{title}</h3>}
            {subtitle && <div className="card-sub">{subtitle}</div>}
          </div>
          {actions && <div className="row row-wrap">{actions}</div>}
        </div>
      )}
      {children}
    </section>
  );
}

export function PageHeader({ title, subtitle, actions, crumb }) {
  return (
    <header className="page-head">
      {crumb && <div className="crumb">{crumb}</div>}
      <div className="between">
        <div>
          <h1>{title}</h1>
          {subtitle && <p className="page-sub">{subtitle}</p>}
        </div>
        {actions && <div className="row row-wrap">{actions}</div>}
      </div>
    </header>
  );
}

export function Stat({ label, value, delta, tone }) {
  return (
    <div className="stat">
      <div className="label">{label}</div>
      <div className={`value ${tone ? `${tone}` : ''}`}>{value}</div>
      {delta && <div className="delta">{delta}</div>}
    </div>
  );
}

export function Bar({ value, max = 100, tone = '' }) {
  const pct = Math.max(0, Math.min(100, (Number(value) / (Number(max) || 1)) * 100));
  return <div className={`bar ${tone}`}><i style={{ width: `${pct}%` }} /></div>;
}

export function Donut({ value, label }) {
  return (
    <div className="donut" style={{ '--pct': Math.max(0, Math.min(100, value)) }}>
      <span>{label ?? `${Math.round(value)}%`}</span>
    </div>
  );
}

export function Spark({ points = [], tones = [] }) {
  const max = Math.max(1, ...points.map(Number));
  return (
    <div className="spark">
      {points.map((p, i) => (
        <i key={i} data-tone={tones[i]} style={{ height: `${(Number(p) / max) * 100}%` }}
          title={String(p)} />
      ))}
    </div>
  );
}

export function Tabs({ tabs, value, onChange }) {
  return (
    <div className="tabs" role="tablist">
      {tabs.map((t) => (
        <button key={t.key} type="button" role="tab" className="tab"
          data-active={value === t.key} onClick={() => onChange(t.key)}>
          {t.label}{t.count != null ? ` (${t.count})` : ''}
        </button>
      ))}
    </div>
  );
}

/* ------------------------------------------------------------------ states */

export function Skeleton({ rows = 3, height = 14 }) {
  return (
    <div className="col" aria-busy="true" aria-label="Loading">
      {Array.from({ length: rows }).map((_, i) => (
        <div key={i} className="skel" style={{ height, width: `${100 - i * 7}%` }} />
      ))}
    </div>
  );
}

export function EmptyState({ icon = '◍', title, message, action, className = '' }) {
  return (
    <div className={`empty ${className}`}>
      <div className="empty-icon">{icon}</div>
      <h4>{title}</h4>
      {message && <p>{message}</p>}
      {action}
    </div>
  );
}

export function ErrorState({ error, onRetry }) {
  return (
    <div className="banner banner-error">
      <span className="banner-icon">✕</span>
      <div>
        <div className="bold">Something went wrong</div>
        <div className="small dim">{String(error?.message || error || 'Unknown error')}</div>
        {onRetry && <button type="button" className="btn btn-sm mt-1" onClick={onRetry}>Retry</button>}
      </div>
    </div>
  );
}

export function Banner({ tone = 'info', title, children, actions, icon }) {
  const icons = { info: 'ℹ', success: '✓', warn: '⚠', warning: '⚠', error: '✕' };
  const cls = tone === 'warning' ? 'warn' : tone;
  return (
    <div className={`banner banner-${cls}`}>
      <span className="banner-icon">{icon || icons[tone] || 'ℹ'}</span>
      <div style={{ flex: 1 }}>
        {title && <div className="bold">{title}</div>}
        {children && <div className="small">{children}</div>}
      </div>
      {actions && <div className="row">{actions}</div>}
    </div>
  );
}

/** Renders loading / error / empty / content for an async resource in one place. */
export function Async({ loading, error, empty, onRetry, skeleton, children }) {
  if (loading) return skeleton || <Skeleton />;
  if (error) return <ErrorState error={error} onRetry={onRetry} />;
  if (empty) return empty;
  return children;
}

/* ------------------------------------------------------------------ forms */

export function Field({ label, hint, error, children, htmlFor }) {
  return (
    <div className="field">
      {label && <label htmlFor={htmlFor}>{label}</label>}
      {children}
      {hint && !error && <div className="hint">{hint}</div>}
      {error && <div className="err">{error}</div>}
    </div>
  );
}

export function TextField({ label, hint, error, ...rest }) {
  return <Field label={label} hint={hint} error={error}><input {...rest} /></Field>;
}

export function SelectField({ label, hint, error, options = [], ...rest }) {
  return (
    <Field label={label} hint={hint} error={error}>
      <select {...rest}>
        {options.map((o) => (
          typeof o === 'string'
            ? <option key={o} value={o}>{o}</option>
            : <option key={o.value} value={o.value}>{o.label}</option>
        ))}
      </select>
    </Field>
  );
}

export function TextAreaField({ label, hint, error, ...rest }) {
  return <Field label={label} hint={hint} error={error}><textarea {...rest} /></Field>;
}

export function Toggle({ checked, onChange, label, disabled }) {
  const btn = (
    <button type="button" className="toggle" data-on={!!checked} disabled={disabled}
      aria-pressed={!!checked} aria-label={label || 'toggle'}
      onClick={() => !disabled && onChange?.(!checked)} />
  );
  if (!label) return btn;
  return <div className="row">{btn}<span className="small">{label}</span></div>;
}

export function Tooltip({ text, children }) {
  const [open, setOpen] = useState(false);
  return (
    <span className="tip" onMouseEnter={() => setOpen(true)} onMouseLeave={() => setOpen(false)}
      onFocus={() => setOpen(true)} onBlur={() => setOpen(false)}>
      {children || <button type="button" className="tip-mark" aria-label={text}>?</button>}
      {open && <span className="tip-body" role="tooltip">{text}</span>}
    </span>
  );
}

/* ------------------------------------------------------------------ overlays */

export function Modal({ open, title, onClose, children, footer, wide = false }) {
  useEffect(() => {
    if (!open) return undefined;
    const onKey = (e) => e.key === 'Escape' && onClose?.();
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [open, onClose]);
  if (!open) return null;
  return (
    <div className="modal-backdrop" onMouseDown={(e) => e.target === e.currentTarget && onClose?.()}>
      <div className={`modal ${wide ? 'modal-wide' : ''}`} role="dialog" aria-modal="true"
        aria-label={typeof title === 'string' ? title : 'dialog'}>
        <div className="modal-head">
          <h3>{title}</h3>
          <button type="button" className="icon-btn" onClick={onClose} aria-label="Close">✕</button>
        </div>
        <div className="modal-body">{children}</div>
        {footer && <div className="modal-foot">{footer}</div>}
      </div>
    </div>
  );
}

export function ConfirmModal({
  open, title, message, confirmLabel = 'Confirm', tone = 'primary', onConfirm, onClose, busy,
}) {
  return (
    <Modal open={open} title={title} onClose={onClose}
      footer={(
        <>
          <button type="button" className="btn" onClick={onClose} disabled={busy}>Cancel</button>
          <button type="button" className={`btn btn-${tone}`} onClick={onConfirm} disabled={busy}>
            {busy ? 'Working…' : confirmLabel}
          </button>
        </>
      )}>
      <p className="dim small">{message}</p>
    </Modal>
  );
}

/* ------------------------------------------------------------------ toasts */

const ToastCtx = createContext(() => {});
export const useToast = () => useContext(ToastCtx);

export function ToastProvider({ children }) {
  const [items, setItems] = useState([]);
  const push = useCallback((message, tone = 'info') => {
    const id = Math.random().toString(36).slice(2);
    setItems((prev) => [...prev, { id, message, tone }]);
    setTimeout(() => setItems((prev) => prev.filter((t) => t.id !== id)), 4200);
  }, []);
  const value = useMemo(() => Object.assign(push, {
    success: (m) => push(m, 'success'),
    error: (m) => push(m, 'error'),
    warning: (m) => push(m, 'warning'),
    info: (m) => push(m, 'info'),
  }), [push]);
  return (
    <ToastCtx.Provider value={value}>
      {children}
      <div className="toast-stack">
        {items.map((t) => (
          <div key={t.id} className={`toast toast-${t.tone}`} role="status">
            <div className="small">{t.message}</div>
          </div>
        ))}
      </div>
    </ToastCtx.Provider>
  );
}

/* ------------------------------------------------------------------ code + logs */

const LANG_LABEL = {
  javascript: 'JavaScript', typescript: 'TypeScript', python: 'Python', yaml: 'YAML',
  dockerfile: 'Dockerfile', json: 'JSON', go: 'Go', ruby: 'Ruby', bash: 'Shell', sql: 'SQL',
};

export const LANGUAGES = Object.keys(LANG_LABEL);
export const languageLabel = (l) => LANG_LABEL[l] || l || 'Plain text';

/**
 * Lightweight embedded editor: monospace surface with language chip, line count and a
 * read-only mode. Deliberately dependency-free so it loads instantly in the preview.
 */
export function CodeEditor({
  value, onChange, language = 'javascript', filename, readOnly = false, minHeight = 260, actions,
}) {
  const lines = String(value || '').split('\n').length;
  return (
    <div className="editor">
      <div className="editor-bar">
        <span className="row" style={{ gap: 8 }}>
          <span className="accent">{filename || `snippet.${language.slice(0, 3)}`}</span>
          <span className="faint">{languageLabel(language)}</span>
        </span>
        <span className="row" style={{ gap: 10 }}>
          <span className="faint">{lines} lines{readOnly ? ' · read-only' : ''}</span>
          {actions}
        </span>
      </div>
      <textarea value={value || ''} readOnly={readOnly} spellCheck={false}
        style={{ minHeight }} onChange={(e) => onChange?.(e.target.value)} />
    </div>
  );
}

export function CodeBlock({ children, className = '' }) {
  return <pre className={`code-block ${className}`}>{children}</pre>;
}

export function LogFeed({ lines = [], autoScroll = true, emptyText = 'No log output yet.' }) {
  const ref = useRef(null);
  useEffect(() => {
    if (autoScroll && ref.current) ref.current.scrollTop = ref.current.scrollHeight;
  }, [lines, autoScroll]);
  if (!lines.length) return <div className="log-feed faint">{emptyText}</div>;
  return (
    <div className="log-feed" ref={ref}>
      {lines.map((l, i) => {
        const level = (l.level || 'info').toLowerCase();
        const cls = { error: 'log-error', warn: 'log-warn', warning: 'log-warn', success: 'log-success', debug: 'log-debug' }[level] || 'log-info';
        return (
          <div className="log-line" key={l.id || i}>
            <span className="ts">{fmtTime(l.timestamp)}</span>
            <span className={cls}>{l.message}</span>
          </div>
        );
      })}
    </div>
  );
}

export function Timeline({ items = [] }) {
  return (
    <div className="timeline">
      {items.map((it, i) => (
        <div className="timeline-item" key={it.id || i} data-tone={it.tone || 'info'}>
          <div className="row" style={{ gap: 8, flexWrap: 'wrap' }}>
            <span className="bold small">{it.title}</span>
            <span className="tiny faint">{fmtDate(it.timestamp)}</span>
          </div>
          {it.description && <div className="small dim">{it.description}</div>}
        </div>
      ))}
    </div>
  );
}

/* ------------------------------------------------------------------ tables */

export function DataTable({ columns, rows, onRowClick, empty, keyField = 'id' }) {
  if (!rows?.length) return empty || <EmptyState title="Nothing here yet" />;
  return (
    <div className="table-wrap">
      <table className="tbl">
        <thead>
          <tr>{columns.map((c) => <th key={c.key} style={c.width ? { width: c.width } : undefined}>{c.header}</th>)}</tr>
        </thead>
        <tbody>
          {rows.map((r, i) => (
            <tr key={r[keyField] || i} className={onRowClick ? 'clickable' : ''}
              onClick={onRowClick ? () => onRowClick(r) : undefined}>
              {columns.map((c) => <td key={c.key}>{c.render ? c.render(r) : r[c.key] ?? '—'}</td>)}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

export function Pagination({ page, pages, onPage }) {
  if (!pages || pages <= 1) return null;
  return (
    <div className="row mt-2" style={{ justifyContent: 'flex-end' }}>
      <button type="button" className="btn btn-sm" disabled={page <= 1}
        onClick={() => onPage(page - 1)}>← Prev</button>
      <span className="small dim">Page {page} of {pages}</span>
      <button type="button" className="btn btn-sm" disabled={page >= pages}
        onClick={() => onPage(page + 1)}>Next →</button>
    </div>
  );
}
