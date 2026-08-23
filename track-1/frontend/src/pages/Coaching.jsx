// Coaching — pick a coach, pick a slot, pay (mock PSP), get a confirmation, manage bookings.
//
// Backend contract (backend/app/routes/onboarding.py):
//   GET  coaching/coaches                     -> [{id, name, title, bio, avatar, specialties,
//                                                  hourly_rate_usd, rating, timezone, languages}]
//   GET  coaching/available-slots?coach_id&date&duration_minutes
//                                             -> {coach_id, coach_name, date, timezone,
//                                                 duration_minutes, slots:[{start,end,available,
//                                                 duration_minutes}]}
//   POST coaching/book {coach_id, scheduled_time, duration_minutes, topic, payment_method, notes}
//                                             -> {session, payment}
//   GET  coaching/sessions                    -> {items, upcoming, total}
//   POST coaching/sessions/{id}/cancel        -> {...session, refund}
//   POST coaching/reminders/dispatch          -> {dispatched, notifications}
//
// Payments are a deterministic mock adapter on the server: no PSP SDK is loaded here and no
// card data ever leaves this component — the card form is a realistic front-end only.
import { useEffect, useMemo, useState } from 'react';
import { api } from '../lib/api.js';
import { useApi } from '../lib/hooks.jsx';
import {
  Async, Banner, Card, ConfirmModal, EmptyState, PageHeader, SelectField, Skeleton, StatusPill,
  Tabs, Tag, TextAreaField, TextField, Tooltip, fmtAgo, fmtDate, fmtMoney, initials, useToast,
} from '../lib/ui.jsx';

/* ------------------------------------------------------------------ date helpers */

const startOfDay = (d) => { const x = new Date(d); x.setHours(0, 0, 0, 0); return x; };
const addDays = (d, n) => { const x = new Date(d); x.setDate(x.getDate() + n); return x; };
const dayKey = (d) => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
const sameDay = (a, b) => dayKey(a) === dayKey(b);
const WEEKDAY = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'];
const clockOf = (iso) => new Date(iso).toLocaleTimeString(undefined, { hour: '2-digit', minute: '2-digit' });

const DURATIONS = [
  { value: '30', label: '30 min — quick unblock' },
  { value: '60', label: '60 min — standard session' },
  { value: '90', label: '90 min — deep dive / pairing' },
];

const PAYMENT_METHODS = [
  { value: 'card', label: 'Card' },
  { value: 'paypal', label: 'PayPal' },
  { value: 'credits', label: 'Account credits' },
  { value: 'invoice', label: 'Invoice my org' },
];

const STEPS = [
  { key: 'coach', label: 'Coach' },
  { key: 'slot', label: 'Time' },
  { key: 'pay', label: 'Payment' },
  { key: 'done', label: 'Confirmed' },
];

const priceFor = (coach, minutes) => Math.round(
  (Number(coach?.hourly_rate_usd || 0) * Number(minutes || 60)) / 60 * 100,
) / 100;

/* ------------------------------------------------------------------ card helpers */

const digitsOnly = (s) => String(s || '').replace(/\D+/g, '');

const formatCardNumber = (raw) => digitsOnly(raw).slice(0, 19).replace(/(.{4})/g, '$1 ').trim();

const formatExpiry = (raw) => {
  const d = digitsOnly(raw).slice(0, 4);
  if (d.length <= 2) return d;
  return `${d.slice(0, 2)}/${d.slice(2)}`;
};

// Luhn — catches typos before the (mock) charge is attempted.
const luhnValid = (number) => {
  const d = digitsOnly(number);
  if (d.length < 13 || d.length > 19) return false;
  let sum = 0;
  let dbl = false;
  for (let i = d.length - 1; i >= 0; i -= 1) {
    let n = Number(d[i]);
    if (dbl) { n *= 2; if (n > 9) n -= 9; }
    sum += n;
    dbl = !dbl;
  }
  return sum % 10 === 0;
};

const cardBrand = (number) => {
  const d = digitsOnly(number);
  if (/^4/.test(d)) return 'Visa';
  if (/^5[1-5]/.test(d) || /^2[2-7]/.test(d)) return 'Mastercard';
  if (/^3[47]/.test(d)) return 'Amex';
  if (/^6/.test(d)) return 'Discover';
  return d ? 'Card' : '';
};

const validateCard = (card) => {
  const errors = {};
  if (!digitsOnly(card.number)) errors.number = 'Card number is required';
  else if (!luhnValid(card.number)) errors.number = 'That card number fails the checksum';

  const exp = digitsOnly(card.expiry);
  if (exp.length !== 4) errors.expiry = 'Use MM/YY';
  else {
    const month = Number(exp.slice(0, 2));
    const year = 2000 + Number(exp.slice(2));
    if (month < 1 || month > 12) errors.expiry = 'Month must be 01–12';
    else {
      const expires = new Date(year, month, 1).getTime();
      if (expires <= Date.now()) errors.expiry = 'That card has expired';
    }
  }

  const cvcLen = digitsOnly(card.cvc).length;
  if (cvcLen < 3 || cvcLen > 4) errors.cvc = '3 or 4 digits';
  if (!card.name.trim()) errors.name = 'Name on card is required';
  return errors;
};

/* ------------------------------------------------------------------ page */

export default function Coaching() {
  const toast = useToast();
  const [tab, setTab] = useState('book');
  const sessions = useApi('coaching/sessions');

  const sessionItems = useMemo(
    () => (Array.isArray(sessions.data) ? sessions.data : sessions.data?.items || []),
    [sessions.data],
  );
  const upcomingCount = sessionItems.filter(
    (s) => s.status === 'scheduled' && new Date(s.scheduled_time).getTime() > Date.now(),
  ).length;

  const dispatchReminders = async () => {
    try {
      const res = await api('coaching/reminders/dispatch', { method: 'POST' });
      toast.success(res.dispatched
        ? `${res.dispatched} reminder${res.dispatched === 1 ? '' : 's'} sent to your notifications`
        : 'No reminders are due yet');
    } catch (err) {
      toast.error(err.message);
    }
  };

  return (
    <>
      <PageHeader
        title="Coaching"
        subtitle="Book time with a deployment coach. Slots are live, payment runs through the sandbox PSP."
        actions={(
          <button type="button" className="btn btn-sm" onClick={dispatchReminders}>
            Send due reminders
          </button>
        )}
      />

      <Tabs
        tabs={[
          { key: 'book', label: 'Book a session' },
          { key: 'sessions', label: 'Upcoming & past', count: sessionItems.length },
        ]}
        value={tab}
        onChange={setTab}
      />

      {tab === 'book' && (
        <BookingFlow
          onBooked={() => sessions.reload()}
          onViewSessions={() => setTab('sessions')}
        />
      )}

      {tab === 'sessions' && (
        <SessionList
          state={sessions}
          items={sessionItems}
          upcomingCount={upcomingCount}
          onBook={() => setTab('book')}
        />
      )}
    </>
  );
}

/* ------------------------------------------------------------------ booking flow */

function BookingFlow({ onBooked, onViewSessions }) {
  const toast = useToast();
  const coaches = useApi('coaching/coaches');
  const [step, setStep] = useState('coach');
  const [coach, setCoach] = useState(null);
  const [duration, setDuration] = useState('60');
  const [weekStart, setWeekStart] = useState(() => startOfDay(new Date()));
  const [day, setDay] = useState(() => startOfDay(new Date()));
  const [slot, setSlot] = useState(null);
  const [topic, setTopic] = useState('');
  const [notes, setNotes] = useState('');
  const [method, setMethod] = useState('card');
  const [card, setCard] = useState({ number: '', expiry: '', cvc: '', name: '' });
  const [cardErrors, setCardErrors] = useState({});
  const [paying, setPaying] = useState(false);
  const [booked, setBooked] = useState(null);

  const coachList = useMemo(
    () => (Array.isArray(coaches.data) ? coaches.data : coaches.data?.items || []),
    [coaches.data],
  );

  const slotsPath = coach
    ? `coaching/available-slots?coach_id=${encodeURIComponent(coach.id)}&date=${dayKey(day)}&duration_minutes=${duration}`
    : null;
  const slots = useApi(slotsPath, { skip: !coach });
  const slotList = slots.data?.slots || [];
  const openSlots = slotList.filter((s) => s.available);

  // Changing coach/day/duration invalidates a previously chosen slot.
  useEffect(() => { setSlot(null); }, [coach?.id, duration, slots.data]);

  const amount = priceFor(coach, duration);
  const today = startOfDay(new Date());
  const week = Array.from({ length: 7 }, (_, i) => addDays(weekStart, i));

  const pickCoach = (c) => {
    setCoach(c);
    setStep('slot');
  };

  const submit = async () => {
    if (method === 'card') {
      const errors = validateCard(card);
      setCardErrors(errors);
      if (Object.keys(errors).length) {
        toast.error('Check the highlighted card fields');
        return;
      }
    }
    setPaying(true);
    try {
      const res = await api('coaching/book', {
        method: 'POST',
        body: {
          coach_id: coach.id,
          scheduled_time: slot.start,
          duration_minutes: Number(duration),
          topic: topic.trim(),
          payment_method: method,
          notes: notes.trim(),
        },
      });
      setBooked(res);
      setStep('done');
      toast.success(`Booked — ${fmtMoney(res.payment?.amount_usd ?? amount)} captured in test mode`);
      onBooked?.();
    } catch (err) {
      toast.error(err.message || 'Booking failed');
      slots.reload();
    } finally {
      setPaying(false);
    }
  };

  const reset = () => {
    setBooked(null);
    setCoach(null);
    setSlot(null);
    setTopic('');
    setNotes('');
    setCardErrors({});
    setStep('coach');
  };

  const activeIndex = STEPS.findIndex((s) => s.key === step);

  return (
    <>
      <div className="wizard-steps">
        {STEPS.map((s, i) => (
          <div key={s.key} className="wizard-step"
            data-state={i === activeIndex ? 'active' : (i < activeIndex ? 'done' : 'todo')}>
            <span className="num">{i < activeIndex ? '✓' : i + 1}</span>
            {s.label}
          </div>
        ))}
      </div>

      {/* ---------------------------------------------------------- step 1: coach */}
      {step === 'coach' && (
        <Async loading={coaches.loading} error={coaches.error} onRetry={coaches.reload}
          skeleton={<div className="grid grid-3">{[0, 1, 2].map((i) => (
            <Card key={i}><Skeleton rows={4} height={16} /></Card>
          ))}</div>}
          empty={coachList.length ? null : (
            <EmptyState icon="◍" title="No coaches available"
              message="The coach directory is empty right now. Reload in a moment — new coaches are added continuously."
              action={<button type="button" className="btn btn-primary" onClick={coaches.reload}>Reload directory</button>} />
          )}>
          <div className="grid grid-3">
            {coachList.map((c) => (
              <CoachCard key={c.id} coach={c} selected={coach?.id === c.id} onSelect={() => pickCoach(c)} />
            ))}
          </div>
        </Async>
      )}

      {/* ----------------------------------------------------- step 2: date + slot */}
      {step === 'slot' && coach && (
        <div className="grid grid-2">
          <Card
            title="Pick a day and time"
            subtitle={`Times shown in your local timezone · coach works ${coach.timezone || 'UTC'} business hours`}
            actions={<button type="button" className="btn btn-sm btn-ghost" onClick={() => setStep('coach')}>← Change coach</button>}
          >
            <div className="between mb-1">
              <button type="button" className="btn btn-sm"
                disabled={weekStart <= today}
                onClick={() => setWeekStart(addDays(weekStart, -7))}>← Prev week</button>
              <span className="small dim">
                {week[0].toLocaleDateString(undefined, { month: 'short', day: 'numeric' })}
                {' – '}
                {week[6].toLocaleDateString(undefined, { month: 'short', day: 'numeric' })}
              </span>
              <button type="button" className="btn btn-sm"
                onClick={() => setWeekStart(addDays(weekStart, 7))}>Next week →</button>
            </div>

            <div className="row row-wrap" style={{ gap: 6 }}>
              {week.map((d) => {
                const past = d < today;
                const active = sameDay(d, day);
                return (
                  <button key={dayKey(d)} type="button" className="btn btn-sm"
                    disabled={past}
                    aria-pressed={active}
                    onClick={() => setDay(d)}
                    style={{
                      flexDirection: 'column', gap: 2, minWidth: 62, padding: '8px 6px',
                      borderColor: active ? 'var(--accent)' : undefined,
                      color: active ? 'var(--accent)' : undefined,
                      background: active ? 'var(--accent-soft)' : undefined,
                    }}>
                    <span className="tiny faint" style={{ color: 'inherit' }}>{WEEKDAY[d.getDay()]}</span>
                    <span className="bold">{d.getDate()}</span>
                  </button>
                );
              })}
            </div>

            <div className="mt-2">
              <SelectField label="Session length" value={duration} options={DURATIONS}
                onChange={(e) => setDuration(e.target.value)} />
            </div>

            <div className="between mb-1">
              <span className="small bold">
                {day.toLocaleDateString(undefined, { weekday: 'long', month: 'long', day: 'numeric' })}
              </span>
              <span className="tiny faint">{openSlots.length} of {slotList.length} open</span>
            </div>

            <Async loading={slots.loading} error={slots.error} onRetry={slots.reload}
              skeleton={<Skeleton rows={3} height={34} />}
              empty={slotList.length ? null : (
                <EmptyState icon="◷" title="No slots on this day"
                  message={`${coach.name} doesn't hold ${duration}-minute sessions on ${day.toLocaleDateString(undefined, { weekday: 'long' })}. Try the next day or a shorter session.`}
                  action={(
                    <button type="button" className="btn btn-primary"
                      onClick={() => { const next = addDays(day, 1); setDay(next); if (next > week[6]) setWeekStart(addDays(weekStart, 7)); }}>
                      Try the next day
                    </button>
                  )} />
              )}>
              {openSlots.length === 0 ? (
                <EmptyState icon="◷" title="Every slot is taken"
                  message={`All ${slotList.length} slots on this day are booked or in the past. Pick another day.`}
                  action={(
                    <button type="button" className="btn btn-primary"
                      onClick={() => { const next = addDays(day, 1); setDay(next); if (next > week[6]) setWeekStart(addDays(weekStart, 7)); }}>
                      Check the next day
                    </button>
                  )} />
              ) : (
                <div className="grid grid-4" style={{ gap: 8 }}>
                  {slotList.map((s) => {
                    const active = slot?.start === s.start;
                    return (
                      <button key={s.start} type="button" className="btn btn-sm"
                        disabled={!s.available}
                        aria-pressed={active}
                        title={s.available ? `${clockOf(s.start)} – ${clockOf(s.end)}` : 'Already booked'}
                        onClick={() => setSlot(s)}
                        style={{
                          justifyContent: 'center',
                          borderColor: active ? 'var(--accent)' : undefined,
                          color: active ? 'var(--accent)' : undefined,
                          background: active ? 'var(--accent-soft)' : undefined,
                        }}>
                        {clockOf(s.start)}
                      </button>
                    );
                  })}
                </div>
              )}
            </Async>
          </Card>

          <Card title="Session details" subtitle="What should the coach prepare before you join?">
            <div className="list-row mb-2">
              <span className="avatar">{initials(coach.name)}</span>
              <div style={{ flex: 1 }}>
                <div className="small bold">{coach.name}</div>
                <div className="tiny dim">{coach.title || 'Deployment coach'}</div>
              </div>
              <span className="tag">{fmtMoney(coach.hourly_rate_usd)}/hr</span>
            </div>

            <TextField label="Topic" value={topic} maxLength={120}
              placeholder="Rollback strategy for a failing container deploy"
              hint="Left blank we file it as “General deployment coaching”."
              onChange={(e) => setTopic(e.target.value)} />

            <TextAreaField label="Notes for the coach" value={notes} rows={5}
              placeholder={'Stack: Node 20 on container service.\nSymptom: health check fails ~40s after boot.\nAlready tried: bumping the timeout, pinning the base image.'}
              hint="Logs, error text and what you already tried — the more concrete, the faster the session moves."
              onChange={(e) => setNotes(e.target.value)} />

            <dl className="kv mt-1">
              <dt>Selected slot</dt>
              <dd>{slot ? `${fmtDate(slot.start)} · ${duration} min` : 'none yet'}</dd>
              <dt>Total</dt>
              <dd>{fmtMoney(amount)}</dd>
            </dl>

            <button type="button" className="btn btn-primary btn-block mt-2"
              disabled={!slot} onClick={() => setStep('pay')}>
              {slot ? `Continue to payment · ${fmtMoney(amount)}` : 'Pick a time slot to continue'}
            </button>
          </Card>
        </div>
      )}

      {/* -------------------------------------------------------- step 3: payment */}
      {step === 'pay' && coach && slot && (
        <PaymentStep
          coach={coach} slot={slot} duration={duration} amount={amount} topic={topic}
          method={method} setMethod={setMethod}
          card={card} setCard={setCard} errors={cardErrors} setErrors={setCardErrors}
          busy={paying} onBack={() => setStep('slot')} onSubmit={submit}
        />
      )}

      {/* ---------------------------------------------------- step 4: confirmation */}
      {step === 'done' && booked && (
        <Confirmation booking={booked} onViewSessions={onViewSessions} onBookAnother={reset} />
      )}
    </>
  );
}

/* ------------------------------------------------------------------ coach card */

function CoachCard({ coach, selected, onSelect }) {
  const specialties = coach.specialties || coach.tags || [];
  return (
    <Card className="feature-card" style={selected ? { borderColor: 'var(--accent)' } : undefined}>
      <div className="row mb-2" style={{ gap: 12, alignItems: 'flex-start' }}>
        <span className="avatar" style={{ width: 40, height: 40, fontSize: 14 }}>
          {initials(coach.name)}
        </span>
        <div style={{ flex: 1, minWidth: 0 }}>
          <div className="card-title truncate">{coach.name}</div>
          <div className="tiny dim truncate">{coach.title || 'Deployment coach'}</div>
        </div>
        {coach.rating != null && (
          <span className="tag" title="Learner rating">★ {Number(coach.rating).toFixed(1)}</span>
        )}
      </div>

      <p className="small dim" style={{ minHeight: 54 }}>
        {coach.bio || 'Hands-on coaching across builds, environments and rollbacks.'}
      </p>

      <div className="row row-wrap mb-2" style={{ gap: 6 }}>
        {specialties.slice(0, 4).map((s) => <Tag key={s}>{s}</Tag>)}
        {specialties.length > 4 && <span className="tiny faint">+{specialties.length - 4}</span>}
      </div>

      <div className="row row-wrap mb-2" style={{ gap: 6 }}>
        <StatusPill status="available" label={`Mon–Fri 09:00–17:00 ${coach.timezone || 'UTC'}`} />
        {(coach.languages || []).slice(0, 2).map((l) => <Tag key={l}>{l}</Tag>)}
      </div>

      <div className="between">
        <span className="bold">{fmtMoney(coach.hourly_rate_usd)}<span className="small dim"> / hour</span></span>
        <button type="button" className={`btn btn-sm ${selected ? '' : 'btn-primary'}`} onClick={onSelect}>
          {selected ? 'Selected' : 'Select coach'}
        </button>
      </div>
    </Card>
  );
}

/* ------------------------------------------------------------------ payment step */

function PaymentStep({
  coach, slot, duration, amount, topic, method, setMethod, card, setCard, errors, setErrors,
  busy, onBack, onSubmit,
}) {
  const patch = (changes) => {
    setCard((c) => ({ ...c, ...changes }));
    setErrors((e) => {
      const next = { ...e };
      Object.keys(changes).forEach((k) => delete next[k]);
      return next;
    });
  };
  const rate = Number(coach.hourly_rate_usd || 0);
  const brand = cardBrand(card.number);

  return (
    <div className="grid grid-2">
      <Card title="Payment" subtitle="Sandbox checkout — the card form is local to your browser."
        actions={<button type="button" className="btn btn-sm btn-ghost" onClick={onBack} disabled={busy}>← Back</button>}>

        <Banner tone="warn" title="Test mode — no real charge">
          This checkout talks to CloudLaunch&apos;s mock payment adapter. Card details are validated
          in the browser, never transmitted, and no payment network is contacted. Use any
          checksum-valid number, e.g. <code>4242 4242 4242 4242</code>.
        </Banner>

        <div className="mt-2">
          <SelectField label="Payment method" value={method} options={PAYMENT_METHODS}
            onChange={(e) => setMethod(e.target.value)} />
        </div>

        {method === 'card' ? (
          <>
            <TextField label="Card number" inputMode="numeric" autoComplete="cc-number"
              placeholder="4242 4242 4242 4242" value={card.number} error={errors.number}
              hint={brand ? `${brand} · ${digitsOnly(card.number).length} digits` : 'Any test number that passes the Luhn checksum.'}
              onChange={(e) => patch({ number: formatCardNumber(e.target.value) })} />

            <div className="grid grid-2" style={{ gap: 12 }}>
              <TextField label="Expiry" inputMode="numeric" autoComplete="cc-exp" placeholder="MM/YY"
                value={card.expiry} error={errors.expiry}
                onChange={(e) => patch({ expiry: formatExpiry(e.target.value) })} />
              <TextField
                label={<span className="row" style={{ gap: 6 }}>CVC<Tooltip text="3 digits on the back of the card, 4 on the front for Amex." /></span>}
                inputMode="numeric" autoComplete="cc-csc" placeholder="123"
                value={card.cvc} error={errors.cvc}
                onChange={(e) => patch({ cvc: digitsOnly(e.target.value).slice(0, 4) })} />
            </div>

            <TextField label="Name on card" autoComplete="cc-name" placeholder="Ada Lovelace"
              value={card.name} error={errors.name}
              onChange={(e) => patch({ name: e.target.value })} />
          </>
        ) : (
          <Banner tone="info" title={`${PAYMENT_METHODS.find((m) => m.value === method)?.label} selected`}>
            The mock adapter settles this method instantly — there is nothing else to fill in.
          </Banner>
        )}
      </Card>

      <Card title="Order summary">
        <div className="list-row mb-2">
          <span className="avatar">{initials(coach.name)}</span>
          <div style={{ flex: 1 }}>
            <div className="small bold">{coach.name}</div>
            <div className="tiny dim">{topic.trim() || 'General deployment coaching'}</div>
          </div>
        </div>

        <dl className="kv">
          <dt>When</dt><dd>{fmtDate(slot.start)}</dd>
          <dt>Duration</dt><dd>{duration} minutes</dd>
          <dt>Rate</dt><dd>{fmtMoney(rate)} / hour</dd>
          <dt>Calculation</dt><dd>{fmtMoney(rate)} × {duration}/60</dd>
        </dl>

        <div className="between mt-2" style={{ borderTop: '1px solid var(--border)', paddingTop: 12 }}>
          <span className="bold">Total due today</span>
          <span className="bold" style={{ fontSize: 20 }}>{fmtMoney(amount)}</span>
        </div>

        <button type="button" className="btn btn-primary btn-block btn-lg mt-2"
          disabled={busy} onClick={onSubmit}>
          {busy ? 'Processing…' : `Pay ${fmtMoney(amount)} & book`}
        </button>
        <div className="tiny faint center mt-1">
          Cancel any time before the session starts for a full refund.
        </div>
      </Card>
    </div>
  );
}

/* ------------------------------------------------------------------ confirmation */

function Confirmation({ booking, onViewSessions, onBookAnother }) {
  const s = booking.session || {};
  const p = booking.payment || {};
  return (
    <div className="grid grid-2">
      <Card>
        <div className="center mb-2">
          <div className="empty-icon" style={{ margin: '0 auto', background: 'var(--green-soft)', color: 'var(--green)' }}>✓</div>
          <h3 className="mt-1">Session confirmed</h3>
          <p className="small dim">
            {s.coach_name} is booked for {fmtDate(s.scheduled_time)}. A confirmation is already in
            your notification centre.
          </p>
        </div>

        <dl className="kv">
          <dt>Coach</dt><dd>{s.coach_name || '—'}</dd>
          <dt>Topic</dt><dd>{s.topic || '—'}</dd>
          <dt>Starts</dt><dd>{fmtDate(s.scheduled_time)}</dd>
          <dt>Duration</dt><dd>{s.duration_minutes} minutes</dd>
          <dt>Meeting link</dt>
          <dd>{s.meeting_url
            ? <a href={s.meeting_url} target="_blank" rel="noreferrer">{s.meeting_url}</a>
            : '—'}</dd>
          <dt>Session ID</dt><dd>{s.id}</dd>
        </dl>

        <div className="row row-wrap mt-2">
          <button type="button" className="btn btn-primary" onClick={onViewSessions}>
            View upcoming sessions →
          </button>
          <button type="button" className="btn" onClick={onBookAnother}>Book another session</button>
        </div>
      </Card>

      <div className="col" style={{ display: 'flex', flexDirection: 'column', gap: 16 }}>
        <Card title="Payment receipt" tight>
          <dl className="kv">
            <dt>Status</dt><dd><StatusPill status={p.status || s.payment_status} /></dd>
            <dt>Amount</dt><dd>{fmtMoney(p.amount_usd ?? s.amount_usd)}</dd>
            <dt>Method</dt><dd>{p.method || s.payment_method || 'card'}</dd>
            <dt>Transaction</dt><dd>{p.transaction_id || '—'}</dd>
            <dt>Receipt</dt>
            <dd>{p.receipt_url
              ? <a href={p.receipt_url} target="_blank" rel="noreferrer">{p.receipt_url}</a>
              : '—'}</dd>
          </dl>
          <Banner tone="info" title="Test mode">
            Captured by the mock adapter — nothing was charged to a real card.
          </Banner>
        </Card>

        <Card title="Calendar & reminders" tight>
          <p className="small dim">
            A reminder is queued for one hour before the session and lands in your notification
            centre. Add it to your own calendar with the details above, or hit
            <strong> Send due reminders</strong> in the page header to flush the queue now.
          </p>
          <Banner tone="info">
            Cancelling from <em>Upcoming &amp; past</em> refunds the full amount and drops the reminder.
          </Banner>
        </Card>
      </div>
    </div>
  );
}

/* ------------------------------------------------------------------ session list */

function SessionList({ state, items, upcomingCount, onBook }) {
  const toast = useToast();
  const [target, setTarget] = useState(null);
  const [busy, setBusy] = useState(false);

  const now = Date.now();
  const upcoming = items.filter((s) => s.status === 'scheduled' && new Date(s.scheduled_time).getTime() > now);
  const past = items.filter((s) => !upcoming.includes(s));

  const cancel = async () => {
    setBusy(true);
    try {
      const res = await api(`coaching/sessions/${target.id}/cancel`, { method: 'POST' });
      toast.success(`Session cancelled · ${fmtMoney(res.refund?.amount_usd ?? target.amount_usd)} refunded`);
      setTarget(null);
      state.reload();
    } catch (err) {
      toast.error(err.message);
    } finally {
      setBusy(false);
    }
  };

  return (
    <>
      <Async loading={state.loading} error={state.error} onRetry={state.reload}
        skeleton={<Skeleton rows={4} height={52} />}
        empty={items.length ? null : (
          <EmptyState icon="◷" title="No coaching sessions yet"
            message="Book a coach to get a live pairing session on your next deploy — slots open Mon–Fri."
            action={<button type="button" className="btn btn-primary" onClick={onBook}>Book your first session</button>} />
        )}>
        <div className="grid grid-2">
          <Card title="Upcoming" subtitle={`${upcomingCount} scheduled`}
            actions={<button type="button" className="btn btn-sm btn-primary" onClick={onBook}>Book a session</button>}>
            {upcoming.length === 0 ? (
              <EmptyState icon="◷" title="Nothing on the calendar"
                message="Your past sessions are on the right. Book another when you hit the next wall."
                action={<button type="button" className="btn btn-primary" onClick={onBook}>Find a coach</button>} />
            ) : upcoming.map((s) => (
              <SessionRow key={s.id} session={s} onCancel={() => setTarget(s)} />
            ))}
          </Card>

          <Card title="Past & cancelled" subtitle={`${past.length} session${past.length === 1 ? '' : 's'}`}>
            {past.length === 0 ? (
              <EmptyState icon="◍" title="No history yet"
                message="Completed and cancelled sessions land here with their receipts." />
            ) : past.map((s) => <SessionRow key={s.id} session={s} />)}
          </Card>
        </div>
      </Async>

      <ConfirmModal
        open={!!target}
        title="Cancel this session?"
        message={target
          ? `${target.coach_name} · ${fmtDate(target.scheduled_time)}. ${fmtMoney(target.amount_usd)} is refunded to your ${target.payment_method || 'card'} and the reminder is dropped.`
          : ''}
        confirmLabel="Cancel session"
        tone="danger"
        busy={busy}
        onConfirm={cancel}
        onClose={() => setTarget(null)}
      />
    </>
  );
}

function SessionRow({ session, onCancel }) {
  const [open, setOpen] = useState(false);
  return (
    <div className="list-row" style={{ flexWrap: 'wrap' }}>
      <span className="avatar">{initials(session.coach_name)}</span>
      <div style={{ flex: 1, minWidth: 160 }}>
        <div className="small bold truncate">{session.topic || 'Coaching session'}</div>
        <div className="tiny dim">
          {session.coach_name} · {fmtDate(session.scheduled_time)} · {session.duration_minutes} min
        </div>
      </div>
      <StatusPill status={session.status} />
      <span className="tag">{fmtMoney(session.amount_usd)}</span>
      <button type="button" className="btn btn-sm btn-ghost" onClick={() => setOpen((o) => !o)}>
        {open ? 'Hide' : 'Details'}
      </button>
      {onCancel && (
        <button type="button" className="btn btn-sm btn-danger" onClick={onCancel}>Cancel</button>
      )}
      {open && (
        <dl className="kv" style={{ width: '100%', marginTop: 6 }}>
          <dt>Payment</dt>
          <dd><StatusPill status={session.payment_status} /> {session.payment_method || 'card'}</dd>
          <dt>Meeting link</dt>
          <dd>{session.meeting_url
            ? <a href={session.meeting_url} target="_blank" rel="noreferrer">{session.meeting_url}</a>
            : '—'}</dd>
          <dt>Receipt</dt>
          <dd>{session.receipt_url
            ? <a href={session.receipt_url} target="_blank" rel="noreferrer">{session.receipt_url}</a>
            : '—'}</dd>
          <dt>Notes</dt>
          <dd style={{ fontFamily: 'inherit' }}>{session.notes || '—'}</dd>
          <dt>Reminder</dt>
          <dd>{session.reminder_sent ? 'sent' : 'queued for 1h before'}</dd>
          <dt>Booked</dt><dd>{fmtAgo(session.created_at)}</dd>
        </dl>
      )}
    </div>
  );
}
