// Inline AI tutor suggestions + error alerts for the deployment-config surface.
// Two shapes from one data source (`tutor/suggestions?context=…`):
//   variant="list"    — dismissible severity-coloured alerts under a form section
//   variant="tooltip" — a ✦ marker next to a single field, details on hover/focus
// Locally derived findings (e.g. the config linter) can be merged in via `alerts`.
import { useMemo } from 'react';
import { useApi, useLocalState } from '../lib/hooks.jsx';
import { navigate } from '../lib/router.jsx';
import { Skeleton, Tooltip } from '../lib/ui.jsx';

const DISMISS_KEY = 'cl_tutor_dismissed';

/** Which config field a suggestion belongs beside — matched against title + message. */
const FIELD_KEYWORDS = {
  repo: ['repo', 'repository', 'git'],
  branch: ['branch', 'commit', 'push', 'rollback', 'redeploy'],
  environment: ['environment', 'env var', 'secret', 'runtime', 'credential', 'version',
    'cpu', 'memory', 'resource', 'scheduler', 'limits'],
  region: ['region', 'zone', 'latency', 'instance'],
  config: ['health', 'health_check', 'config', 'manifest', 'yaml', 'policy', 'recovery',
    'timeout', 'check'],
};

const SEVERITY_ICON = {
  error: '✕', warning: '⚠', success: '✓', info: '✦',
};

const RANK = { error: 0, warning: 1, info: 2, success: 3 };

/** The backend has no severity column — infer it, then let an explicit value win. */
function severityOf(item) {
  if (item.severity) return item.severity;
  if (String(item.id || '').startsWith('sug-failed-')) return 'error';
  return 'info';
}

const normalise = (item) => ({
  id: String(item.id || item.code || item.title || Math.random().toString(36).slice(2)),
  title: item.title || item.code || 'Tutor suggestion',
  message: item.message || item.detail || item.fix || '',
  action_route: item.action_route || '',
  action_label: item.action_label || 'Open',
  severity: severityOf(item),
});

function matchesField(item, field) {
  if (!field) return true;
  const keys = FIELD_KEYWORDS[field] || [field];
  const hay = `${item.title} ${item.message}`.toLowerCase();
  return keys.some((k) => hay.includes(k));
}

export function InlineAlert({ item, onDismiss }) {
  return (
    <div className="inline-alert" data-severity={item.severity} role="note">
      <span className="ia-icon" aria-hidden="true">{SEVERITY_ICON[item.severity] || '✦'}</span>
      <div className="ia-body">
        <div className="ia-title">{item.title}</div>
        {item.message && <div className="ia-msg">{item.message}</div>}
        {item.action_route && (
          <button type="button" className="linklike tiny mt-1"
            onClick={() => navigate(item.action_route)}>
            {item.action_label} →
          </button>
        )}
      </div>
      {onDismiss && (
        <button type="button" className="ia-dismiss" aria-label={`Dismiss: ${item.title}`}
          onClick={() => onDismiss(item.id)}>✕</button>
      )}
    </div>
  );
}

export default function TutorSuggestions({
  context = 'deployment_config',
  field = '',
  variant = 'list',
  max = 4,
  alerts = [],
  heading,
  className = '',
}) {
  const { data, loading, error } = useApi(`tutor/suggestions?context=${encodeURIComponent(context)}`);
  const [dismissed, setDismissed] = useLocalState(DISMISS_KEY, {});

  const items = useMemo(() => {
    const remote = Array.isArray(data) ? data : data?.items || [];
    const merged = [...alerts, ...remote].map(normalise);
    const seen = new Set();
    return merged
      .filter((i) => (seen.has(i.id) ? false : seen.add(i.id)))
      .filter((i) => !dismissed[i.id])
      .filter((i) => matchesField(i, field))
      .sort((a, b) => (RANK[a.severity] ?? 9) - (RANK[b.severity] ?? 9))
      .slice(0, max);
  }, [data, alerts, dismissed, field, max]);

  const dismiss = (id) => setDismissed((d) => ({ ...d, [id]: true }));

  // A tutor panel is never load-bearing: on error it simply renders nothing.
  if (error) return null;

  if (variant === 'tooltip') {
    if (loading || !items.length) return null;
    const worst = items[0];
    const text = items.map((i) => `${i.title} — ${i.message}`).join('\n\n');
    return (
      <Tooltip text={text}>
        <button type="button" className="tutor-mark" data-severity={worst.severity}
          aria-label={`AI tutor: ${worst.title}`}>✦</button>
      </Tooltip>
    );
  }

  if (loading) return <Skeleton rows={2} height={34} />;
  if (!items.length) return null;

  return (
    <div className={className}>
      {heading && (
        <div className="between mb-1">
          <span className="tiny faint bold" style={{ letterSpacing: '.06em', textTransform: 'uppercase' }}>
            {heading}
          </span>
          {data?.muted && <span className="tiny faint">tutor muted in settings</span>}
        </div>
      )}
      {items.map((item) => <InlineAlert key={item.id} item={item} onDismiss={dismiss} />)}
    </div>
  );
}
