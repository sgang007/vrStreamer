// Settings — recovery policies, resilience thresholds, notification delivery, AI tutor
// behaviour and account details. Everything persists through the backend immediately.
import { useEffect, useState } from 'react';
import { api } from '../lib/api.js';
import { useApi, useApp } from '../lib/hooks.jsx';
import {
  Async, Banner, Card, Field, PageHeader, SelectField, Skeleton, Tabs, TextField, Toggle,
  Tooltip, useToast,
} from '../lib/ui.jsx';

const TABS = [
  { key: 'recovery', label: 'Recovery & resilience' },
  { key: 'notifications', label: 'Notifications' },
  { key: 'tutor', label: 'AI tutor' },
  { key: 'account', label: 'Account' },
];

const NOTIFY_EVENTS = [
  ['deploy_success', 'Deployment succeeded'],
  ['deploy_failure', 'Deployment failed'],
  ['sla_breach', 'SLA breach detected'],
  ['recovery', 'Automatic recovery ran'],
  ['community', 'Community replies'],
  ['billing', 'Renewals & usage limits'],
];

function NumberSetting({ label, hint, value, min, max, onChange, suffix }) {
  return (
    <Field label={<span className="row" style={{ gap: 6 }}>{label}<Tooltip text={hint} /></span>}>
      <div className="row">
        <input type="number" value={value ?? ''} min={min} max={max}
          onChange={(e) => onChange(e.target.value === '' ? '' : Number(e.target.value))} />
        {suffix && <span className="small faint nowrap">{suffix}</span>}
      </div>
    </Field>
  );
}

export default function Settings() {
  const toast = useToast();
  const { user } = useApp();
  const [tab, setTab] = useState('recovery');
  const settings = useApi('settings');
  const policies = useApi('settings/recovery-policies');
  const tutorPrefs = useApi('user/tutor-preferences');
  const [draft, setDraft] = useState(null);
  const [saving, setSaving] = useState(false);
  const [savingTutor, setSavingTutor] = useState(false);

  useEffect(() => { if (settings.data) setDraft(settings.data); }, [settings.data]);

  const patch = (changes) => setDraft((d) => ({ ...(d || {}), ...changes }));

  const save = async () => {
    if (!draft) return;
    setSaving(true);
    try {
      const saved = await api('settings', { method: 'PATCH', body: draft });
      settings.setData(saved);
      setDraft(saved);
      toast.success('Settings saved and applied');
    } catch (err) {
      toast.error(err.message);
    } finally {
      setSaving(false);
    }
  };

  // Optimistic write. PUT is the documented verb; some deployments only expose POST, so a
  // 404 from PUT falls through to POST rather than surfacing as a failure to the user.
  const saveTutor = async (changes) => {
    const previous = tutorPrefs.data;
    const next = { ...(previous || {}), ...changes };
    tutorPrefs.setData(next);
    setSavingTutor(true);
    try {
      let saved;
      try {
        saved = await api('user/tutor-preferences', { method: 'PUT', body: changes });
      } catch (err) {
        if (!/404/.test(String(err?.message || ''))) throw err;
        saved = await api('user/tutor-preferences', { method: 'POST', body: changes });
      }
      if (saved && typeof saved === 'object') tutorPrefs.setData({ ...next, ...saved });
      toast.success('Tutor preferences updated');
    } catch (err) {
      toast.error(err.message || 'Could not save tutor preferences');
      tutorPrefs.setData(previous);
      tutorPrefs.reload();
    } finally {
      setSavingTutor(false);
    }
  };

  const policyList = Array.isArray(policies.data) ? policies.data : policies.data?.items || [];
  const policyOptions = policyList.map((p) => ({ value: p.key, label: p.label }));
  const activePolicy = policyList.find((p) => p.key === draft?.recovery_policy);

  return (
    <>
      <PageHeader
        title="Settings"
        subtitle="Tune how CloudLaunch recovers from failures, what it tells you, and how the tutor behaves."
        actions={tab === 'recovery' || tab === 'notifications' ? (
          <button type="button" className="btn btn-primary" onClick={save} disabled={saving || !draft}>
            {saving ? 'Saving…' : 'Save changes'}
          </button>
        ) : null}
      />

      <Tabs tabs={TABS} value={tab} onChange={setTab} />

      <Async loading={settings.loading} error={settings.error} onRetry={settings.reload}
        skeleton={<Skeleton rows={6} height={40} />}>
        {tab === 'recovery' && draft && (
          <div className="grid grid-2">
            <Card title="Recovery policy" subtitle="What happens automatically when a deployment fails.">
              <SelectField label="Policy" value={draft.recovery_policy || 'retry_then_rollback'}
                options={policyOptions.length ? policyOptions : [
                  { value: 'retry_then_rollback', label: 'Retry, then roll back' },
                  { value: 'retry_only', label: 'Retry only' },
                  { value: 'rollback_only', label: 'Roll back immediately' },
                  { value: 'manual', label: 'Manual — notify me only' },
                ]}
                onChange={(e) => patch({ recovery_policy: e.target.value })} />
              {activePolicy?.description && <Banner tone="info">{activePolicy.description}</Banner>}
              <div className="grid grid-2 mt-2">
                <NumberSetting label="Max retries" min={0} max={10} suffix="attempts"
                  hint="How many times a failed deployment is retried before the policy escalates. 0–10."
                  value={draft.max_retries} onChange={(v) => patch({ max_retries: v })} />
                <NumberSetting label="Retry backoff" min={1} max={600} suffix="seconds"
                  hint="Base delay between retries; each attempt doubles it."
                  value={draft.retry_backoff_seconds} onChange={(v) => patch({ retry_backoff_seconds: v })} />
                <NumberSetting label="Deploy timeout" min={30} max={3600} suffix="seconds"
                  hint="A deployment that exceeds this is treated as failed. 30–3600."
                  value={draft.timeout_seconds} onChange={(v) => patch({ timeout_seconds: v })} />
                <NumberSetting label="Health check interval" min={5} max={600} suffix="seconds"
                  hint="How often the monitor probes a running deployment."
                  value={draft.health_check_interval_seconds}
                  onChange={(v) => patch({ health_check_interval_seconds: v })} />
              </div>
            </Card>

            <Card title="Resilience thresholds" subtitle="Breaching any of these triggers failure detection.">
              <div className="grid grid-2">
                <NumberSetting label="CPU threshold" min={1} max={100} suffix="%"
                  hint="Sustained CPU above this raises a resource alert."
                  value={draft.cpu_threshold_percent} onChange={(v) => patch({ cpu_threshold_percent: v })} />
                <NumberSetting label="Memory threshold" min={1} max={100} suffix="%"
                  hint="Sustained memory above this raises a resource alert."
                  value={draft.memory_threshold_percent} onChange={(v) => patch({ memory_threshold_percent: v })} />
                <NumberSetting label="Error rate threshold" min={0} max={100} suffix="%"
                  hint="Request error rate that counts as an incident."
                  value={draft.error_rate_threshold} onChange={(v) => patch({ error_rate_threshold: v })} />
              </div>
              <div className="between mt-2">
                <div>
                  <div className="small bold">Pause syncs when the connection drops</div>
                  <div className="tiny dim">
                    Chunked uploads resume from the last acknowledged chunk instead of restarting.
                  </div>
                </div>
                <Toggle checked={draft.auto_pause_on_connectivity_loss !== false}
                  onChange={(v) => patch({ auto_pause_on_connectivity_loss: v })} />
              </div>
            </Card>
          </div>
        )}

        {tab === 'notifications' && draft && (
          <div className="grid grid-2">
            <Card title="Delivery channels">
              <div className="between mb-2">
                <span className="small">In-app notifications</span>
                <Toggle checked={draft.notify_in_app !== false} onChange={(v) => patch({ notify_in_app: v })} />
              </div>
              <div className="between">
                <span className="small">Email</span>
                <Toggle checked={!!draft.notify_email} onChange={(v) => patch({ notify_email: v })} />
              </div>
            </Card>
            <Card title="Alert me about">
              {NOTIFY_EVENTS.map(([key, label]) => (
                <div className="between mb-1" key={key}>
                  <span className="small">{label}</span>
                  <Toggle checked={draft.notify_on?.[key] !== false}
                    onChange={(v) => patch({ notify_on: { ...(draft.notify_on || {}), [key]: v } })} />
                </div>
              ))}
            </Card>
          </div>
        )}

        {tab === 'tutor' && (
          <TutorSettings prefs={tutorPrefs} saving={savingTutor} onSave={saveTutor} />
        )}

        {tab === 'account' && (
          <div className="grid grid-2">
            <Card title="Account">
              <TextField label="Name" defaultValue={user?.name || ''} readOnly />
              <TextField label="Email" defaultValue={user?.email || ''} readOnly />
              <Banner tone="info" title="Demo workspace">
                You are signed in as the seeded demo user, so profile edits are read-only.
                Create an account from the sign-in screen to manage your own details.
              </Banner>
            </Card>
            <Card title="Session">
              <dl className="kv">
                <dt>User ID</dt><dd>{user?.id}</dd>
                <dt>Role</dt><dd>{user?.is_admin ? 'platform admin' : 'member'}</dd>
                <dt>Auth provider</dt><dd>{user?.preferred_auth_provider || 'password'}</dd>
              </dl>
            </Card>
          </div>
        )}
      </Async>
    </>
  );
}

/* ------------------------------------------------------------------ AI tutor */

const FREQUENCIES = [
  { value: 'off', label: 'Off', copy: 'Silent unless you open the panel and ask.' },
  { value: 'low', label: 'Low', copy: 'Only interrupts for a real failure.' },
  { value: 'medium', label: 'Medium', copy: 'Errors and warnings, inline where they happen.' },
  { value: 'high', label: 'High', copy: 'Proactive tips before you hit the problem.' },
];

const STYLES = [
  { value: 'concise', label: 'Concise', copy: 'One paragraph: the fix, nothing else.' },
  { value: 'detailed', label: 'Detailed', copy: 'The fix plus why it broke and what to watch.' },
  { value: 'interactive', label: 'Interactive', copy: 'Asks you questions and works it out with you.' },
];

function ChoiceRow({ label, hint, options, value, disabled, onChange }) {
  return (
    <div className="field">
      <label className="row" style={{ gap: 6 }}>{label}{hint && <Tooltip text={hint} />}</label>
      <div className="chip-row" role="radiogroup" aria-label={label}>
        {options.map((o) => (
          <button type="button" key={o.value} className="chip" role="radio"
            aria-checked={value === o.value} data-active={value === o.value}
            disabled={disabled} onClick={() => value !== o.value && onChange(o.value)}>
            {o.label}
          </button>
        ))}
      </div>
      <div className="hint">{options.find((o) => o.value === value)?.copy || ''}</div>
    </div>
  );
}

function TutorSettings({ prefs, saving, onSave }) {
  const data = prefs.data || {};
  const enabled = data.enabled !== false;
  const frequency = data.frequency || 'medium';
  const style = data.style || 'detailed';

  return (
    <div className="grid grid-2">
      <Card title="AI tutor"
        subtitle="How often the tutor speaks up, and how much of the reasoning it shows."
        actions={saving ? <span className="tiny faint">Saving…</span> : null}>
        {prefs.loading && !prefs.data ? <Skeleton rows={5} height={26} /> : (
          <>
            {prefs.error && (
              <Banner tone="warn" title="Using defaults">
                Preferences could not be loaded — changes below still try to save.
              </Banner>
            )}

            <div className="between mb-2">
              <div>
                <div className="small bold">Tutor enabled</div>
                <div className="tiny dim">Turning it off hides the dock and every inline hint.</div>
              </div>
              <Toggle checked={enabled} disabled={saving}
                onChange={(v) => onSave({ enabled: v })} />
            </div>

            <ChoiceRow
              label="Interaction frequency"
              hint="Controls how many proactive cards the tutor pushes. Off still answers direct questions."
              options={FREQUENCIES}
              value={frequency}
              disabled={saving || !enabled}
              onChange={(v) => onSave({ frequency: v })}
            />

            <ChoiceRow
              label="Tutoring style"
              hint="Applied to every chat reply and inline explanation."
              options={STYLES}
              value={style}
              disabled={saving || !enabled}
              onChange={(v) => onSave({ style: v })}
            />

            <hr className="hr" />

            <div className="between mb-2">
              <div>
                <div className="small bold">Inline suggestions while editing</div>
                <div className="tiny dim">Config hints next to the deployment form fields.</div>
              </div>
              <Toggle checked={data.auto_suggest !== false} disabled={saving || !enabled}
                onChange={(v) => onSave({ auto_suggest: v })} />
            </div>
            <div className="between">
              <div>
                <div className="small bold">Explain errors in deployment logs</div>
                <div className="tiny dim">Attaches doc sources to answers about failed builds.</div>
              </div>
              <Toggle checked={data.explain_errors !== false} disabled={saving || !enabled}
                onChange={(v) => onSave({ explain_errors: v })} />
            </div>

            {!enabled && (
              <Banner tone="info" title="Tutor is off">
                Nothing is lost — re-enable it and your transcript and preferences come back.
              </Banner>
            )}
          </>
        )}
      </Card>
      <TutorEngagementCard />
    </div>
  );
}

function TutorEngagementCard() {
  const { data, loading } = useApi('tutor/engagement');
  return (
    <Card title="Adaptive tutoring" subtitle="The tutor adjusts its style from how you actually respond.">
      {loading ? <Skeleton rows={4} /> : (
        <dl className="kv">
          <dt>Interactions</dt><dd>{data?.interactions ?? 0}</dd>
          <dt>Suggestions accepted</dt>
          <dd>{data?.acceptance_rate != null ? `${Math.round(data.acceptance_rate * 100)}%` : '—'}</dd>
          <dt>Avg. response time</dt>
          <dd>{data?.response_time_avg_ms != null ? `${Math.round(data.response_time_avg_ms)}ms` : '—'}</dd>
          <dt>Adapted style</dt><dd>{data?.adapted_style || '—'}</dd>
          <dt>Why</dt>
          <dd style={{ fontFamily: 'inherit' }}>{data?.rationale || 'Not enough signal yet.'}</dd>
        </dl>
      )}
    </Card>
  );
}
