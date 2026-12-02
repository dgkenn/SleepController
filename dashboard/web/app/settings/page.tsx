'use client';

import { useState, useEffect } from 'react';
import AuthGuard from '@/components/AuthGuard';
import BottomNav from '@/components/BottomNav';
import BigButton from '@/components/BigButton';
import PushEnableCard from '@/components/PushEnableCard';
import useSWR from 'swr';
import { SettingsResponse, fetcher, api } from '@/lib/api';

// The page used to offer number fields for the neutral, deep bias, wake ramp, wake window,
// vibration power, max step, HRV target and max wake events. They were saved to settings_kv and
// nothing read them back, so they changed nothing. Those numbers are learned or set elsewhere;
// this list says where, instead of offering inputs that do nothing.
const WHERE_NUMBERS_COME_FROM: { what: string; how: string }[] = [
  {
    what: 'Overnight temperature curve',
    how: 'Autopilot learns it every night (Tonight → Autopilot): early, middle and late offsets around your neutral.',
  },
  {
    what: 'Neutral temperature',
    how: 'Moved by your morning comfort review (too cold / just right / too warm).',
  },
  {
    what: 'Wake window and vibration',
    how: 'Set on the Smart Wake card (Tonight) each night you set an alarm.',
  },
  {
    what: 'Step size, HRV target, wake-event target',
    how: 'Fixed safety limits and benchmarks in the controller config; not editable here.',
  },
];

function SettingsContent() {
  const { data, mutate } = useSWR<SettingsResponse>('/api/settings', fetcher);
  // Exclusive control: the daemon overwrites any level the Eight Sleep app (or its schedule)
  // sets. Default ON; stored as the boolean setting `pod_guard`.
  const [podGuard, setPodGuard] = useState<boolean>(true);
  // n-of-1 randomized maintenance-temperature offset (settings key `thermal_trial`).
  const [thermalTrial, setThermalTrial] = useState<boolean>(true);
  const [saving, setSaving] = useState(false);
  const [toast, setToast] = useState('');

  useEffect(() => {
    if (data) {
      const storedGuard = (data.stored as Record<string, unknown>)['pod_guard'];
      setPodGuard(
        typeof storedGuard === 'boolean' ? storedGuard : (data.defaults.pod_guard ?? true),
      );
      const storedTrial = (data.stored as Record<string, unknown>)['thermal_trial'];
      setThermalTrial(
        typeof storedTrial === 'boolean' ? storedTrial : (data.defaults.thermal_trial ?? false),
      );
    }
  }, [data]);

  const showToast = (msg: string) => {
    setToast(msg);
    setTimeout(() => setToast(''), 2500);
  };

  const handleSave = async () => {
    setSaving(true);
    try {
      await api.saveSettings({
        pod_guard: podGuard,
        thermal_trial: thermalTrial,
      });
      await mutate();
      showToast('Settings saved');
    } catch {
      showToast('Failed to save settings');
    } finally {
      setSaving(false);
    }
  };

  return (
    <div className="flex flex-col min-h-screen">
      {toast && (
        <div className="fixed top-4 left-4 right-4 z-50 bg-surface-card border border-surface-border rounded-xl px-4 py-3 text-sm text-white text-center shadow-lg">
          {toast}
        </div>
      )}

      <div className="flex-1 overflow-y-auto pb-24">
        <div className="px-4 pt-14 pb-4">
          <h1 className="text-xl font-bold text-white mb-1">Settings</h1>
          <p className="text-sm text-gray-500">Exclusive control, the temperature trial and alerts</p>
        </div>

        <div className="px-4 space-y-4">
          {/* Web Push: buzz the phone the moment a critical controller/bed issue appears */}
          <PushEnableCard />

          {/* Exclusive control of the bed (pod guard) */}
          <div className="bg-surface-card rounded-2xl p-4 border border-surface-border">
            <p className="text-xs text-gray-500 uppercase tracking-wider mb-2">Exclusive control</p>
            <label className="flex items-center justify-between gap-4 min-h-[44px]">
              <span className="text-sm text-gray-300">
                Block the Eight Sleep app from changing the bed
              </span>
              <input
                type="checkbox"
                checked={podGuard}
                onChange={(e) => setPodGuard(e.target.checked)}
                className="w-6 h-6 accent-brand shrink-0"
              />
            </label>
            <p className="text-xs text-gray-500 mt-1">
              When on, any level the app or its schedule sets is written back to this
              controller&apos;s level within about a minute, all night. Overrides are counted on
              the Diagnostics page under &quot;External controller conflict&quot;. Default on.
            </p>
          </div>

          {/* n-of-1 randomized temperature trial */}
          <div className="bg-surface-card rounded-2xl p-4 border border-surface-border">
            <p className="text-xs text-gray-500 uppercase tracking-wider mb-2">Temperature trial</p>
            <label className="flex items-center justify-between gap-4 min-h-[44px]">
              <span className="text-sm text-gray-300">
                Randomise the overnight temperature to find what works
              </span>
              <input
                type="checkbox"
                checked={thermalTrial}
                onChange={(e) => setThermalTrial(e.target.checked)}
                className="w-6 h-6 accent-brand shrink-0"
              />
            </label>
            <p className="text-xs text-gray-500 mt-1">
              On eligible nights the maintenance temperature is shifted by a small randomised
              amount, warmer or cooler, inside your comfort band. It is the only way to learn
              whether cooling prevents your awakenings or causes them. Turning this off returns
              the bed to today&apos;s fixed policy tonight. While Autopilot is on the trial stands
              down (Autopilot changes the same temperatures) and its recorded nights seed Autopilot.
            </p>
          </div>

          {/* Where the controller's numbers come from (read-only) */}
          <div className="bg-surface-card rounded-2xl p-4 border border-surface-border space-y-3">
            <p className="text-xs text-gray-500 uppercase tracking-wider">What the bed learns</p>
            {WHERE_NUMBERS_COME_FROM.map((row) => (
              <div key={row.what}>
                <p className="text-sm text-gray-300">{row.what}</p>
                <p className="text-xs text-gray-500">{row.how}</p>
              </div>
            ))}
          </div>

          {/* Actions */}
          <div className="flex gap-3">
            <BigButton
              onClick={handleSave}
              loading={saving}
              className="flex-1"
            >
              Save
            </BigButton>
          </div>
        </div>
      </div>

      <BottomNav />
    </div>
  );
}

export default function SettingsPage() {
  return (
    <AuthGuard>
      <SettingsContent />
    </AuthGuard>
  );
}
