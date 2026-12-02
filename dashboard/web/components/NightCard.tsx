import { NightSummary } from '@/lib/api';
import { fmtDuration as fmtMin } from '@/lib/format';

interface NightCardProps {
  night: NightSummary;
  compact?: boolean;
}

const NO_PHYSIOLOGY_MSG =
  "No HR/HRV/stage data — the Pod or the watch didn't report it for this period.";

function fmtDate(d: string) {
  const dt = new Date(`${d}T12:00:00`);
  return Number.isNaN(dt.getTime())
    ? d
    : dt.toLocaleDateString([], { weekday: 'short', month: 'short', day: 'numeric' });
}

function fmtHrv(hrv: number | null | undefined) {
  return hrv == null ? '—' : `${hrv.toFixed(0)} ms`;
}

function Stat({ label, value }: { label: string; value: string }) {
  return (
    <div className="flex flex-col gap-0.5">
      <span className="text-xs text-gray-500">{label}</span>
      <span className="text-sm font-semibold text-white">{value}</span>
    </div>
  );
}

export default function NightCard({ night, compact = false }: NightCardProps) {
  // Physiology (deep/REM/HRV) is missing when the Pod or the watch didn't report it; when all
  // three are absent, show an explicit message instead of letting the stats read as zeros.
  const noPhysiology = night.deep_min == null && night.rem_min == null && night.avg_hrv == null;
  const eff = night.sleep_efficiency != null ? `${(night.sleep_efficiency * 100).toFixed(0)}%` : '—';
  const wakes = night.wake_events != null ? String(night.wake_events) : '—';

  if (compact) {
    return (
      <div className="bg-surface-card rounded-xl px-4 py-3 border border-surface-border flex items-center justify-between gap-3">
        <span className="text-sm text-gray-300">{fmtDate(night.date)}</span>
        <span className="flex gap-3 text-xs text-gray-400 tabular-nums">
          <span className="text-white font-medium">{fmtMin(night.total_sleep_min)}</span>
          <span>{wakes} wakes</span>
          <span>{eff}</span>
        </span>
      </div>
    );
  }

  return (
    <div className="bg-surface-card rounded-2xl p-4 border border-surface-border space-y-3">
      <div className="flex items-baseline justify-between">
        <span className="text-sm font-medium text-gray-300">{fmtDate(night.date)}</span>
        <span className="text-xl font-bold text-white tabular-nums">{fmtMin(night.total_sleep_min)}</span>
      </div>
      <div className="grid grid-cols-3 gap-3">
        <Stat label="Deep" value={fmtMin(night.deep_min)} />
        <Stat label="REM" value={fmtMin(night.rem_min)} />
        <Stat label="Avg HRV" value={fmtHrv(night.avg_hrv)} />
        <Stat label="Efficiency" value={eff} />
        <Stat label="Awakenings" value={wakes} />
      </div>
      {noPhysiology && <p className="text-xs text-gray-600 leading-relaxed">{NO_PHYSIOLOGY_MSG}</p>}
    </div>
  );
}
