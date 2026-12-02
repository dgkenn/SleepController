'use client';

import { useEffect, useRef, useState } from 'react';
import AuthGuard from '@/components/AuthGuard';
import BottomNav from '@/components/BottomNav';

type ExportStatus = {
  state?: string;
  nights?: number;
  first_night?: string | null;
  last_night?: string | null;
  sleep_segments?: number;
  stage_sources?: Record<string, number>;
  points?: Record<string, number>;
  error?: string;
};

/** Import Apple Health's full export (every night the Watch staged, Apple's and AutoSleep's,
 *  plus heart rate/HRV/breathing around sleep) so the stager can be tuned to you from history. */
function ImportContent() {
  const [file, setFile] = useState<File | null>(null);
  const [pct, setPct] = useState<number | null>(null);
  const [msg, setMsg] = useState('');
  const [status, setStatus] = useState<ExportStatus | null>(null);
  const poll = useRef<ReturnType<typeof setInterval> | null>(null);

  const refresh = async () => {
    try {
      const r = await fetch('/api/apple/export/status', { credentials: 'include' });
      if (r.ok) setStatus(await r.json());
    } catch {
      /* the computer may be restarting */
    }
  };

  useEffect(() => {
    refresh();
    return () => {
      if (poll.current) clearInterval(poll.current);
    };
  }, []);

  const upload = () => {
    if (!file) return;
    setMsg('Uploading…');
    setPct(0);
    const xhr = new XMLHttpRequest();
    xhr.open('POST', '/api/apple/export');
    xhr.withCredentials = true;
    xhr.setRequestHeader('Content-Type', 'application/zip');
    xhr.upload.onprogress = (e) => {
      if (e.lengthComputable) setPct(Math.round((e.loaded / e.total) * 100));
    };
    xhr.onload = () => {
      if (xhr.status >= 200 && xhr.status < 300) {
        setMsg('Uploaded. Importing on the computer — this can take a few minutes for a large export.');
        if (poll.current) clearInterval(poll.current);
        poll.current = setInterval(refresh, 5000);
      } else {
        let detail = '';
        try {
          detail = JSON.parse(xhr.responseText).detail;
        } catch {
          detail = xhr.statusText;
        }
        setMsg(`The computer refused it: ${detail}`);
      }
    };
    xhr.onerror = () => setMsg('Could not reach the computer. Are you on the home Wi-Fi?');
    xhr.send(file);
  };

  const done = status?.state === 'done';
  useEffect(() => {
    if ((done || status?.state === 'error') && poll.current) {
      clearInterval(poll.current);
      poll.current = null;
    }
  }, [done, status?.state]);

  const card = 'bg-surface-card rounded-2xl p-4 border border-surface-border space-y-3';
  return (
    <div className="max-w-md mx-auto p-4 space-y-4 pb-24">
      <h1 className="text-lg font-semibold text-white">Import Apple Health history</h1>
      <div className={card}>
        <ol className="text-xs text-gray-400 leading-relaxed list-decimal pl-4 space-y-1">
          <li>
            On this iPhone open <b>Health</b> → your picture (top right) → <b>Export All Health Data</b> →
            Export. It takes a minute or two.
          </li>
          <li>
            In the share sheet choose <b>Save to Files</b>.
          </li>
          <li>Come back here, pick <b>export.zip</b> and tap Upload (stay on the home Wi-Fi).</li>
        </ol>
        <input
          type="file"
          accept=".zip,application/zip"
          onChange={(e) => setFile(e.target.files?.[0] ?? null)}
          className="text-xs text-gray-300"
        />
        <button
          onClick={upload}
          disabled={!file || (pct !== null && pct < 100 && msg === 'Uploading…')}
          className="text-xs px-3 py-2 rounded-lg font-medium bg-brand text-white disabled:opacity-50"
        >
          Upload
        </button>
        {pct !== null && msg === 'Uploading…' && (
          <p className="text-[11px] text-gray-400">{pct}%</p>
        )}
        {msg && <p className="text-[11px] text-gray-400">{msg}</p>}
      </div>
      {status && status.state && status.state !== 'none' && (
        <div className={card}>
          <p className="text-xs text-gray-500 uppercase tracking-wider">Last import</p>
          {status.state === 'importing' && <p className="text-sm text-gray-300">Importing…</p>}
          {status.state === 'error' && <p className="text-sm text-red-400">{status.error}</p>}
          {done && (
            <div className="text-sm text-gray-300 space-y-1">
              <p>
                {status.nights} nights ({status.first_night} → {status.last_night})
              </p>
              <p className="text-xs text-gray-400">
                Stages by source:{' '}
                {Object.entries(status.stage_sources ?? {})
                  .map(([k, v]) => `${k} ${v}`)
                  .join(', ') || 'none'}
              </p>
              <p className="text-xs text-gray-400">
                Around sleep:{' '}
                {Object.entries(status.points ?? {})
                  .map(([k, v]) => `${k.replace(/_/g, ' ')} ${v}`)
                  .join(', ') || 'none'}
              </p>
              <p className="text-xs text-gray-500">
                The morning comparison and your personal stager calibration now rerun over these nights.
              </p>
            </div>
          )}
        </div>
      )}
    </div>
  );
}

export default function ImportPage() {
  return (
    <AuthGuard>
      <ImportContent />
      <BottomNav />
    </AuthGuard>
  );
}
