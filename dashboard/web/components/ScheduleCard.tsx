'use client';

import useSWR from 'swr';
import { fetcher } from '@/lib/api';

interface SleepAudit {
  nights: number;
  need_h: number;
  avg_sleep_h?: number;
  debt_h?: number;
  short_nights?: number;
  onset_mean?: string;
  wake_mean?: string;
  onset_sd_min?: number | null;
  wake_sd_min?: number | null;
  sri?: number | null;
  social_jetlag_min?: number | null;
  latency_min?: number;
  findings?: string[];
  tonight?: { wake: string; asleep_by: string; in_bed_by: string; extra_for_debt_min: number; lights_down_by: string; wake_is_usual?: boolean };
  message?: string;
}

/** Tonight's bedtime from the alarm, your measured sleep need/debt and how long you take to
 *  fall asleep; plus how regular your schedule is. All from the Watch's measured sleep. */
export default function ScheduleCard() {
  const { data } = useSWR<SleepAudit>('/api/sleep/audit', fetcher, { refreshInterval: 300000 });
  if (!data || data.nights === 0) return null;
  const t = data.tonight;

  return (
    <div className="bg-surface-card rounded-2xl p-4 border border-surface-border space-y-3">
      <div className="flex items-baseline justify-between">
        <p className="text-sm font-semibold text-white">Your bedtime</p>
        <p className="text-[11px] text-gray-500">last {data.nights} nights, measured by the Watch</p>
      </div>

      {t && (
        <div className="grid grid-cols-3 gap-2 text-center">
          <div className="rounded-xl bg-surface-raised p-2">
            <p className="text-[10px] uppercase text-gray-500">Lights down</p>
            <p className="text-base font-semibold text-white">{t.lights_down_by}</p>
          </div>
          <div className="rounded-xl bg-brand/15 border border-brand/40 p-2">
            <p className="text-[10px] uppercase text-gray-400">In bed</p>
            <p className="text-base font-semibold text-brand">{t.in_bed_by}</p>
          </div>
          <div className="rounded-xl bg-surface-raised p-2">
            <p className="text-[10px] uppercase text-gray-500">{t.wake_is_usual ? 'Usual wake' : 'Alarm'}</p>
            <p className="text-base font-semibold text-white">{t.wake}</p>
          </div>
        </div>
      )}
      {data.message && <p className="text-xs text-gray-400">{data.message}</p>}

      <div className="grid grid-cols-3 gap-2 text-xs">
        <div>
          <p className="text-gray-500">Asleep</p>
          <p className="text-white">{data.avg_sleep_h?.toFixed(1)} h <span className="text-gray-500">/ {data.need_h} h</span></p>
        </div>
        <div>
          <p className="text-gray-500">Sleep debt</p>
          <p className={(data.debt_h ?? 0) >= 3 ? 'text-warning' : 'text-white'}>{data.debt_h} h</p>
        </div>
        <div>
          <p className="text-gray-500">Regularity</p>
          <p className={data.sri != null && data.sri < 70 ? 'text-warning' : 'text-white'}>
            {data.sri != null ? `${Math.round(data.sri)}/100` : '—'}
          </p>
        </div>
      </div>
      <p className="text-[11px] text-gray-500">
        Usually asleep {data.onset_mean}{data.onset_sd_min != null ? ` ± ${data.onset_sd_min} min` : ''}, up{' '}
        {data.wake_mean}{data.wake_sd_min != null ? ` ± ${data.wake_sd_min} min` : ''}
        {data.social_jetlag_min != null ? ` · weekends ${data.social_jetlag_min} min off` : ''}.
      </p>
      {data.findings && data.findings.length > 0 && (
        <ul className="list-disc pl-5 text-xs text-gray-300 space-y-1">
          {data.findings.map((f) => <li key={f}>{f}</li>)}
        </ul>
      )}
    </div>
  );
}
