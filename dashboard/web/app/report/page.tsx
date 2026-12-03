'use client';

import { useState } from 'react';
import useSWR from 'swr';
import Link from 'next/link';
import AuthGuard from '@/components/AuthGuard';
import BottomNav from '@/components/BottomNav';
import { fetcher } from '@/lib/api';

interface Night {
  night: string;
  onset: string;
  final: string;
  total_sleep_min: number;
  sleep_efficiency: number | null;
  waso_min: number;
  awakenings: number;
  awakenings_per_h: number | null;
  deep_min: number;
  rem_min: number;
  hr_min: number | null;
  spo2_n: number;
  spo2_min: number | null;
  spo2_below_90: number;
  resp_mean: number | null;
  breathing_disturbances: number | null;
  hr_jumps_per_h: number | null;
  snore_min: number | null;
  rested?: number;
  groggy?: number;
}

interface DoctorReport {
  generated: string;
  summary: {
    nights: number;
    total_sleep_h: number | null;
    sleep_efficiency_pct: number | null;
    waso_min: number | null;
    awakenings_per_h: number | null;
    deep_min: number | null;
    rem_min: number | null;
    spo2_readings: number;
    spo2_lowest: number | null;
    spo2_nights_below_90: number;
    resp_mean: number | null;
    breathing_disturbances: number | null;
    hr_jumps_per_h: number | null;
    snore_min: number | null;
    snoring_measured: boolean;
    bedtime_mean: string | null;
    bedtime_sd_min: number | null;
    wake_mean: string | null;
    wake_sd_min: number | null;
    rested: number | null;
  };
  nights: Night[];
  stands_out: string[];
  not_measured: string[];
  caveats: string[];
}

const dash = (v: number | null | undefined, unit = '', digits = 0) =>
  v === null || v === undefined ? '—' : `${v.toFixed(digits)}${unit}`;

const clock = (iso: string) => iso.slice(11, 16);

function Stat({ label, value, hint }: { label: string; value: string; hint?: string }) {
  return (
    <div className="rounded-xl border border-surface-border bg-surface-card p-3 print:border-gray-300 print:bg-white">
      <p className="text-[11px] uppercase tracking-wide text-gray-500">{label}</p>
      <p className="text-lg font-semibold text-white print:text-black">{value}</p>
      {hint && <p className="text-[11px] text-gray-500">{hint}</p>}
    </div>
  );
}

function ReportContent() {
  const [n, setN] = useState(14);
  const { data, error, isLoading } = useSWR<DoctorReport>(`/api/report/doctor?nights=${n}`, fetcher);
  const s = data?.summary;

  return (
    <div className="flex flex-col min-h-screen print:min-h-0 print:bg-white print:text-black">
      <div className="flex-1 overflow-y-auto pb-24 print:pb-0">
        <div className="px-4 pt-14 pb-3 print:pt-2">
          <Link href="/more" className="text-xs text-gray-500 print:hidden">‹ More</Link>
          <h1 className="text-xl font-bold text-white print:text-black">Sleep report for my doctor</h1>
          <p className="text-sm text-gray-500">
            {data ? `Last ${data.summary.nights} nights · Apple Watch + Eight Sleep Pod · made ${data.generated.replace('T', ' ')}` : 'Loading…'}
          </p>
          <div className="flex gap-2 mt-3 print:hidden">
            {[14, 30].map((k) => (
              <button
                key={k}
                onClick={() => setN(k)}
                className={`px-3 py-1.5 rounded-full text-xs border ${n === k ? 'border-brand text-brand' : 'border-surface-border text-gray-400'}`}
              >
                {k} nights
              </button>
            ))}
            <button
              onClick={() => window.print()}
              className="ml-auto px-3 py-1.5 rounded-full text-xs border border-surface-border text-gray-300"
            >
              Print / save PDF
            </button>
          </div>
        </div>

        {error && <p className="px-4 text-sm text-red-400">Couldn&apos;t build the report.</p>}
        {isLoading && <p className="px-4 text-sm text-gray-500">Building the report…</p>}
        {data && s && s.nights === 0 && (
          <p className="px-4 text-sm text-gray-400">
            No nights with Apple Watch sleep yet. The report fills in as the phone sends Health data.
          </p>
        )}

        {data && s && s.nights > 0 && (
          <div className="px-4 space-y-5">
            {data.stands_out.length > 0 && (
              <section className="rounded-2xl border border-amber-500/40 bg-amber-500/10 p-4 print:border-gray-400 print:bg-white">
                <h2 className="text-sm font-semibold text-amber-300 print:text-black mb-1">Worth discussing</h2>
                <ul className="list-disc pl-5 text-sm text-gray-200 print:text-black space-y-1">
                  {data.stands_out.map((x) => <li key={x}>{x}</li>)}
                </ul>
              </section>
            )}

            <section>
              <h2 className="text-sm font-semibold text-gray-300 print:text-black mb-2">Sleep</h2>
              <div className="grid grid-cols-2 sm:grid-cols-4 gap-2">
                <Stat label="Sleep a night" value={dash(s.total_sleep_h, ' h', 1)} />
                <Stat label="Efficiency" value={dash(s.sleep_efficiency_pct, '%')} />
                <Stat label="Awake after onset" value={dash(s.waso_min, ' min')} />
                <Stat label="Awakenings" value={dash(s.awakenings_per_h, '/h', 1)} />
                <Stat label="Deep" value={dash(s.deep_min, ' min')} />
                <Stat label="REM" value={dash(s.rem_min, ' min')} />
                <Stat label="Asleep at" value={s.bedtime_mean ?? '—'} hint={s.bedtime_sd_min != null ? `± ${s.bedtime_sd_min} min` : undefined} />
                <Stat label="Up at" value={s.wake_mean ?? '—'} hint={s.wake_sd_min != null ? `± ${s.wake_sd_min} min` : undefined} />
              </div>
            </section>

            <section>
              <h2 className="text-sm font-semibold text-gray-300 print:text-black mb-2">Breathing</h2>
              <div className="grid grid-cols-2 sm:grid-cols-4 gap-2">
                <Stat label="Lowest SpO₂" value={dash(s.spo2_lowest, '%')} hint={`${s.spo2_readings} readings`} />
                <Stat label="Nights < 90%" value={String(s.spo2_nights_below_90)} />
                <Stat label="Breathing rate" value={dash(s.resp_mean, '/min', 1)} />
                <Stat label="Breathing disturbances" value={dash(s.breathing_disturbances, '/h', 1)} hint="Apple" />
                <Stat label="Heart-rate jumps" value={dash(s.hr_jumps_per_h, '/h', 1)} hint="≥10 bpm surges" />
                <Stat label="Snoring" value={s.snoring_measured ? dash(s.snore_min, ' min') : 'not measured'} />
                <Stat label="Felt rested" value={dash(s.rested, '/10', 1)} />
              </div>
            </section>

            <section>
              <h2 className="text-sm font-semibold text-gray-300 print:text-black mb-2">Night by night</h2>
              <div className="overflow-x-auto rounded-xl border border-surface-border print:border-gray-300">
                <table className="w-full text-xs text-gray-300 print:text-black">
                  <thead className="text-gray-500">
                    <tr className="text-left">
                      {['Night', 'Asleep', 'Up', 'Sleep h', 'WASO', 'Wakes', 'Low SpO₂', '<90', 'Resp', 'BD/h', 'HR jumps/h', 'Rested'].map((h) => (
                        <th key={h} className="px-2 py-2 font-medium whitespace-nowrap">{h}</th>
                      ))}
                    </tr>
                  </thead>
                  <tbody>
                    {data.nights.map((r) => (
                      <tr key={r.night} className="border-t border-surface-border print:border-gray-200">
                        <td className="px-2 py-1.5 whitespace-nowrap">{r.night.slice(5)}</td>
                        <td className="px-2 py-1.5">{clock(r.onset)}</td>
                        <td className="px-2 py-1.5">{clock(r.final)}</td>
                        <td className="px-2 py-1.5">{(r.total_sleep_min / 60).toFixed(1)}</td>
                        <td className="px-2 py-1.5">{r.waso_min.toFixed(0)}</td>
                        <td className="px-2 py-1.5">{r.awakenings}</td>
                        <td className={`px-2 py-1.5 ${r.spo2_below_90 ? 'text-amber-300 print:font-bold print:text-black' : ''}`}>{dash(r.spo2_min)}</td>
                        <td className="px-2 py-1.5">{r.spo2_n ? r.spo2_below_90 : '—'}</td>
                        <td className="px-2 py-1.5">{dash(r.resp_mean, '', 1)}</td>
                        <td className="px-2 py-1.5">{dash(r.breathing_disturbances, '', 1)}</td>
                        <td className="px-2 py-1.5">{dash(r.hr_jumps_per_h, '', 1)}</td>
                        <td className="px-2 py-1.5">{dash(r.rested)}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </section>

            {data.not_measured.length > 0 && (
              <section>
                <h2 className="text-sm font-semibold text-gray-300 print:text-black mb-1">Not measured yet</h2>
                <ul className="list-disc pl-5 text-xs text-gray-400 print:text-black space-y-1">
                  {data.not_measured.map((x) => <li key={x}>{x}</li>)}
                </ul>
              </section>
            )}

            <section>
              <h2 className="text-sm font-semibold text-gray-300 print:text-black mb-1">About these numbers</h2>
              <ul className="list-disc pl-5 text-xs text-gray-500 print:text-black space-y-1">
                {data.caveats.map((x) => <li key={x}>{x}</li>)}
              </ul>
            </section>
          </div>
        )}
      </div>
      <div className="print:hidden">
        <BottomNav />
      </div>
    </div>
  );
}

export default function ReportPage() {
  return (
    <AuthGuard>
      <ReportContent />
    </AuthGuard>
  );
}
