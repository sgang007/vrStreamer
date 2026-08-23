// Public landing page at `/`. No auth, no redirects — anyone can read the whole story and
// walk straight into the studio via the demo session.
import { useEffect, useState } from 'react';
import { Link, navigate } from '../lib/router.jsx';
import { continueAsDemo } from '../lib/auth.js';
import { api } from '../lib/api.js';
import { fmtMoney, useToast } from '../lib/ui.jsx';

const STEPS = [
  {
    n: 1,
    title: 'Connect Git',
    body: 'Point CloudLaunch at a GitHub or GitLab repo. Push events arrive over a signed webhook — no CI YAML to hand-write.',
    code: 'cloudlaunch link github.com/you/api',
  },
  {
    n: 2,
    title: 'Configure',
    body: 'Pick a versioned runtime or build a custom one. Libraries, env vars and Dockerfiles stay version-controlled next to your code.',
    code: 'runtime: python-3.12 · region: us-east-1',
  },
  {
    n: 3,
    title: 'Deploy',
    body: 'One click. Watch the live log feed, get AI annotations on failures, and roll back to the last stable build instantly.',
    code: '✓ deployed in 47s → aurora-api.cloudlaunch.app',
  },
];

const FEATURES = [
  {
    icon: '▲',
    title: 'One-click code-to-cloud',
    body: 'Edit, commit, push and deploy from a single surface. Git controls and the deploy pipeline share one state machine, so what you see is what ships.',
  },
  {
    icon: '❏',
    title: 'Versioned runtimes',
    body: 'Every environment change is an immutable version linked to a Git ref. Provision the exact runtime a commit was built against — or roll back to it.',
  },
  {
    icon: '◎',
    title: 'Auto-recovery & assurance',
    body: 'Continuous monitoring detects failed containers, config drift and threshold breaches, then retries, rolls back or rescales per your policy.',
  },
  {
    icon: '⧉',
    title: 'Secure code sharing',
    body: 'Share snippets and deployment configs with viewer / editor / admin roles. Every share is syntax-checked and security-scanned before it moves.',
  },
  {
    icon: '✦',
    title: 'AI deployment tutor',
    body: 'Inline suggestions on your config, plain-English annotations on error logs, and a post-deploy summary of what you just learned.',
  },
  {
    icon: '☰',
    title: 'Audit & compliance',
    body: 'Every auth event, permission change and deployment action is logged, filterable and exportable to CSV or JSON. SLAs are measured, not promised.',
  },
];

const SIGNALS = [
  { icon: '⏱', title: 'Deploys take too long', body: 'Indie devs lose hours per release wiring CI, IAM and container registries by hand.' },
  { icon: '◷', title: 'Cloud pricing is opaque', body: 'Per-seat, per-build and egress fees stack up before the first user arrives.' },
  { icon: '⧩', title: 'Toolchains do not talk', body: 'The IDE, the repo and the cloud console each hold a different version of the truth.' },
  { icon: '↻', title: 'Failures need babysitting', body: 'A failed container at 2am means a manual rollback nobody is awake for.' },
  { icon: '⚿', title: 'Access control is bolted on', body: 'Sharing a config safely usually means sharing a credential you cannot revoke.' },
  { icon: '◔', title: 'No visibility into SLAs', body: 'Uptime and support-response promises are marketing copy, not measured numbers.' },
  { icon: '≋', title: 'Bad networks break deploys', body: 'A dropped connection mid-upload restarts the whole artifact transfer.' },
  { icon: '✎', title: 'Onboarding is a wall of docs', body: 'New cloud users need coaching and context, not a 40-page getting-started guide.' },
];

const FALLBACK_PLANS = [
  { id: 'free', name: 'Free', price_monthly: 0, description: 'Kick the tyres' },
  { id: 'indie', name: 'Indie', price_monthly: 5, description: 'For solo builders', highlighted: true },
  { id: 'studio', name: 'Studio', price_monthly: 19, description: 'For small teams' },
  { id: 'scale', name: 'Scale', price_monthly: 49, description: 'For agencies' },
];

export default function Landing() {
  const toast = useToast();
  const [plans, setPlans] = useState([]);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    api('subscriptions/plans')
      .then((res) => setPlans((Array.isArray(res) ? res : res?.plans || res?.items || []).slice(0, 4)))
      .catch(() => setPlans([]));
  }, []);

  const startDemo = async () => {
    setBusy(true);
    try {
      await continueAsDemo();
      navigate('/app');
    } catch (err) {
      toast.error(err.message || 'Could not start the demo session');
      navigate('/signin');
    } finally {
      setBusy(false);
    }
  };

  const shown = plans.length ? plans : FALLBACK_PLANS;

  return (
    <div className="landing">
      <nav className="landing-nav">
        <Link to="/" className="row" style={{ gap: 10, color: 'inherit', textDecoration: 'none' }}>
          <span className="brand-mark">CL</span>
          <span className="bold">CloudLaunch Studio</span>
        </Link>
        <div className="spacer" />
        <a href="#how" className="small dim" style={{ textDecoration: 'none' }}>How it works</a>
        <a href="#features" className="small dim" style={{ textDecoration: 'none' }}>Features</a>
        <a href="#pricing" className="small dim" style={{ textDecoration: 'none' }}>Pricing</a>
        <Link to="/signin" className="btn btn-sm">Sign in</Link>
        <button type="button" className="btn btn-sm btn-primary" onClick={startDemo} disabled={busy}>
          Get Started
        </button>
      </nav>

      <header className="hero">
        <span className="eyebrow">◆ Built for indie developers and freelancers</span>
        <h1>Deploy in <span className="grad">one click</span>.<br />Not one afternoon.</h1>
        <p className="lede">
          CloudLaunch Studio turns a Git push into a running service — versioned runtimes,
          automatic recovery, audited access and an AI tutor watching your back. From{' '}
          {fmtMoney(shown[1]?.price_monthly ?? 5)}/month.
        </p>
        <div className="hero-cta">
          <button type="button" className="btn btn-primary btn-lg" onClick={startDemo} disabled={busy}>
            {busy ? 'Starting…' : 'Get Started — explore the demo'}
          </button>
          <Link to="/signin" className="btn btn-lg">Create an account</Link>
        </div>
        <p className="tiny faint mt-2">No credit card. The demo workspace is fully populated.</p>

        <div className="landing-terminal">
          <div className="terminal-bar"><i /><i /><i /></div>
          <div className="log-feed" style={{ maxHeight: 'none', border: 0, borderRadius: 0 }}>
            <div className="log-line"><span className="ts">12:04:11</span><span className="log-info">→ push received · main · 8f2c1ad &quot;tighten rate limits&quot;</span></div>
            <div className="log-line"><span className="ts">12:04:12</span><span className="log-info">→ resolving runtime python-3.12 (env v7)</span></div>
            <div className="log-line"><span className="ts">12:04:19</span><span className="log-info">→ installing 24 dependencies</span></div>
            <div className="log-line"><span className="ts">12:04:38</span><span className="log-warn">⚠ DATABASE_URL not set for preview — using project default</span></div>
            <div className="log-line"><span className="ts">12:04:51</span><span className="log-info">→ health check /api/health · 200 in 41ms</span></div>
            <div className="log-line"><span className="ts">12:04:58</span><span className="log-success">✓ deployed → https://aurora-api.cloudlaunch.app (47s)</span></div>
          </div>
        </div>
      </header>

      <section className="section" id="how">
        <div className="section-head">
          <h2>Three steps to production</h2>
          <p>Connect, configure, deploy. Everything after that is automatic.</p>
        </div>
        <div className="grid grid-3">
          {STEPS.map((s) => (
            <div className="card step-card" key={s.n}>
              <div className="step-num">{s.n}</div>
              <h3 className="mb-1">{s.title}</h3>
              <p className="small dim">{s.body}</p>
              <div className="tag mt-2 truncate">{s.code}</div>
            </div>
          ))}
        </div>
      </section>

      <section className="section" id="signals">
        <div className="section-head">
          <h2>What indie developers keep telling us</h2>
          <p>Eight signals from freelancers and solo founders shipping to the cloud — each one is something CloudLaunch fixes.</p>
        </div>
        <div className="grid grid-4">
          {SIGNALS.map((s) => (
            <div className="signal-chip" key={s.title}>
              <span aria-hidden className="accent">{s.icon}</span>
              <div>
                <div className="bold small">{s.title}</div>
                <div className="tiny dim">{s.body}</div>
              </div>
            </div>
          ))}
        </div>
      </section>

      <section className="section" id="features">
        <div className="section-head">
          <h2>Everything in one studio</h2>
          <p>Six capabilities that normally need six vendors.</p>
        </div>
        <div className="grid grid-3">
          {FEATURES.map((f) => (
            <div className="card feature-card" key={f.title}>
              <div className="feature-icon">{f.icon}</div>
              <h3 className="mb-1">{f.title}</h3>
              <p className="small dim">{f.body}</p>
            </div>
          ))}
        </div>
      </section>

      <section className="section" id="pricing">
        <div className="section-head">
          <h2>Ultra-low, transparent pricing</h2>
          <p>Published limits, published SLAs, no surprise egress bill.</p>
        </div>
        <div className="grid grid-4">
          {shown.map((p) => (
            <div className="card plan-card" key={p.id || p.key} data-featured={!!p.highlighted}>
              {p.highlighted && <span className="ribbon">Most popular</span>}
              <div>
                <div className="bold">{p.name}</div>
                <div className="tiny dim">{p.description || p.support_level}</div>
              </div>
              <div className="plan-price">
                {fmtMoney(p.price_monthly)}<small>{p.price_monthly ? ' /mo' : ''}</small>
              </div>
              <div className="tiny dim">
                {p.usage_limits?.deployments_per_month
                  ? `${p.usage_limits.deployments_per_month} deploys/mo · ${p.usage_limits.projects} projects`
                  : 'Unmetered during the demo'}
              </div>
              <button type="button" className={`btn ${p.highlighted ? 'btn-primary' : ''} btn-block`}
                onClick={startDemo}>
                Start with {p.name}
              </button>
            </div>
          ))}
        </div>
        <p className="center small dim mt-3">
          Full comparison, SLAs and upgrade paths live in the studio at{' '}
          <Link to="/app/pricing">Plans &amp; billing</Link>.
        </p>
      </section>

      <section className="section center">
        <div className="card" style={{ padding: 40 }}>
          <h2 className="mb-1">Ship your next commit in 47 seconds</h2>
          <p className="dim mb-3">
            The demo workspace comes loaded with live deployments, environments, audit trails
            and billing — nothing to set up.
          </p>
          <button type="button" className="btn btn-primary btn-lg" onClick={startDemo} disabled={busy}>
            Get Started
          </button>
        </div>
      </section>

      <footer className="landing-foot">
        CloudLaunch Studio — one-click deployment for indie developers and freelancers.
      </footer>
    </div>
  );
}
