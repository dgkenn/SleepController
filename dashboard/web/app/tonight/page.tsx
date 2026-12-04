'use client';

import { useState, useEffect, useRef } from 'react';
import AuthGuard from '@/components/AuthGuard';
import BottomNav from '@/components/BottomNav';
import ModeToggle from '@/components/ModeToggle';
import TempStepper from '@/components/TempStepper';
import BedNowLine from '@/components/BedNowLine';
import WakeTimePicker from '@/components/WakeTimePicker';
import PowerControls from '@/components/PowerControls';
import SleepSessionCard from '@/components/SleepSessionCard';
import SleepPlanCard from '@/components/SleepPlanCard';
import WeatherCard from '@/components/WeatherCard';
import PreemptionCard from '@/components/PreemptionCard';
import SafetyGuardrailCard from '@/components/SafetyGuardrailCard';
import GymCard from '@/components/GymCard';
import HueCard from '@/components/HueCard';
import AutopilotCard from '@/components/AutopilotCard';
import ScheduleCard from '@/components/ScheduleCard';
import { stateLabel } from '@/lib/labels';
import { fmtClock12, isValidHHMM } from '@/lib/format';
import WakeLightCard from '@/components/WakeLightCard';
import PhoneAlarmCard from '@/components/PhoneAlarmCard';
import DeviceStatusCard from '@/components/DeviceStatusCard';
import ArmbandCard from '@/components/ArmbandCard';
import Disclosure from '@/components/Disclosure';
import BigButton from '@/components/BigButton';
import EmergencyStop from '@/components/EmergencyStop';
import useSWR from 'swr';
import { TonightResponse, SleepPlan, CBTIAdviceResponse, CBTIDirection, api, fetcher } from '@/lib/api';

// ---------------------------------------------------------------------------
// Advisory CBT-I sleep-window guidance (sleepctl.cbti). PURELY ADVISORY: it never changes
// how the bed is controlled -- it only computes and explains a recommended time-in-bed. Kept
// as a self-contained card (own fetch), matching PreemptionCard/SafetyGuardrailCard/GymCard
// elsewhere on this page.
// ---------------------------------------------------------------------------

function fmtHM(totalMin: number): string {
  const h = Math.floor(totalMin / 60);
  const m = Math.round(totalMin % 60);
  return `${h} h ${m} m`;
}

const CBTI_DIRECTION_META: Record<CBTIDirection, { label: string; color: string }> = {
  compress: { label: 'Compress time-in-bed', color: 'text-warning' },
  expand: { label: 'Expand time-in-bed', color: 'text-success' },
  hold: { label: 'Hold steady', color: 'text-gray-300' },
};

function CBTIAdviceCard() {
  const { data } = useSWR<CBTIAdviceResponse>('/api/cbti/advice', fetcher, {
    refreshInterval: 60000,
  });

  if (!data) return null;
  const dm = CBTI_DIRECTION_META[data.direction];
  const haveEstimate = data.baseline_tib_min != null;
  const changeTxt =
    data.change_min === 0 ? 'no change' : `${data.change_min > 0 ? '+' : ''}${data.change_min} min`;

  return (
    <div className="bg-surface-card rounded-2xl p-4 border border-surface-border space-y-3">
      <div className="flex items-center justify-between">
        <p className="text-xs text-gray-500 uppercase tracking-wider">Sleep-window advice (CBT-I)</p>
        <span className="text-[10px] font-semibold px-2 py-0.5 rounded-full bg-surface-raised border border-surface-border text-gray-400 uppercase">
          Advisory only
        </span>
      </div>

      <p className="text-[11px] text-gray-500 leading-relaxed">
        Sleep-restriction / stimulus-control guidance computed from your recent sleep efficiency.
        It never changes how the bed is controlled — you decide whether to act on it.
      </p>

      <div className="flex items-center justify-between">
        <span className={`text-sm font-semibold ${dm.color}`}>{dm.label}</span>
        <span className="text-xs text-gray-500">{changeTxt}</span>
      </div>

      <div className="grid grid-cols-2 gap-3">
        <div>
          <p className="text-gray-500 text-xs">Recommended time-in-bed</p>
          <p className="text-white font-medium text-sm">
            {haveEstimate ? fmtHM(data.recommended_tib_min) : '—'}
          </p>
        </div>
        <div>
          <p className="text-gray-500 text-xs">Confidence</p>
          <p className="text-white font-medium text-sm">{Math.round(data.confidence * 100)}%</p>
        </div>
      </div>

      {/* Safety notes exist because a safety rule fired (e.g. refused to restrict before an
          on-call shift) -- rendered prominently, never buried below the fold. */}
      {data.safety_notes.length > 0 && (
        <div className="bg-danger/10 border border-danger/30 rounded-xl px-3 py-2 space-y-1.5">
          <p className="text-danger text-xs font-medium">Safety note</p>
          {data.safety_notes.map((n, i) => (
            <p key={i} className="text-[11px] text-danger/90 leading-snug">
              {n}
            </p>
          ))}
        </div>
      )}

      <p className="text-xs text-gray-400 leading-relaxed">{data.rationale}</p>

      {data.tips.length > 0 && (
        <div className="space-y-1.5 pt-1 border-t border-surface-border">
          <p className="text-[10px] text-gray-500 uppercase tracking-wider">Stimulus-control tips</p>
          {data.tips.map((t, i) => (
            <p key={i} className="text-[11px] text-gray-400 leading-snug">
              {t}
            </p>
          ))}
        </div>
      )}

      <p className="text-[10px] text-gray-600">
        Based on {data.eligible_nights} eligible night(s)
        {data.mean_efficiency != null
          ? ` · mean efficiency ${(data.mean_efficiency * 100).toFixed(0)}%`
          : ''}
        {data.upcoming_high_stakes ? ' · upcoming high-stakes duty flagged' : ''}
      </p>
    </div>
  );
}

// The Pod's temperature range: the daemon clamps to it and the API refuses anything outside.
const TEMP_MIN_F = 55;
const TEMP_MAX_F = 110;

function TonightContent() {
  const { data, mutate } = useSWR<TonightResponse>('/api/tonight', fetcher, {
    refreshInterval: 15000,
  });
  const { data: plan, mutate: mutatePlan } = useSWR<SleepPlan>('/api/tonight/plan', fetcher, {
    refreshInterval: 30000,
  });

  const [mode, setMode] = useState<'auto' | 'manual' | 'view'>('auto');
  const [targetTemp, setTargetTemp] = useState(70);
  const [wakeTime, setWakeTime] = useState('07:00');
  const [windowMin, setWindowMin] = useState(30); // 30 min before the alarm; 0 = Auto
  const [vibration, setVibration] = useState(50);
  const [nightType, setNightType] = useState('auto');
  const [loading, setLoading] = useState<string | null>(null);
  const [toast, setToast] = useState('');
  const tempDebounce = useRef<ReturnType<typeof setTimeout> | null>(null);

  useEffect(() => {
    if (data) {
      // 'paused'/'away' are runtime states, not selectable modes — keep the toggle on a real mode
      if (data.mode === 'auto' || data.mode === 'manual' || data.mode === 'view') {
        setMode(data.mode);
      }
      setTargetTemp(data.target_temp_f ?? 70);
      if (data.wake) {
        setWakeTime(data.wake.wake_time);
        setWindowMin(data.wake.window_min ?? 30);
        if (data.wake.vibration_power != null) setVibration(data.wake.vibration_power);
        if (data.wake.night_type) setNightType(data.wake.night_type);
      } else if (data.schedule?.required_wake_time) {
        setWakeTime(data.schedule.required_wake_time);
      }
    }
  }, [data]);

  const showToast = (msg: string) => {
    setToast(msg);
    setTimeout(() => setToast(''), 2500);
  };

  const handleControl = async (cmd: 'start' | 'pause' | 'resume' | 'stop') => {
    setLoading(cmd);
    try {
      await api.control(cmd);
      showToast(`Command "${cmd}" queued`);
      await mutate();
    } catch (e) {
      showToast(`Error: ${e instanceof Error ? e.message : 'Unknown'}`);
    } finally {
      setLoading(null);
    }
  };

  const handleModeChange = async (m: 'auto' | 'manual' | 'view') => {
    const prev = mode;
    setMode(m);
    try {
      await api.setMode(m);
      showToast(`Mode set to ${m}`);
    } catch {
      setMode(prev);
      showToast('Failed to update mode');
    }
  };

  // Realtime temperature: update the dial instantly and push the change to the
  // daemon (debounced for slider drags). The daemon applies it within ~1s.
  const handleTempChange = (raw: number) => {
    if (!Number.isFinite(raw)) return;
    // The Pod's range (the API refuses anything outside it).
    const next = Math.min(TEMP_MAX_F, Math.max(TEMP_MIN_F, raw));
    setTargetTemp(next);
    if (mode !== 'manual') return;
    if (tempDebounce.current) clearTimeout(tempDebounce.current);
    tempDebounce.current = setTimeout(() => {
      api.setTemp(next).then(() => mutate()).catch(() => showToast('Failed to set temp'));
    }, 350);
  };

  const handleWakeSave = async (t: string, w: number, v: number, nt: string) => {
    // An empty or half-typed time is never sent (it used to arm "wake at ''" and toast
    // "Smart wake set for ").
    if (!isValidHHMM(t)) return;
    setWakeTime(t);
    setWindowMin(w);
    setVibration(v);
    setNightType(nt);
    try {
      await api.setWake(t, w, v, undefined, nt);
      showToast(`Smart wake set for ${fmtClock12(t)}`);
      await Promise.all([mutate(), mutatePlan()]);
    } catch {
      showToast('Failed to update wake time');
    }
  };

  const handleWakeClear = async () => {
    try {
      await api.clearWake();
      showToast('Smart wake cleared');
      await Promise.all([mutate(), mutatePlan()]);
    } catch {
      showToast('Failed to clear wake');
    }
  };

  const state = data?.state ?? 'idle';
  const canStart = ['idle', 'off', 'stopped'].includes(state.toLowerCase());
  const canPause = state.toLowerCase() === 'sleeping' || state.toLowerCase() === 'running';
  const canResume = state.toLowerCase() === 'paused';
  const canStop = !['idle', 'off', 'stopped'].includes(state.toLowerCase());

  return (
    <div className="flex flex-col min-h-screen">
      {/* Toast */}
      {toast && (
        <div className="fixed top-4 left-4 right-4 z-50 bg-surface-card border border-surface-border rounded-xl px-4 py-3 text-sm text-white text-center shadow-lg">
          {toast}
        </div>
      )}

      <div className="flex-1 overflow-y-auto pb-24">
        <div className="px-4 pt-14 pb-4">
          <h1 className="text-xl font-bold text-white mb-1">Tonight</h1>
          <p className="text-sm text-gray-500">
            {state === 'idle' ? 'Not in bed yet' : <>Now: <span className="text-white font-medium">{stateLabel(state)}</span></>}
          </p>
        </div>

        <div className="px-4 space-y-4">
          {/* The armband, only while it is being worn (always on Admin) */}
          <ArmbandCard />

          {/* 1. The alarm: the evening's main job */}
          <WakeTimePicker
            value={wakeTime}
            windowMin={windowMin}
            vibration={vibration}
            nightType={nightType}
            onChange={handleWakeSave}
            onClear={data?.wake ? handleWakeClear : undefined}
            disabled={mode === 'view'}
            status={data?.smart_wake}
            armed={!!data?.wake}
          />

          {/* When to be in bed for that alarm, from measured sleep, debt and regularity */}
          <ScheduleCard />

          {/* 2. Tonight's temperature curve (Autopilot) */}
          <AutopilotCard />

          {/* 3. Who controls the bed, and the target */}
          <div className="bg-surface-card rounded-2xl p-4 border border-surface-border space-y-4">
            <ModeToggle value={mode} onChange={handleModeChange} />
            <TempStepper
              value={targetTemp}
              min={TEMP_MIN_F}
              max={TEMP_MAX_F}
              onChange={handleTempChange}
              disabled={mode === 'auto' || mode === 'view'}
            />
            <BedNowLine bed={data?.bed_now} powerOn={data?.power_on ?? true} />
            <p className="text-xs text-gray-600 text-center">
              {mode === 'manual'
                ? 'You set the temperature · applies within a second'
                : mode === 'auto'
                ? 'Autopilot sets the temperature · switch to Manual to take over'
                : 'View only'}
            </p>
          </div>

          {/* Everything else, one tap away */}
          {plan && (
            <Disclosure
              title="Tonight's plan"
              summary={`${({ normal: 'Normal night', constrained: 'Short night', recovery: 'Recovery night' } as Record<string, string>)[plan.mode] ?? 'Targets'}${
                plan.sleep_debt_min >= 60 ? ` · ${Math.round(plan.sleep_debt_min / 60)}h sleep debt` : ''
              }`}
              storageKey="tonight-plan"
            >
              <SleepPlanCard plan={plan} />
            </Disclosure>
          )}

          <Disclosure title="Wake-up extras" summary="lamp · room lights · phone" storageKey="tonight-wake-extras">
            <WakeLightCard />
            <HueCard />
            <PhoneAlarmCard />
          </Disclosure>

          <Disclosure title="Fall asleep & naps" summary="help me fall asleep · nap" storageKey="tonight-session">
            <SleepSessionCard
              sessionMode={data?.session_mode ?? 'night'}
              nap={data?.nap ?? null}
              napDeadline={data?.nap_deadline ?? null}
              controllerState={data?.state ?? null}
              onChanged={() => mutate()}
              onToast={showToast}
            />
          </Disclosure>

          <Disclosure title="Bed controls" summary="power · away · start / stop · reset" storageKey="tonight-controls">
            <PowerControls
              powerOn={data?.power_on ?? true}
              away={data?.away ?? false}
              onChanged={() => mutate()}
              onToast={showToast}
            />
            <div className="bg-surface-card rounded-2xl p-4 border border-surface-border space-y-3">
              <p className="text-xs text-gray-500 uppercase tracking-wider">Session</p>
              <div className="grid grid-cols-2 gap-3">
                <BigButton
                  variant="primary"
                  disabled={!canStart || !!loading}
                  loading={loading === 'start'}
                  onClick={() => handleControl('start')}
                >
                  Start
                </BigButton>
                <BigButton
                  variant="secondary"
                  disabled={!canPause || !!loading}
                  loading={loading === 'pause'}
                  onClick={() => handleControl('pause')}
                >
                  Pause
                </BigButton>
                <BigButton
                  variant="secondary"
                  disabled={!canResume || !!loading}
                  loading={loading === 'resume'}
                  onClick={() => handleControl('resume')}
                >
                  Resume
                </BigButton>
                <BigButton
                  variant="ghost"
                  disabled={!canStop || !!loading}
                  loading={loading === 'stop'}
                  onClick={() => handleControl('stop')}
                >
                  Stop
                </BigButton>
              </div>
            </div>
            <EmergencyStop />
          </Disclosure>

          <Disclosure title="How it's going" summary="wake prevention · safety · device" storageKey="tonight-system">
            <PreemptionCard />
            <SafetyGuardrailCard />
            {data && <DeviceStatusCard data={data} />}
          </Disclosure>

          <Disclosure title="More" summary="CBT-I · gym · weather" storageKey="tonight-extras">
            <CBTIAdviceCard />
            <GymCard />
            <WeatherCard />
          </Disclosure>
        </div>
      </div>

      <BottomNav />
    </div>
  );
}

export default function TonightPage() {
  return (
    <AuthGuard>
      <TonightContent />
    </AuthGuard>
  );
}
