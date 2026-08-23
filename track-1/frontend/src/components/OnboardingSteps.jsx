// Wizard building blocks for /app/onboarding. Every form here is fully controlled by the
// page so progress can be persisted to localStorage and replayed after a reload.
import { useRef } from 'react';
import {
  Banner, Card, CodeEditor, Field, SelectField, Tag, TextField, Toggle,
} from '../lib/ui.jsx';

/* ------------------------------------------------------------------ catalogue */

export const SKILL_LEVELS = [
  { value: 'beginner', label: 'Beginner — first deployments' },
  { value: 'intermediate', label: 'Intermediate — shipped a few apps' },
  { value: 'advanced', label: 'Advanced — running production traffic' },
];

export const PROJECT_TYPES = [
  { value: 'web_app', label: 'Web app' },
  { value: 'api', label: 'API / backend service' },
  { value: 'static_site', label: 'Static site' },
  { value: 'worker', label: 'Background worker' },
  { value: 'mobile_backend', label: 'Mobile backend' },
  { value: 'other', label: 'Something else' },
];

export const PRIMARY_LANGUAGES = [
  '', 'javascript', 'typescript', 'python', 'go', 'ruby', 'rust', 'java', 'php', 'kotlin',
  'elixir', 'other',
];

export const GOALS = [
  ['first_deploy', 'Ship my first deployment'],
  ['learn_basics', 'Learn the basics of cloud deploys'],
  ['portfolio', 'Put a portfolio project online'],
  ['ci_cd', 'Automate builds on every push'],
  ['rollbacks', 'Roll back safely when a deploy breaks'],
  ['team_collaboration', 'Collaborate with teammates'],
  ['monitoring', 'Monitor health and logs'],
  ['cost_control', 'Keep the bill predictable'],
  ['security', 'Harden secrets and access'],
  ['scaling', 'Scale beyond one instance'],
];

export const PROVIDERS = [
  { value: 'github', label: 'GitHub' },
  { value: 'gitlab', label: 'GitLab' },
  { value: 'bitbucket', label: 'Bitbucket' },
];

export const REGIONS = [
  { value: 'us-east-1', label: 'us-east-1 · N. Virginia' },
  { value: 'us-west-2', label: 'us-west-2 · Oregon' },
  { value: 'eu-west-1', label: 'eu-west-1 · Ireland' },
  { value: 'eu-central-1', label: 'eu-central-1 · Frankfurt' },
  { value: 'ap-south-1', label: 'ap-south-1 · Mumbai' },
  { value: 'ap-southeast-2', label: 'ap-southeast-2 · Sydney' },
];

export const SERVICE_TYPES = [
  { value: 'container', label: 'Container — long-running HTTP service' },
  { value: 'static', label: 'Static — prebuilt assets on the CDN' },
  { value: 'worker', label: 'Worker — queue consumer, no inbound port' },
  { value: 'serverless', label: 'Serverless — per-request functions' },
];

export const INSTANCE_SIZES = [
  { value: 'nano', label: 'nano · 0.25 vCPU / 512 MB' },
  { value: 'small', label: 'small · 0.5 vCPU / 1 GB' },
  { value: 'medium', label: 'medium · 1 vCPU / 2 GB' },
  { value: 'large', label: 'large · 2 vCPU / 4 GB' },
];

export const RUNTIMES = [
  'node-20', 'node-22', 'python-3.11', 'python-3.12', 'go-1.22', 'ruby-3.3', 'custom',
];

export const CONFIG_TEMPLATES = {
  yaml: {
    filename: 'cloudlaunch.yaml',
    body: `# cloudlaunch.yaml — build, run and health configuration
version: 1
runtime: node-20
build:
  command: npm ci && npm run build
  output_dir: dist
run:
  command: npm start
  port: 3000
health:
  path: /healthz
  interval_seconds: 30
env:
  NODE_ENV: production
  LOG_LEVEL: info
`,
  },
  dockerfile: {
    filename: 'Dockerfile',
    body: `FROM node:20.14-alpine
WORKDIR /app

COPY package*.json ./
RUN npm ci --omit=dev

COPY . .

RUN adduser --system --uid 1001 app
USER app

EXPOSE 3000
CMD ["npm", "start"]
`,
  },
};

/* ------------------------------------------------------------------ validation */

// Accepts https://host/owner/repo(.git) and git@host:owner/repo(.git)
const HTTP_REPO = /^https?:\/\/[a-z0-9.-]+\.[a-z]{2,}\/[\w.-]+\/[\w.-]+?(\.git)?\/?$/i;
const SSH_REPO = /^git@[a-z0-9.-]+\.[a-z]{2,}:[\w.-]+\/[\w.-]+?(\.git)?$/i;

export function validateRepoUrl(url, provider) {
  const value = (url || '').trim();
  if (!value) return 'Repository URL is required.';
  if (!HTTP_REPO.test(value) && !SSH_REPO.test(value)) {
    return 'Expected https://host/owner/repo or git@host:owner/repo.';
  }
  const host = { github: 'github.com', gitlab: 'gitlab.com', bitbucket: 'bitbucket.org' }[provider];
  if (host && /^https?:\/\//i.test(value) && !value.toLowerCase().includes(host)) {
    return `Does not look like a ${provider} URL — expected ${host} (self-hosted? switch provider).`;
  }
  return '';
}

export function validateGitStep(v) {
  const errors = {};
  const repo = validateRepoUrl(v.repo_url, v.provider);
  if (repo) errors.repo_url = repo;
  if (!(v.branch || '').trim()) errors.branch = 'Name the branch we build from, e.g. main.';
  else if (/\s/.test(v.branch.trim())) errors.branch = 'Branch names cannot contain spaces.';
  if ((v.auth_token || '').trim() && v.auth_token.trim().length < 8) {
    errors.auth_token = 'That token looks too short — paste the full value.';
  }
  return errors;
}

export function validateConfigStep(v) {
  const errors = {};
  if (!(v.config || '').trim()) errors.config = 'Paste a config or load the starter template.';
  if (!(v.start_command || '').trim()) errors.start_command = 'Start command is required.';
  return errors;
}

export const maskToken = (token) => {
  const value = (token || '').trim();
  if (!value) return '';
  return `${'•'.repeat(Math.max(4, Math.min(16, value.length - 4)))}${value.slice(-4)}`;
};

/* ------------------------------------------------------------------ chrome */

export function StepIndicator({ steps, current, completed = [], onJump }) {
  return (
    <div className="wizard-steps" role="list" aria-label="Onboarding progress">
      {steps.map((step, index) => {
        const done = completed.includes(step.key);
        const state = index === current ? 'active' : done ? 'done' : 'todo';
        const reachable = done || index <= current;
        return (
          <button key={step.key} type="button" role="listitem" className="wizard-step"
            data-state={state} disabled={!reachable}
            aria-current={index === current ? 'step' : undefined}
            style={{ font: 'inherit', fontSize: 12.5, cursor: reachable ? 'pointer' : 'default' }}
            onClick={() => reachable && onJump?.(index)}>
            <span className="num">{done && index !== current ? '✓' : index + 1}</span>
            {step.label}
          </button>
        );
      })}
    </div>
  );
}

export function WizardStep({
  index, total, title, description, children, onBack, onNext, nextLabel = 'Continue',
  busy, error, secondary,
}) {
  return (
    <Card className="step-card" title={title} subtitle={description}
      actions={<span className="tiny faint nowrap">Step {index + 1} of {total}</span>}>
      {error && <Banner tone="error" title="That step could not be saved">{error}</Banner>}
      {children}
      <div className="between mt-2">
        <div className="row row-wrap">
          <button type="button" className="btn" onClick={onBack} disabled={!onBack || busy}>
            ← Back
          </button>
          {secondary}
        </div>
        <button type="button" className="btn btn-primary" onClick={onNext} disabled={busy}>
          {busy ? 'Saving…' : nextLabel}
        </button>
      </div>
    </Card>
  );
}

/* ------------------------------------------------------------------ step forms */

export function QuestionnaireForm({ value, patch, errors = {} }) {
  const toggleGoal = (goal) => {
    const goals = value.goals || [];
    patch({ goals: goals.includes(goal) ? goals.filter((g) => g !== goal) : [...goals, goal] });
  };
  return (
    <>
      <div className="grid grid-2">
        <SelectField label="How would you describe your deployment experience?"
          value={value.skill_level || 'beginner'} options={SKILL_LEVELS}
          onChange={(e) => patch({ skill_level: e.target.value })} />
        <SelectField label="What are you deploying?" value={value.project_type || 'web_app'}
          options={PROJECT_TYPES} onChange={(e) => patch({ project_type: e.target.value })} />
        <TextField label="Years of hands-on experience" type="number" min="0" max="40" step="0.5"
          value={value.experience_years ?? ''} error={errors.experience_years}
          hint="Rough number is fine — it only tunes the recommended track."
          onChange={(e) => patch({ experience_years: e.target.value })} />
        <SelectField label="Primary language" value={value.primary_language || ''}
          options={PRIMARY_LANGUAGES.map((l) => ({
            value: l, label: l ? l[0].toUpperCase() + l.slice(1) : 'Prefer not to say',
          }))}
          onChange={(e) => patch({ primary_language: e.target.value })} />
      </div>
      <Field label="What do you want out of CloudLaunch?"
        hint="Pick everything that applies — goals shape both the score and the module plan."
        error={errors.goals}>
        <div className="grid grid-2 mt-1">
          {GOALS.map(([key, label]) => (
            <label className="check-row" key={key}>
              <input type="checkbox" checked={(value.goals || []).includes(key)}
                onChange={() => toggleGoal(key)} />
              {label}
            </label>
          ))}
        </div>
      </Field>
    </>
  );
}

export function GitRepoForm({ value, patch, errors = {} }) {
  return (
    <>
      <div className="grid grid-2">
        <SelectField label="Provider" value={value.provider || 'github'} options={PROVIDERS}
          onChange={(e) => patch({ provider: e.target.value })} />
        <TextField label="Branch to deploy" value={value.branch || ''} error={errors.branch}
          placeholder="main" spellCheck={false}
          onChange={(e) => patch({ branch: e.target.value })} />
      </div>
      <TextField label="Repository URL" value={value.repo_url || ''} error={errors.repo_url}
        placeholder="https://github.com/you/your-app" spellCheck={false}
        hint="HTTPS or SSH. We only read the branch you pick."
        onChange={(e) => patch({ repo_url: e.target.value })} />
      <TextField label="Access token" type="password" value={value.auth_token || ''}
        error={errors.auth_token} placeholder="ghp_… / glpat-…" autoComplete="off"
        hint="Needs repo:read only. The token stays in this form — we persist the last 4 characters so you can recognise it."
        onChange={(e) => patch({ auth_token: e.target.value })} />
      {value.auth_token ? (
        <div className="small dim">
          Stored as <span className="accent" style={{ fontFamily: 'var(--mono)' }}>
            {maskToken(value.auth_token)}
          </span>
        </div>
      ) : null}
      <div className="between mt-2">
        <div>
          <div className="small bold">Deploy on every push</div>
          <div className="tiny dim">A push to {value.branch || 'main'} triggers a build automatically.</div>
        </div>
        <Toggle checked={!!value.auto_deploy} onChange={(v) => patch({ auto_deploy: v })} />
      </div>
    </>
  );
}

export function DeploymentTargetForm({ value, patch }) {
  const service = value.service || 'container';
  return (
    <>
      <div className="grid grid-2">
        <SelectField label="AWS region" value={value.region || 'us-east-1'} options={REGIONS}
          hint="Pick the region closest to your users — it cannot be changed after the first deploy."
          onChange={(e) => patch({ region: e.target.value })} />
        <SelectField label="Service type" value={service} options={SERVICE_TYPES}
          onChange={(e) => patch({ service: e.target.value })} />
      </div>
      <SelectField label="Instance size" value={value.instance_size || 'small'}
        options={INSTANCE_SIZES} disabled={service === 'static'}
        hint={service === 'static'
          ? 'Static sites are served from the CDN — no instance to size.'
          : 'Start small; autoscaling handles bursts and you can resize any time.'}
        onChange={(e) => patch({ instance_size: e.target.value })} />
      <Banner tone="info" title={`${service} on ${value.region || 'us-east-1'}`}>
        {service === 'worker'
          ? 'Workers get no public URL — they read from the queue and report health through the runtime.'
          : service === 'static'
            ? 'Assets are uploaded to the edge cache and invalidated on every deploy.'
            : 'Rolling deploys with health checks; a failed check rolls back to the last good release.'}
      </Banner>
    </>
  );
}

export function ConfigUploadForm({ value, patch, errors = {} }) {
  const fileRef = useRef(null);
  const language = value.config_format === 'dockerfile' ? 'dockerfile' : 'yaml';
  const template = CONFIG_TEMPLATES[language];

  const loadFile = (event) => {
    const file = event.target.files?.[0];
    if (!file) return;
    const reader = new FileReader();
    reader.onload = () => {
      const name = file.name.toLowerCase();
      patch({
        config: String(reader.result || ''),
        config_filename: file.name,
        config_format: name.includes('dockerfile') ? 'dockerfile' : 'yaml',
      });
    };
    reader.readAsText(file);
    event.target.value = '';
  };

  return (
    <>
      <div className="grid grid-2">
        <SelectField label="Runtime" value={value.runtime || 'node-20'} options={RUNTIMES}
          onChange={(e) => patch({ runtime: e.target.value })} />
        <SelectField label="Config format" value={language}
          options={[{ value: 'yaml', label: 'cloudlaunch.yaml' },
            { value: 'dockerfile', label: 'Dockerfile' }]}
          hint="Switch any time — the editor keeps what you typed."
          onChange={(e) => patch({
            config_format: e.target.value,
            config_filename: CONFIG_TEMPLATES[e.target.value].filename,
          })} />
        <TextField label="Build command" value={value.build_command || ''}
          placeholder="npm run build" spellCheck={false}
          onChange={(e) => patch({ build_command: e.target.value })} />
        <TextField label="Start command" value={value.start_command || ''}
          error={errors.start_command} placeholder="npm start" spellCheck={false}
          onChange={(e) => patch({ start_command: e.target.value })} />
      </div>

      <Field label="Environment config" error={errors.config}
        hint="Paste your file, load one from disk, or start from the template and edit it.">
        <CodeEditor language={language} value={value.config || ''}
          filename={value.config_filename || template.filename} minHeight={280}
          onChange={(text) => patch({ config: text })}
          actions={(
            <>
              <button type="button" className="btn btn-sm"
                onClick={() => patch({ config: template.body, config_filename: template.filename })}>
                Load starter template
              </button>
              <button type="button" className="btn btn-sm" onClick={() => fileRef.current?.click()}>
                Upload file
              </button>
            </>
          )} />
      </Field>
      <input ref={fileRef} type="file" onChange={loadFile} style={{ display: 'none' }}
        accept=".yaml,.yml,.dockerfile,Dockerfile,text/plain" />
      <div className="row row-wrap">
        <Tag>{(value.config || '').split('\n').length} lines</Tag>
        <Tag>{language === 'yaml' ? 'YAML' : 'Dockerfile'}</Tag>
        {value.config_filename ? <Tag>{value.config_filename}</Tag> : null}
      </div>
    </>
  );
}
