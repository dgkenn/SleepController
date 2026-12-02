import type { DiagCheck, DiagnosticsReport } from '@/lib/api';

/**
 * Checks that describe PAST nights or data quality: worth reading on Diagnostics, never a
 * banner. A banner means "something needs you now" (the box, the bed or a feed is down).
 */
const NOTE_ONLY = new Set([
  'session_span',
  'device_level_glitch',
  'staging_plausibility',
  'comfort_band',
  'calibration',
  'prevention_timing',
  'preemption_dead_zone',
  'preemption_ran',
  'maintenance_reached',
  'maintenance_acted',
  'wake_cue',
  'thermal_trial',
  'calendar',
  'shift',
  'log_sizes',
  'wearable_battery',
]);

export type Attention = {
  level: 'ok' | 'notes' | 'action' | 'down' | 'unknown';
  /** The checks that need the user now (warn/fail outside NOTE_ONLY). */
  action: DiagCheck[];
  /** Past-night / data-quality notes (warn outside the banner). */
  notes: DiagCheck[];
};

export function attention(report: DiagnosticsReport | undefined | null): Attention {
  if (!report) return { level: 'unknown', action: [], notes: [] };
  const bad = (report.checks || []).filter((c) => c.status === 'warn' || c.status === 'fail');
  const action = bad.filter((c) => c.status === 'fail' || !NOTE_ONLY.has(c.id));
  const notes = bad.filter((c) => !action.includes(c));
  const level =
    report.verdict === 'DOWN' ? 'down' : action.length ? 'action' : notes.length ? 'notes' : 'ok';
  return { level, action, notes };
}
