// Plans & Billing — the subscription selector, metered usage, invoices and payment methods.
//
// Every write goes through the billing routes in `app.routes.subscriptions` and is followed
// by a full refetch, so the plan cards, the usage meters and the invoice table can never
// drift apart. Plan changes are pro-rated server side: the modal says so up front and the
// toast reports the amount the API actually captured.
import { useCallback, useMemo, useState } from 'react';
import { api } from '../lib/api.js';
import { useApi } from '../lib/hooks.jsx';
import {
  Async, Bar, Banner, Card, ConfirmModal, DataTable, EmptyState, Modal, PageHeader,
  SelectField, Skeleton, Stat, StatusPill, Tabs, Tag, TextField, Toggle, fmtDate, useToast,
} from '../lib/ui.jsx';

/* ------------------------------------------------------------------ helpers */

const usd = (n) => `$${Number(n || 0).toFixed(2)}`;
const compactUsd = (n) => (Number(n) === 0
  ? 'Free'
  : `$${Number(n || 0).toFixed(2).replace(/\.00$/, '')}`);

// Same keys the backend uses for `usage_limits` and for each usage row's `metric`, so the
// two join without a lookup table.
const LIMIT_ORDER = ['deployments_per_month', 'projects', 'seats', 'build_minutes',
  'storage_gb', 'bandwidth_gb'];
const LIMIT_LABELS = {
  deployments_per_month: 'Deploys / month',
  projects: 'Projects',
  seats: 'Team seats',
  build_minutes: 'Build minutes',
  storage_gb: 'Storage',
  bandwidth_gb: 'Bandwidth',
};
const LIMIT_UNITS = { storage_gb: ' GB', bandwidth_gb: ' GB' };

// A limit of 0 means unlimited — that is the contract in subscriptions.py.
const limitText = (metric, value) => {
  const n = Number(value || 0);
  return n <= 0 ? 'Unlimited' : `${n.toLocaleString()}${LIMIT_UNITS[metric] || ''}`;
};

const meterTone = (percent) => (percent >= 100 ? 'red' : percent >= 80 ? 'amber' : 'green');

const CARD_BRANDS = [
  { value: 'visa', label: 'Visa' },
  { value: 'mastercard', label: 'Mastercard' },
  { value: 'amex', label: 'American Express' },
  { value: 'discover', label: 'Discover' },
];

const CANCEL_REASONS = [
  { value: 'too_expensive', label: 'Too expensive' },
  { value: 'missing_feature', label: 'Missing a feature I need' },
  { value: 'switching', label: 'Switching to another tool' },
  { value: 'project_finished', label: 'The project shipped or paused' },
  { value: 'other', label: 'Something else' },
];

const asList = (data) => (Array.isArray(data) ? data : data?.items || []);

/* ------------------------------------------------------------------ plan card */

function PlanCard({ plan, cycle, current, subscription, trialAvailable, onChange, onTrial }) {
  const price = cycle === 'annual' ? plan.price_annual : plan.price_monthly;
  const level = Number(plan.tier_level || 0);
  const currentLevel = Number(current?.tier_level || 0);
  const isCurrent = plan.key === (subscription?.plan_key || current?.key);
  const direction = level > currentLevel ? 'upgrade' : 'downgrade';
  const limits = plan.usage_limits || {};
  const trialDays = Number(plan.trial_days || 0);
  const canTrial = trialAvailable && trialDays > 0 && level > currentLevel;

  return (
    <Card tight className="plan-card" data-featured={plan.highlighted ? 'true' : undefined}>
      {isCurrent && <span className="ribbon">Current plan</span>}
      {!isCurrent && plan.highlighted && <span className="ribbon">Most popular</span>}

      <div>
        <div className="between" style={{ alignItems: 'flex-start' }}>
          <h3 style={{ fontSize: 16 }}>{plan.name}</h3>
          {isCurrent && <StatusPill status={subscription?.status || 'active'} />}
        </div>
        <div className="plan-price mt-1">
          {compactUsd(price)}
          <small>{Number(price) === 0 ? '' : cycle === 'annual' ? ' / year' : ' / month'}</small>
        </div>
        {cycle === 'annual' && Number(price) > 0 && (
          <div className="tiny faint mono">
            {usd(price / 12)}/mo effective · saves {compactUsd(plan.price_monthly * 12 - price)}
          </div>
        )}
        <p className="small dim mt-1" style={{ minHeight: 38 }}>{plan.description}</p>
      </div>

      <dl className="kv" style={{ gridTemplateColumns: '1fr auto', gap: '4px 10px', fontSize: 12.5 }}>
        {LIMIT_ORDER.map((metric) => (
          <span key={metric} style={{ display: 'contents' }}>
            <dt>{LIMIT_LABELS[metric]}</dt>
            <dd style={{ textAlign: 'right' }}>{limitText(metric, limits[metric])}</dd>
          </span>
        ))}
      </dl>

      <div className="col" style={{ gap: 7, flex: 1 }}>
        {(plan.features || []).map((f) => (
          <div className="plan-feature" key={f}>
            <span className="check">✓</span><span>{f}</span>
          </div>
        ))}
      </div>

      <div className="row row-wrap" style={{ gap: 6 }}>
        <Tag>{plan.support_level || 'Community'}</Tag>
        {trialDays > 0 && <Tag>{trialDays}-day trial</Tag>}
      </div>

      <div className="col" style={{ gap: 6 }}>
        <button type="button" className={`btn btn-block ${isCurrent ? '' : 'btn-primary'}`}
          disabled={isCurrent} onClick={() => onChange(plan, direction)}>
          {isCurrent ? 'Your current plan'
            : direction === 'upgrade' ? `Upgrade to ${plan.name}` : `Switch to ${plan.name}`}
        </button>
        {canTrial && (
          <button type="button" className="btn btn-sm btn-block" onClick={() => onTrial(plan)}>
            Start the {trialDays}-day trial — no card
          </button>
        )}
      </div>
    </Card>
  );
}

/* ------------------------------------------------------------------ usage meters */

function UsageMeters({ state, plan, onUpgrade }) {
  const rows = state.data?.usage || [];
  const warnings = state.data?.warnings || [];

  return (
    <Card title="Usage this period"
      subtitle={`Measured against your ${plan?.name || 'current'} limits · period ${state.data?.period || '—'}`}
      actions={(
        <button type="button" className="btn btn-sm" onClick={state.reload}>Recalculate</button>
      )}>
      <Async loading={state.loading} error={state.error} onRetry={state.reload}
        skeleton={<Skeleton rows={6} height={30} />}
        empty={rows.length ? null : (
          <EmptyState icon="◎" title="No usage recorded yet"
            message="Metering starts with your first deploy. Ship something and these meters fill in within seconds."
            action={(
              <button type="button" className="btn btn-primary" onClick={state.reload}>
                Refresh usage
              </button>
            )} />
        )}>
        {warnings.map((w) => (
          <div className="inline-alert mb-1" key={w.metric} data-severity={w.severity}>
            <span className="ia-icon">{w.severity === 'error' ? '✕' : '⚠'}</span>
            <div className="ia-body">
              <div className="ia-title">{w.percent}% of limit</div>
              <div className="ia-msg">{w.message}</div>
            </div>
            <button type="button" className="btn btn-sm" onClick={onUpgrade}>Upgrade</button>
          </div>
        ))}

        <div className="col" style={{ gap: 14 }}>
          {rows.map((row) => (
            <div key={row.metric}>
              <div className="progress-meta">
                <span>
                  {row.label}
                  {row.unlimited && <span className="faint"> · no cap on this plan</span>}
                </span>
                <b>
                  {Number(row.used).toLocaleString()}
                  <span className="faint" style={{ fontWeight: 400 }}>
                    {row.unlimited ? ' used' : ` / ${Number(row.limit).toLocaleString()}`}
                  </span>
                </b>
              </div>
              <Bar value={row.unlimited ? 0 : row.percent} max={100}
                tone={row.unlimited ? '' : meterTone(row.percent)} />
              <div className="between mt-1">
                <span className="tiny faint mono">{row.metric}</span>
                <span className="tiny faint mono">
                  {row.unlimited ? 'unlimited' : `${row.percent}%`}
                </span>
              </div>
            </div>
          ))}
        </div>
      </Async>
    </Card>
  );
}

/* ------------------------------------------------------------------ invoices */

function InvoiceHistory({ state, onSeePlans }) {
  const rows = asList(state.data);
  const totalPaid = state.data?.total_paid_usd;

  const columns = [
    {
      key: 'number',
      header: 'Invoice',
      width: 150,
      render: (r) => <span className="mono-sha">{r.number || r.id}</span>,
    },
    {
      key: 'issued_at',
      header: 'Issued',
      width: 170,
      render: (r) => <span className="small dim">{fmtDate(r.issued_at)}</span>,
    },
    {
      key: 'period',
      header: 'Period',
      render: (r) => (
        <span className="tiny faint mono">
          {fmtDate(r.period_start)} → {fmtDate(r.period_end)}
        </span>
      ),
    },
    {
      key: 'lines',
      header: 'Detail',
      render: (r) => (
        <div className="col" style={{ gap: 2 }}>
          {(r.lines || []).length
            ? r.lines.map((l, i) => (
              <span className="tiny dim" key={i}>
                {l.description} <span className="mono">{usd(l.amount_usd)}</span>
              </span>
            ))
            : <span className="tiny faint">Subscription charge</span>}
        </div>
      ),
    },
    {
      key: 'amount_usd',
      header: 'Amount',
      width: 110,
      render: (r) => <span className="mono-sha">{usd(r.amount_usd)}</span>,
    },
    {
      key: 'status',
      header: 'Status',
      width: 120,
      render: (r) => <StatusPill status={r.status || 'paid'} />,
    },
  ];

  return (
    <Card title="Invoice history"
      subtitle={totalPaid != null
        ? `${state.data?.total ?? rows.length} invoice(s) · ${usd(totalPaid)} paid to date`
        : 'Every charge and credit on this account'}
      actions={<button type="button" className="btn btn-sm" onClick={state.reload}>Refresh</button>}>
      <Async loading={state.loading} error={state.error} onRetry={state.reload}
        skeleton={<Skeleton rows={5} height={34} />}>
        <DataTable columns={columns} rows={rows}
          empty={(
            <EmptyState icon="▤" title="No invoices yet"
              message="You are on a plan that has never been charged. The first invoice appears the moment you upgrade, and every pro-rata credit is itemised on it."
              action={(
                <button type="button" className="btn btn-primary" onClick={onSeePlans}>
                  Compare plans
                </button>
              )} />
          )} />
      </Async>
    </Card>
  );
}

/* ------------------------------------------------------------------ payment methods */

function AddCardModal({ open, onClose, onAdded }) {
  const toast = useToast();
  const [form, setForm] = useState({
    brand: 'visa', last4: '', exp_month: 12, exp_year: 2030, is_default: true,
  });
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);

  const set = (key, value) => { setForm((f) => ({ ...f, [key]: value })); setError(''); };

  const submit = async () => {
    if (!/^\d{4}$/.test(String(form.last4).trim())) {
      setError('Enter exactly the last 4 digits — CloudLaunch never accepts a full card number.');
      return;
    }
    setBusy(true);
    try {
      const saved = await api('payment-methods', {
        method: 'POST',
        body: {
          brand: form.brand,
          last4: String(form.last4).trim(),
          exp_month: Number(form.exp_month),
          exp_year: Number(form.exp_year),
          is_default: !!form.is_default,
        },
      });
      toast.success(`${saved.display} saved${saved.is_default ? ' as the default' : ''}`);
      setForm({ brand: 'visa', last4: '', exp_month: 12, exp_year: 2030, is_default: true });
      onAdded?.();
      onClose();
    } catch (err) {
      setError(err.message || 'The billing API rejected this card');
      toast.error(err.message || 'Could not save that card');
    } finally {
      setBusy(false);
    }
  };

  const years = Array.from({ length: 10 }, (_, i) => {
    const y = new Date().getFullYear() + i;
    return { value: y, label: String(y) };
  });
  const months = Array.from({ length: 12 }, (_, i) => ({
    value: i + 1, label: String(i + 1).padStart(2, '0'),
  }));

  return (
    <Modal open={open} title="Add a payment method" onClose={onClose}
      footer={(
        <>
          <button type="button" className="btn" onClick={onClose} disabled={busy}>Cancel</button>
          <button type="button" className="btn btn-primary" onClick={submit} disabled={busy}>
            {busy ? 'Saving…' : 'Save card'}
          </button>
        </>
      )}>
      {error && <Banner tone="error" title="Card rejected">{error}</Banner>}
      <Banner tone="info" title="Tokenised — no card number is stored">
        Billing takes the brand, the display digits and the expiry, mints an opaque{' '}
        <span className="mono">tok_…</span> vault reference and stores only that. A request
        carrying a real PAN is rejected with a 422 before anything is written.
      </Banner>
      <div className="grid grid-2" style={{ gap: 12 }}>
        <SelectField label="Brand" value={form.brand} options={CARD_BRANDS}
          onChange={(e) => set('brand', e.target.value)} />
        <TextField label="Last 4 digits" value={form.last4} inputMode="numeric" maxLength={4}
          placeholder="4242" autoComplete="off"
          hint="Display digits only — used to tell your cards apart."
          onChange={(e) => set('last4', e.target.value.replace(/\D/g, '').slice(0, 4))} />
        <SelectField label="Expiry month" value={form.exp_month} options={months}
          onChange={(e) => set('exp_month', e.target.value)} />
        <SelectField label="Expiry year" value={form.exp_year} options={years}
          onChange={(e) => set('exp_year', e.target.value)} />
      </div>
      <div className="field">
        <label htmlFor="pm-default">Default for renewals</label>
        <Toggle checked={!!form.is_default}
          label={form.is_default ? 'Charge this card' : 'Keep as a backup'}
          onChange={(next) => set('is_default', next)} />
      </div>
    </Modal>
  );
}

function PaymentMethods({ state, onChanged }) {
  const toast = useToast();
  const rows = asList(state.data);
  const [adding, setAdding] = useState(false);
  const [removing, setRemoving] = useState(null);
  const [busyId, setBusyId] = useState('');

  const makeDefault = async (row) => {
    setBusyId(row.id);
    try {
      await api(`payment-methods/${row.id}/default`, { method: 'POST' });
      toast.success(`${row.display} is now the default`);
      onChanged();
    } catch (err) {
      toast.error(err.message || 'Could not change the default card');
    } finally {
      setBusyId('');
    }
  };

  const remove = async () => {
    setBusyId(removing.id);
    try {
      await api(`payment-methods/${removing.id}`, { method: 'DELETE' });
      toast.success(`${removing.display} removed`);
      setRemoving(null);
      onChanged();
    } catch (err) {
      toast.error(err.message || 'Could not remove that card');
      setRemoving(null);
    } finally {
      setBusyId('');
    }
  };

  return (
    <>
      <Card title="Payment methods"
        subtitle="The default card is charged on renewal and on every pro-rated plan change."
        actions={(
          <button type="button" className="btn btn-sm btn-primary" onClick={() => setAdding(true)}>
            Add a card
          </button>
        )}>
        <Async loading={state.loading} error={state.error} onRetry={state.reload}
          skeleton={<Skeleton rows={3} height={44} />}
          empty={rows.length ? null : (
            <EmptyState icon="▭" title="No payment method on file"
              message="Free plans need no card. Add one before upgrading so a renewal never fails silently."
              action={(
                <button type="button" className="btn btn-primary" onClick={() => setAdding(true)}>
                  Add a payment method
                </button>
              )} />
          )}>
          {rows.map((row) => (
            <div className="list-row" key={row.id}>
              <span className="avatar" style={{ borderRadius: 6 }}>
                {String(row.brand || 'card').slice(0, 2).toUpperCase()}
              </span>
              <div style={{ flex: 1, minWidth: 0 }}>
                <div className="row" style={{ gap: 8 }}>
                  <span className="small bold">{row.display}</span>
                  {row.is_default && <StatusPill status="active" label="default" />}
                </div>
                <div className="tiny faint mono truncate">
                  expires {String(row.exp_month).padStart(2, '0')}/{row.exp_year} · {row.token}
                </div>
              </div>
              <div className="row" style={{ gap: 8 }}>
                {!row.is_default && (
                  <button type="button" className="btn btn-sm" disabled={busyId === row.id}
                    onClick={() => makeDefault(row)}>Make default</button>
                )}
                <button type="button" className="btn btn-sm btn-danger" disabled={busyId === row.id}
                  onClick={() => setRemoving(row)}>Remove</button>
              </div>
            </div>
          ))}
        </Async>
      </Card>

      <AddCardModal open={adding} onClose={() => setAdding(false)} onAdded={onChanged} />

      <ConfirmModal open={!!removing} title="Remove this card?" tone="danger"
        busy={!!busyId} confirmLabel="Remove card"
        message={removing
          ? `${removing.display} is deleted from the vault. ${removing.is_default
            ? 'Your next card on file becomes the default automatically.'
            : 'Your default card is unaffected.'}`
          : ''}
        onConfirm={remove} onClose={() => setRemoving(null)} />
    </>
  );
}

/* ------------------------------------------------------------------ comparison */

function ComparisonTable({ comparison }) {
  const [open, setOpen] = useState(false);
  const plans = comparison?.plans || [];
  const rows = useMemo(
    () => [...(comparison?.rows || []), ...(comparison?.features || [])],
    [comparison],
  );
  if (!rows.length) return null;

  const cell = (row, key) => {
    const value = row.values?.[key];
    if (row.format === 'boolean') {
      return value ? <span className="ok bold">✓</span> : <span className="faint">—</span>;
    }
    if (row.format === 'currency') return <span className="mono">{compactUsd(value)}</span>;
    if (row.format === 'limit') return <span className="mono">{limitText(row.key, value)}</span>;
    if (row.format === 'days') {
      return Number(value) > 0
        ? <span className="mono">{value} days</span>
        : <span className="faint">—</span>;
    }
    return <span className="small dim">{value || '—'}</span>;
  };

  return (
    <Card title="Full comparison" subtitle="Every limit and feature, side by side."
      actions={(
        <button type="button" className="btn btn-sm" onClick={() => setOpen((o) => !o)}>
          {open ? 'Hide the matrix' : 'Show the matrix'}
        </button>
      )}>
      {!open ? (
        <p className="small dim">
          {rows.length} rows across {plans.length} plans. A limit of{' '}
          <span className="mono">0</span> means unlimited.
        </p>
      ) : (
        <div className="table-wrap">
          <table className="tbl">
            <thead>
              <tr>
                <th>Capability</th>
                {plans.map((p) => (
                  <th key={p.key} style={{ width: 130, textAlign: 'center' }}>{p.name}</th>
                ))}
              </tr>
            </thead>
            <tbody>
              {rows.map((row) => (
                <tr key={row.key}>
                  <td className="small">{row.label}</td>
                  {plans.map((p) => (
                    <td key={p.key} style={{ textAlign: 'center' }}>{cell(row, p.key)}</td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </Card>
  );
}

/* ------------------------------------------------------------------ cancel flow */

function CancelModal({ open, plan, endsAt, downgradeTo, onClose, onCancelled, onDowngrade }) {
  const toast = useToast();
  const [reason, setReason] = useState('too_expensive');
  const [feedback, setFeedback] = useState('');
  const [busy, setBusy] = useState(false);

  const submit = async () => {
    setBusy(true);
    try {
      const res = await api('subscriptions/cancel', {
        method: 'POST', body: { reason, feedback: feedback.trim() },
      });
      toast.warning(`${plan?.name || 'Your plan'} cancels on ${String(res.effective_at || '').slice(0, 10)}`);
      onCancelled();
      onClose();
    } catch (err) {
      toast.error(err.message || 'Cancellation failed');
    } finally {
      setBusy(false);
    }
  };

  return (
    <Modal open={open} title={`Cancel ${plan?.name || 'your plan'}?`} onClose={onClose}
      footer={(
        <>
          <button type="button" className="btn" onClick={onClose} disabled={busy}>
            Keep my plan
          </button>
          <button type="button" className="btn btn-danger" onClick={submit} disabled={busy}>
            {busy ? 'Cancelling…' : 'Cancel at period end'}
          </button>
        </>
      )}>
      <Banner tone="warn" title="Nothing stops today">
        You keep every {plan?.name || 'paid'} feature until {fmtDate(endsAt)}. Reactivating
        before then is one click and changes nothing.
      </Banner>
      {downgradeTo && (
        <div className="list-row mb-2">
          <div style={{ flex: 1 }}>
            <div className="small bold">Only need a smaller plan?</div>
            <div className="tiny dim">
              {downgradeTo.name} at {compactUsd(downgradeTo.price_monthly)}/mo keeps your
              projects deployable and credits the time you have not used.
            </div>
          </div>
          <button type="button" className="btn btn-sm btn-primary" disabled={busy}
            onClick={() => { onClose(); onDowngrade(downgradeTo); }}>
            Switch to {downgradeTo.name}
          </button>
        </div>
      )}
      <SelectField label="Why are you leaving?" value={reason} options={CANCEL_REASONS}
        hint="Recorded against the subscription so the team can act on it."
        onChange={(e) => setReason(e.target.value)} />
      <div className="field">
        <label htmlFor="cancel-feedback">Anything else? (optional)</label>
        <textarea id="cancel-feedback" rows={3} value={feedback}
          placeholder="What would have made this work for you?"
          onChange={(e) => setFeedback(e.target.value)} />
      </div>
    </Modal>
  );
}

/* ------------------------------------------------------------------ page */

export default function Pricing() {
  const toast = useToast();
  const [tab, setTab] = useState('plans');
  const [cycle, setCycle] = useState('monthly');
  const [pending, setPending] = useState(null);   // { plan, direction }
  const [trialFor, setTrialFor] = useState(null); // plan
  const [cancelling, setCancelling] = useState(false);
  const [busy, setBusy] = useState(false);

  const me = useApi('subscriptions/user');
  const catalogue = useApi('subscriptions/plans');
  const usage = useApi('subscriptions/usage');
  const invoices = useApi('invoices?page=1&page_size=25');
  const methods = useApi('payment-methods');

  const subscription = me.data?.subscription || null;
  const plan = me.data?.plan || null;
  const plans = useMemo(() => catalogue.data?.plans || [], [catalogue.data]);
  const warnings = me.data?.warnings || [];

  const meReload = me.reload;
  const usageReload = usage.reload;
  const invoicesReload = invoices.reload;
  const methodsReload = methods.reload;
  const refreshAll = useCallback(() => {
    meReload();
    usageReload();
    invoicesReload();
    methodsReload();
  }, [meReload, usageReload, invoicesReload, methodsReload]);

  const changePlan = async () => {
    const { plan: target, direction } = pending;
    setBusy(true);
    try {
      const res = await api(`subscriptions/${direction}`, {
        method: 'POST', body: { plan_key: target.key, billing_cycle: cycle },
      });
      const p = res.proration || {};
      toast.success(`You are on ${res.plan?.name || target.name} — ${usd(p.charge_usd)} charged`
        + (p.credit_usd ? ` after a ${usd(p.credit_usd)} credit` : ''));
      setPending(null);
      refreshAll();
    } catch (err) {
      toast.error(err.message || 'The plan change was rejected');
      setPending(null);
    } finally {
      setBusy(false);
    }
  };

  const startTrial = async () => {
    setBusy(true);
    try {
      const res = await api('subscriptions/start-trial', {
        method: 'POST', body: { plan_key: trialFor.key },
      });
      toast.success(`${res.trial_days}-day ${res.plan?.name || trialFor.name} trial started`);
      setTrialFor(null);
      refreshAll();
    } catch (err) {
      toast.error(err.message || 'Could not start the trial');
      setTrialFor(null);
    } finally {
      setBusy(false);
    }
  };

  const reactivate = async () => {
    setBusy(true);
    try {
      const res = await api('subscriptions/reactivate', { method: 'POST' });
      toast.success(`${res.plan?.name || 'Your plan'} reactivated — nothing was interrupted`);
      refreshAll();
    } catch (err) {
      toast.error(err.message || 'Reactivation failed');
    } finally {
      setBusy(false);
    }
  };

  const cancelScheduled = !!subscription?.cancel_at_period_end;
  const trialing = subscription?.status === 'trialing';
  const currentLevel = Number(plan?.tier_level || 0);
  const bestDowngrade = useMemo(() => {
    const options = plans.filter((p) => Number(p.tier_level || 0) < currentLevel);
    return options.length ? options[options.length - 1] : null;
  }, [plans, currentLevel]);
  const seatLimit = limitText('seats', plan?.usage_limits?.seats);
  const goToPlans = () => setTab('plans');

  const tabs = [
    { key: 'plans', label: 'Plans', count: plans.length },
    { key: 'usage', label: 'Usage', count: (usage.data?.usage || []).length },
    { key: 'invoices', label: 'Invoices', count: invoices.data?.total },
    { key: 'payment', label: 'Payment methods', count: asList(methods.data).length },
  ];

  return (
    <>
      <PageHeader title="Plans & Billing" crumb="Account"
        subtitle="Transparent per-month pricing, metered against what you actually ship. Every plan change is pro-rated to the day."
        actions={(
          <>
            <div className="chip-row" role="group" aria-label="Billing cycle">
              <button type="button" className="chip" data-active={cycle === 'monthly'}
                onClick={() => setCycle('monthly')}>Monthly</button>
              <button type="button" className="chip" data-active={cycle === 'annual'}
                onClick={() => setCycle('annual')}>Annual · 2 months free</button>
            </div>
            <button type="button" className="btn" onClick={refreshAll}>Refresh</button>
          </>
        )} />

      {/* ------------------------------------------------ current subscription */}
      <Async loading={me.loading} error={me.error} onRetry={me.reload}
        skeleton={<Skeleton rows={3} height={64} />}>
        <div className="grid grid-4 mb-2">
          <Stat label="Current plan" value={plan?.name || '—'}
            delta={`${subscription?.billing_cycle || 'monthly'} billing · tier ${plan?.tier_level ?? 0}`} />
          <Stat label="Next charge" value={compactUsd(me.data?.next_amount_usd)}
            tone={cancelScheduled ? 'warn' : ''}
            delta={cancelScheduled
              ? 'Cancels at period end — nothing will be billed'
              : `on ${fmtDate(me.data?.next_renewal_ts)}`} />
          <Stat label="Seats in use" value={subscription?.seats ?? 1}
            delta={seatLimit === 'Unlimited' ? 'Unlimited on this plan' : `of ${seatLimit}`} />
          <Stat label="Limits at risk" value={warnings.length}
            tone={warnings.length ? 'warn' : 'ok'}
            delta={warnings.length
              ? 'Open the usage tab for detail'
              : 'Everything inside plan limits'} />
        </div>

        {cancelScheduled && (
          <Banner tone="warn"
            title={`${plan?.name || 'Your plan'} cancels on ${fmtDate(subscription?.current_period_end)}`}
            actions={(
              <button type="button" className="btn btn-sm btn-primary" disabled={busy}
                onClick={reactivate}>Reactivate</button>
            )}>
            Every feature stays on until then. Reactivating restores the normal renewal and
            costs nothing extra.
          </Banner>
        )}

        {trialing && !cancelScheduled && (
          <Banner tone="info" title={`Trialing ${plan?.name || 'a paid plan'}`}
            actions={(
              <button type="button" className="btn btn-sm btn-primary" onClick={goToPlans}>
                Pick a plan
              </button>
            )}>
            Free until{' '}
            {fmtDate(subscription?.trial_ends_at || subscription?.current_period_end)}. No card
            is charged until you choose a paid plan.
          </Banner>
        )}

        {!cancelScheduled && !trialing && currentLevel > 0 && (
          <div className="row row-wrap mb-2" style={{ gap: 8 }}>
            <span className="small dim">
              Renews {fmtDate(me.data?.next_renewal_ts)} for{' '}
              {compactUsd(me.data?.next_amount_usd)}.
            </span>
            {me.data?.payment_method
              ? <Tag>{me.data.payment_method.display || `card •••• ${me.data.payment_method.last4}`}</Tag>
              : <Tag>no card on file</Tag>}
            <span className="spacer" />
            <button type="button" className="btn btn-sm" onClick={() => setCancelling(true)}>
              Cancel subscription
            </button>
          </div>
        )}
      </Async>

      <Tabs tabs={tabs} value={tab} onChange={setTab} />

      {tab === 'plans' && (
        <Async loading={catalogue.loading} error={catalogue.error} onRetry={catalogue.reload}
          skeleton={<Skeleton rows={4} height={220} />}
          empty={plans.length ? null : (
            <Card>
              <EmptyState icon="◫" title="The plan catalogue is empty"
                message="No subscription plans are published, so nothing can be selected yet. The catalogue is seeded on backend boot."
                action={(
                  <button type="button" className="btn btn-primary" onClick={catalogue.reload}>
                    Reload the catalogue
                  </button>
                )} />
            </Card>
          )}>
          <div className="grid grid-4">
            {plans.map((p) => (
              <PlanCard key={p.key} plan={p} cycle={cycle} current={plan}
                subscription={subscription} trialAvailable={!!me.data?.trial_available}
                onChange={(target, direction) => setPending({ plan: target, direction })}
                onTrial={setTrialFor} />
            ))}
          </div>
          <div className="mt-2">
            <ComparisonTable comparison={catalogue.data?.comparison} />
          </div>
        </Async>
      )}

      {tab === 'usage' && <UsageMeters state={usage} plan={plan} onUpgrade={goToPlans} />}

      {tab === 'invoices' && <InvoiceHistory state={invoices} onSeePlans={goToPlans} />}

      {tab === 'payment' && (
        <PaymentMethods state={methods} onChanged={() => { methodsReload(); meReload(); }} />
      )}

      {/* ------------------------------------------------ plan change confirmation */}
      <Modal open={!!pending}
        title={pending?.direction === 'upgrade'
          ? `Upgrade to ${pending?.plan?.name}?`
          : `Switch down to ${pending?.plan?.name}?`}
        onClose={() => setPending(null)}
        footer={(
          <>
            <button type="button" className="btn" onClick={() => setPending(null)} disabled={busy}>
              Cancel
            </button>
            <button type="button" className="btn btn-primary" onClick={changePlan} disabled={busy}>
              {busy ? 'Working…' : pending?.direction === 'upgrade' ? 'Upgrade now' : 'Switch plan'}
            </button>
          </>
        )}>
        {pending && (
          <>
            <div className="row row-wrap mb-2" style={{ gap: 10 }}>
              <Tag>{plan?.name || 'current'}</Tag>
              <span className="accent">→</span>
              <Tag>{pending.plan.name}</Tag>
              <Tag>{cycle}</Tag>
            </div>
            <dl className="kv">
              <dt>New price</dt>
              <dd>
                {compactUsd(cycle === 'annual'
                  ? pending.plan.price_annual : pending.plan.price_monthly)}
                {' '}per {cycle === 'annual' ? 'year' : 'month'}
              </dd>
              <dt>Effective</dt><dd>Immediately</dd>
              <dt>Billing</dt>
              <dd>
                Pro-rated to the day: you are credited for the unused part of{' '}
                {plan?.name || 'your current plan'} and charged only the difference.
              </dd>
              <dt>Deploys / month</dt>
              <dd>
                {limitText('deployments_per_month',
                  pending.plan.usage_limits?.deployments_per_month)}
              </dd>
              <dt>Seats</dt><dd>{limitText('seats', pending.plan.usage_limits?.seats)}</dd>
              <dt>Support</dt><dd>{pending.plan.support_level || 'Community'}</dd>
            </dl>
            {pending.direction === 'downgrade' && (
              <Banner tone="warn" title="Check your usage first">
                Anything already above the {pending.plan.name} limits keeps running, but new
                work is blocked once you cross them. The usage tab shows where you stand.
              </Banner>
            )}
            {!asList(methods.data).length
              && Number(cycle === 'annual'
                ? pending.plan.price_annual : pending.plan.price_monthly) > 0 && (
              <Banner tone="info" title="No card on file">
                Billing captures against a mock vault, so this change goes through. Add a
                payment method before your next renewal.
              </Banner>
            )}
          </>
        )}
      </Modal>

      <ConfirmModal open={!!trialFor} title={`Start the ${trialFor?.name} trial?`}
        confirmLabel={`Start ${trialFor?.trial_days || 14}-day trial`} busy={busy}
        message={trialFor
          ? `${trialFor.trial_days} days of ${trialFor.name} with no card required. When it ends you drop back to Free unless you pick a plan — nothing is charged automatically.`
          : ''}
        onConfirm={startTrial} onClose={() => setTrialFor(null)} />

      <CancelModal open={cancelling} plan={plan}
        endsAt={subscription?.current_period_end} downgradeTo={bestDowngrade}
        onClose={() => setCancelling(false)} onCancelled={refreshAll}
        onDowngrade={(target) => setPending({ plan: target, direction: 'downgrade' })} />
    </>
  );
}
