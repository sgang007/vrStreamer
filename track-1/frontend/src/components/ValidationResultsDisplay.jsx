// Validation + security scan results for one code share.
// Renders the compact inline summary (banner + score + top findings) that sits on the share
// detail screen, and a full report Modal with every finding, its remediation and the
// dependency advisory table. "Re-run validation" POSTs to revalidate and swaps the report in
// place, so the panel refreshes without a page reload.
import { useMemo, useState } from 'react';
import { api } from '../lib/api.js';
import { useApi } from '../lib/hooks.jsx';
import {
  Async, Banner, Bar, Card, CodeBlock, DataTable, EmptyState, Modal, Skeleton, StatusPill,
  Tag, fmtDate, useToast,
} from '../lib/ui.jsx';

/** Backend severities are critical/high/medium/low/info — map them onto the pill palette. */
export const SEVERITY_TONE = {
  critical: 'red', high: 'red', medium: 'amber', low: 'amber', info: 'cyan',
};
const SEVERITY_ORDER = ['critical', 'high', 'medium', 'low', 'info'];
const CATEGORY_LABEL = {
  syntax: 'Syntax', security: 'Security', dependency: 'Dependency', style: 'Style',
};
const DEP_TONE = { vulnerable: 'red', outdated: 'amber', unknown: 'gray', ok: 'green' };

const errText = (err, fallback) => {
  const message = String(err?.message || '');
  return !message || message === '[object Object]' ? fallback : message;
};

// `.bar` takes green/amber/red; text takes the ok/warn/bad helpers from styles.css.
const scoreTone = (score) => (score >= 80 ? 'green' : score >= 50 ? 'amber' : 'red');
const scoreText = (score) => (score >= 80 ? 'ok' : score >= 50 ? 'warn' : 'bad');

/** One finding row: severity pill, rule, message and the concrete remediation step. */
function Finding({ issue }) {
  return (
    <div className="list-row" style={{ alignItems: 'flex-start', gap: 12 }}>
      <StatusPill status={issue.severity} label={issue.severity}
        tone={SEVERITY_TONE[issue.severity] || 'gray'} />
      <div style={{ flex: 1, minWidth: 0 }}>
        <div className="row row-wrap" style={{ gap: 8 }}>
          <span className="small bold">{issue.message}</span>
          <Tag>{CATEGORY_LABEL[issue.category] || issue.category || 'check'}</Tag>
        </div>
        <div className="tiny faint" style={{ fontFamily: 'var(--mono)' }}>
          {issue.rule}
          {issue.line ? ` · line ${issue.line}` : ''}
          {issue.column ? `:${issue.column}` : ''}
        </div>
        {issue.remediation && (
          <div className="small dim mt-1">
            <span className="ok bold">Fix&nbsp;→&nbsp;</span>{issue.remediation}
          </div>
        )}
      </div>
    </div>
  );
}

export default function ValidationResultsDisplay({ shareId, canRevalidate = true, onValidated }) {
  const toast = useToast();
  const state = useApi(`code-shares/${shareId}/validation`, { skip: !shareId });
  const [open, setOpen] = useState(false);
  const [filter, setFilter] = useState('all');
  const [busy, setBusy] = useState(false);

  const report = state.data;
  const issues = useMemo(() => {
    const rows = report?.issues || [];
    const order = (i) => SEVERITY_ORDER.indexOf(i.severity);
    return [...rows].sort((a, b) => order(a) - order(b) || (a.line || 0) - (b.line || 0));
  }, [report]);

  const counts = report?.issue_counts || {};
  const blocking = (counts.critical || 0) + (counts.high || 0);
  const dependencies = report?.dependencies || [];
  const syntaxErrors = report?.syntax?.errors || [];
  const shown = filter === 'all' ? issues : issues.filter((i) => i.severity === filter);
  // The analyser 404s until a share has been validated at least once.
  const neverRun = /never been validated/i.test(String(state.error?.message || ''));

  const revalidate = async () => {
    setBusy(true);
    try {
      const res = await api(`code-shares/${shareId}/revalidate`, { method: 'POST' });
      state.setData(res);
      onValidated?.(res);
      toast[res.valid ? 'success' : 'warning'](
        res.valid
          ? `Validation passed — score ${res.score}/100`
          : `${res.issue_counts?.critical || 0} critical finding(s) — share is blocked`,
      );
    } catch (err) {
      toast.error(errText(err, 'Re-validation failed'));
    } finally {
      setBusy(false);
    }
  };

  const runButton = (
    <button type="button" className="btn btn-sm" disabled={busy || !canRevalidate || !shareId}
      onClick={revalidate}>
      {busy ? 'Scanning…' : 'Re-run validation'}
    </button>
  );

  return (
    <Card title="Validation & security scan"
      subtitle="Syntax, hardcoded secrets, insecure patterns and dependency advisories."
      actions={(
        <>
          {report && (
            <button type="button" className="btn btn-sm" onClick={() => setOpen(true)}>
              View details
            </button>
          )}
          {runButton}
        </>
      )}>
      <Async loading={state.loading} error={neverRun ? null : state.error} onRetry={state.reload}
        skeleton={<Skeleton rows={4} height={26} />}
        empty={report ? null : (
          <EmptyState icon="◎" title="Not scanned yet"
            message="This snippet has never been through the analyser. Run it to get a security score, syntax check and dependency advisories."
            action={(
              <button type="button" className="btn btn-primary" disabled={busy || !canRevalidate}
                onClick={revalidate}>
                {busy ? 'Scanning…' : 'Run validation'}
              </button>
            )} />
        )}>
        {report && (
          <>
            <Banner tone={report.valid ? 'success' : 'error'}
              title={report.valid
                ? `Passed — no blocking findings (${report.language || 'text'})`
                : `Blocked — ${counts.critical || 0} critical finding(s)`}>
              {blocking > 0
                ? `${blocking} finding(s) must be resolved before this share can sync to Git.`
                : `Scanned ${fmtDate(report.scanned_at)} in ${report.duration_ms ?? 0}ms · ${issues.length} total finding(s).`}
            </Banner>

            <div className="row row-wrap mt-2" style={{ gap: 8 }}>
              {SEVERITY_ORDER.map((sev) => (
                <StatusPill key={sev} status={sev} tone={SEVERITY_TONE[sev]}
                  label={`${counts[sev] || 0} ${sev}`} />
              ))}
              <Tag>{report.syntax?.ok ? 'syntax ok' : `${syntaxErrors.length} syntax error(s)`}</Tag>
              <Tag>{dependencies.length} dependenc(ies)</Tag>
            </div>

            <div className="mt-2">
              <div className="between mb-1">
                <span className="small dim">Security score</span>
                <span className={`small bold ${scoreText(report.score || 0)}`}>
                  {report.score ?? 0}/100
                </span>
              </div>
              <Bar value={report.score || 0} tone={scoreTone(report.score || 0)} />
            </div>

            {issues.length === 0 ? (
              <div className="mt-2">
                <EmptyState icon="✓" title="Clean scan"
                  message="No secrets, insecure patterns or vulnerable dependencies found in this snippet." />
              </div>
            ) : (
              <>
                <div className="small bold mt-3 mb-1">Top findings</div>
                {issues.slice(0, 3).map((issue) => <Finding key={issue.id} issue={issue} />)}
                {issues.length > 3 && (
                  <button type="button" className="linklike small mt-2"
                    onClick={() => setOpen(true)}>
                    Show all {issues.length} findings →
                  </button>
                )}
              </>
            )}
          </>
        )}
      </Async>

      <Modal open={open} wide title="Validation report" onClose={() => setOpen(false)}
        footer={(
          <>
            <button type="button" className="btn" onClick={() => setOpen(false)}>Close</button>
            {runButton}
          </>
        )}>
        {report && (
          <>
            <div className="row row-wrap mb-2" style={{ gap: 8 }}>
              <StatusPill status={report.status || (report.valid ? 'passed' : 'blocked')} />
              <Tag>{report.language || 'text'}</Tag>
              <Tag>score {report.score ?? 0}/100</Tag>
              <Tag>{fmtDate(report.scanned_at)}</Tag>
            </div>

            <div className="tabs mb-2" role="tablist">
              {['all', ...SEVERITY_ORDER].map((key) => (
                <button key={key} type="button" role="tab" className="tab"
                  data-active={filter === key} onClick={() => setFilter(key)}>
                  {key === 'all' ? `All (${issues.length})` : `${key} (${counts[key] || 0})`}
                </button>
              ))}
            </div>

            {shown.length === 0
              ? <EmptyState icon="◍" title="Nothing at this severity"
                  message="Pick another severity to see the rest of the report." />
              : shown.map((issue) => <Finding key={issue.id} issue={issue} />)}

            {syntaxErrors.length > 0 && (
              <>
                <div className="small bold mt-3 mb-1">Parser output</div>
                <CodeBlock>
                  {syntaxErrors.map((e) => `line ${e.line}:${e.column} — ${e.message}`).join('\n')}
                </CodeBlock>
              </>
            )}

            <div className="small bold mt-3 mb-1">Declared dependencies</div>
            <DataTable keyField="name"
              columns={[
                { key: 'name', header: 'Package', render: (d) => (
                  <span className="small" style={{ fontFamily: 'var(--mono)' }}>{d.name}</span>
                ) },
                { key: 'version', header: 'Version', width: 110, render: (d) => (
                  <span className="small" style={{ fontFamily: 'var(--mono)' }}>{d.version}</span>
                ) },
                { key: 'status', header: 'Status', width: 130, render: (d) => (
                  <StatusPill status={d.status} label={d.status}
                    tone={DEP_TONE[d.status] || 'gray'} />
                ) },
                { key: 'advisory', header: 'Advisory', render: (d) => (
                  <span className="small dim">{d.advisory || 'No known advisory.'}</span>
                ) },
              ]}
              rows={dependencies}
              empty={(
                <EmptyState icon="◍" title="No manifest detected"
                  message="Dependency advisories apply to requirements.txt and package.json shares." />
              )} />
          </>
        )}
      </Modal>
    </Card>
  );
}
