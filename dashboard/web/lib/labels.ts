const STATE_LABELS: Record<string, string> = {
  idle: 'Not in bed',
  induction: 'Falling asleep',
  maintenance: 'Asleep',
  wake_recovery: 'Back to sleep',
  wake_window: 'Waking up',
  calibration: 'Calibrating',
};

/** A controller state in words ("wake_window" -> "Waking up"). */
export function stateLabel(state: string | null | undefined): string {
  const s = String(state ?? '').toLowerCase();
  return STATE_LABELS[s] ?? (s ? s.charAt(0).toUpperCase() + s.slice(1).replace(/_/g, ' ') : '');
}
