'use client';

import { useState } from 'react';
import AuthGuard from '@/components/AuthGuard';
import BottomNav from '@/components/BottomNav';
import StateBadge from '@/components/StateBadge';
import StatusHero from '@/components/StatusHero';
import HealthBanner from '@/components/HealthBanner';
import ArmbandCard from '@/components/ArmbandCard';
import SnoozeBar from '@/components/SnoozeBar';
import AlertBanner from '@/components/AlertBanner';
import EmergencyStop from '@/components/EmergencyStop';
import QuickTemp from '@/components/QuickTemp';
import BedtimePanel from '@/components/BedtimePanel';
import CheckInCard from '@/components/CheckInCard';
import ReadinessCard from '@/components/ReadinessCard';
import ShiftCard from '@/components/ShiftCard';
import CircadianCard from '@/components/CircadianCard';
import Disclosure from '@/components/Disclosure';
import { useStatusStream } from '@/lib/useStatusStream';
import useSWR from 'swr';
import { CheckInStatus, fetcher } from '@/lib/api';
import { fmtDuration } from '@/lib/format';

function HomeContent() {
  const { data, error } = useStatusStream();
  const { data: checkin, mutate: mutateCheckin } = useSWR<CheckInStatus>(
    '/api/checkin/status', fetcher, { refreshInterval: 60000 }
  );
  const [alerts, setAlerts] = useState(data?.alerts ?? []);
  // The check-in just saved on this visit. Saving makes the check-in no longer due, which used
  // to unmount the card the instant it was saved, so its confirmation never showed. It stays
  // until the user leaves the page.
  const [checkinSaved, setCheckinSaved] = useState<{ date: string | null } | null>(null);

  // Sync alerts when data changes
  const currentAlerts = data?.alerts ?? alerts;
  // Bedtime: the evening and night, or any time a night is running. Home then shows the night
  // at a glance and the +/-, and the daytime cards step aside.
  const hour = new Date().getHours();
  const nightState = ['induction', 'maintenance', 'wake_recovery', 'wake_window'].includes(
    String(data?.state ?? '').toLowerCase()
  );
  const bedtime = nightState || hour >= 20 || hour < 6;

  const handleAck = (id: string) => {
    setAlerts((prev) => prev.filter((a) => a.id !== id));
  };

  if (error && !data) {
    return (
      <div className="flex flex-col items-center justify-center flex-1 gap-4 text-center px-6">
        <svg className="w-12 h-12 text-danger" viewBox="0 0 24 24" fill="currentColor">
          <path d="M12 2C6.48 2 2 6.48 2 12s4.48 10 10 10 10-4.48 10-10S17.52 2 12 2zm1 15h-2v-2h2v2zm0-4h-2V7h2v6z" />
        </svg>
        <div>
          <p className="text-lg font-semibold text-white">Cannot reach controller</p>
          <p className="text-sm text-gray-500 mt-1">Check that the backend is running</p>
        </div>
      </div>
    );
  }

  if (!data) {
    return (
      <div className="flex items-center justify-center flex-1">
        <div className="w-8 h-8 border-2 border-brand border-t-transparent rounded-full animate-spin" />
      </div>
    );
  }

  return (
    <div className="flex flex-col min-h-screen">
      <div className="flex-1 overflow-y-auto pb-24">
        {/* Header */}
        <div className="px-4 pt-14 pb-4 space-y-3">
          <h1 className="text-xl font-bold text-white">Status</h1>
          <StateBadge state={data.state} mode={data.mode} stale={data.stale} />
        </div>

        <div className="px-4 space-y-4">
          {/* Unmissable fused health verdict (daemon-alive + stale + device-online -- not just
              SSE transport like the Live/Polling dot above). Above everything else: a half-asleep
              user should see "is it working" before any coaching content. */}
          <HealthBanner />

          {/* A ringing wake: Snooze / I'm awake, first thing on the screen */}
          <SnoozeBar alert={data.wake_alert} />

          {/* The armband, only while it is being worn (always on Admin) */}
          <ArmbandCard />

          {/* Alerts */}
          {currentAlerts.length > 0 && (
            <AlertBanner alerts={currentAlerts} onAck={handleAck} />
          )}

          {bedtime ? (
            <BedtimePanel data={data} />
          ) : (
            /* Hero temps + armed wake alarm — "what's my bed doing + when's my alarm" */
            <StatusHero data={data} />
          )}

          {/* Realtime temperature control */}
          <QuickTemp
            targetF={data.target_temp_f}
            powerOn={data.power_on ?? true}
            bed={data.bed_now}
            room={data.room}
            simple={data.simple_control}
            curve={data.curve}
            heldHint={data.mode === 'auto' && !['idle', 'off', 'stopped'].includes(String(data.state).toLowerCase())}
          />

          {/* Last night summary -- the one number you want first thing */}
          {!bedtime && data.last_night && (
            <div className="bg-surface-card rounded-2xl p-4 border border-surface-border">
              <div className="flex items-center justify-between mb-3">
                <h2 className="text-sm font-semibold text-gray-400 uppercase tracking-wider">
                  Last Night
                </h2>
                {data.last_night.perfect_sleep && (
                  <div className="flex items-center gap-2" title={data.last_night.perfect_sleep.rationale}>
                    <span className="text-[10px] text-gray-500 uppercase">Perfect Sleep</span>
                    <span
                      className={`text-sm font-bold tabular-nums ${
                        data.last_night.perfect_sleep.score >= 80
                          ? 'text-success'
                          : data.last_night.perfect_sleep.score >= 60
                            ? 'text-warning'
                            : 'text-danger'
                      }`}
                    >
                      {data.last_night.perfect_sleep.score.toFixed(0)}
                      <span className="text-gray-600 text-xs font-normal">/100</span>
                    </span>
                  </div>
                )}
              </div>
              <div className="grid grid-cols-3 gap-3 text-center">
                {[
                  {
                    label: 'Sleep',
                    value: fmtDuration(data.last_night.total_sleep_min),
                  },
                  {
                    label: 'Efficiency',
                    value:
                      data.last_night.sleep_efficiency != null
                        ? `${(data.last_night.sleep_efficiency * 100).toFixed(0)}%`
                        : '—',
                  },
                  {
                    label: 'Awakenings',
                    value: data.last_night.wake_events != null ? String(data.last_night.wake_events) : '—',
                  },
                ].map((s) => (
                  <div key={s.label}>
                    <p className="text-xs text-gray-500">{s.label}</p>
                    <p className="text-lg font-bold text-white">{s.value}</p>
                  </div>
                ))}
              </div>
            </div>
          )}

          {/* Wake-up exit survey (shown when a check-in is due). Below the summary, not above
              it: a 20-second form is a lot to put between a half-awake person and "how did I
              sleep", and it only appears on mornings anyway. */}
          {!bedtime && (checkin?.due || checkinSaved) && (
            <Disclosure
              title="How did you sleep?"
              summary={checkinSaved ? 'saved' : '20-second check-in'}
              storageKey="home-checkin"
            >
              <CheckInCard
                date={checkinSaved ? checkinSaved.date : checkin?.date ?? null}
                onDone={() => {
                  setCheckinSaved({ date: checkin?.date ?? null });
                  mutateCheckin();
                }}
              />
            </Disclosure>
          )}

          {/* Planning -- readiness, shift debt, circadian. Three tall cards of guidance that
              used to sit above the summary and make Home three screens long. Collapsed by
              default; the section remembers if you open it. */}
          {!bedtime && (
            <Disclosure title="Today's plan" summary="readiness · shift · circadian" storageKey="home-plan">
              <ReadinessCard />
              <ShiftCard />
              <CircadianCard />
            </Disclosure>
          )}

          {/* Reset (two taps): small here; the full controls are on Tonight */}
          <EmergencyStop compact />
        </div>
      </div>

      <BottomNav />
    </div>
  );
}

export default function HomePage() {
  return (
    <AuthGuard>
      <HomeContent />
    </AuthGuard>
  );
}
