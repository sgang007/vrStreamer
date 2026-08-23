// IDE Workspace — the web-embeddable shape of the CloudLaunch IDE plugin: a file rail, an
// editor pane, and a right rail carrying live deployment status plus the tutor entry point.
// The same three-pane layout is what the VS Code / JetBrains plugins host in a webview.
import { useEffect, useMemo, useState } from 'react';
import { api } from '../lib/api.js';
import { useApi, useApp, useLocalState } from '../lib/hooks.jsx';
import { navigate } from '../lib/router.jsx';
import {
  Async, Banner, Card, CodeEditor, EmptyState, PageHeader, Skeleton, Tag, useToast,
} from '../lib/ui.jsx';
import IDEDeploymentStatus, { DeployPill } from '../components/IDEDeploymentStatus.jsx';

const STARTER_FILES = [
  {
    path: 'cloudlaunch.yaml',
    language: 'yaml',
    content: `name: web
runtime: node-20
build:
  command: npm ci && npm run build
run:
  command: npm start
  port: 3000
health_check:
  path: /healthz
  timeout_seconds: 10
resources:
  cpu: 0.5
  memory: 512Mi
`,
  },
  {
    path: 'Dockerfile',
    language: 'dockerfile',
    content: `FROM node:20-slim
WORKDIR /app
COPY package*.json ./
RUN npm ci --omit=dev
COPY . .
EXPOSE 3000
CMD ["npm", "start"]
`,
  },
  {
    path: 'src/server.js',
    language: 'javascript',
    content: `import express from 'express';

const app = express();

app.get('/healthz', (_req, res) => res.status(200).send('ok'));
app.get('/', (_req, res) => res.send('hello from CloudLaunch'));

app.listen(process.env.PORT || 3000);
`,
  },
];

const LINTABLE = ['yaml', 'dockerfile'];

export default function IdeWorkspace() {
  const toast = useToast();
  const { project } = useApp();
  const projectId = project?.id || '';

  const [files, setFiles] = useLocalState('cl_ide_files', STARTER_FILES);
  const [activePath, setActivePath] = useLocalState('cl_ide_active', STARTER_FILES[0].path);
  const [saved, setSaved] = useState({});
  const [lint, setLint] = useState(null);
  const [linting, setLinting] = useState(false);
  const [selectedDeployment, setSelectedDeployment] = useState('');

  const list = useApi(`deployments?page_size=8${projectId ? `&project_id=${projectId}` : ''}`);
  const runs = useMemo(
    () => (Array.isArray(list.data) ? list.data : list.data?.items || []),
    [list.data],
  );

  useEffect(() => {
    if (!runs.length) { setSelectedDeployment(''); return; }
    if (!runs.some((d) => d.id === selectedDeployment)) setSelectedDeployment(runs[0].id);
  }, [runs, selectedDeployment]);

  const fileList = Array.isArray(files) && files.length ? files : STARTER_FILES;
  const active = fileList.find((f) => f.path === activePath) || fileList[0];

  const patchActive = (content) => {
    setLint(null);
    setSaved((s) => ({ ...s, [active.path]: false }));
    setFiles(fileList.map((f) => (f.path === active.path ? { ...f, content } : f)));
  };

  const saveFile = () => {
    setSaved((s) => ({ ...s, [active.path]: true }));
    toast.success(`${active.path} saved to this workspace`);
  };

  const runLint = async () => {
    setLinting(true);
    try {
      setLint(await api('deployments/validate-config', {
        method: 'POST',
        body: { content: active.content, format: 'auto', project_id: projectId },
      }));
    } catch (err) {
      toast.error(err.message || 'Could not validate this file');
    } finally {
      setLinting(false);
    }
  };

  const askTutor = (prompt) => window.dispatchEvent(
    new CustomEvent('cl:tutor-open', { detail: { prompt } }),
  );

  const findings = lint
    ? [...(lint.errors || []).map((f) => ({ ...f, severity: 'error' })),
      ...(lint.warnings || []).map((f) => ({ ...f, severity: 'warning' })),
      ...(lint.suggestions || []).map((f) => ({ ...f, severity: 'info' }))]
    : [];

  return (
    <>
      <PageHeader
        title="IDE Workspace"
        subtitle="The plugin surface: edit, validate and watch a deployment without leaving the editor."
        actions={(
          <>
            <button type="button" className="btn" onClick={() => askTutor('Review my deployment config')}>
              ✦ Ask the tutor
            </button>
            <button type="button" className="btn btn-primary"
              onClick={() => navigate('/app/deployments?new=1')}>
              Deploy from here
            </button>
          </>
        )}
      />

      <div className="ide-layout">
        {/* ---------------------------------------------------------- files */}
        <div className="ide-pane">
          <div className="ide-pane-head">
            <span>Explorer</span>
            <span>{fileList.length}</span>
          </div>
          <div className="ide-pane-body">
            {fileList.map((f) => (
              <button type="button" key={f.path} className="file-row"
                data-active={f.path === active.path} onClick={() => { setActivePath(f.path); setLint(null); }}>
                <span aria-hidden="true">◦</span>
                <span className="truncate">{f.path}</span>
                {saved[f.path] === false && <span className="dirty" title="Unsaved changes">•</span>}
              </button>
            ))}
            <hr className="hr" />
            <button type="button" className="btn btn-sm btn-block"
              onClick={() => { setFiles(STARTER_FILES); setActivePath(STARTER_FILES[0].path); setLint(null); }}>
              Reset sample files
            </button>
          </div>
        </div>

        {/* ---------------------------------------------------------- editor */}
        <div className="col">
          <CodeEditor
            value={active.content}
            onChange={patchActive}
            language={active.language}
            filename={active.path}
            minHeight={380}
            actions={(
              <>
                {LINTABLE.includes(active.language) && (
                  <button type="button" className="btn btn-sm" onClick={runLint} disabled={linting}>
                    {linting ? 'Validating…' : 'Validate'}
                  </button>
                )}
                <button type="button" className="btn btn-sm" onClick={saveFile}>Save</button>
              </>
            )}
          />

          {lint && (
            <Card tight title="Validation report"
              actions={<Tag>score {lint.score ?? '—'}/100</Tag>}>
              <Banner tone={lint.valid ? 'success' : 'error'}
                title={lint.valid ? 'No blocking errors' : 'Fix these before you deploy'}>
                {lint.summary || 'Config linted.'}
              </Banner>
              {findings.length ? (
                <div className="mt-2">
                  {findings.map((f, i) => (
                    <div className="inline-alert" data-severity={f.severity} key={`${f.code}-${i}`}>
                      <span className="ia-icon" aria-hidden="true">
                        {f.severity === 'error' ? '✕' : f.severity === 'warning' ? '⚠' : '✦'}
                      </span>
                      <div className="ia-body">
                        <div className="ia-title">
                          {String(f.code || f.severity).replace(/_/g, ' ')}
                          {f.line ? ` · line ${f.line}` : ''}
                        </div>
                        <div className="ia-msg">
                          {[f.message, f.suggestion].filter(Boolean).join(' ')}
                        </div>
                        <button type="button" className="linklike tiny mt-1"
                          onClick={() => askTutor(`Explain this config finding: ${f.code} — ${f.message}`)}>
                          Ask the tutor →
                        </button>
                      </div>
                    </div>
                  ))}
                </div>
              ) : (
                <div className="small faint mt-1">Nothing to report — this file is deployable.</div>
              )}
            </Card>
          )}

          {!lint && LINTABLE.includes(active.language) && (
            <Banner tone="info" title="Validate before you deploy">
              Linting {active.path} here catches missing health checks, unpinned runtimes and
              undeclared resources in about a second — long before a build agent sees it.
            </Banner>
          )}
        </div>

        {/* ---------------------------------------------------------- right rail */}
        <div className="ide-rail">
          <div className="ide-pane">
            <div className="ide-pane-head">
              <span>Deployment</span>
              {selectedDeployment && <span>live</span>}
            </div>
            <div className="ide-pane-body">
              <Async loading={list.loading && !list.data} error={list.error} onRetry={list.reload}
                skeleton={<Skeleton rows={3} height={16} />}
                empty={runs.length ? null : (
                  <EmptyState icon="▲" title="No runs to watch"
                    message="Deploy once and this rail streams the pipeline beside your code."
                    action={(
                      <button type="button" className="btn btn-sm btn-primary"
                        onClick={() => navigate('/app/deployments?new=1')}>
                        Deploy now
                      </button>
                    )} />
                )}>
                <div className="field">
                  <label htmlFor="ide-deployment">Watching</label>
                  <select id="ide-deployment" value={selectedDeployment}
                    onChange={(e) => setSelectedDeployment(e.target.value)}>
                    {runs.map((d) => (
                      <option key={d.id} value={d.id}>
                        {(d.commit_sha || '').slice(0, 7)} · {d.branch || 'main'} · {d.status}
                      </option>
                    ))}
                  </select>
                </div>
                <IDEDeploymentStatus
                  deploymentId={selectedDeployment}
                  variant="compact"
                  onOpen={() => navigate(`/app/deployments/${selectedDeployment}`)}
                />
              </Async>
            </div>
          </div>

          <div className="ide-pane">
            <div className="ide-pane-head"><span>AI tutor</span></div>
            <div className="ide-pane-body">
              <p className="small dim mb-2">
                The tutor reads the file you have open and the run you are watching.
              </p>
              <button type="button" className="btn btn-primary btn-block mb-1"
                onClick={() => askTutor(`Review ${active.path} for deploy blockers`)}>
                ✦ Review this file
              </button>
              <button type="button" className="btn btn-block mb-1"
                onClick={() => askTutor('Why did my last build fail?')}>
                Explain my last failure
              </button>
              <button type="button" className="btn btn-block"
                onClick={() => navigate('/app/docs')}>
                Open the docs
              </button>
            </div>
          </div>

          <div className="ide-pane">
            <div className="ide-pane-head"><span>Recent runs</span></div>
            <div className="ide-pane-body">
              {runs.length ? runs.slice(0, 4).map((d) => (
                <button type="button" key={d.id} className="file-row"
                  onClick={() => navigate(`/app/deployments/${d.id}`)}>
                  <DeployPill status={d.status} />
                  <span className="truncate">{(d.commit_sha || '').slice(0, 7)}</span>
                </button>
              )) : <div className="tiny faint">Nothing deployed yet.</div>}
            </div>
          </div>

          {/*
            IDE AUTH SLOT — the integrator mounts the IDE authentication panel here
            (device-code sign-in / token sync with `ide-plugins/sync-auth`). Leave the id
            intact: the plugin host looks it up by id before injecting.
          */}
          <div id="ide-auth-slot" />
          <div className="ide-slot">IDE auth panel mounts above (#ide-auth-slot).</div>
        </div>
      </div>
    </>
  );
}
