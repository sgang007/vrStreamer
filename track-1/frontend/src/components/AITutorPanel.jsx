// AI deployment tutor — a dockable chat panel mounted once by App.jsx and available from
// every studio screen (including the IDE workspace). It remembers whether it is open, how
// it is docked and the whole transcript, and it passes the current route as context so the
// backend answers about the surface you are actually looking at.
//
// Any screen can open it without importing it:
//   window.dispatchEvent(new CustomEvent('cl:tutor-open', { detail: { prompt: '…' } }))
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { api } from '../lib/api.js';
import { useLocalState } from '../lib/hooks.jsx';
import { navigate } from '../lib/router.jsx';
import { useToast } from '../lib/ui.jsx';

/** Map a studio route onto the tutor's context vocabulary. */
const contextFor = (route = '') => {
  if (route.includes('/deployments')) return 'deployment_config';
  if (route.includes('/environments')) return 'environment';
  if (route.includes('/ide')) return 'code_editor';
  if (route.includes('/code-share')) return 'code_editor';
  if (route.includes('/git')) return 'git';
  if (route.includes('/audit') || route.includes('/assurance')) return 'logs';
  return 'deployment_config';
};

/** Route-specific starter prompts — what a developer on this screen usually asks next. */
const QUICK_PROMPTS = {
  deployment_config: [
    'Why did my build fail?',
    'What should my health check path be?',
    'How do I roll back safely?',
  ],
  environment: [
    'How do secrets differ from plain env vars?',
    'How do I promote staging to production?',
    'Why pin my runtime version?',
  ],
  code_editor: [
    'Review this file for deploy blockers',
    'What belongs in a Dockerfile vs the manifest?',
    'How do I wire this repo to a deployment?',
  ],
  git: [
    'How does auto-deploy on push work?',
    'What happens to an in-flight deploy when I force-push?',
  ],
  logs: [
    'Explain the last error in my logs',
    'Which log level should I filter to?',
    'What counts as an SLA breach?',
  ],
};

const GREETING = {
  role: 'assistant',
  content:
    "I'm your deployment tutor. Ask about a failing build, environment variables, rollbacks "
    + 'or cost — or open a deployment and I will read its logs with you.',
};

const MAX_TRANSCRIPT = 60;

const DOCKS = [
  { key: 'corner', label: 'Corner', icon: '▭' },
  { key: 'wide', label: 'Wide', icon: '▬' },
  { key: 'side', label: 'Full height', icon: '▮' },
];

export default function AITutorPanel({ route = '' }) {
  const [open, setOpen] = useLocalState('cl_tutor_open', false);
  const [dock, setDock] = useLocalState('cl_tutor_dock', 'corner');
  const [messages, setMessages] = useLocalState('cl_tutor_transcript', [GREETING]);
  const [draft, setDraft] = useState('');
  const [busy, setBusy] = useState(false);
  const [suggestions, setSuggestions] = useState([]);
  const [prefs, setPrefs] = useState(null);
  const sessionId = useRef(`sess-${Math.random().toString(36).slice(2, 10)}`);
  const scrollRef = useRef(null);
  const inputRef = useRef(null);
  const toast = useToast();
  const context = contextFor(route);

  const transcript = Array.isArray(messages) && messages.length ? messages : [GREETING];

  const prompts = useMemo(
    () => QUICK_PROMPTS[context] || QUICK_PROMPTS.deployment_config,
    [context],
  );

  /* ---------------------------------------------------------------- data */

  // Preferences drive the header context line and the "tutor disabled" opt-out, so they are
  // loaded once on mount rather than only when the dock opens.
  useEffect(() => {
    api('user/tutor-preferences').then(setPrefs).catch(() => setPrefs(null));
  }, []);

  useEffect(() => {
    if (!open) { setSuggestions([]); return; }
    api(`tutor/suggestions?context=${encodeURIComponent(context)}`)
      .then((res) => setSuggestions((Array.isArray(res) ? res : res?.items || []).slice(0, 2)))
      .catch(() => setSuggestions([]));
  }, [open, context]);

  /* ---------------------------------------------------------------- send */

  const send = useCallback(async (text) => {
    const message = String(text ?? '').trim();
    if (!message || busy) return;
    setDraft('');
    setMessages((prev) => {
      const base = Array.isArray(prev) && prev.length ? prev : [GREETING];
      return [...base, { role: 'user', content: message, at: Date.now() }].slice(-MAX_TRANSCRIPT);
    });
    setBusy(true);
    try {
      const res = await api('ai/chat', {
        method: 'POST',
        body: { message, context, session_id: sessionId.current },
      });
      setMessages((prev) => [...prev, {
        role: 'assistant',
        content: res.reply || 'I could not work that one out.',
        suggestions: res.suggestions || [],
        sources: res.sources || [],
        at: Date.now(),
      }].slice(-MAX_TRANSCRIPT));
    } catch (err) {
      toast.error(err.message || 'The tutor is unavailable');
      setMessages((prev) => [...prev, {
        role: 'assistant',
        error: true,
        content: 'I could not reach the tutor service just now — try again in a moment.',
        at: Date.now(),
      }].slice(-MAX_TRANSCRIPT));
    } finally {
      setBusy(false);
    }
  }, [busy, context, setMessages, toast]);

  /* ---------------------------------------------------------------- a11y + wiring */

  // ESC closes the dock from anywhere in the studio.
  useEffect(() => {
    if (!open) return undefined;
    const onKey = (e) => { if (e.key === 'Escape') setOpen(false); };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [open, setOpen]);

  // Other screens (the IDE rail, empty states) open the tutor through a DOM event, so no
  // component has to import this one.
  useEffect(() => {
    const onOpen = (e) => {
      setOpen(true);
      const prompt = e?.detail?.prompt;
      if (prompt) setDraft(String(prompt));
    };
    window.addEventListener('cl:tutor-open', onOpen);
    return () => window.removeEventListener('cl:tutor-open', onOpen);
  }, [setOpen]);

  useEffect(() => {
    if (open) inputRef.current?.focus();
  }, [open]);

  useEffect(() => {
    if (scrollRef.current) scrollRef.current.scrollTop = scrollRef.current.scrollHeight;
  }, [transcript.length, busy, open]);

  /* ---------------------------------------------------------------- render */

  // Turned off in Settings → stay out of the way entirely until it is re-enabled.
  if (prefs && prefs.enabled === false && !open) return null;

  if (!open) {
    return (
      <button type="button" className="btn btn-primary tutor-fab" onClick={() => setOpen(true)}
        aria-label="Open the AI deployment tutor">
        ✦ AI Tutor
      </button>
    );
  }

  return (
    <aside className="tutor-dock" data-dock={dock} aria-label="AI deployment tutor">
      <div className="modal-head">
        <div style={{ minWidth: 0 }}>
          <h3>✦ AI Deployment Tutor</h3>
          <div className="tiny faint truncate">
            context: {context.replace(/_/g, ' ')}
            {prefs?.style ? ` · ${prefs.style}` : ''}
            {prefs?.frequency ? ` · ${prefs.frequency}` : ''}
          </div>
        </div>
        <div className="tutor-head-actions">
          {DOCKS.map((d) => (
            <button type="button" key={d.key} className="icon-btn"
              aria-label={`Dock: ${d.label}`} aria-pressed={dock === d.key}
              style={dock === d.key ? { color: 'var(--accent)' } : undefined}
              onClick={() => setDock(d.key)}>{d.icon}</button>
          ))}
          <button type="button" className="icon-btn" aria-label="Clear conversation"
            onClick={() => setMessages([GREETING])}>⌫</button>
          <button type="button" className="icon-btn" aria-label="Close tutor"
            onClick={() => setOpen(false)}>✕</button>
        </div>
      </div>

      {suggestions.length > 0 && (
        <div style={{ padding: '10px 14px 0' }}>
          {suggestions.map((s) => (
            <div key={s.id} className="inline-alert" data-severity={
              String(s.id || '').startsWith('sug-failed-') ? 'error' : 'info'
            }>
              <span className="ia-icon" aria-hidden="true">✦</span>
              <div className="ia-body">
                <div className="ia-title">{s.title}</div>
                <div className="ia-msg">{s.message}</div>
                {s.action_route && (
                  <button type="button" className="linklike tiny mt-1"
                    onClick={() => { navigate(s.action_route); setOpen(false); }}>
                    {s.action_label || 'Open'} →
                  </button>
                )}
              </div>
            </div>
          ))}
        </div>
      )}

      <div className="chat-scroll" ref={scrollRef} role="log" aria-live="polite"
        aria-label="Tutor conversation">
        {transcript.map((m, i) => (
          <div className="bubble-row" data-role={m.role} key={`${m.at || 'seed'}-${i}`}>
            <div className={`bubble bubble-${m.role === 'user' ? 'user' : 'ai'}`}>
              <div style={{ whiteSpace: 'pre-wrap' }}>{m.content}</div>
              {m.sources?.length > 0 && (
                <div className="tiny faint mt-1">
                  docs: {m.sources.map((s) => s.title || s.slug).join(' · ')}
                </div>
              )}
              {m.suggestions?.length > 0 && (
                <div className="chip-row mt-1">
                  {m.suggestions.map((s, j) => (
                    <button type="button" key={j} className="chip" disabled={busy}
                      onClick={() => (s.route
                        ? (navigate(s.route), setOpen(false))
                        : send(s.label))}>
                      {s.label}
                    </button>
                  ))}
                </div>
              )}
            </div>
            <span className="bubble-meta">{m.role === 'user' ? 'you' : 'tutor'}</span>
          </div>
        ))}

        {busy && (
          <div className="bubble-row" data-role="assistant">
            <div className="bubble bubble-ai" aria-label="Tutor is typing">
              <span className="typing"><i /><i /><i /></span>
            </div>
            <span className="bubble-meta">tutor is typing…</span>
          </div>
        )}
      </div>

      <div style={{ padding: '0 12px 8px' }}>
        <div className="chip-row">
          {prompts.map((p) => (
            <button type="button" key={p} className="chip" disabled={busy} onClick={() => send(p)}>
              {p}
            </button>
          ))}
        </div>
      </div>

      <form className="chat-input" onSubmit={(e) => { e.preventDefault(); send(draft); }}>
        <input id="tutor-input" ref={inputRef} value={draft} autoComplete="off"
          onChange={(e) => setDraft(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); send(draft); }
          }}
          placeholder="Why did my build fail?" aria-label="Ask the tutor" />
        <button type="submit" className="btn btn-primary" disabled={busy || !draft.trim()}>
          {busy ? '…' : 'Ask'}
        </button>
      </form>
    </aside>
  );
}
