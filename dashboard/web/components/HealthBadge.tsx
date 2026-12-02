'use client';

import Link from 'next/link';
import useSWR from 'swr';
import { fetcher, DiagnosticsReport } from '@/lib/api';
import { attention } from '@/lib/health';

const STYLE = {
  ok: { dot: 'bg-success', text: 'text-success', label: '' },
  notes: { dot: 'bg-gray-500', text: 'text-gray-500', label: '' },
  action: { dot: 'bg-warning', text: 'text-warning', label: 'Check' },
  down: { dot: 'bg-danger', text: 'text-danger', label: 'Down' },
  unknown: { dot: 'bg-gray-600', text: 'text-gray-500', label: '' },
};

/**
 * Persistent, always-visible health badge -- polls the auth-gated GET /diagnostics summary
 * and shows a color-coded dot + short verdict label. Tapping it opens the full /diagnostics
 * page. Degrades to a grey "Unknown" state on any fetch error/timeout/pre-login state rather
 * than blocking or erroring the page it's mounted in.
 */
export default function HealthBadge() {
  const { data, error } = useSWR<DiagnosticsReport>('/api/diagnostics', fetcher, {
    refreshInterval: 45000,
    revalidateOnFocus: false,
    shouldRetryOnError: true,
    errorRetryInterval: 30000,
  });

  const level = error ? 'unknown' : attention(data).level;
  const style = STYLE[level];
  const label = style.label;
  return (
    <Link
      href="/diagnostics"
      aria-label={`System health: ${label || level}. Open diagnostics.`}
      className="fixed top-0 right-0 z-[60] flex items-center gap-1.5 pl-3 pr-4 py-3 pt-[calc(env(safe-area-inset-top,0px)+0.5rem)] min-h-[44px] min-w-[44px] active:opacity-70"
    >
      <span
        className={`w-2 h-2 rounded-full ${style.dot} ${
          level === 'action' || level === 'down' ? 'animate-pulseDot' : ''
        }`}
      />
      {label && <span className={`text-[11px] font-medium ${style.text}`}>{label}</span>}
    </Link>
  );
}
