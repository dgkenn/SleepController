'use client';

import { useEffect, useState } from 'react';
import { api, type WakeAlert } from '@/lib/api';

/** While the wake rings (bed vibration, lights, phone) or sits on snooze: one big Snooze button
 *  and "I'm awake". Snooze stops the vibration, turns the lights off and quiets the phone, then
 *  all of it starts again after the snooze. */
export default function SnoozeBar({
  alert,
  onChanged,
}: {
  alert?: WakeAlert | null;
  onChanged?: () => void;
}) {
  const [busy, setBusy] = useState<string | null>(null);
  const [msg, setMsg] = useState<string | null>(null);
  const [snoozedLocal, setSnoozedLocal] = useState<string | null>(null);
  const [, tick] = useState(0);

  const until = alert?.snoozed_until ?? snoozedLocal;
  useEffect(() => {
    if (!until) return;
    const id = setInterval(() => tick((n) => n + 1), 15000);
    return () => clearInterval(id);
  }, [until]);
  useEffect(() => {
    if (alert?.ringing) setSnoozedLocal(null);
  }, [alert?.ringing]);

  if (!alert || (!alert.ringing && !until)) return null;
  const mins = alert.snooze_min || 9;

  const snooze = async () => {
    setBusy('snooze');
    try {
      await api.snooze(mins);
      const t = new Date(Date.now() + mins * 60000);
      setSnoozedLocal(t.toISOString());
      setMsg(null);
      onChanged?.();
    } catch {
      setMsg("Couldn't reach the bed's computer.");
    } finally {
      setBusy(null);
    }
  };

  const awake = async () => {
    setBusy('awake');
    try {
      await api.wakeUp();
      setSnoozedLocal(null);
      setMsg('Good morning.');
      onChanged?.();
    } catch {
      setMsg("Couldn't reach the bed's computer.");
    } finally {
      setBusy(null);
    }
  };

  let label = 'Time to get up';
  if (until) {
    const left = Math.max(0, Math.ceil((new Date(until).getTime() - Date.now()) / 60000));
    const at = new Date(until).toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' });
    label = `Snoozed until ${at} · ${left} min`;
  }

  return (
    <div className="bg-surface-card rounded-2xl p-4 border border-brand/40 space-y-3">
      <div className="flex items-baseline justify-between">
        <p className="text-sm font-semibold text-gray-100">{label}</p>
        {alert.snooze_count > 0 && (
          <p className="text-[11px] text-gray-500 tabular-nums">snoozed {alert.snooze_count}×</p>
        )}
      </div>
      <div className="grid grid-cols-2 gap-2">
        <button
          onClick={snooze}
          disabled={!!busy}
          className="py-4 rounded-xl bg-surface-raised border border-surface-border text-gray-100 font-semibold active:scale-[0.98] transition disabled:opacity-50"
        >
          {until ? `Snooze again (${mins})` : `Snooze ${mins} min`}
        </button>
        <button
          onClick={awake}
          disabled={!!busy}
          className="py-4 rounded-xl bg-brand text-surface font-semibold active:scale-[0.98] transition disabled:opacity-50"
        >
          ☀️ I&apos;m awake
        </button>
      </div>
      <p className="text-[11px] text-gray-500 leading-relaxed">
        Snooze stops the bed vibrating, turns the lights off and quiets your phone, then wakes you
        again.
      </p>
      {msg && <p className="text-[11px] text-gray-500">{msg}</p>}
    </div>
  );
}
