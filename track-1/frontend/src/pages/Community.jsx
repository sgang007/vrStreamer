// Community — live chat channels, a Q&A forum and (for platform admins) a moderation queue.
//
// Backend contract (backend/app/routes/onboarding.py):
//   GET  chat/channels                    -> [{id, key, name, topic, description, member_count,
//                                              message_count, thread_count}]
//   GET  chat/{channelId}/messages?after&limit
//                                         -> {channel_id, channel, messages, latest_timestamp,
//                                             has_more}
//   POST chat/{channelId}/messages {content}          -> message
//   POST chat/messages/{id}/flag {reason}             -> moderation flag
//   GET  chat/moderation/flags?status                 -> {items, total, open}   (admin)
//   POST chat/moderate {target_type,target_id,action,reason}  (admin; delete|hide|dismiss|pin)
//   GET  forum/threads?channel_id&tag&q&page&page_size -> {items,total,page,page_size,pages,tags}
//   POST forum/threads {channel_id,title,body,tags}    -> thread
//   GET  forum/threads/{id}                            -> {...thread, replies, channel_name}
//   POST forum/threads/{id}/replies {body}             -> reply
//   POST forum/replies/{id}/accept                     -> {...reply, thread_solved}
//
// Chat transport: a WebSocket is preferred (`ws/chat/{channelId}`, resolved relative to
// import.meta.env.BASE_URL so it survives the preview proxy). If the socket cannot be opened —
// or drops later — the stream silently falls back to REST polling. Sending always goes over
// REST so the composer behaves identically in both modes.
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { api } from '../lib/api.js';
import { getToken } from '../lib/auth.js';
import { useApi, useApp, usePolledApi } from '../lib/hooks.jsx';
import {
  Async, Banner, Card, CodeBlock, ConfirmModal, DataTable, EmptyState, Modal, PageHeader,
  Pagination, SelectField, Skeleton, StatusPill, Tabs, Tag, TextAreaField, TextField,
  fmtAgo, fmtDate, initials, useToast,
} from '../lib/ui.jsx';

const POLL_MS = 4000;
const FLAG_REASONS = ['spam', 'harassment', 'off-topic', 'wrong information', 'other'];

/* ------------------------------------------------------------------ chat transport */

/** Candidate socket URLs, relative to the Vite base so the preview proxy keeps working. */
const socketUrls = (channelId) => {
  const proto = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
  const raw = import.meta.env.BASE_URL || '/';
  const base = raw.endsWith('/') ? raw : `${raw}/`;
  const origin = `${proto}//${window.location.host}`;
  const token = getToken();
  const qs = token ? `?token=${encodeURIComponent(token)}` : '';
  const id = encodeURIComponent(channelId);
  // The REST surface lives under `<base>api/`; try there first, then a bare `<base>ws/` mount.
  return [`${origin}${base}api/ws/chat/${id}${qs}`, `${origin}${base}ws/chat/${id}${qs}`];
};

/** Normalise whatever shape the socket pushes into a flat list of message objects. */
const extractMessages = (payload) => {
  if (!payload || typeof payload !== 'object') return [];
  if (Array.isArray(payload)) return payload.filter((m) => m && m.id);
  if (Array.isArray(payload.messages)) return payload.messages.filter((m) => m && m.id);
  if (payload.message && typeof payload.message === 'object') return [payload.message];
  if (payload.data && typeof payload.data === 'object') return extractMessages(payload.data);
  if (payload.id && payload.content != null) return [payload];
  return [];
};

/**
 * One channel's message stream. WebSocket when available, REST polling otherwise; callers get
 * a single merged, de-duplicated, chronologically sorted list plus a transport status.
 */
function useChannelStream(channelId) {
  const [messages, setMessages] = useState([]);
  const [status, setStatus] = useState('connecting'); // connecting | live | polling

  const merge = useCallback((incoming) => {
    const rows = (incoming || []).filter((m) => m && m.id);
    if (!rows.length) return;
    setMessages((prev) => {
      const byId = new Map(prev.map((m) => [m.id, m]));
      rows.forEach((m) => byId.set(m.id, { ...(byId.get(m.id) || {}), ...m }));
      return [...byId.values()].sort((a, b) => (a.timestamp || 0) - (b.timestamp || 0));
    });
  }, []);

  useEffect(() => {
    if (!channelId) return undefined;
    setMessages([]);
    setStatus('connecting');

    let cancelled = false;
    let socket = null;
    let attempt = 0;
    const urls = socketUrls(channelId);

    const openNext = () => {
      if (cancelled) return;
      if (attempt >= urls.length) { setStatus('polling'); return; }
      const url = urls[attempt];
      attempt += 1;
      let opened = false;
      try {
        socket = new WebSocket(url);
      } catch {
        openNext();
        return;
      }
      socket.onopen = () => { opened = true; if (!cancelled) setStatus('live'); };
      socket.onmessage = (evt) => {
        if (cancelled) return;
        try { merge(extractMessages(JSON.parse(evt.data))); } catch { /* ignore keep-alives */ }
      };
      socket.onerror = () => { /* handled by onclose */ };
      socket.onclose = () => {
        if (cancelled) return;
        // Opened then dropped -> polling keeps the channel usable. Never opened -> try the
        // next candidate mount point before giving up on sockets entirely.
        if (opened) setStatus('polling');
        else openNext();
      };
    };
    openNext();

    return () => {
      cancelled = true;
      try { socket?.close(); } catch { /* already closed */ }
    };
  }, [channelId, merge]);

  const polled = usePolledApi(
    channelId ? `chat/${encodeURIComponent(channelId)}/messages?limit=100` : null,
    POLL_MS,
    { skip: !channelId || status === 'live' },
  );

  useEffect(() => { merge(polled.data?.messages); }, [polled.data, merge]);

  return {
    messages,
    status,
    merge,
    loading: polled.loading && messages.length === 0,
    error: polled.error,
    reload: polled.reload,
  };
}

/* ------------------------------------------------------------------ message body */

/** Render ```fenced``` blocks with CodeBlock, everything else as wrapped text. */
function MessageBody({ content }) {
  const parts = useMemo(() => {
    const text = String(content || '');
    const re = /```([\w+#.-]*)\r?\n?([\s\S]*?)```/g;
    const out = [];
    let last = 0;
    let m = re.exec(text);
    while (m) {
      if (m.index > last) out.push({ type: 'text', value: text.slice(last, m.index) });
      out.push({ type: 'code', lang: m[1] || '', value: m[2].replace(/\s+$/, '') });
      last = m.index + m[0].length;
      m = re.exec(text);
    }
    if (last < text.length) out.push({ type: 'text', value: text.slice(last) });
    return out.length ? out : [{ type: 'text', value: text }];
  }, [content]);

  return (
    <>
      {parts.map((p, i) => (p.type === 'code' ? (
        <div key={i} className="mt-1">
          {p.lang && <div className="tiny faint" style={{ fontFamily: 'var(--mono)' }}>{p.lang}</div>}
          <CodeBlock>{p.value}</CodeBlock>
        </div>
      ) : (
        p.value.trim() && <div key={i} style={{ whiteSpace: 'pre-wrap' }}>{p.value.trim()}</div>
      )))}
    </>
  );
}

/* ------------------------------------------------------------------ page */

export default function Community() {
  const { user } = useApp();
  const isAdmin = !!(user?.is_admin || user?.is_demo);
  const [tab, setTab] = useState('chat');
  const channels = useApi('chat/channels');

  const channelList = useMemo(
    () => (Array.isArray(channels.data) ? channels.data : channels.data?.items || []),
    [channels.data],
  );

  const tabs = [
    { key: 'chat', label: 'Chat', count: channelList.length || undefined },
    { key: 'forum', label: 'Forum' },
    ...(isAdmin ? [{ key: 'moderation', label: 'Moderation' }] : []),
  ];

  return (
    <>
      <PageHeader
        title="Community"
        subtitle="Real-time channels for quick unblocks, a searchable forum for answers that outlive the scrollback."
        actions={isAdmin && <StatusPill status="active" label="moderator" />}
      />

      <Tabs tabs={tabs} value={tab} onChange={setTab} />

      {tab === 'chat' && <ChatTab channels={channels} channelList={channelList} user={user} />}
      {tab === 'forum' && <ForumTab channelList={channelList} user={user} />}
      {tab === 'moderation' && isAdmin && <ModerationTab />}
    </>
  );
}

/* ------------------------------------------------------------------ chat */

function ChatTab({ channels, channelList, user }) {
  const toast = useToast();
  const [channelId, setChannelId] = useState('');
  const [draft, setDraft] = useState('');
  const [sending, setSending] = useState(false);
  const [flagTarget, setFlagTarget] = useState(null);
  const scroller = useRef(null);

  useEffect(() => {
    if (!channelId && channelList.length) setChannelId(channelList[0].id);
  }, [channelList, channelId]);

  const channel = channelList.find((c) => c.id === channelId) || null;
  const stream = useChannelStream(channelId);
  const { messages, status } = stream;

  useEffect(() => {
    if (scroller.current) scroller.current.scrollTop = scroller.current.scrollHeight;
  }, [messages.length, channelId]);

  const send = async (e) => {
    e.preventDefault();
    const content = draft.trim();
    if (!content || sending || !channelId) return;
    setSending(true);
    try {
      const msg = await api(`chat/${encodeURIComponent(channelId)}/messages`, {
        method: 'POST', body: { content },
      });
      stream.merge([msg]);
      setDraft('');
      toast.success('Message posted');
    } catch (err) {
      toast.error(err.message || 'Message not sent');
    } finally {
      setSending(false);
    }
  };

  const chip = {
    live: <StatusPill status="connected" label="live · websocket" />,
    polling: <StatusPill status="syncing" label={`polling · ${POLL_MS / 1000}s`} />,
    connecting: <StatusPill status="unknown" label="connecting…" />,
  }[status];

  return (
    <>
      <div style={{ display: 'grid', gridTemplateColumns: 'minmax(190px, 250px) minmax(0, 1fr)', gap: 16, alignItems: 'start' }}>
        <Card title="Channels" tight>
          <Async loading={channels.loading} error={channels.error} onRetry={channels.reload}
            skeleton={<Skeleton rows={4} height={28} />}
            empty={channelList.length ? null : (
              <EmptyState icon="◍" title="No channels"
                message="No chat channels have been created yet."
                action={<button type="button" className="btn btn-primary" onClick={channels.reload}>Reload</button>} />
            )}>
            <div className="col" style={{ gap: 4 }}>
              {channelList.map((c) => {
                const active = c.id === channelId;
                return (
                  <button key={c.id} type="button" className="btn btn-sm"
                    aria-pressed={active}
                    onClick={() => setChannelId(c.id)}
                    style={{
                      justifyContent: 'space-between', textAlign: 'left', width: '100%',
                      borderColor: active ? 'var(--accent)' : 'transparent',
                      color: active ? 'var(--accent)' : undefined,
                      background: active ? 'var(--accent-soft)' : 'transparent',
                    }}>
                    <span className="truncate">#{c.key || c.name}</span>
                    <span className="tiny faint">{c.message_count ?? 0}</span>
                  </button>
                );
              })}
            </div>
          </Async>
        </Card>

        <div className="card" style={{ padding: 0, display: 'flex', flexDirection: 'column', height: 'min(66vh, 660px)' }}>
          <div className="between" style={{ padding: '12px 14px', borderBottom: '1px solid var(--border)' }}>
            <div style={{ minWidth: 0 }}>
              <div className="card-title truncate">#{channel?.key || channel?.name || 'channel'}</div>
              <div className="tiny dim truncate">
                {channel?.topic || channel?.description || 'Ask anything about builds, environments and rollbacks.'}
              </div>
            </div>
            <div className="row" style={{ gap: 8 }}>
              {channel?.member_count != null && <span className="tag">{channel.member_count} members</span>}
              {chip}
            </div>
          </div>

          <div className="chat-scroll" ref={scroller}>
            {stream.loading && <Skeleton rows={4} height={30} />}
            {!stream.loading && stream.error && messages.length === 0 && (
              <Banner tone="error" title="Channel unavailable"
                actions={<button type="button" className="btn btn-sm" onClick={stream.reload}>Retry</button>}>
                {String(stream.error.message || stream.error)}
              </Banner>
            )}
            {!stream.loading && !messages.length && !stream.error && (
              <EmptyState icon="◌" title="No messages yet"
                message="Be the first to post — paste a failing log or a config snippet and someone will pick it up."
                action={(
                  <button type="button" className="btn btn-primary"
                    onClick={() => setDraft('Hey all — stuck on ')}>
                    Start the conversation
                  </button>
                )} />
            )}

            {messages.map((m) => {
              const mine = user?.id && m.user_id === user.id;
              return (
                <div key={m.id} className="col"
                  style={{ gap: 3, maxWidth: '90%', alignSelf: mine ? 'flex-end' : 'flex-start' }}>
                  <div className="row" style={{ gap: 8, justifyContent: mine ? 'flex-end' : 'flex-start' }}>
                    {!mine && (
                      <span className="avatar" style={{ width: 22, height: 22, fontSize: 10 }}>
                        {initials(m.author_name)}
                      </span>
                    )}
                    <span className="tiny bold">{mine ? 'You' : (m.author_name || 'someone')}</span>
                    <span className="tiny faint" title={fmtDate(m.timestamp)}>{fmtAgo(m.timestamp)}</span>
                    {m.pinned && <span className="tag">pinned</span>}
                    {m.flagged && <StatusPill status="warning" label="flagged" />}
                    {!mine && (
                      <button type="button" className="linklike tiny" onClick={() => setFlagTarget(m)}>
                        flag
                      </button>
                    )}
                  </div>
                  <div className={`bubble ${mine ? 'bubble-user' : 'bubble-ai'}`} style={{ maxWidth: '100%' }}>
                    <MessageBody content={m.content} />
                  </div>
                </div>
              );
            })}
          </div>

          <form className="chat-input" onSubmit={send}>
            <input value={draft} onChange={(e) => setDraft(e.target.value)}
              disabled={!channelId}
              aria-label="Message"
              placeholder={channel ? `Message #${channel.key || channel.name} — wrap code in \`\`\`` : 'Pick a channel'} />
            <button type="submit" className="btn btn-primary" disabled={sending || !draft.trim()}>
              {sending ? 'Sending…' : 'Send'}
            </button>
          </form>
        </div>
      </div>

      <FlagModal message={flagTarget} onClose={() => setFlagTarget(null)}
        onFlagged={(id) => stream.merge([{ id, flagged: true }])} />
    </>
  );
}

function FlagModal({ message, onClose, onFlagged }) {
  const toast = useToast();
  const [reason, setReason] = useState(FLAG_REASONS[0]);
  const [detail, setDetail] = useState('');
  const [busy, setBusy] = useState(false);

  const submit = async () => {
    setBusy(true);
    try {
      await api(`chat/messages/${encodeURIComponent(message.id)}/flag`, {
        method: 'POST',
        body: { reason: detail.trim() ? `${reason}: ${detail.trim()}` : reason },
      });
      toast.success('Flagged for moderator review');
      onFlagged?.(message.id);
      setDetail('');
      onClose();
    } catch (err) {
      toast.error(err.message);
    } finally {
      setBusy(false);
    }
  };

  return (
    <Modal open={!!message} title="Flag this message" onClose={onClose}
      footer={(
        <>
          <button type="button" className="btn" onClick={onClose} disabled={busy}>Cancel</button>
          <button type="button" className="btn btn-danger" onClick={submit} disabled={busy}>
            {busy ? 'Flagging…' : 'Flag message'}
          </button>
        </>
      )}>
      {message && (
        <>
          <div className="list-row mb-2">
            <span className="avatar">{initials(message.author_name)}</span>
            <div style={{ flex: 1, minWidth: 0 }}>
              <div className="tiny bold">{message.author_name}</div>
              <div className="small dim truncate">{message.content}</div>
            </div>
          </div>
          <SelectField label="Reason" value={reason} options={FLAG_REASONS}
            onChange={(e) => setReason(e.target.value)} />
          <TextAreaField label="Extra context" rows={3} value={detail}
            placeholder="Optional — what should the moderator look at?"
            hint="Flags go to the moderation queue; the author is not notified."
            onChange={(e) => setDetail(e.target.value)} />
        </>
      )}
    </Modal>
  );
}

/* ------------------------------------------------------------------ forum */

function ForumTab({ channelList, user }) {
  const [openThread, setOpenThread] = useState(null);
  const [page, setPage] = useState(1);
  const [channelId, setChannelId] = useState('');
  const [tag, setTag] = useState('');
  const [search, setSearch] = useState('');
  const [query, setQuery] = useState('');
  const [creating, setCreating] = useState(false);

  const path = `forum/threads?page=${page}&page_size=10`
    + (channelId ? `&channel_id=${encodeURIComponent(channelId)}` : '')
    + (tag ? `&tag=${encodeURIComponent(tag)}` : '')
    + (query ? `&q=${encodeURIComponent(query)}` : '');
  const threads = useApi(path);

  const items = threads.data?.items || [];
  const tags = threads.data?.tags || [];

  if (openThread) {
    return (
      <ThreadDetail threadId={openThread} user={user}
        onBack={() => setOpenThread(null)} onChanged={threads.reload} />
    );
  }

  const filtered = !!(channelId || tag || query);

  return (
    <>
      <Card
        title="Q&A threads"
        subtitle="Answers that outlive the chat scrollback. Accepted answers mark a thread solved."
        actions={(
          <button type="button" className="btn btn-sm btn-primary" onClick={() => setCreating(true)}>
            New thread
          </button>
        )}
      >
        <form className="row row-wrap mb-2" style={{ gap: 10, alignItems: 'flex-end' }}
          onSubmit={(e) => { e.preventDefault(); setPage(1); setQuery(search.trim()); }}>
          <div style={{ flex: '1 1 220px' }}>
            <TextField label="Search" value={search} placeholder="health check timeout"
              onChange={(e) => setSearch(e.target.value)} />
          </div>
          <div style={{ flex: '0 1 190px' }}>
            <SelectField label="Channel" value={channelId}
              options={[{ value: '', label: 'All channels' },
                ...channelList.map((c) => ({ value: c.id, label: `#${c.key || c.name}` }))]}
              onChange={(e) => { setPage(1); setChannelId(e.target.value); }} />
          </div>
          <div style={{ flex: '0 1 170px' }}>
            <SelectField label="Tag" value={tag}
              options={[{ value: '', label: 'All tags' }, ...tags.map((t) => ({ value: t, label: t }))]}
              onChange={(e) => { setPage(1); setTag(e.target.value); }} />
          </div>
          <button type="submit" className="btn" style={{ marginBottom: 14 }}>Apply</button>
          {filtered && (
            <button type="button" className="btn btn-ghost" style={{ marginBottom: 14 }}
              onClick={() => { setSearch(''); setQuery(''); setTag(''); setChannelId(''); setPage(1); }}>
              Clear
            </button>
          )}
        </form>

        <Async loading={threads.loading} error={threads.error} onRetry={threads.reload}
          skeleton={<Skeleton rows={5} height={44} />}
          empty={items.length ? null : (
            <EmptyState icon="◍"
              title={filtered ? 'No threads match those filters' : 'No threads yet'}
              message={filtered
                ? 'Widen the search or clear the filters — the answer may be phrased differently.'
                : 'Ask the first question. Paste the error, the config and what you already tried.'}
              action={filtered ? (
                <button type="button" className="btn btn-primary"
                  onClick={() => { setSearch(''); setQuery(''); setTag(''); setChannelId(''); setPage(1); }}>
                  Clear filters
                </button>
              ) : (
                <button type="button" className="btn btn-primary" onClick={() => setCreating(true)}>
                  Start the first thread
                </button>
              )} />
          )}>
          {items.map((t) => (
            <button key={t.id} type="button" className="list-row"
              onClick={() => setOpenThread(t.id)}
              style={{ width: '100%', textAlign: 'left', cursor: 'pointer', flexWrap: 'wrap', font: 'inherit', color: 'inherit' }}>
              <span className="avatar">{initials(t.author_name)}</span>
              <span style={{ flex: 1, minWidth: 180 }}>
                <span className="row" style={{ gap: 8, flexWrap: 'wrap' }}>
                  {t.pinned && <span className="tag">pinned</span>}
                  <span className="small bold">{t.title}</span>
                  {t.solved && <StatusPill status="resolved" label="solved" />}
                </span>
                <span className="tiny dim" style={{ display: 'block' }}>
                  {t.author_name} · {fmtAgo(t.updated_at || t.created_at)} · {t.views || 0} views
                </span>
              </span>
              <span className="row row-wrap" style={{ gap: 6 }}>
                {(t.tags || []).slice(0, 3).map((x) => <Tag key={x}>{x}</Tag>)}
              </span>
              <span className="tag">{t.replies_count || 0} {t.replies_count === 1 ? 'reply' : 'replies'}</span>
            </button>
          ))}
          <Pagination page={threads.data?.page || page} pages={threads.data?.pages || 1} onPage={setPage} />
        </Async>
      </Card>

      <NewThreadModal open={creating} channelList={channelList}
        onClose={() => setCreating(false)}
        onCreated={(thread) => { setCreating(false); threads.reload(); setOpenThread(thread.id); }} />
    </>
  );
}

function NewThreadModal({ open, channelList, onClose, onCreated }) {
  const toast = useToast();
  const [title, setTitle] = useState('');
  const [body, setBody] = useState('');
  const [tags, setTags] = useState('');
  const [channelId, setChannelId] = useState('');
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    if (open && !channelId && channelList.length) setChannelId(channelList[0].id);
  }, [open, channelId, channelList]);

  const submit = async () => {
    if (!title.trim()) { toast.error('Give the thread a title'); return; }
    if (!channelId) { toast.error('Pick a channel'); return; }
    setBusy(true);
    try {
      const thread = await api('forum/threads', {
        method: 'POST',
        body: {
          channel_id: channelId,
          title: title.trim(),
          body: body.trim(),
          tags: tags.split(',').map((t) => t.trim()).filter(Boolean),
        },
      });
      toast.success('Thread published');
      setTitle(''); setBody(''); setTags('');
      onCreated(thread);
    } catch (err) {
      toast.error(err.message);
    } finally {
      setBusy(false);
    }
  };

  return (
    <Modal open={open} title="New thread" onClose={onClose} wide
      footer={(
        <>
          <button type="button" className="btn" onClick={onClose} disabled={busy}>Cancel</button>
          <button type="button" className="btn btn-primary" onClick={submit} disabled={busy}>
            {busy ? 'Publishing…' : 'Publish thread'}
          </button>
        </>
      )}>
      <SelectField label="Channel" value={channelId}
        options={channelList.map((c) => ({ value: c.id, label: `#${c.key || c.name}` }))}
        onChange={(e) => setChannelId(e.target.value)} />
      <TextField label="Title" value={title} maxLength={200}
        placeholder="Container health check fails 40s after boot"
        hint={`${title.length}/200 — one concrete problem per thread.`}
        onChange={(e) => setTitle(e.target.value)} />
      <TextAreaField label="Body" value={body} rows={9}
        placeholder={'What happens, what you expected, and what you already tried.\n\n```\nERROR health check timeout after 30s\n```'}
        hint="Fenced ```code``` blocks render as syntax-styled blocks."
        onChange={(e) => setBody(e.target.value)} />
      <TextField label="Tags" value={tags} placeholder="docker, healthcheck, node-20"
        hint="Comma separated — they drive the tag filter."
        onChange={(e) => setTags(e.target.value)} />
    </Modal>
  );
}

function ThreadDetail({ threadId, user, onBack, onChanged }) {
  const toast = useToast();
  const thread = useApi(`forum/threads/${encodeURIComponent(threadId)}`);
  const [reply, setReply] = useState('');
  const [busy, setBusy] = useState(false);
  const [accepting, setAccepting] = useState(null);

  const data = thread.data;
  const replies = data?.replies || [];
  const isAuthor = !!(user?.id && data?.author_id === user.id);

  const postReply = async (e) => {
    e.preventDefault();
    if (!reply.trim()) return;
    setBusy(true);
    try {
      await api(`forum/threads/${encodeURIComponent(threadId)}/replies`, {
        method: 'POST', body: { body: reply.trim() },
      });
      setReply('');
      toast.success('Reply posted');
      thread.reload();
      onChanged?.();
    } catch (err) {
      toast.error(err.message);
    } finally {
      setBusy(false);
    }
  };

  const accept = async () => {
    setBusy(true);
    try {
      await api(`forum/replies/${encodeURIComponent(accepting.id)}/accept`, { method: 'POST' });
      toast.success('Answer accepted — thread marked solved');
      setAccepting(null);
      thread.reload();
      onChanged?.();
    } catch (err) {
      toast.error(err.message);
    } finally {
      setBusy(false);
    }
  };

  return (
    <>
      <button type="button" className="btn btn-sm btn-ghost mb-2" onClick={onBack}>← All threads</button>

      <Async loading={thread.loading} error={thread.error} onRetry={thread.reload}
        skeleton={<Skeleton rows={6} height={30} />}>
        {data && (
          <>
            <Card
              title={data.title}
              subtitle={`${data.author_name} · ${fmtDate(data.created_at)} · ${data.views || 0} views${data.channel_name ? ` · ${data.channel_name}` : ''}`}
              actions={data.solved ? <StatusPill status="resolved" label="solved" /> : <StatusPill status="pending" label="open" />}
            >
              <div className="row row-wrap mb-2" style={{ gap: 6 }}>
                {(data.tags || []).map((t) => <Tag key={t}>{t}</Tag>)}
              </div>
              {data.body
                ? <MessageBody content={data.body} />
                : <p className="small faint">No detail was added to this thread.</p>}
            </Card>

            <Card className="mt-2"
              title={`${replies.length} ${replies.length === 1 ? 'reply' : 'replies'}`}
              subtitle={isAuthor ? 'You opened this thread — accept the reply that solved it.' : undefined}>
              {replies.length === 0 ? (
                <EmptyState icon="◌" title="No replies yet"
                  message="Know the answer? Post it below — accepted answers are pinned to the top."
                  action={(
                    <button type="button" className="btn btn-primary"
                      onClick={() => document.getElementById('reply-composer')?.focus()}>
                      Write the first reply
                    </button>
                  )} />
              ) : replies.map((r) => (
                <div key={r.id} className="list-row" style={{ alignItems: 'flex-start', flexWrap: 'wrap' }}>
                  <span className="avatar">{initials(r.author_name)}</span>
                  <div style={{ flex: 1, minWidth: 200 }}>
                    <div className="row" style={{ gap: 8, flexWrap: 'wrap' }}>
                      <span className="tiny bold">{r.author_name}</span>
                      <span className="tiny faint">{fmtAgo(r.created_at)}</span>
                      {r.is_answer && <StatusPill status="success" label="accepted answer" />}
                    </div>
                    <div className="small mt-1"><MessageBody content={r.body} /></div>
                  </div>
                  {isAuthor && !r.is_answer && (
                    <button type="button" className="btn btn-sm" onClick={() => setAccepting(r)}>
                      Accept answer
                    </button>
                  )}
                </div>
              ))}

              <form className="mt-2" onSubmit={postReply}>
                <TextAreaField label="Your reply" id="reply-composer" rows={5} value={reply}
                  placeholder={'Answer with the concrete fix.\n\n```\nHEALTHCHECK --start-period=60s\n```'}
                  hint="Fenced ```code``` blocks render as code."
                  onChange={(e) => setReply(e.target.value)} />
                <button type="submit" className="btn btn-primary" disabled={busy || !reply.trim()}>
                  {busy ? 'Posting…' : 'Post reply'}
                </button>
              </form>
            </Card>
          </>
        )}
      </Async>

      <ConfirmModal
        open={!!accepting}
        title="Accept this answer?"
        message={accepting
          ? `“${String(accepting.body).slice(0, 140)}” by ${accepting.author_name} becomes the accepted answer and the thread is marked solved.`
          : ''}
        confirmLabel="Accept answer"
        busy={busy}
        onConfirm={accept}
        onClose={() => setAccepting(null)}
      />
    </>
  );
}

/* ------------------------------------------------------------------ moderation */

const MOD_ACTIONS = {
  dismiss: { label: 'Approve', tone: 'primary', copy: 'clears the flag and leaves the content visible' },
  hide: { label: 'Hide', tone: 'primary', copy: 'hides the content from the channel but keeps it on record' },
  delete: { label: 'Delete', tone: 'danger', copy: 'permanently removes the content' },
};

function ModerationTab() {
  const toast = useToast();
  const [status, setStatus] = useState('open');
  const flags = useApi(`chat/moderation/flags${status ? `?status=${status}` : ''}`);
  const [pending, setPending] = useState(null); // {flag, action}
  const [busy, setBusy] = useState(false);

  const items = flags.data?.items || [];

  const moderate = async () => {
    setBusy(true);
    try {
      await api('chat/moderate', {
        method: 'POST',
        body: {
          target_type: pending.flag.target_type,
          target_id: pending.flag.target_id,
          action: pending.action,
          reason: pending.flag.reason || '',
        },
      });
      toast.success(`${MOD_ACTIONS[pending.action].label} applied — flag resolved`);
      setPending(null);
      flags.reload();
    } catch (err) {
      toast.error(err.message);
    } finally {
      setBusy(false);
    }
  };

  const columns = [
    {
      key: 'content',
      header: 'Reported content',
      render: (f) => (
        <div style={{ minWidth: 220 }}>
          <div className="small truncate" style={{ maxWidth: 380 }}>
            {f.target_preview || <span className="faint">content already removed</span>}
          </div>
          <div className="tiny faint">
            {f.target_author || 'unknown author'} · {String(f.target_type || '').replace(/_/g, ' ')}
          </div>
        </div>
      ),
    },
    { key: 'reason', header: 'Reason', render: (f) => <span className="small">{f.reason || '—'}</span> },
    { key: 'status', header: 'Status', render: (f) => <StatusPill status={f.status === 'open' ? 'pending' : f.status} /> },
    { key: 'created_at', header: 'Reported', render: (f) => <span className="tiny faint">{fmtAgo(f.created_at)}</span> },
    {
      key: 'actions',
      header: '',
      render: (f) => (f.status === 'open' ? (
        <div className="row" style={{ gap: 6 }}>
          {Object.entries(MOD_ACTIONS).map(([action, meta]) => (
            <button key={action} type="button"
              className={`btn btn-sm ${meta.tone === 'danger' ? 'btn-danger' : ''}`}
              onClick={() => setPending({ flag: f, action })}>
              {meta.label}
            </button>
          ))}
        </div>
      ) : (
        <span className="tiny faint">
          {f.action ? `${MOD_ACTIONS[f.action]?.label || f.action} applied` : 'resolved'}
        </span>
      )),
    },
  ];

  return (
    <>
      <Card
        title="Moderation queue"
        subtitle={`${flags.data?.open ?? 0} open of ${flags.data?.total ?? 0} flags`}
        actions={(
          <div className="row" style={{ gap: 8 }}>
            <select value={status} onChange={(e) => setStatus(e.target.value)}
              aria-label="Filter by status" style={{ width: 160 }}>
              <option value="open">Open</option>
              <option value="actioned">Actioned</option>
              <option value="dismissed">Dismissed</option>
              <option value="">All</option>
            </select>
            <button type="button" className="btn btn-sm" onClick={flags.reload}>Refresh</button>
          </div>
        )}
      >
        <Banner tone="info" title="Admin only">
          Approving clears the flag, hiding removes the content from the feed but keeps the record,
          deleting is permanent. Every action is written to the audit log.
        </Banner>

        <div className="mt-2">
          <Async loading={flags.loading} error={flags.error} onRetry={flags.reload}
            skeleton={<Skeleton rows={4} height={38} />}>
            <DataTable columns={columns} rows={items}
              empty={(
                <EmptyState icon="✓"
                  title={status === 'open' ? 'Queue is clear' : 'Nothing here'}
                  message={status === 'open'
                    ? 'No open flags. Members can flag any chat message and it lands here.'
                    : 'No flags with that status yet.'}
                  action={status !== 'open'
                    ? <button type="button" className="btn btn-primary" onClick={() => setStatus('open')}>Show open flags</button>
                    : <button type="button" className="btn" onClick={flags.reload}>Refresh queue</button>} />
              )} />
          </Async>
        </div>
      </Card>

      <ConfirmModal
        open={!!pending}
        title={pending ? `${MOD_ACTIONS[pending.action].label} this content?` : ''}
        message={pending
          ? `This ${MOD_ACTIONS[pending.action].copy}, and resolves every open flag on “${(pending.flag.target_preview || pending.flag.target_id).slice(0, 100)}”.`
          : ''}
        confirmLabel={pending ? MOD_ACTIONS[pending.action].label : 'Confirm'}
        tone={pending ? MOD_ACTIONS[pending.action].tone : 'primary'}
        busy={busy}
        onConfirm={moderate}
        onClose={() => setPending(null)}
      />
    </>
  );
}
