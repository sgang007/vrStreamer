// Top-bar project selector. Every feature screen scopes its data to `useApp().project`,
// so this is the single place a project is chosen.
import { useState } from 'react';
import { useApp } from '../lib/hooks.jsx';
import { StatusPill } from '../lib/ui.jsx';

export default function ProjectSwitcher() {
  const { projects, project, setProjectId, loading } = useApp();
  const [open, setOpen] = useState(false);

  if (loading) return <div className="skel" style={{ width: 160, height: 20 }} />;
  if (!projects.length) {
    return <span className="small faint">No projects yet</span>;
  }

  return (
    <div style={{ position: 'relative' }}>
      <button type="button" className="btn btn-sm" onClick={() => setOpen((o) => !o)}>
        <span className="mono">{project?.name || 'Select project'}</span>
        <span className="faint">▾</span>
      </button>
      {open && (
        <div className="dropdown" style={{ left: 0, right: 'auto', width: 300 }}
          onMouseLeave={() => setOpen(false)}>
          <div className="dropdown-head tiny faint">Projects</div>
          <div className="dropdown-list">
            {projects.map((p) => (
              <button key={p.id} type="button" className="dropdown-item"
                style={{
                  width: '100%', background: 'none', border: 0, textAlign: 'left',
                  cursor: 'pointer', color: 'inherit', font: 'inherit',
                }}
                onClick={() => { setProjectId(p.id); setOpen(false); }}>
                <div style={{ flex: 1 }}>
                  <div className="small bold mono">{p.name}</div>
                  <div className="tiny faint">{p.runtime} · {p.region}</div>
                </div>
                {p.role && <StatusPill status={p.role} tone={p.role === 'admin' ? 'cyan' : 'gray'} />}
              </button>
            ))}
          </div>
        </div>
      )}
    </div>
  );
}
