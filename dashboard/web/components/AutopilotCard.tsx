'use client';

import { useState } from 'react';
import useSWR from 'swr';
import { api, fetcher, AutopilotInfo } from '@/lib/api';

const PHASES: { key: 'early' | 'middle' | 'late'; label: string }[] = [
  { key: 'early', label: 'Early' },
  { key: 'middle', label: 'Middle' },
  { key: 'late', label: 'Late' },
];

const fmt = (v: number | undefined | null) =>
  v == null ? '—' : `${v > 0 ? '+' : v < 0 ? '−' : '±'}${Math.abs(v).toFixed(1)}°F`;

/** Autopilot: a research-based temperature curve for the three parts of the night that learns
 *  from every night (awakenings and your own changes to the dial). */
export default function AutopilotCard() {
  const { data, mutate } = useSWR<AutopilotInfo>('/api/autopilot', fetcher, { refreshInterval: 60000 });
  const [busy, setBusy] = useState(false);
  if (!data) return null;

  const toggle = async () => {
    setBusy(true);
    try {
      await api.autopilotSet(!data.enabled);
      await mutate();
    } finally {
      setBusy(false);
    }
  };

  const tonight = data.tonight ?? data.best ?? null;
  const neutralF = data.neutral_f;

  return (
    <div className="bg-surface-card rounded-2xl p-4 border border-surface-border space-y-3">
      <div className="flex items-center justify-between">
        <p className="text-xs text-gray-500 uppercase tracking-wider">Autopilot</p>
        <button
          onClick={toggle}
          disabled={busy}
          className={`relative w-11 h-6 rounded-full transition-colors disabled:opacity-50 ${
            data.enabled ? 'bg-success' : 'bg-surface-raised border border-surface-border'
          }`}
          aria-label="Toggle Autopilot"
          aria-pressed={data.enabled}
        >
          <span
            className={`absolute top-0.5 w-5 h-5 rounded-full bg-white transition-transform ${
              data.enabled ? 'translate-x-5' : 'translate-x-0.5'
            }`}
          />
        </button>
      </div>

      <p className="text-[11px] text-gray-500 leading-relaxed">
        Starts from the research curve (a touch cooler early, neutral in the middle, warmer before you
        wake) and learns every night from your awakenings and any change you make to the temperature.
        Each change starts early enough for the bed to reach you on time.
      </p>

      {data.enabled && tonight && (
        <div className="grid grid-cols-3 gap-2">
          {PHASES.map((p) => {
            const off = tonight[p.key];
            const best = data.best?.[p.key];
            const trying = data.explore_phase === p.key;
            return (
              <div
                key={p.key}
                className={`rounded-xl p-2 border ${
                  trying ? 'border-amber-500/60 bg-amber-500/5' : 'border-surface-border bg-surface-raised'
                }`}
              >
                <p className="text-[10px] text-gray-500 uppercase">{p.label}</p>
                <p className="text-sm font-semibold text-white">{fmt(off)}</p>
                {neutralF != null && off != null && (
                  <p className="text-[10px] text-gray-500">{(neutralF + off).toFixed(1)}°F water</p>
                )}
                <p className="text-[10px] text-gray-600">{data.phases?.[p.key]}</p>
                {trying && best != null && (
                  <p className="text-[10px] text-amber-400">trying (best {fmt(best)})</p>
                )}
              </div>
            );
          })}
        </div>
      )}

      {data.enabled && data.why && <p className="text-[11px] text-gray-400">Tonight: {data.why}.</p>}
      {data.enabled && (
        <p className="text-[11px] text-gray-600">
          {data.nights === 0 ? 'No nights learned yet.' : `Learned from ${data.nights} night${data.nights === 1 ? '' : 's'}.`}
        </p>
      )}
      {!data.enabled && <p className="text-[11px] text-gray-500">Off: the fixed schedule runs.</p>}
    </div>
  );
}
