'use client';

import { dialToF, fToLevel, formatDial, levelToDial } from '@/lib/dial';

interface TempStepperProps {
  /** Target water temperature in °F (what the API takes). Shown on the Eight Sleep dial. */
  value: number;
  onChange: (valueF: number) => void;
  min?: number;
  max?: number;
  disabled?: boolean;
}

/** The manual temperature on the Eight Sleep dial (-10 ... +10): +/- move ONE dial step, the
 *  slider moves in half steps. The API still takes °F (water), shown small underneath. */
export default function TempStepper({
  value,
  onChange,
  min = 55,
  max = 110, // the Pod's range (the daemon clamps to 55-110F; the API refuses outside it)
  disabled = false,
}: TempStepperProps) {
  const dial = levelToDial(fToLevel(value));
  const minDial = levelToDial(fToLevel(min));
  const maxDial = levelToDial(fToLevel(max));

  const setDial = (d: number) => {
    const clamped = Math.max(minDial, Math.min(maxDial, Math.round(d * 10) / 10));
    onChange(Math.round(dialToF(clamped) * 10) / 10);
  };

  const pct = Math.min(100, Math.max(0, ((dial - minDial) / (maxDial - minDial)) * 100));
  const isWarm = dial > 0;

  return (
    <div className="space-y-4">
      <div className="flex items-center justify-center">
        <div className="relative">
          <svg viewBox="0 0 200 120" className="w-48 h-28">
            <path
              d="M 20 100 A 80 80 0 0 1 180 100"
              fill="none"
              stroke="#2a2a3a"
              strokeWidth="12"
              strokeLinecap="round"
            />
            <path
              d="M 20 100 A 80 80 0 0 1 180 100"
              fill="none"
              stroke={isWarm ? '#f97316' : '#60a5fa'}
              strokeWidth="12"
              strokeLinecap="round"
              strokeDasharray={`${(pct / 100) * 251.3} 251.3`}
              className="transition-all duration-300"
            />
          </svg>
          <div className="absolute inset-0 flex items-center justify-center pt-6">
            <div className="text-center">
              <span className="text-4xl font-bold text-white tabular-nums">{formatDial(dial)}</span>
              <p className="text-[11px] text-gray-500 tabular-nums">{value.toFixed(1)}°F water</p>
            </div>
          </div>
        </div>
      </div>

      <div className="flex items-center justify-center gap-8">
        <button
          onClick={() => setDial(Math.round(dial) - 1)}
          disabled={disabled || dial <= minDial}
          className="w-20 h-16 rounded-2xl bg-[#2a7aff] text-white font-semibold
            flex flex-col items-center justify-center leading-tight active:scale-90 transition-all duration-100
            disabled:opacity-30 disabled:cursor-not-allowed"
          aria-label="Colder"
        >
          <span className="text-2xl" aria-hidden>↓</span>
          <span className="text-xs">Colder</span>
        </button>

        <div className="text-center">
          <span className="text-xs text-gray-500">
            {formatDial(minDial)} … {formatDial(maxDial)}
          </span>
        </div>

        <button
          onClick={() => setDial(Math.round(dial) + 1)}
          disabled={disabled || dial >= maxDial}
          className="w-20 h-16 rounded-2xl bg-[#ff3b30] text-white font-semibold
            flex flex-col items-center justify-center leading-tight active:scale-90 transition-all duration-100
            disabled:opacity-30 disabled:cursor-not-allowed"
          aria-label="Hotter"
        >
          <span className="text-2xl" aria-hidden>↑</span>
          <span className="text-xs">Hotter</span>
        </button>
      </div>

      <div className="px-2">
        <input
          type="range"
          min={minDial}
          max={maxDial}
          step={0.5}
          value={dial}
          disabled={disabled}
          onChange={(e) => {
            const v = parseFloat(e.target.value);
            if (Number.isFinite(v)) setDial(v);
          }}
          className="w-full h-2 accent-brand disabled:opacity-30"
          aria-label="Temperature dial"
        />
        <div className="flex justify-between text-xs text-gray-600 mt-1">
          <span>{formatDial(minDial)} cool</span>
          <span>warm {formatDial(maxDial)}</span>
        </div>
      </div>
    </div>
  );
}
