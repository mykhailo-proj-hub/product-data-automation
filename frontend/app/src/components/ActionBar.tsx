import { useId } from 'react';

export interface Action {
  label: string;
  onRun: () => void;
  kind?: 'primary' | 'secondary' | 'ghost';
  // When set, the action stays focusable but explains why it cannot run yet (FR-008).
  blockedReason?: string;
}

// At most one primary action per bar; extra primaries are shown as secondary.
export function ActionBar({ actions, size }: { actions: Action[]; size?: 'sm' }) {
  let primaryUsed = false;
  return (
    <div className="actions">
      {actions.map(action => {
        let kind = action.kind ?? 'secondary';
        if (kind === 'primary') {
          if (primaryUsed) kind = 'secondary';
          primaryUsed = true;
        }
        return <ActionButton key={action.label} action={action} kind={kind} size={size} />;
      })}
    </div>
  );
}

function ActionButton({ action, kind, size }: { action: Action; kind: string; size?: 'sm' }) {
  const hintId = useId();
  const blocked = action.blockedReason !== undefined;
  return (
    <span className="action-item">
      <button type="button" className={`btn btn-${kind}${size ? ' btn-sm' : ''}`}
        aria-disabled={blocked || undefined} aria-describedby={blocked ? hintId : undefined}
        onClick={() => { if (!blocked) action.onRun(); }}>
        {action.label}
      </button>
      {blocked && <span id={hintId} className="action-hint">{action.blockedReason}</span>}
    </span>
  );
}
