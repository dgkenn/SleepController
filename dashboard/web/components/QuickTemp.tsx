'use client';

import { useState, useEffect, useRef } from 'react';
import { api, type BedNow, type CurveStatus, type RoomInfo } from '@/lib/api';
import BedNowLine from '@/components/BedNowLine';
import { fToLevel, formatDial, levelToDial, levelToF, stepDeltaF } from '@/lib/dial';

interface QuickTempProps {
  targetF: number | null;
  powerOn: boolean;
  /** Auto during a night: a tap is held for an hour, then Autopilot resumes. */
  heldHint?: boolean;
  /** Where the bed is now and where it is heading (shown under the dial). */
  bed?: BedNow | null;
  /** The bedroom temperature and the bed's compensation for it. */
  room?: RoomInfo | null;
  /** Simple mode on the bed (a change holds for the rest of the night). */
  simple?: boolean;
  /** No live heart rate: following the learned curve. */
  curve?: CurveStatus | null;
}

/** Realtime bed control on the Home screen, on the Eight Sleep dial (-10 ... +10). Each +/-
 *  is ONE dial step (ten Pod levels), like the Eight Sleep app; the daemon applies it within
 *  ~1 s and the value reconciles with the live status stream. °F (the water) is shown small. */
export default function QuickTemp({ targetF, powerOn, heldHint = false, bed, room, simple = false, curve }: QuickTempProps) {
  const [optimisticLevel, setOptimisticLevel] = useState<number | null>(null);
  const [busy, setBusy] = useState(false);

  // The level the bed is heading to: the Pod's accepted level, else our target in levels.
  const liveLevel =
    bed?.heading_level ?? (targetF != null && Number.isFinite(targetF) ? fToLevel(targetF) : null);

  useEffect(() => {
    setOptimisticLevel(null);
  }, [liveLevel]);

  const level = optimisticLevel ?? liveLevel;

  // Phantom touches: 2026-12-05 a phone left on the bed sent seven "+" in 12 s. After two
  // quick taps the buttons pause for a few seconds; a deliberate third tap still works then.
  const tapTimes = useRef<number[]>([]);
  const [paused, setPaused] = useState(false);

  const step = async (steps: number) => {
    if (!powerOn || paused) return;
    const nowMs = Date.now();
    tapTimes.current = tapTimes.current.filter((t) => nowMs - t < 6000).concat(nowMs);
    if (tapTimes.current.length >= 2) {
      setPaused(true);
      setTimeout(() => {
        tapTimes.current = [];
        setPaused(false);
      }, 4000);
    }
    const from = level ?? -40;
    const delta = stepDeltaF(from, steps);
    if (Math.abs(delta) < 0.01) return;
    setOptimisticLevel(Math.max(-100, Math.min(100, from + steps * 10)));
    setBusy(true);
    try {
      await api.nudgeTemp(Math.max(-20, Math.min(20, Math.round(delta * 100) / 100)));
    } catch {
      setOptimisticLevel(null);
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="bg-surface-card rounded-2xl p-4 border border-surface-border">
      <div className="flex items-center justify-between mb-3">
        <p className="text-xs text-gray-500 uppercase tracking-wider">Bed</p>
      </div>
      <div className="flex items-center justify-between gap-4">
        <button
          onClick={() => step(-1)}
          disabled={!powerOn || busy || paused}
          className="w-20 h-14 rounded-2xl bg-[#2a7aff] text-white font-semibold flex flex-col items-center justify-center leading-tight active:scale-90 transition disabled:opacity-30"
          aria-label="Colder"
        >
          <span className="text-xl" aria-hidden>↓</span>
          <span className="text-xs">Colder</span>
        </button>
        <div className="text-center">
          <span className="text-4xl font-bold text-white tabular-nums">
            {powerOn && level != null ? formatDial(levelToDial(level)) : '--'}
          </span>
          <p className="text-[11px] text-gray-600 mt-0.5 tabular-nums">
            {powerOn
              ? level != null
                ? `${levelToF(level).toFixed(1)}°F water`
                : 'target'
              : 'bed off'}
          </p>
        </div>
        <button
          onClick={() => step(1)}
          disabled={!powerOn || busy || paused}
          className="w-20 h-14 rounded-2xl bg-[#ff3b30] text-white font-semibold flex flex-col items-center justify-center leading-tight active:scale-90 transition disabled:opacity-30"
          aria-label="Hotter"
        >
          <span className="text-xl" aria-hidden>↑</span>
          <span className="text-xs">Hotter</span>
        </button>
      </div>
      {paused && (
        <p className="text-[11px] text-gray-500 text-center mt-2">
          Two quick taps — pausing a moment so a pocket or pillow can&apos;t keep turning it up.
        </p>
      )}
      <BedNowLine bed={bed} room={room} powerOn={powerOn} />
      {curve?.active && powerOn && (
        <p className="text-[11px] text-gray-500 text-center mt-2">
          No live heart rate — following your learned curve
          {curve.onset_assumed
            ? ` (asleep assumed ${curve.onset_assumed.slice(11, 16)})`
            : ''}
          .
        </p>
      )}
      {heldHint && powerOn && (
        <p className="text-[11px] text-gray-600 text-center mt-2">
          {simple
            ? 'Simple mode: a change holds for the rest of the night, and the bed learns it.'
            : 'A change holds for an hour, then Autopilot takes over again (and learns from it).'}
        </p>
      )}
    </div>
  );
}
