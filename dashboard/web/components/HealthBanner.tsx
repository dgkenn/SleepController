'use client';

import Link from 'next/link';
import useSWR from 'swr';
import { fetcher, DiagnosticsReport } from '@/lib/api';
import { attention } from '@/lib/health';

/**
 * Shown only when something needs the user NOW (the box, the bed or a data feed is down).
 * Notes about past nights stay on the Diagnostics page; the corner dot links there.
 */
export default function HealthBanner() {
  const { data, error } = useSWR<DiagnosticsReport>('/api/diagnostics', fetcher, {
    refreshInterval: 45000,
    revalidateOnFocus: false,
    shouldRetryOnError: true,
    errorRetryInterval: 30000,
  });
  if (error) {
    return (
      <Link href="/diagnostics" className="block text-xs text-gray-500 px-1">
        Can&apos;t check the system&apos;s health right now ›
      </Link>
    );
  }
  if (!data) return null;
  const a = attention(data);
  if (a.level !== 'action' && a.level !== 'down') return null;
  const down = a.level === 'down';
  const first = a.action[0];
  return (
    <Link
      href="/diagnostics"
      className={`block rounded-2xl p-4 border active:opacity-80 transition-opacity ${
        down ? 'bg-danger/10 border-danger/30' : 'bg-warning/10 border-warning/30'
      }`}
    >
      <div className="flex items-center gap-3">
        <span className={`w-2.5 h-2.5 rounded-full shrink-0 ${down ? 'bg-danger' : 'bg-warning'}`} />
        <div className="min-w-0 flex-1">
          <p className={`text-sm font-semibold ${down ? 'text-danger' : 'text-warning'}`}>
            {down ? 'The controller is down' : first?.title ?? 'Needs a look'}
          </p>
          <p className="text-xs text-gray-400 line-clamp-2">
            {down ? data.headline : first?.remedy || first?.detail}
          </p>
        </div>
        <svg className="w-4 h-4 text-gray-600 shrink-0" viewBox="0 0 24 24" fill="currentColor">
          <path d="M8.59 16.59L13.17 12 8.59 7.41 10 6l6 6-6 6z" />
        </svg>
      </div>
    </Link>
  );
}
