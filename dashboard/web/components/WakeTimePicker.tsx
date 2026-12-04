'use client';

import { useEffect, useState } from 'react';
import { api, SmartWakeStatus } from '@/lib/api';
import { hhmmToMinutes, isValidHHMM } from '@/lib/format';

interface WakeTimePickerProps {
  value: string; // "HH:MM"
  windowMin?: number;
  vibration?: number; // 0=off, 20 low, 50 med, 100 high
  nightType?: string; // auto | work | recovery
  onChange: (time: string, windowMin: number, vibration: number, nightType: string) => void;
  onClear?: () => void;
  disabled?: boolean;
  status?: SmartWakeStatus | null;
  armed?: boolean;
}

const VIBE_OPTIONS = [
  { value: 0, label: 'Off' },
  { value: 20, label: 'Gentle' },
  { value: 50, label: 'Medium' },
  { value: 100, label: 'Strong' },
];

const NIGHT_TYPES = [
  { value: 'auto', label: 'Auto', hint: 'Infer from your wake time + sleep debt' },
  { value: 'work', label: 'Work', hint: 'Short night — maximise quality per hour' },
  { value: 'recovery', label: 'Recovery', hint: 'Off day — maximise recovery, repay debt' },
];

export default function WakeTimePicker({
  value,
  windowMin = 30,
  vibration = 50,
  nightType = 'auto',
  onChange,
  onClear,
  disabled = false,
  status,
  armed = false,
}: WakeTimePickerProps) {
  const [testMsg, setTestMsg] = useState('');
  // What the time field shows while it is being edited. Clearing it (or a half-typed time) is
  // never sent: only a complete HH:MM reaches onChange, so a blank field can't arm "wake at ''".
  const [draft, setDraft] = useState(value);
  useEffect(() => setDraft(value), [value]);
  const emit = (t: string, w: number, v: number, nt: string) => {
    if (!isValidHHMM(t)) return;
    onChange(t, w, v, nt);
  };
  const [testing, setTesting] = useState(false);
  const runTest = async (lightsOnly = false) => {
    setTesting(true);
    try {
      await api.wakeTest(lightsOnly ? { vibration: false, lamp: false } : undefined);
      setTestMsg(
        lightsOnly
          ? 'Sent: the room lights start at their dimmest and brighten to full over 3 minutes.'
          : 'Sent: the room lights start a 3-minute sunrise and the lamp comes on now; the bed vibrates in about a minute.'
      );
    } catch {
      setTestMsg('Could not reach the computer that runs the bed.');
    } finally {
      setTesting(false);
    }
  };
  const fmt = (iso?: string | null) =>
    iso ? new Date(iso).toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' }) : '';
  const win = windowMin > 0 ? windowMin : 30;
  const wakeMin = hhmmToMinutes(value);
  const clock = (m: number | null) => {
    if (m == null || !Number.isFinite(m)) return '—';
    const d = ((Math.round(m) % 1440) + 1440) % 1440;
    return `${Math.floor(d / 60) % 12 || 12}:${String(d % 60).padStart(2, '0')}${d < 720 ? ' am' : ' pm'}`;
  };
  const windowStart = clock(wakeMin == null ? null : wakeMin - win);
  const windowEnd = clock(wakeMin);
  const fallbackStart = clock(wakeMin == null ? null : wakeMin - Math.round(win * 0.4));
  const steps: { on: boolean; short: string; label: string }[] = [
    { on: vibration > 0 && (status?.vibration ?? true), short: 'Vibration', label: 'Bed vibration (starts gentle, builds)' },
    { on: !!status?.lamp, short: 'Therapy lamp', label: 'Therapy lamp' },
    { on: !!status?.room_lights, short: 'Room lights', label: 'All room lights to full (Hue)' },
  ];
  return (
    <div className="bg-surface-raised rounded-2xl p-4 space-y-4">
      <div className="flex items-center justify-between">
        <h3 className="text-sm font-semibold text-gray-400 uppercase tracking-wider">
          Smart Wake
          {armed && <span className="ml-2 normal-case tracking-normal text-[11px] text-success">● on</span>}
        </h3>
        {onClear && (
          <button
            onClick={onClear}
            disabled={disabled}
            className="text-xs text-gray-500 hover:text-danger disabled:opacity-40"
          >
            Clear
          </button>
        )}
      </div>

      {/* Night type — drives the whole controller's objective for tonight */}
      <div>
        <label className="block text-xs text-gray-500 mb-1.5">Night type</label>
        <div className="grid grid-cols-3 gap-2">
          {NIGHT_TYPES.map((n) => (
            <button
              key={n.value}
              disabled={disabled}
              title={n.hint}
              onClick={() => emit(value, windowMin, vibration, n.value)}
              className={`py-2 rounded-xl text-xs font-medium transition-all min-h-[40px] disabled:opacity-40 ${
                nightType === n.value
                  ? 'bg-brand text-surface'
                  : 'bg-surface-card border border-surface-border text-gray-400'
              }`}
            >
              {n.label}
            </button>
          ))}
        </div>
      </div>

      <div className="flex items-center gap-4">
        <div className="flex-1">
          <label className="block text-xs text-gray-500 mb-1">Wake by</label>
          <input
            type="time"
            value={draft}
            disabled={disabled}
            onChange={(e) => {
              setDraft(e.target.value);
              emit(e.target.value, windowMin, vibration, nightType);
            }}
            className="
              w-full bg-surface-card border border-surface-border rounded-xl
              px-4 py-3 text-xl font-semibold text-white
              disabled:opacity-40 disabled:cursor-not-allowed
              focus:outline-none focus:border-brand
              min-h-[52px]
            "
          />
        </div>

        <div className="w-28">
          <label className="block text-xs text-gray-500 mb-1">Window</label>
          <select
            value={windowMin}
            disabled={disabled}
            onChange={(e) => emit(value, parseInt(e.target.value, 10) || 0, vibration, nightType)}
            className="
              w-full bg-surface-card border border-surface-border rounded-xl
              px-3 py-3 text-white text-sm font-medium
              disabled:opacity-40 disabled:cursor-not-allowed
              focus:outline-none focus:border-brand
              min-h-[52px]
            "
          >
            <option value={0}>Auto</option>
            <option value={10}>10 min</option>
            <option value={15}>15 min</option>
            <option value={20}>20 min</option>
            <option value={30}>30 min</option>
            <option value={45}>45 min</option>
          </select>
        </div>
      </div>

      {/* Vibration intensity — heat is always part of the smart wake (silent, no audio) */}
      <div>
        <label className="block text-xs text-gray-500 mb-1.5">Vibration</label>
        <div className="grid grid-cols-4 gap-2">
          {VIBE_OPTIONS.map((o) => (
            <button
              key={o.value}
              disabled={disabled}
              onClick={() => emit(value, windowMin, o.value, nightType)}
              className={`py-2 rounded-xl text-xs font-medium transition-all min-h-[40px] disabled:opacity-40 ${
                vibration === o.value
                  ? 'bg-brand text-surface'
                  : 'bg-surface-card border border-surface-border text-gray-400'
              }`}
            >
              {o.label}
            </button>
          ))}
        </div>
      </div>

      <p className="text-xs text-gray-400">
        {wakeMin == null ? (
          <>Pick a wake-by time to set the smart wake.</>
        ) : windowMin > 0 ? (
          <>
            Between <b className="text-white">{windowStart}</b> and <b className="text-white">{windowEnd}</b>{' '}
            it wakes you when you start to surface on your own; if you don&apos;t, at your first light
            sleep after <b className="text-white">{fallbackStart}</b>. Never from deep sleep before{' '}
            {windowEnd}.
          </>
        ) : (
          <>Wakes you at your lightest sleep in a window chosen for tonight, by {windowEnd}.</>
        )}
      </p>

      <div className="flex flex-wrap gap-1.5">
        {steps.map((st) => (
          <span
            key={st.label}
            className={`text-[11px] px-2 py-1 rounded-lg border ${
              st.on ? 'border-success/30 text-gray-200' : 'border-surface-border text-gray-600'
            }`}
          >
            {st.on ? '✓ ' : ''}
            {st.short}
          </span>
        ))}
      </div>
      {steps.some((st) => !st.on) && (
        <p className="text-[11px] text-gray-600">Grey ones aren&apos;t set up yet (Wake-up extras below).</p>
      )}

      {status?.ringing_since && (
        <p className="text-xs text-amber-400">Vibrating since {fmt(status.ringing_since)}.</p>
      )}
      {status?.last && !status.ringing_since && (
        <p className="text-[11px] text-gray-500">
          Last wake {fmt(status.last.fire)}
          {status.last.stage ? `, from ${status.last.stage.toLowerCase()} sleep` : ''}
        </p>
      )}

      <div className="flex flex-wrap gap-2">
        <button
          onClick={() => runTest(false)}
          disabled={testing || disabled}
          className="text-xs px-3 py-2 rounded-lg font-medium bg-surface-card text-gray-200 border border-surface-border disabled:opacity-50"
        >
          {testing ? 'Sending…' : 'Test the wake now'}
        </button>
        {status?.room_lights && (
          <button
            onClick={() => runTest(true)}
            disabled={testing || disabled}
            className="text-xs px-3 py-2 rounded-lg font-medium bg-surface-card text-gray-200 border border-surface-border disabled:opacity-50"
          >
            Test the sunrise only
          </button>
        )}
      </div>
      {testMsg && <p className="text-[11px] text-gray-400">{testMsg}</p>}
    </div>
  );
}
