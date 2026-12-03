'use client';

import { useState } from 'react';
import useSWR from 'swr';
import { api, fetcher, AutopilotInfo, StatusResponse } from '@/lib/api';

const clock = (m: number) => {
  const x = ((m % 1440) + 1440) % 1440;
  return `${Math.floor(x / 60) % 12 || 12}:${String(x % 60).padStart(2, '0')}${x < 720 ? ' am' : ' pm'}`;
};
const off = (v?: number | null) =>
  v == null ? '—' : `${v > 0 ? '+' : v < 0 ? '−' : '±'}${Math.abs(v).toFixed(1)}°`;

/**
 * Home at bedtime: the night at a glance, dim, nothing to read. Alarm and window, tonight's
 * temperature curve, and "Help me fall asleep" before sleep. The +/- card sits right below.
 */
export default function BedtimePanel({ data }: { data: StatusResponse }) {
  const { data: ap } = useSWR<AutopilotInfo>('/api/autopilot', fetcher, { refreshInterval: 120000 });
  const [msg, setMsg] = useState('');
  const state = String(data.state || '').toLowerCase();
  const asleep = ['maintenance', 'wake_recovery', 'wake_window'].includes(state);

  const w = data.wake;
  let alarm: string | null = null;
  let window: string | null = null;
  if (w?.wake_time) {
    const [h, m] = w.wake_time.split(':').map((x) => parseInt(x, 10));
    if (!Number.isNaN(h)) {
      alarm = clock(h * 60 + m);
      if (w.window_min) window = `${clock(h * 60 + m - w.window_min)} – ${alarm}`;
    }
  }
  const curve = ap?.enabled ? ap.tonight ?? ap.best : null;

  const induce = async () => {
    try {
      await api.induceSleep();
      setMsg('Fall-asleep program started.');
    } catch {
      setMsg("Couldn't reach the bed's computer.");
    }
  };

  return (
    <div className="bg-surface-card rounded-2xl p-4 border border-surface-border space-y-3">
      <div className="flex items-baseline justify-between">
        <p className="text-xs text-gray-500 uppercase tracking-wider">Tonight</p>
        <p className="text-[11px] text-gray-600">{asleep ? 'asleep — all automatic' : 'ready'}</p>
      </div>

      <div className="flex items-baseline justify-between">
        <div>
          <p className="text-[11px] text-gray-500">Alarm</p>
          <p className="text-2xl font-semibold text-gray-200 tabular-nums">{alarm ?? 'not set'}</p>
          {window && <p className="text-[11px] text-gray-500">smart window {window}</p>}
        </div>
        {curve && (
          <div className="text-right">
            <p className="text-[11px] text-gray-500">Autopilot curve</p>
            <p className="text-sm text-gray-300 tabular-nums">
              {off(curve.early)} · {off(curve.middle)} · {off(curve.late)}
            </p>
            <p className="text-[10px] text-gray-600">early · middle · late</p>
          </div>
        )}
      </div>

      {!asleep && (
        <button
          onClick={induce}
          className="w-full py-3 rounded-xl text-sm font-medium bg-surface-raised border border-surface-border text-gray-200 active:opacity-80"
        >
          Help me fall asleep
        </button>
      )}
      {msg && <p className="text-[11px] text-gray-500">{msg}</p>}
    </div>
  );
}
