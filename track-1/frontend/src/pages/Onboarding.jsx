// Onboarding — the guided setup wizard a new developer walks before their first deploy.
// Progress is persisted twice: locally (so a reload resumes mid-step) and on the backend
// (so the checklist, skill assessment and recommended track survive a new browser).
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { api } from '../lib/api.js';
import { useApi, useLocalState } from '../lib/hooks.jsx';
import { navigate } from '../lib/router.jsx';
import {
  Async, Banner, Bar, Card, ConfirmModal, EmptyState, PageHeader, Skeleton,
  StatusPill, Tag, TextAreaField, SelectField, useToast,
} from '../lib/ui.jsx';
import {
  ConfigUploadForm, DeploymentTargetForm, GitRepoForm, QuestionnaireForm, StepIndicator,
  WizardStep, CONFIG_TEMPLATES, maskToken, validateConfigStep, validateGitStep,
} from '../components/OnboardingSteps.jsx';

const STORAGE_KEY = 'cl_onboarding_wizard';

const STEPS = [
  { key: 'questionnaire', label: 'Skill check', title: 'Tell us where you are',
    description: 'A few answers set your recommended track and how much the tutor steps in.' },
  { key: 'connect_git', label: 'Git repo', title: 'Connect your Git repository',
    description: 'Point CloudLaunch at the repo and branch we should build from.' },
  { key: 'deployment_target', label: 'Target', title: 'Choose a deployment target',
    description: 'Region, service shape and instance size for the first environment.' },
  { key: 'environment_config', label: 'Config', title: 'Upload your environment config',
    description: 'Paste a cloudlaunch.yaml or a Dockerfile — edit it here before we store it.' },
  { key: 'review', label: 'Review', title: 'Review and finish',
    description: 'Confirm what we captured, pick a plan and invite anyone who needs access.' },
];

const DEFAULT_DRAFT = {
  step: 0,
  questionnaire: {
    skill_level: 'beginner', project_type: 'web_app', goals: [], experience_years: '',
    primary_language: '',
  },
  connect_git: { provider: 'github', repo_url: '', branch: 'main', auth_token: '', auto_deploy: true },
  deployment_target: { region: 'us-east-1', service: 'container', instance_size: 'small' },
  environment_config: {
    runtime: 'node-20', build_command: '', start_command: '', config_format: 'yaml',
    config_filename: CONFIG_TEMPLATES.yaml.filename, config: '',
  },
  review: { plan: 'free', billing_cycle: 'monthly', emails: '', role: 'viewer' },
  assessment: null,
};

const CHECKLIST_ROUTES = {
  '/projects': '/app',
  '/environments': '/app/environments',
  '/deployments': '/app/deployments',
  '/billing': '/app/pricing',
  '/team': '/app/team',
};

const isBlank = (v) => v === '' || v === null || v === undefined
  || (Array.isArray(v) && v.length === 0);

/** Server-recorded step data fills only the fields the user has not typed into yet. */
const mergeStep = (local, server) => {
  const merged = { ...(local || {}) };
  Object.entries(server || {}).forEach(([key, value]) => {
    if (isBlank(merged[key]) && !isBlank(value)) merged[key] = value;
  });
  return merged;
};

export default function Onboarding() {
  const toast = useToast();
  const [draft, setDraft] = useLocalState(STORAGE_KEY, DEFAULT_DRAFT);
  const progress = useApi('onboarding/progress');
  const checklist = useApi('onboarding/checklist');
  const [session, setSession] = useState(null);
  const [fieldErrors, setFieldErrors] = useState({});
  const [stepError, setStepError] = useState('');
  const [busy, setBusy] = useState(false);
  const [confirmReset, setConfirmReset] = useState(false);
  const hydrated = useRef(false);

  const step = Math.min(Math.max(Number(draft.step) || 0, 0), STEPS.length - 1);
  const patchStep = useCallback((key, changes) => {
    setDraft((d) => ({ ...d, [key]: { ...(d[key] || {}), ...changes } }));
  }, [setDraft]);

  /* hydrate once from the backend so a fresh browser resumes where the account left off */
  useEffect(() => {
    if (!progress.data) return;
    setSession(progress.data);
    if (hydrated.current) return;
    hydrated.current = true;
    const server = progress.data;
    const byKey = Object.fromEntries((server.steps || []).map((s) => [s.key, s.data || {}]));
    const doneKeys = new Set(server.completed_steps || []);
    setDraft((d) => {
      const next = {
        ...d,
        questionnaire: mergeStep(d.questionnaire, {
          ...(server.answers || {}),
          skill_level: server.skill_level || '',
          project_type: server.project_type || '',
          goals: server.goals || [],
        }),
        connect_git: mergeStep(d.connect_git, byKey.connect_git),
        deployment_target: mergeStep(d.deployment_target, byKey.deployment_target),
        environment_config: mergeStep(d.environment_config, byKey.environment_config),
        review: mergeStep(d.review, {
          plan: byKey.choose_plan?.plan,
          billing_cycle: byKey.choose_plan?.billing_cycle,
          role: byKey.invite_team?.role,
          // the backend stores invitees as a list; the textarea works in plain text
          emails: (byKey.invite_team?.emails || []).join(', '),
        }),
      };
      if (!next.assessment && server.assessment_score != null) {
        next.assessment = {
          score: server.assessment_score,
          level: server.skill_level,
          track: server.recommended_track,
          rationale: server.track_description || '',
          recommended_modules: [],
        };
      }
      if (!Number(d.step)) {
        // resume at the first step the backend has not recorded yet
        const order = ['connect_git', 'deployment_target', 'environment_config'];
        let resume = server.skill_level ? 1 : 0;
        order.forEach((key, i) => { if (doneKeys.has(key)) resume = Math.max(resume, i + 2); });
        next.step = Math.min(resume, STEPS.length - 1);
      }
      return next;
    });
  }, [progress.data, setDraft]);

  const goTo = useCallback((index) => {
    setFieldErrors({});
    setStepError('');
    setDraft((d) => ({ ...d, step: Math.min(Math.max(index, 0), STEPS.length - 1) }));
  }, [setDraft]);

  const recordStep = async (stepKey, data) => {
    const res = await api('onboarding/steps', { method: 'POST', body: { step_key: stepKey, data } });
    if (res?.session) setSession(res.session);
    return res;
  };

  const submit = async () => {
    setFieldErrors({});
    setStepError('');
    setBusy(true);
    try {
      if (step === 0) {
        const q = draft.questionnaire || {};
        const years = String(q.experience_years ?? '').trim();
        if (years && (Number.isNaN(Number(years)) || Number(years) < 0)) {
          setFieldErrors({ experience_years: 'Enter a positive number of years.' });
          return;
        }
        const res = await api('onboarding/questionnaire', {
          method: 'POST',
          body: {
            skill_level: q.skill_level || 'beginner',
            project_type: q.project_type || 'web_app',
            goals: q.goals || [],
            experience_years: years ? Number(years) : null,
            primary_language: q.primary_language === 'other' ? '' : (q.primary_language || ''),
          },
        });
        if (res?.session) setSession(res.session);
        setDraft((d) => ({
          ...d,
          step: 1,
          assessment: { ...(res?.assessment || {}), track: res?.recommended_track || '' },
        }));
        toast.success(`Skill assessed — ${res?.assessment?.level || 'level'} · `
          + `${res?.recommended_track || 'recommended'} track`);
        return;
      }

      if (step === 1) {
        const v = draft.connect_git || {};
        const errors = validateGitStep(v);
        if (Object.keys(errors).length) { setFieldErrors(errors); return; }
        await recordStep('connect_git', {
          provider: v.provider || 'github',
          repo_url: v.repo_url.trim(),
          branch: v.branch.trim(),
          auto_deploy: !!v.auto_deploy,
          has_auth_token: !!(v.auth_token || '').trim(),
          auth_token_masked: maskToken(v.auth_token),
        });
        toast.success('Repository connected');
        goTo(2);
        return;
      }

      if (step === 2) {
        const v = draft.deployment_target || {};
        await recordStep('deployment_target', {
          region: v.region || 'us-east-1',
          service: v.service || 'container',
          instance_size: v.service === 'static' ? '' : (v.instance_size || 'small'),
        });
        toast.success('Deployment target saved');
        goTo(3);
        return;
      }

      if (step === 3) {
        const v = draft.environment_config || {};
        const errors = validateConfigStep(v);
        if (Object.keys(errors).length) { setFieldErrors(errors); return; }
        await recordStep('environment_config', {
          runtime: v.runtime || 'node-20',
          build_command: (v.build_command || '').trim(),
          start_command: v.start_command.trim(),
          config_format: v.config_format === 'dockerfile' ? 'dockerfile' : 'yaml',
          config_filename: v.config_filename || CONFIG_TEMPLATES.yaml.filename,
          config: v.config,
        });
        toast.success('Environment config stored');
        goTo(4);
        return;
      }

      // final step — record the plan + invites so the backend marks onboarding complete
      const v = draft.review || {};
      const emails = String(v.emails || '').split(/[\s,;]+/).map((e) => e.trim()).filter(Boolean);
      const invalid = emails.filter((e) => !/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(e));
      if (invalid.length) {
        setFieldErrors({ emails: `Not a valid email address: ${invalid.join(', ')}` });
        return;
      }
      await recordStep('choose_plan', {
        plan: v.plan || 'free', billing_cycle: v.billing_cycle || 'monthly',
      });
      await recordStep('invite_team', {
        emails, role: v.role || 'viewer', skipped: emails.length === 0,
      });
      checklist.reload();
      toast.success('Onboarding complete — your workspace is configured');
      navigate('/app');
    } catch (err) {
      setStepError(err.message);
      toast.error(err.message);
    } finally {
      setBusy(false);
    }
  };

  const reset = async () => {
    setBusy(true);
    try {
      const fresh = await api('onboarding/reset', { method: 'POST' });
      setSession(fresh);
      setDraft(DEFAULT_DRAFT);
      setFieldErrors({});
      setStepError('');
      checklist.reload();
      toast.success('Onboarding reset — starting from step one');
    } catch (err) {
      toast.error(err.message);
    } finally {
      setBusy(false);
      setConfirmReset(false);
    }
  };

  const completed = useMemo(() => {
    const done = new Set(session?.completed_steps || []);
    const keys = [];
    if (session?.skill_level) keys.push('questionnaire');
    ['connect_git', 'deployment_target', 'environment_config'].forEach((k) => {
      if (done.has(k)) keys.push(k);
    });
    if (done.has('choose_plan') && done.has('invite_team')) keys.push('review');
    return keys;
  }, [session]);

  const current = STEPS[step];
  const configFormat = draft.environment_config?.config_format === 'dockerfile'
    ? 'dockerfile' : 'yaml';

  return (
    <>
      <PageHeader
        title="Onboarding"
        subtitle="Five steps from an empty workspace to a repository that deploys itself."
        actions={(
          <>
            <button type="button" className="btn" onClick={() => {
              toast.info('Paused — resume any time from the sidebar.');
              navigate('/app');
            }}>Skip for now</button>
            <button type="button" className="btn btn-ghost" onClick={() => setConfirmReset(true)}>
              Reset onboarding
            </button>
          </>
        )} />

      <StepIndicator steps={STEPS} current={step} completed={completed} onJump={goTo} />

      {session?.status === 'completed' && (
        <Banner tone="success" title="Onboarding already complete"
          actions={<button type="button" className="btn btn-sm" onClick={() => navigate('/app')}>
            Go to dashboard
          </button>}>
          Re-saving any step updates what we have on file — nothing is duplicated.
        </Banner>
      )}

      <Async loading={progress.loading} error={progress.error} onRetry={progress.reload}
        skeleton={<Skeleton rows={7} height={34} />}>
        <WizardStep index={step} total={STEPS.length} title={current.title}
          description={current.description} busy={busy} error={stepError}
          onBack={step > 0 ? () => goTo(step - 1) : null}
          nextLabel={step === STEPS.length - 1 ? 'Finish setup' : 'Save & continue'}
          onNext={submit}
          secondary={step === 3 ? (
            <button type="button" className="btn btn-ghost" disabled={busy}
              onClick={() => patchStep('environment_config', {
                config: CONFIG_TEMPLATES[configFormat].body,
                config_filename: CONFIG_TEMPLATES[configFormat].filename,
              })}>Reset to template</button>
          ) : null}>
          {step === 0 && (
            <QuestionnaireForm value={draft.questionnaire || {}} errors={fieldErrors}
              patch={(c) => patchStep('questionnaire', c)} />
          )}
          {step === 1 && (
            <GitRepoForm value={draft.connect_git || {}} errors={fieldErrors}
              patch={(c) => patchStep('connect_git', c)} />
          )}
          {step === 2 && (
            <DeploymentTargetForm value={draft.deployment_target || {}}
              patch={(c) => patchStep('deployment_target', c)} />
          )}
          {step === 3 && (
            <ConfigUploadForm value={draft.environment_config || {}} errors={fieldErrors}
              patch={(c) => patchStep('environment_config', c)} />
          )}
          {step === 4 && (
            <ReviewStep draft={draft} errors={fieldErrors} patch={(c) => patchStep('review', c)}
              onEdit={goTo} />
          )}
        </WizardStep>
      </Async>

      <div className="grid grid-2 mt-2">
        <AssessmentCard assessment={draft.assessment} session={session} onRetake={() => goTo(0)} />
        <ChecklistCard state={checklist} />
      </div>

      <ConfirmModal open={confirmReset} title="Reset onboarding?" tone="danger" busy={busy}
        confirmLabel="Reset everything"
        message="Every answer, connected repo and stored config from this wizard is deleted. Your projects, environments and deployments are untouched."
        onConfirm={reset} onClose={() => setConfirmReset(false)} />
    </>
  );
}

/* ------------------------------------------------------------------ review */

function ReviewStep({ draft, errors, patch, onEdit }) {
  const git = draft.connect_git || {};
  const target = draft.deployment_target || {};
  const config = draft.environment_config || {};
  const review = draft.review || {};
  const goals = draft.questionnaire?.goals || [];
  const rows = [
    ['Skill level', draft.questionnaire?.skill_level || '—', 0],
    ['Goals', goals.length ? goals.join(', ').replace(/_/g, ' ') : 'none picked', 0],
    ['Repository', git.repo_url || '—', 1],
    ['Branch', `${git.branch || '—'}${git.auto_deploy ? ' · auto-deploy on' : ''}`, 1],
    ['Access token', git.auth_token ? maskToken(git.auth_token) : 'not provided', 1],
    ['Region', target.region || '—', 2],
    ['Service', `${target.service || '—'}${target.instance_size ? ` · ${target.instance_size}` : ''}`, 2],
    ['Runtime', config.runtime || '—', 3],
    ['Start command', config.start_command || '—', 3],
    ['Config file', `${config.config_filename || '—'} · ${(config.config || '').split('\n').length} lines`, 3],
  ];
  return (
    <>
      <div className="table-wrap mb-2">
        <table className="tbl">
          <thead>
            <tr><th style={{ width: '28%' }}>Setting</th><th>Value</th><th style={{ width: 80 }}>Edit</th></tr>
          </thead>
          <tbody>
            {rows.map(([label, value, index]) => (
              <tr key={label}>
                <td className="dim">{label}</td>
                <td style={{ fontFamily: 'var(--mono)', fontSize: 12.5 }}>{value}</td>
                <td>
                  <button type="button" className="btn btn-sm" onClick={() => onEdit(index)}>Edit</button>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>

      <div className="grid grid-2">
        <SelectField label="Plan" value={review.plan || 'free'}
          options={[{ value: 'free', label: 'Free — 30 deploys / month' },
            { value: 'indie', label: 'Indie — $5 / month' },
            { value: 'studio', label: 'Studio — $19 / month' },
            { value: 'scale', label: 'Scale — $49 / month' }]}
          hint="Change it any time from Plans & Billing."
          onChange={(e) => patch({ plan: e.target.value })} />
        <SelectField label="Billing cycle" value={review.billing_cycle || 'monthly'}
          options={[{ value: 'monthly', label: 'Monthly' },
            { value: 'annual', label: 'Annual — two months free' }]}
          onChange={(e) => patch({ billing_cycle: e.target.value })} />
      </div>

      <div className="grid grid-2">
        <TextAreaField label="Invite teammates (optional)" rows={3} value={review.emails || ''}
          error={errors.emails} placeholder="maya@example.com, sam@example.com"
          hint="Comma or newline separated. Leave it empty to finish solo — invite later from Team & Roles."
          onChange={(e) => patch({ emails: e.target.value })} />
        <SelectField label="Default role for invitees" value={review.role || 'viewer'}
          options={[{ value: 'viewer', label: 'Viewer — read-only' },
            { value: 'deployer', label: 'Deployer — deploy and edit config' },
            { value: 'admin', label: 'Admin — full control' }]}
          onChange={(e) => patch({ role: e.target.value })} />
      </div>

      <Banner tone="success" title="Ready to ship">
        Finishing marks onboarding complete and drops you on the dashboard, where the first
        deploy is one click away.
      </Banner>
    </>
  );
}

/* ------------------------------------------------------------------ side panels */

const TRACK_COPY = {
  foundations: 'Ship your very first deployment with the guardrails on.',
  shipping: 'Get comfortable with environments, rollbacks and CI-style workflows.',
  scale: 'Cost, security and reliability for apps that already have users.',
};

function AssessmentCard({ assessment, session, onRetake }) {
  const score = assessment?.score ?? session?.assessment_score;
  const track = assessment?.track || session?.recommended_track || '';
  if (score == null) {
    return (
      <Card title="Skill assessment">
        <EmptyState icon="◔" title="Not assessed yet"
          message="Answer the skill check and we score your experience 0-100, then pick a learning track to match."
          action={(
            <button type="button" className="btn btn-primary" onClick={onRetake}>
              Start the skill check
            </button>
          )} />
      </Card>
    );
  }
  const barTone = score >= 68 ? 'green' : score >= 35 ? 'amber' : '';
  const textTone = score >= 68 ? 'ok' : score >= 35 ? 'warn' : 'accent';
  return (
    <Card title="Skill assessment"
      subtitle="Scored from your answers — it tunes recommendations, it never locks anything."
      actions={<button type="button" className="btn btn-sm" onClick={onRetake}>Retake</button>}>
      <div className="between mb-1">
        <span className="small dim">Readiness score</span>
        <span className={`bold ${textTone}`}>{score}/100</span>
      </div>
      <Bar value={score} tone={barTone} />
      <div className="row row-wrap mt-2">
        <StatusPill status={score >= 68 ? 'active' : 'pending'}
          label={assessment?.level || session?.skill_level || 'beginner'} />
        {track && <Tag>{track} track</Tag>}
      </div>
      <p className="small dim mt-2">
        {assessment?.rationale || TRACK_COPY[track] || session?.track_description || ''}
      </p>
      {assessment?.recommended_modules?.length ? (
        <>
          <div className="small bold mt-2 mb-1">Recommended modules</div>
          <div className="row row-wrap">
            {assessment.recommended_modules.map((m) => <Tag key={m}>{m}</Tag>)}
          </div>
        </>
      ) : null}
    </Card>
  );
}

function ChecklistCard({ state }) {
  const items = Array.isArray(state.data) ? state.data : state.data?.items || [];
  const done = items.filter((i) => i.done).length;
  return (
    <Card title="Workspace checklist"
      subtitle="Derived from what actually exists in your workspace, not from this wizard."
      actions={items.length ? <Tag>{done}/{items.length} done</Tag> : null}>
      <Async loading={state.loading} error={state.error} onRetry={state.reload}
        skeleton={<Skeleton rows={5} height={38} />}
        empty={items.length ? null : (
          <EmptyState icon="✓" title="Nothing to track yet"
            message="Create a project and the checklist fills itself in as you go."
            action={(
              <button type="button" className="btn btn-primary" onClick={() => navigate('/app')}>
                Open the dashboard
              </button>
            )} />
        )}>
        {items.map((item) => (
          <div className="list-row" key={item.key}>
            <StatusPill status={item.done ? 'completed' : 'pending'}
              label={item.done ? 'done' : 'to do'} />
            <div style={{ flex: 1, minWidth: 0 }}>
              <div className="small bold truncate">{item.title}</div>
              <div className="tiny faint truncate">{item.detail}</div>
            </div>
            {!item.done && item.cta_route && (
              <button type="button" className="btn btn-sm"
                onClick={() => navigate(CHECKLIST_ROUTES[item.cta_route] || `/app${item.cta_route}`)}>
                {item.cta_label || 'Open'}
              </button>
            )}
          </div>
        ))}
      </Async>
    </Card>
  );
}
