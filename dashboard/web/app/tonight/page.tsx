'use client';

import { useState, useEffect, useRef } from 'react';
import AuthGuard from '@/components/AuthGuard';
import BottomNav from '@/components/BottomNav';
import ModeToggle from '@/components/ModeToggle';
import TempStepper from '@/components/TempStepper';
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
  const handleTempChange = (next: number) => {
    setTargetTemp(next);
    if (mode !== 'manual') return;
    if (tempDebounce.current) clearTimeout(tempDebounce.current);
    tempDebounce.current = setTimeout(() => {
      api.setTemp(next).then(() => mutate()).catch(() => showToast('Failed to set temp'));
    }, 350);
  };

  const handleTempSave = async () => {
    setLoading('temp');
    try {
      await api.setTemp(targetTemp);
      showToast(`Target set to ${targetTemp}°F`);
      await mutate();
    } catch {
      showToast('Failed to update temperature');
    } finally {
      setLoading(null);
    }
  };

  const handleWakeSave = async (t: string, w: number, v: number, nt: string) => {
    setWakeTime(t);
    setWindowMin(w);
    setVibration(v);
    setNightType(nt);
    try {
      await api.setWake(t, w, v, undefined, nt);
      showToast(`Smart wake set for ${t}`);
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
            State: <span className="text-white font-medium">{state}</span>
            {data?.setpoint && (
              <span className="ml-3 text-gray-500">
                Setpoint v{data.setpoint.version}
              </span>
            )}
          </p>
        </div>

        <div className="px-4 space-y-5">
          {/* Mode Toggle */}          {/* Connected / streaming / consumed -- the first thing to check before bed */}
          <ArmbandCard />

          {/* Mode Toggle */}
          <div>
            <p className="text-xs text-gray-500 uppercase tracking-wider mb-2">Mode</p>
            <ModeToggle value={mode} onChange={handleModeChange} />
          </div>

          {/* Temperature */}
          <div className="bg-surface-card rounded-2xl p-4 border border-surface-border">
            <p className="text-xs text-gray-500 uppercase tracking-wider mb-4">
              Target Temperature
            </p>
            <TempStepper
              value={targetTemp}
              onChange={handleTempChange}
              disabled={mode === 'auto' || mode === 'view'}
            />
            {mode === 'manual' && (
              <p className="text-xs text-gray-500 text-center mt-3">
                Adjusts in realtime · applies within ~1s
              </p>
            )}
            {mode === 'auto' && (
              <p className="text-xs text-gray-600 text-center mt-3">
                Auto mode — AI controls temperature
              </p>
            )}
          </div>

          {/* On-demand sleep onset + naps */}
          <SleepSessionCard
            sessionMode={data?.session_mode ?? 'night'}
            nap={data?.nap ?? null}
            napDeadline={data?.nap_deadline ?? null}
            controllerState={data?.state ?? null}
            onChanged={() => mutate()}
            onToast={showToast}
          />

          {/* Control Buttons -- used to be the LAST card on a five-screen page, under gym, Hue and
              the weather. The thing you tap most lives near the top now. */}
          <div className="bg-surface-card rounded-2xl p-4 border border-surface-border space-y-3">
            <p className="text-xs text-gray-500 uppercase tracking-wider">Controls</p>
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

          {/* Pre-emption, safety backstop and device health: worth a glance, not a scroll. */}
          <Disclosure title="System" summary="pre-emption · safety · device" storageKey="tonight-system">
            <PreemptionCard />
            <SafetyGuardrailCard />
            {data && <DeviceStatusCard data={data} />}
          </Disclosure>

          {/* Power / Away / Prime */}
          <PowerControls
            powerOn={data?.power_on ?? true}
            away={data?.away ?? false}
            onChanged={() => mutate()}
            onToast={showToast}
          />

          {/* Autopilot: the night's temperature curve, learned every night */}
          <AutopilotCard />

          {/* Smart Wake */}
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

          {/* Wake-aware sleep plan (driven by the wake time + night type above) */}
          {plan && <SleepPlanCard plan={plan} />}

          {/* The phone alarm: rings at the wake until "I'm awake" (ntfy or Pushover). */}
          <PhoneAlarmCard />

          {/* The morning therapy lamp: set up from here, then one tap to run a dose. */}
          <WakeLightCard />

          {/* Room lights: on at full at the wake moment. */}
          <HueCard />

          {/* Advisory and setup cards: CBT-I guidance, gym call, dawn light, weather. */}
          <Disclosure title="More for tonight" summary="CBT-I · gym · weather" storageKey="tonight-extras">
            <CBTIAdviceCard />
            <GymCard />
            <WeatherCard />
          </Disclosure>

          {/* Setpoint info */}
          {data?.setpoint && (
            <Disclosure title="Current setpoint" summary={`neutral ${data.setpoint.neutral_f.toFixed(1)}°F · v${data.setpoint.version}`} storageKey="tonight-setpoint">
            <div className="bg-surface-card rounded-2xl p-4 border border-surface-border">
              <p className="text-xs text-gray-500 uppercase tracking-wider mb-3">
                Current Setpoint
              </p>
              <div className="grid grid-cols-2 gap-2 text-sm">
                {[
                  ['Neutral', `${data.setpoint.neutral_f.toFixed(1)}°F`],
                  ['Deep bias', `${data.setpoint.deep_bias_f > 0 ? '+' : ''}${data.setpoint.deep_bias_f.toFixed(1)}°F`],
                  ['REM offset', `${data.setpoint.rem_warm_offset_f > 0 ? '+' : ''}${data.setpoint.rem_warm_offset_f.toFixed(1)}°F`],
                  ['Wake ramp', `${data.setpoint.wake_ramp_f > 0 ? '+' : ''}${data.setpoint.wake_ramp_f.toFixed(1)}°F`],
                ].map(([label, val]) => (
                  <div key={label}>
                    <p className="text-gray-500 text-xs">{label}</p>
                    <p className="text-white font-medium">{val}</p>
                  </div>
                ))}
              </div>
              <p className="text-xs text-gray-600 mt-2">
                Source: {data.setpoint.source} · v{data.setpoint.version}
              </p>
            </div>
            </Disclosure>
          )}

          {/* Emergency Stop */}
          <EmergencyStop />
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
