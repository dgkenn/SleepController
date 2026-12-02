'use client';

import { useState } from 'react';
import { api, SmartWakeStatus } from '@/lib/api';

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
  const [testing, setTesting] = useState(false);
  const runTest = async () => {
    setTesting(true);
    try {
      await api.wakeTest();
      setTestMsg('Sent: lights and lamp on now, the bed vibrates in about a minute and stops a couple of minutes later.');
    } catch {
      setTestMsg('Could not reach the computer that runs the bed.');
    } finally {
      setTesting(false);
    }
  };
  const fmt = (iso?: string | null) =>
    iso ? new Date(iso).toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' }) : '';
  const win = windowMin > 0 ? windowMin : 30;
  const [hh, mm] = value.split(':').map((x) => parseInt(x, 10));
  const startMin = (((hh * 60 + mm - win) % 1440) + 1440) % 1440;
  const clock = (m: number) =>
    `${Math.floor(m / 60) % 12 || 12}:${String(m % 60).padStart(2, '0')}${m < 720 ? ' am' : ' pm'}`;
  const windowStart = clock(startMin);
  const windowEnd = Number.isNaN(hh) ? value : clock(hh * 60 + mm);
  const steps: { on: boolean; label: string }[] = [
    { on: vibration > 0 && (status?.vibration ?? true), label: 'Bed vibration (starts gentle, builds)' },
    { on: !!status?.lamp, label: 'Therapy lamp' },
    { on: !!status?.room_lights, label: 'All room lights to full (Hue)' },
  ];
  return (
    <div className="bg-surface-raised rounded-2xl p-4 space-y-4">
      <div className="flex items-center justify-between">
        <h3 className="text-sm font-semibold text-gray-400 uppercase tracking-wider">
          Smart Wake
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
              onClick={() => onChange(value, windowMin, vibration, n.value)}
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
            value={value}
            disabled={disabled}
            onChange={(e) => onChange(e.target.value, windowMin, vibration, nightType)}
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
            onChange={(e) => onChange(value, parseInt(e.target.value), vibration, nightType)}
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
              onClick={() => onChange(value, windowMin, o.value, nightType)}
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

      <p className="text-xs text-gray-600 leading-relaxed">
        {windowMin > 0 ? (
          <>
            Wakes you at your lightest sleep between <b className="text-gray-400">{windowStart}</b> and{' '}
            <b className="text-gray-400">{windowEnd}</b>; if you stay in deep sleep, at {windowEnd}.
          </>
        ) : (
          <>
            Wakes you at your lightest sleep in a window chosen for tonight before {value} (wider when
            you’re rested, narrower on short nights or in sleep debt).
          </>
        )}{' '}
        The bed warms toward it. Alarms set in the Eight Sleep app are picked up in the evening with a
        30-minute window. Audio stays off.
      </p>

      <div className="space-y-1">
        <p className="text-xs text-gray-500">At the wake moment</p>
        {steps.map((st) => (
          <p key={st.label} className={`text-xs ${st.on ? 'text-gray-300' : 'text-gray-600'}`}>
            {st.on ? '✓' : '○'} {st.label}
            {!st.on && st.label.includes('Hue') && ' — not set up (Room lights card below)'}
            {!st.on && st.label.includes('lamp') && ' — not set up'}
          </p>
        ))}
        {armed && <p className="text-xs text-success">Armed for {windowEnd}.</p>}
        {status?.ringing_since && (
          <p className="text-xs text-amber-400">Vibrating since {fmt(status.ringing_since)}.</p>
        )}
        {status?.last && !status.ringing_since && (
          <p className="text-xs text-gray-500">
            Last wake: {fmt(status.last.fire)}
            {status.last.stage ? ` from ${status.last.stage.toLowerCase()} sleep` : ''} ({status.last.why})
          </p>
        )}
      </div>

      <button
        onClick={runTest}
        disabled={testing || disabled}
        className="text-xs px-3 py-2 rounded-lg font-medium bg-surface-card text-gray-200 border border-surface-border disabled:opacity-50"
      >
        {testing ? 'Sending…' : 'Test the full wake now'}
      </button>
      {testMsg && <p className="text-[11px] text-gray-400">{testMsg}</p>}
    </div>
  );
}
