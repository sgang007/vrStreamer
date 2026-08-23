// Top-bar notification bell. Every feature funnels alerts here through core.notify() on
// the backend: deployment outcomes, SLA breaches, recovery actions, community replies,
// coaching reminders and billing warnings.
import { useState } from 'react';
import { api } from '../lib/api.js';
import { useApp } from '../lib/hooks.jsx';
import { Link } from '../lib/router.jsx';
import { EmptyState, fmtAgo, useToast } from '../lib/ui.jsx';

const ICONS = {
  success: { mark: '✓', color: 'var(--green)' },
  info: { mark: 'ℹ', color: 'var(--accent)' },
  warning: { mark: '⚠', color: 'var(--amber)' },
  error: { mark: '✕', color: 'var(--red)' },
};

export default function NotificationCenter() {
  const { notifications, unread, reloadNotifications } = useApp();
  const [open, setOpen] = useState(false);
  const toast = useToast();

  const markAll = async () => {
    try {
      await api('notifications/read-all', { method: 'POST' });
      reloadNotifications();
    } catch (err) {
      toast.error(err.message);
    }
  };

  const markOne = async (n) => {
    if (n.read) return;
    try {
      await api(`notifications/${n.id}`, { method: 'PATCH', body: { read: true } });
      reloadNotifications();
    } catch { /* non-critical */ }
  };

  return (
    <div style={{ position: 'relative' }}>
      <button type="button" className="icon-btn" aria-label={`Notifications (${unread} unread)`}
        onClick={() => setOpen((o) => !o)}>
        ◔
        {unread > 0 && <span className="badge-dot">{unread > 9 ? '9+' : unread}</span>}
      </button>
      {open && (
        <div className="dropdown" onMouseLeave={() => setOpen(false)}>
          <div className="dropdown-head between">
            <span className="bold small">Notifications</span>
            {unread > 0 && (
              <button type="button" className="linklike small" onClick={markAll}>
                Mark all read
              </button>
            )}
          </div>
          <div className="dropdown-list">
            {notifications.length === 0 ? (
              <div style={{ padding: 12 }}>
                <EmptyState icon="◔" title="You're all caught up"
                  message="Deployment results, SLA breaches and community replies land here." />
              </div>
            ) : notifications.slice(0, 12).map((n) => {
              const icon = ICONS[n.severity] || ICONS.info;
              return (
                <div key={n.id} className="dropdown-item" data-unread={!n.read}
                  onMouseEnter={() => markOne(n)}>
                  <span style={{ color: icon.color }}>{icon.mark}</span>
                  <div style={{ flex: 1, minWidth: 0 }}>
                    <div className="small bold">{n.title}</div>
                    {n.message && <div className="tiny dim">{n.message}</div>}
                    <div className="tiny faint">{fmtAgo(n.created_at)}</div>
                  </div>
                </div>
              );
            })}
          </div>
          <div className="dropdown-foot center">
            <Link to="/app/notifications" className="small" onClick={() => setOpen(false)}>
              View all notifications
            </Link>
          </div>
        </div>
      )}
    </div>
  );
}
