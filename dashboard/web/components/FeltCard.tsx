'use client';

import useSWR from 'swr';
import { fetcher } from '@/lib/api';

interface FeltMeasure {
  measure: string;
  label: string;
  rho: number;
  nights: number;
  strength: 'unclear' | 'weak' | 'moderate' | 'strong';
  as_expected: boolean;
}

interface FeltResponse {
  rated_nights: number;
  rated_with_measurements: number;
  min_rated: number;
  status: 'collecting' | 'ready';
  measures: FeltMeasure[];
  awakenings_remembered_vs_measured?: { nights: number; remembered_mean: number; measured_mean: number };
}

/** Which measured outcomes follow the morning "how rested" rating. */
export default function FeltCard() {
  const { data } = useSWR<FeltResponse>('/api/outcomes/felt', fetcher, { refreshInterval: 0 });
  if (!data) return null;
  const clear = data.measures.filter((m) => m.strength !== 'unclear');
  const avm = data.awakenings_remembered_vs_measured;

  return (
    <div className="bg-surface-card rounded-2xl p-4 border border-surface-border space-y-3">
      <div>
        <p className="text-sm font-semibold text-white">What matches how you feel</p>
        <p className="text-xs text-gray-500">
          Which measurements follow your morning &ldquo;how rested&rdquo; rating.
        </p>
      </div>

      {data.status === 'collecting' ? (
        <p className="text-xs text-gray-400">
          {data.rated_with_measurements} of {data.min_rated} rated nights so far. Rate each morning
          on Home (three taps) and this fills in.
        </p>
      ) : clear.length === 0 ? (
        <p className="text-xs text-gray-400">
          Over {data.rated_with_measurements} rated nights, nothing measured clearly follows how
          rested you feel yet.
        </p>
      ) : (
        <ul className="space-y-1.5">
          {clear.slice(0, 5).map((m) => (
            <li key={m.measure} className="flex items-center justify-between text-xs">
              <span className="text-gray-300">{m.label}</span>
              <span className={m.as_expected ? 'text-brand' : 'text-warning'}>
                {m.strength} · {m.rho > 0 ? 'more = more rested' : 'more = less rested'}
              </span>
            </li>
          ))}
        </ul>
      )}

      {avm && (
        <p className="text-[11px] text-gray-500">
          Wake-ups you remember: {avm.remembered_mean} a night; the Watch counted {avm.measured_mean}
          {' '}({avm.nights} nights).
        </p>
      )}
    </div>
  );
}
