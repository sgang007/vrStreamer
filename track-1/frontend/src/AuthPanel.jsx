// Sign-up / sign-in, OAuth + SSO providers, plus the REQUIRED one-click demo entry.
//
// Keep the demo button prominent on every auth screen — visitors must reach the whole
// product without typing credentials. The provider buttons are driven by
// GET auth-providers, so enabling a provider in auth settings changes this screen.
import { useMemo, useState } from 'react';
import { continueAsDemo, setSession, signin, signup } from './lib/auth.js';
import { api } from './lib/api.js';
import { useApi } from './lib/hooks.jsx';
import { Tabs } from './lib/ui.jsx';

// Provider id -> the glyph we draw in the button. Anything unknown falls back to its
// initial, so a newly published provider still renders sensibly.
const MARKS = {
  'github-oauth': '⌥', 'gitlab-oauth': '⌦', 'google-oauth': 'G', 'okta-sso': '◉',
  'azure-ad-sso': '⧉', 'magic-link': '✦', password: '✉',
};

const EMAIL_RE = /^[^\s@]+@[^\s@]+\.[^\s@]+$/;
const MIN_PASSWORD = 6;

export default function AuthPanel({ onAuthed }) {
  const [mode, setMode] = useState('signin');
  const [email, setEmail] = useState('');
  const [name, setName] = useState('');
  const [password, setPassword] = useState('');
  const [touched, setTouched] = useState({});
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const [pending, setPending] = useState('');   // provider id mid-flight

  const providers = useApi('auth-providers');
  const rows = useMemo(
    () => (Array.isArray(providers.data) ? providers.data : providers.data?.items || []),
    [providers.data],
  );
  const oauthProviders = rows.filter((p) => p.enabled && p.type === 'oauth');
  const ssoProviders = rows.filter((p) => p.type === 'sso');
  const enabledSso = ssoProviders.filter((p) => p.enabled);

  const fieldErrors = {
    email: !EMAIL_RE.test(email.trim()) ? 'Enter a valid email address.' : '',
    password: password.length < MIN_PASSWORD
      ? `Use at least ${MIN_PASSWORD} characters.` : '',
  };
  const formValid = !fieldErrors.email && !fieldErrors.password;
  const show = (key) => (touched[key] ? fieldErrors[key] : '');

  const run = async (fn) => {
    setBusy(true);
    setError('');
    try {
      const user = await fn();
      onAuthed?.(user);
      return user;
    } catch (err) {
      setError(err.message || 'something went wrong');
      return null;
    } finally {
      setBusy(false);
      setPending('');
    }
  };

  const submit = (e) => {
    e.preventDefault();
    setTouched({ email: true, password: true });
    if (!formValid) return;
    run(() => (mode === 'signin'
      ? signin(email.trim(), password)
      : signup(email.trim(), password, name.trim())));
  };

  // The OAuth adapters are mocked server-side: authorize hands back a state token, the
  // callback exchanges it for a real session. No third-party network call is made.
  const oauth = (providerId) => {
    setPending(providerId);
    return run(async () => {
      const { state } = await api('auth/oauth/authorize', {
        method: 'POST',
        body: { provider: providerId, redirect_uri: `${window.location.origin}/signin` },
      });
      const session = await api('auth/oauth/callback', {
        method: 'POST',
        body: { provider: providerId, state, code: `demo-code-${providerId}` },
      });
      setSession(session);
      return session.user;
    });
  };

  const switchMode = (next) => {
    setMode(next);
    setError('');
    setTouched({});
  };

  return (
    <section className="card auth-card">
      <Tabs value={mode} onChange={switchMode}
        tabs={[{ key: 'signin', label: 'Sign in' }, { key: 'signup', label: 'Create account' }]} />

      <h2>{mode === 'signin' ? 'Welcome back' : 'Create your account'}</h2>
      <p className="small dim mb-2">
        {mode === 'signin'
          ? 'Pick up where your last deploy left off.'
          : 'Free tier, no credit card, deploy in minutes.'}
      </p>

      <button type="button" className="btn btn-primary demo-button" disabled={busy}
        onClick={() => run(continueAsDemo)}>
        {busy && !pending ? 'Opening demo…' : 'Continue as demo user →'}
      </button>
      <p className="tiny faint center mt-1">
        Full workspace, seeded projects, nothing to type.
      </p>

      {(oauthProviders.length > 0 || providers.loading) && (
        <>
          <div className="auth-divider">or continue with</div>
          <div className="row row-wrap" style={{ gap: 8 }}>
            {providers.loading && <div className="skel" style={{ height: 34, flex: 1 }} />}
            {oauthProviders.map((p) => (
              <button key={p.id} type="button" className="btn"
                style={{ flex: '1 1 120px' }} disabled={busy}
                title={p.description} onClick={() => oauth(p.id)}>
                <span className="mono">{MARKS[p.id] || p.name[0]}</span>
                {pending === p.id ? 'Redirecting…' : p.name.replace(' OAuth', '')}
              </button>
            ))}
          </div>
        </>
      )}

      {ssoProviders.length > 0 && (
        <>
          <div className="auth-divider">enterprise single sign-on</div>
          <div className="row row-wrap" style={{ gap: 8 }}>
            {ssoProviders.map((p) => (
              <button key={p.id} type="button" className="btn" style={{ flex: '1 1 140px' }}
                disabled={busy || !p.enabled}
                title={p.enabled ? p.description : `${p.name} is not enabled for this workspace`}
                onClick={() => oauth(p.id)}>
                <span className="mono">{MARKS[p.id] || 'SSO'}</span>
                {pending === p.id ? 'Redirecting…' : p.name}
              </button>
            ))}
          </div>
          {!enabledSso.length && (
            <p className="tiny faint mt-1">
              SSO ships on the Scale plan — an admin enables it under Authentication settings.
            </p>
          )}
        </>
      )}

      <div className="auth-divider">or use email</div>
      <form onSubmit={submit} noValidate>
        {mode === 'signup' && (
          <div className="field">
            <label htmlFor="auth-name">Name</label>
            <input id="auth-name" value={name} onChange={(e) => setName(e.target.value)}
              placeholder="Your name" autoComplete="name" />
            <div className="hint">Optional — we derive one from your email otherwise.</div>
          </div>
        )}
        <div className="field">
          <label htmlFor="auth-email">Email</label>
          <input id="auth-email" type="email" value={email} autoComplete="email"
            placeholder="you@example.com"
            onBlur={() => setTouched((t) => ({ ...t, email: true }))}
            onChange={(e) => { setEmail(e.target.value); setError(''); }} />
          {show('email') && <div className="err">{show('email')}</div>}
        </div>
        <div className="field">
          <label htmlFor="auth-password">Password</label>
          <input id="auth-password" type="password" value={password}
            autoComplete={mode === 'signin' ? 'current-password' : 'new-password'}
            placeholder={`At least ${MIN_PASSWORD} characters`}
            onBlur={() => setTouched((t) => ({ ...t, password: true }))}
            onChange={(e) => { setPassword(e.target.value); setError(''); }} />
          {show('password')
            ? <div className="err">{show('password')}</div>
            : <div className="hint">
              {mode === 'signup' ? 'Stored as a pbkdf2 hash — never in plain text.' : ' '}
            </div>}
        </div>
        <button type="submit" className="btn btn-block" disabled={busy}>
          {busy && !pending ? 'Working…' : mode === 'signin' ? 'Sign in' : 'Create account'}
        </button>
      </form>

      {error && <p className="auth-error">{error}</p>}

      <p className="auth-switch">
        {mode === 'signin' ? 'New here? ' : 'Already have an account? '}
        <button type="button" className="linklike"
          onClick={() => switchMode(mode === 'signin' ? 'signup' : 'signin')}>
          {mode === 'signin' ? 'Create an account' : 'Sign in'}
        </button>
      </p>
    </section>
  );
}
