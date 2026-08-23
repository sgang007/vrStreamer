// Inline "?" affordance: hover for the one-line explanation, click for the full
// contextual doc. Wraps the shared Tooltip so hover styling stays identical everywhere.
//
//   <HelpTip contextKey="audit" />
//   <HelpTip contextKey="roles" text="viewer < deployer < admin." label="Role model" />
//
// The tooltip copy comes from GET docs/context/{key} unless `text` is supplied. Responses
// are cached per key for the page session so a screen full of tips makes one request each,
// once, and only after the user actually hovers.
import { useCallback, useState } from 'react';
import { api } from '../lib/api.js';
import { Modal, Tooltip } from '../lib/ui.jsx';
import ContextualHelpPanel from './ContextualHelpPanel.jsx';

const cache = new Map();

export default function HelpTip({
  contextKey = '', topic = '', text = '', label = '', panel = true, className = '',
}) {
  const [tip, setTip] = useState(() => text || cache.get(contextKey) || '');
  const [open, setOpen] = useState(false);

  const load = useCallback(() => {
    if (text || !contextKey || cache.has(contextKey)) return;
    cache.set(contextKey, ''); // claim the key so hovering twice fires one request
    api(`docs/context/${contextKey}`)
      .then((d) => { cache.set(contextKey, d.tooltip || d.title || ''); setTip(cache.get(contextKey)); })
      .catch(() => { cache.set(contextKey, ''); });
  }, [contextKey, text]);

  const tooltipText = tip || label || (panel ? 'Open the docs for this screen' : 'Help');

  return (
    <span className={`row ${className}`} style={{ gap: 6, display: 'inline-flex' }}
      onMouseEnter={load} onFocus={load}>
      <Tooltip text={tooltipText}>
        <button type="button" className="tip-mark"
          aria-label={label || `Help: ${contextKey || topic}`}
          onClick={panel ? () => setOpen(true) : undefined}
          style={panel ? { cursor: 'pointer' } : undefined}>
          ?
        </button>
      </Tooltip>
      {label && <span className="tiny faint nowrap">{label}</span>}

      {panel && (
        <Modal open={open} title={label || 'Documentation'} onClose={() => setOpen(false)}
          footer={(
            <button type="button" className="btn" onClick={() => setOpen(false)}>Close</button>
          )}>
          <ContextualHelpPanel compact contextKey={contextKey} topic={topic} title={label} />
        </Modal>
      )}
    </span>
  );
}
