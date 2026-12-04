/** "7h 05m" from minutes (any float); "—" when unknown. */
export function fmtDuration(min: number | null | undefined): string {
  if (min == null || !Number.isFinite(min)) return '—';
  const m = Math.max(0, Math.round(min));
  return `${Math.floor(m / 60)}h ${String(m % 60).padStart(2, '0')}m`;
}

/** A 0-100 score shown as such: negative and NaN read as "—". */
export function fmtScore(v: number | null | undefined): string {
  if (v == null || !Number.isFinite(v)) return '—';
  return String(Math.max(0, Math.round(v)));
}

/** True for a usable 24-hour "HH:MM" (also "H:MM"); false for '', "99:99", "12:" and the like. */
export function isValidHHMM(t: string | null | undefined): t is string {
  if (typeof t !== 'string') return false;
  const m = /^(\d{1,2}):(\d{2})$/.exec(t.trim());
  if (!m) return false;
  const h = Number(m[1]);
  const mi = Number(m[2]);
  return h >= 0 && h <= 23 && mi >= 0 && mi <= 59;
}

/** Minutes after midnight for a valid "HH:MM", else null. */
export function hhmmToMinutes(t: string | null | undefined): number | null {
  if (!isValidHHMM(t)) return null;
  const [h, m] = t.trim().split(':').map(Number);
  return h * 60 + m;
}

/** "6:30 am" from "06:30"; "—" when the value is not a valid HH:MM (never "12:NaN pm"). */
export function fmtClock12(t: string | null | undefined): string {
  const mins = hhmmToMinutes(t);
  if (mins == null) return '—';
  const h = Math.floor(mins / 60);
  return `${h % 12 || 12}:${String(mins % 60).padStart(2, '0')}${h < 12 ? ' am' : ' pm'}`;
}
