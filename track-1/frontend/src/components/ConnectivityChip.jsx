// Live connectivity indicator for the top status bar. The sync engine pauses deployments
// when the link drops, so surfacing it globally is part of the resilience story.
import { api } from '../lib/api.js';
import { usePolledApi } from '../lib/hooks.jsx';
import { useToast } from '../lib/ui.jsx';

export default function ConnectivityChip() {
  const toast = useToast();
  const { data, reload } = usePolledApi('connectivity', 15000);
  const online = data ? data.online !== false : true;
  const degraded = !!data?.degraded;
  const tone = !online ? 'var(--red)' : degraded ? 'var(--amber)' : 'var(--green)';
  const label = !online ? 'Offline' : degraded ? 'Degraded' : 'Connected';

  const simulate = async () => {
    try {
      const next = await api('connectivity/simulate', {
        method: 'POST',
        body: { online: !online, latency_ms: online ? 0 : 42, bandwidth_kbps: online ? 0 : 8200 },
      });
      toast[next.online ? 'success' : 'warning'](
        next.online ? 'Connection restored — paused syncs resumed' : 'Simulating connection loss — in-flight syncs paused',
      );
      reload();
    } catch (err) {
      toast.error(err.message);
    }
  };

  return (
    <button type="button" className="status-chip" onClick={simulate}
      title="Toggle the simulated network link to exercise pause/resume"
      style={{ cursor: 'pointer', background: 'var(--surface)' }}>
      <span style={{ width: 7, height: 7, borderRadius: '50%', background: tone }} />
      <span>{label}</span>
      {online && data?.latency_ms ? <span className="faint mono tiny">{data.latency_ms}ms</span> : null}
    </button>
  );
}
