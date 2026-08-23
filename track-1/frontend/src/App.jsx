// CloudLaunch Studio — app shell + route table.
// `/` is a fully public landing page; everything under `/app` renders inside the studio
// shell (sidebar + status bar) and is gated by the auth screen, which always offers the
// one-click demo session.
import { useEffect, useState } from 'react';
import { Link, match, navigate, useRoute } from './lib/router.jsx';
import { AppProvider, useApp } from './lib/hooks.jsx';
import { ToastProvider } from './lib/ui.jsx';
import { signout } from './lib/auth.js';
import AuthPanel from './AuthPanel.jsx';
import NotificationCenter from './components/NotificationCenter.jsx';
import AITutorPanel from './components/AITutorPanel.jsx';
import ProjectSwitcher from './components/ProjectSwitcher.jsx';
import ConnectivityChip from './components/ConnectivityChip.jsx';

import Landing from './pages/Landing.jsx';
import Dashboard from './pages/Dashboard.jsx';
import Deployments from './pages/Deployments.jsx';
import DeploymentDetail from './pages/DeploymentDetail.jsx';
import Environments from './pages/Environments.jsx';
import EnvironmentDetail from './pages/EnvironmentDetail.jsx';
import GitWorkspace from './pages/GitWorkspace.jsx';
import CodeShare from './pages/CodeShare.jsx';
import Assurance from './pages/Assurance.jsx';
import AuditLogs from './pages/AuditLogs.jsx';
import Integrations from './pages/Integrations.jsx';
import Community from './pages/Community.jsx';
import Coaching from './pages/Coaching.jsx';
import Docs from './pages/Docs.jsx';
import Onboarding from './pages/Onboarding.jsx';
import Team from './pages/Team.jsx';
import AuthSettings from './pages/AuthSettings.jsx';
import Settings from './pages/Settings.jsx';
import Pricing from './pages/Pricing.jsx';
import Admin from './pages/Admin.jsx';
import IdeWorkspace from './pages/IdeWorkspace.jsx';
import NotificationsPage from './pages/Notifications.jsx';

const NAV = [
  {
    label: 'Deploy',
    items: [
      { to: '/app', icon: '◈', label: 'Overview', exact: true },
      { to: '/app/deployments', icon: '▲', label: 'Deployments' },
      { to: '/app/environments', icon: '❏', label: 'Environments' },
      { to: '/app/git', icon: '⑂', label: 'Git' },
      { to: '/app/ide', icon: '⌘', label: 'IDE Workspace' },
    ],
  },
  {
    label: 'Assure',
    items: [
      { to: '/app/assurance', icon: '◎', label: 'Assurance' },
      { to: '/app/audit', icon: '☰', label: 'Audit Logs' },
      { to: '/app/code-share', icon: '⧉', label: 'Code Share' },
      { to: '/app/integrations', icon: '⚯', label: 'Integrations' },
    ],
  },
  {
    label: 'Learn',
    items: [
      { to: '/app/docs', icon: '❍', label: 'Docs' },
      { to: '/app/community', icon: '✦', label: 'Community' },
      { to: '/app/coaching', icon: '☏', label: 'Coaching' },
      { to: '/app/onboarding', icon: '➜', label: 'Onboarding' },
    ],
  },
  {
    label: 'Account',
    items: [
      { to: '/app/team', icon: '⚇', label: 'Team & Roles' },
      { to: '/app/auth-settings', icon: '⚿', label: 'Authentication' },
      { to: '/app/pricing', icon: '◫', label: 'Plans & Billing' },
      { to: '/app/settings', icon: '⚙', label: 'Settings' },
      { to: '/app/admin', icon: '⛨', label: 'Admin', adminOnly: true },
    ],
  },
];

// Route table: first match wins.
const ROUTES = [
  ['/app', Dashboard],
  ['/app/deployments', Deployments],
  ['/app/deployments/:id', DeploymentDetail],
  ['/app/environments', Environments],
  ['/app/environments/:id', EnvironmentDetail],
  ['/app/git', GitWorkspace],
  ['/app/ide', IdeWorkspace],
  ['/app/code-share', CodeShare],
  ['/app/code-share/:id', CodeShare],
  ['/app/assurance', Assurance],
  ['/app/audit', AuditLogs],
  ['/app/integrations', Integrations],
  ['/app/community', Community],
  ['/app/coaching', Coaching],
  ['/app/docs', Docs],
  ['/app/docs/:slug', Docs],
  ['/app/onboarding', Onboarding],
  ['/app/team', Team],
  ['/app/auth-settings', AuthSettings],
  ['/app/settings', Settings],
  ['/app/pricing', Pricing],
  ['/app/notifications', NotificationsPage],
  ['/app/admin', Admin],
  ['/app/projects/:projectId/audit-logs', AuditLogs],
];

function isActive(path, item) {
  if (item.exact) return path === item.to;
  return path === item.to || path.startsWith(`${item.to}/`);
}

function Sidebar({ path, open, onClose }) {
  const { user } = useApp();
  return (
    <aside className="sidebar" data-open={open} onClick={onClose}>
      <Link to="/" className="sidebar-brand" style={{ color: 'inherit', textDecoration: 'none' }}>
        <span className="brand-mark">CL</span>
        <span>CloudLaunch</span>
      </Link>
      <nav className="sidebar-nav">
        {NAV.map((group) => (
          <div key={group.label}>
            <div className="nav-group-label">{group.label}</div>
            {group.items
              .filter((item) => !item.adminOnly || user?.is_admin || user?.is_demo)
              .map((item) => (
                <Link key={item.to} to={item.to} className="nav-item"
                  data-active={isActive(path, item)}>
                  <span className="nav-icon">{item.icon}</span>
                  <span>{item.label}</span>
                </Link>
              ))}
          </div>
        ))}
      </nav>
      <div className="sidebar-foot">
        <Link to="/app/docs" className="nav-item"><span className="nav-icon">?</span>Help &amp; docs</Link>
      </div>
    </aside>
  );
}

function TopBar({ onMenu }) {
  const { user } = useApp();
  const [menu, setMenu] = useState(false);
  return (
    <header className="topbar">
      <button type="button" className="icon-btn sidebar-toggle" onClick={onMenu} aria-label="Menu">☰</button>
      <ProjectSwitcher />
      <div className="spacer" />
      <ConnectivityChip />
      <NotificationCenter />
      <div style={{ position: 'relative' }}>
        <button type="button" className="icon-btn" onClick={() => setMenu((m) => !m)}
          aria-label="Account menu" style={{ width: 'auto', padding: '0 6px', gap: 8 }}>
          <span className="avatar">{(user?.name || user?.email || '?').slice(0, 2).toUpperCase()}</span>
        </button>
        {menu && (
          <div className="dropdown" style={{ width: 240 }} onMouseLeave={() => setMenu(false)}>
            <div className="dropdown-head">
              <div className="bold small">{user?.name || 'Signed in'}</div>
              <div className="tiny faint">{user?.email}</div>
            </div>
            <div className="dropdown-list">
              <Link to="/app/settings" className="dropdown-item small" onClick={() => setMenu(false)}>
                Account settings
              </Link>
              <Link to="/app/pricing" className="dropdown-item small" onClick={() => setMenu(false)}>
                Plan &amp; billing
              </Link>
            </div>
            <div className="dropdown-foot">
              <button type="button" className="btn btn-sm btn-block"
                onClick={() => { signout(); setMenu(false); navigate('/'); }}>
                Sign out
              </button>
            </div>
          </div>
        )}
      </div>
    </header>
  );
}

function AuthScreen() {
  return (
    <div className="auth-screen">
      <div style={{ width: '100%', maxWidth: 420 }}>
        <div className="center mb-3">
          <Link to="/" className="row" style={{ justifyContent: 'center', color: 'inherit', textDecoration: 'none' }}>
            <span className="brand-mark">CL</span>
            <span className="bold" style={{ fontSize: 18 }}>CloudLaunch Studio</span>
          </Link>
          <p className="dim small mt-1">Sign in to deploy, or explore everything as the demo user.</p>
        </div>
        <AuthPanel onAuthed={() => navigate('/app')} />
      </div>
    </div>
  );
}

function StudioShell({ path }) {
  const [menuOpen, setMenuOpen] = useState(false);
  useEffect(() => { setMenuOpen(false); }, [path]);

  let Page = null;
  let params = {};
  for (const [pattern, Component] of ROUTES) {
    const m = match(pattern, path);
    if (m) { Page = Component; params = m; break; }
  }

  return (
    <div className="shell">
      <Sidebar path={path} open={menuOpen} onClose={() => setMenuOpen(false)} />
      <div className="main">
        <TopBar onMenu={() => setMenuOpen((o) => !o)} />
        <div className="page">
          {Page ? <Page {...params} /> : (
            <div className="empty mt-3">
              <div className="empty-icon">404</div>
              <h4>Page not found</h4>
              <p>{path} doesn&apos;t exist in the studio.</p>
              <Link to="/app" className="btn btn-primary">Back to overview</Link>
            </div>
          )}
        </div>
      </div>
      <AITutorPanel route={path} />
    </div>
  );
}

function Routes() {
  const path = useRoute();
  const { user } = useApp();

  if (path === '/' || path === '/index.html') return <Landing />;
  if (path === '/signin' || path === '/signup') {
    return user ? <StudioShell path="/app" /> : <AuthScreen />;
  }
  if (path.startsWith('/app')) {
    return user ? <StudioShell path={path} /> : <AuthScreen />;
  }
  return <Landing />;
}

export default function App() {
  return (
    <ToastProvider>
      <AppProvider>
        <Routes />
      </AppProvider>
    </ToastProvider>
  );
}
