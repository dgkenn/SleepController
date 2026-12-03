'use client';

import useSWR from 'swr';
import { fetcher } from '@/lib/api';

interface Effect {
  outcome: string;
  label: string;
  unit: string;
  with: number;
  without: number;
  diff: number;
  p: number;
  worse: boolean;
  verdict: 'likely' | 'possible' | 'no clear link';
}

interface Factor {
  factor: string;
  label: string;
  with: number;
  without: number;
  effects: Effect[];
  headline: string | null;
}

interface DisruptorsResponse {
  nights: number;
  min_each: number;
  factors: Factor[];
  not_enough: { factor: string; label: string; with: number; without: number }[];
}

/** What goes with your worse nights: each factor's nights vs the rest, permutation-tested. */
export default function DisruptorsCard() {
  const { data } = useSWR<DisruptorsResponse>('/api/outcomes/disruptors', fetcher, { refreshInterval: 0 });
  if (!data) return null;
  const shown = data.factors
    .map((f) => ({ f, e: f.effects.filter((e) => e.verdict !== 'no clear link').sort((a, b) => a.p - b.p) }))
    .filter((x) => x.e.length > 0);

  return (
    <div className="bg-surface-card rounded-2xl p-4 border border-surface-border space-y-3">
      <div>
        <p className="text-sm font-semibold text-white">What disrupts your sleep</p>
        <p className="text-xs text-gray-500">
          Nights with each factor vs nights without, over {data.nights} nights the Watch measured.
        </p>
      </div>
      {shown.length === 0 ? (
        <p className="text-xs text-gray-400">
          Nothing stands out yet. Tick the &ldquo;Anything last night?&rdquo; chips in the morning
          check-in so each factor gets {data.min_each}+ nights on each side.
        </p>
      ) : (
        <ul className="space-y-2">
          {shown.slice(0, 6).map(({ f, e }) => (
            <li key={f.factor} className="text-xs">
              <p className="text-gray-200 font-medium">
                {f.label} <span className="text-gray-500 font-normal">({f.with} nights)</span>
              </p>
              {e.slice(0, 2).map((x) => (
                <p key={x.outcome} className={x.worse ? 'text-warning' : 'text-brand'}>
                  {x.label}: {x.with}{x.unit} vs {x.without}{x.unit} · {x.verdict}
                </p>
              ))}
            </li>
          ))}
        </ul>
      )}
      {data.not_enough.length > 0 && (
        <p className="text-[11px] text-gray-600">
          Not enough nights yet: {data.not_enough.map((n) => n.label.toLowerCase()).join(', ')}.
        </p>
      )}
      <p className="text-[10px] text-gray-600">Associations, not proof: a factor can travel with the real cause.</p>
    </div>
  );
}
