'use client';

import { useState, useEffect } from 'react';
import AuthGuard from '@/components/AuthGuard';
import BottomNav from '@/components/BottomNav';
import NightCard from '@/components/NightCard';
import NoteEditor from '@/components/NoteEditor';
import MetricChart from '@/components/MetricChart';
import useSWR from 'swr';
import Link from 'next/link';
import { NightSummary, NightSample, Note, Intervention, fetcher, api } from '@/lib/api';

function DataContent() {
  const today = new Date().toISOString().slice(0, 10);
  const [selectedDate, setSelectedDate] = useState(today);

  const { data: nights } = useSWR<NightSummary[]>('/api/nights?limit=30', fetcher, {
    refreshInterval: 60000,
  });

  const { data: samples } = useSWR<NightSample[]>(
    selectedDate ? `/api/nights/${selectedDate}/samples` : null,
    fetcher
  );

  const { data: interventions } = useSWR<Intervention[]>(
    '/api/interventions?limit=500',
    fetcher
  );

  const [note, setNote] = useState<string>('');

  useEffect(() => {
    api.notes(selectedDate).then((notes: Note[]) => {
      setNote(notes[0]?.text ?? '');
    }).catch(() => setNote(''));
  }, [selectedDate]);

  // Newest first; the page opens on the latest recorded night, not on today's (empty) date.
  const sorted = [...(nights ?? [])].sort((a, b) => (a.date < b.date ? 1 : -1));
  const latest = sorted[0]?.date;
  useEffect(() => {
    if (latest && selectedDate === today) setSelectedDate(latest);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [latest]);
  const lastNight = sorted.find((n) => n.date === selectedDate) ?? null;
  const [allInterventions, setAllInterventions] = useState(false);
  // Only the changes made during the night on screen (a night runs noon to noon). The API
  // returns the oldest rows first, so the card used to show September with bare times.
  const nightOf = (ts: string) => {
    const d = new Date(new Date(ts).getTime() - 12 * 3600 * 1000);
    return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
  };
  const nightChanges = (interventions ?? [])
    .filter((iv) => iv.ts && nightOf(iv.ts) === selectedDate)
    .sort((a, b) => ((a.ts ?? '') < (b.ts ?? '') ? -1 : 1));
  const displayDate = selectedDate;

  // Format samples for chart
  const chartData = (samples ?? []).map((s) => ({
    ts: new Date(s.ts).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }),
    hr: s.heart_rate,
    bed: s.bed_temp_f,
    hrv: s.hrv,
  }));

  // HR/HRV can be missing when neither the Pod nor the watch reported them -- bed temp always
  // comes from the thermal side and is unaffected. Don't let an all-null series render as a flat
  // "0" line.
  const hasHr = chartData.some((d) => d.hr != null);
  const hasHrv = chartData.some((d) => d.hrv != null);
  const NO_PHYSIOLOGY_MSG =
    "No HR/HRV/stage data — the Pod or the watch didn't report it for this period.";

  return (
    <div className="flex flex-col min-h-screen">
      <div className="flex-1 overflow-y-auto pb-24">
        <div className="px-4 pt-14 pb-4">
          <div className="flex items-center justify-between">
            <h1 className="text-xl font-bold text-white mb-1">Sleep Data</h1>
            <Link href="/analytics" className="text-xs text-brand font-medium min-h-[44px] flex items-center">
              Trends →
            </Link>
          </div>
        </div>

        <div className="px-4 space-y-4">
          {/* Date selector */}
          <div className="flex items-center gap-2">
            <label className="text-sm text-gray-400">Date:</label>
            <input
              type="date"
              value={selectedDate}
              max={today}
              onChange={(e) => setSelectedDate(e.target.value)}
              className="
                bg-surface-card border border-surface-border rounded-xl
                px-3 py-2 text-white text-sm
                focus:outline-none focus:border-brand min-h-[44px]
              "
            />
          </div>

          {/* Last night summary */}
          {lastNight ? (
            <NightCard night={lastNight} />
          ) : (
            <div className="bg-surface-card rounded-2xl p-4 border border-surface-border text-center text-gray-500 text-sm">
              No summary for this night
            </div>
          )}

          {/* The night's curves: shown when there is something to draw */}
          {(hasHr || chartData.some((d) => d.bed != null)) && (
            <div className="bg-surface-card rounded-2xl p-4 border border-surface-border">
              <p className="text-xs text-gray-500 uppercase tracking-wider mb-3">
                {hasHr ? 'Heart rate & bed temperature' : 'Bed temperature'}
              </p>
              <MetricChart
                data={chartData}
                xKey="ts"
                lines={
                  hasHr
                    ? [
                        { key: 'hr', label: 'HR (bpm)', color: '#ef4444' },
                        { key: 'bed', label: 'Bed Temp °F', color: '#60a5fa' },
                      ]
                    : [{ key: 'bed', label: 'Bed Temp °F', color: '#60a5fa' }]
                }
                yFormatter={(v) => v.toFixed(0)}
                height={200}
              />
            </div>
          )}

          {hasHrv && (
            <div className="bg-surface-card rounded-2xl p-4 border border-surface-border">
              <p className="text-xs text-gray-500 uppercase tracking-wider mb-3">HRV (ms)</p>
              <MetricChart
                data={chartData}
                xKey="ts"
                lines={[{ key: 'hrv', label: 'HRV (ms)', color: '#22c55e' }]}
                yFormatter={(v) => `${v.toFixed(0)}ms`}
                height={160}
              />
            </div>
          )}

          {!hasHr && !chartData.some((d) => d.bed != null) && (
            <p className="text-xs text-gray-600 text-center">No heart-rate or bed data recorded for this night.</p>
          )}

          {/* Interventions */}
          {nightChanges.length > 0 && (
          <div className="bg-surface-card rounded-2xl p-4 border border-surface-border">
            <p className="text-xs text-gray-500 uppercase tracking-wider mb-3">
              What the bed did that night
            </p>
            {(
              <div className="divide-y divide-surface-border">
                {nightChanges.slice(0, allInterventions ? 500 : 5).map((iv, i) => (
                  <div key={i} className="py-2.5 flex items-center justify-between gap-3">
                    <div className="min-w-0">
                      <p className="text-sm font-medium text-white capitalize">
                        {iv.action}{' '}
                        {iv.magnitude_f ? (
                          <span className="text-gray-400 font-normal">
                            {Math.abs(iv.magnitude_f).toFixed(1)}°F
                          </span>
                        ) : null}
                      </p>
                      <p className="text-xs text-gray-500 truncate">{iv.reason}</p>
                    </div>
                    <div className="text-right text-xs shrink-0">
                      <p className="text-gray-400">
                        {iv.ts
                          ? new Date(iv.ts).toLocaleTimeString([], {
                              hour: '2-digit',
                              minute: '2-digit',
                            })
                          : ''}
                      </p>
                      <p className="text-gray-600">{iv.state}</p>
                    </div>
                  </div>
                ))}
              </div>
            )}
            {nightChanges.length > 5 && (
              <button
                onClick={() => setAllInterventions((v) => !v)}
                className="mt-2 text-xs text-brand"
              >
                {allInterventions ? 'Show fewer' : `Show all ${nightChanges.length}`}
              </button>
            )}
          </div>
          )}

          {/* Night history */}
          <div>
            <p className="text-xs text-gray-500 uppercase tracking-wider mb-3 px-0">
              Night History
            </p>
            <div className="space-y-2">
              {sorted.filter((n) => n.date !== selectedDate).slice(0, 10).map((n) => (
                <button
                  key={n.date}
                  onClick={() => setSelectedDate(n.date)}
                  className="w-full text-left"
                >
                  <NightCard night={n} compact />
                </button>
              ))}
            </div>
          </div>

          {/* Note editor */}
          <NoteEditor date={displayDate} initialText={note} />
        </div>
      </div>

      <BottomNav />
    </div>
  );
}

export default function DataPage() {
  return (
    <AuthGuard>
      <DataContent />
    </AuthGuard>
  );
}
