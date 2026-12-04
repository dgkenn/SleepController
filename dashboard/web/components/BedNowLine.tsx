'use client';

import { useState } from 'react';
import { api, type BedNow, type RoomInfo } from '@/lib/api';
import { formatDial, levelToDial, levelToF } from '@/lib/dial';

/** "Bed now −5.7 → heading to −4.4 · warming", on the Eight Sleep dial like its app: where the
 *  bed is and where it is heading. The Pod ramps over minutes, so the two differ after any
 *  change. The water °F is shown small underneath. */
export default function BedNowLine({
  bed,
  room,
  powerOn = true,
}: {
  bed?: BedNow | null;
  room?: RoomInfo | null;
  powerOn?: boolean;
}) {
  if (!powerOn || !bed || (bed.now_f == null && bed.heading_f == null)) return room ? <RoomLine room={room} /> : null;
  const dial = (n: number | null) => (n == null ? '--' : formatDial(levelToDial(n)));
  const arrow =
    bed.trend === 'warming' ? 'warming' : bed.trend === 'cooling' ? 'cooling' : bed.trend === 'steady' ? 'holding' : null;
  const tone =
    bed.trend === 'warming' ? 'text-orange-400' : bed.trend === 'cooling' ? 'text-sky-400' : 'text-gray-400';

  return (
    <>
    <div className="grid grid-cols-2 gap-2 mt-3 text-center">
      <div className="rounded-xl bg-surface-raised border border-surface-border py-2">
        <p className="text-[10px] text-gray-500 uppercase tracking-wider">Bed now</p>
        {/* The Pod's own level on the dial; a measured cover-surface temperature (warmed by
            your body, so not the dial's water) is shown as what it is. */}
        <p className="text-lg font-semibold text-gray-100 tabular-nums">
          {bed.now_level != null ? dial(bed.now_level) : bed.now_f != null ? `${bed.now_f.toFixed(1)}°F` : '--'}
        </p>
        <p className="text-[10px] text-gray-600 tabular-nums">
          {bed.now_measured && bed.now_f != null
            ? `surface ${bed.now_f.toFixed(0)}°F (measured)`
            : bed.now_level != null
              ? `${levelToF(bed.now_level).toFixed(1)}°F water`
              : ''}
        </p>
      </div>
      <div className="rounded-xl bg-surface-raised border border-surface-border py-2">
        <p className="text-[10px] text-gray-500 uppercase tracking-wider">Heading to</p>
        <p className={`text-lg font-semibold tabular-nums ${tone}`}>
          {bed.heading_level != null ? dial(bed.heading_level) : '--'}
        </p>
        <p className="text-[10px] text-gray-600 tabular-nums">
          {[bed.heading_f != null ? `${bed.heading_f.toFixed(1)}°F water` : null, arrow]
            .filter(Boolean)
            .join(' · ')}
        </p>
      </div>
    </div>
    {room && <RoomLine room={room} />}
    </>
  );
}

/** "Room 63°F · 7° colder than usual · bed +2.0°F for it", plus "Check with thermometer":
 *  the Pod's room sensor sits in the bed system and can read several degrees off, so a
 *  thermometer reading corrects it (and enough of them show whether it follows the room). */
function RoomLine({ room }: { room: RoomInfo }) {
  const [open, setOpen] = useState(false);
  const [value, setValue] = useState('');
  const [msg, setMsg] = useState<string | null>(null);

  const submit = async () => {
    const v = parseFloat(value);
    if (!Number.isFinite(v) || v < 40 || v > 100) {
      setMsg('Enter the thermometer reading in °F (40-100).');
      return;
    }
    try {
      await api.calibrateRoom(v);
      setMsg('Saved — the room reading is corrected within a few seconds.');
      setOpen(false);
      setValue('');
    } catch {
      setMsg("Couldn't reach the bed's computer.");
    }
  };

  let line: string;
  if (room.f == null) {
    line =
      room.source === 'pod_unreliable'
        ? `The Pod's room sensor doesn't follow your room (it reads ${room.raw_f?.toFixed(0) ?? '--'}°F) — room adjustment off`
        : 'Room temperature unknown';
  } else {
    const gap = room.usual_f != null ? room.f - room.usual_f : null;
    const bias = room.bias_f ?? 0;
    const parts = [`Room ${room.f.toFixed(0)}°F`];
    if (gap != null && Math.abs(gap) >= 0.5)
      parts.push(`${Math.abs(gap).toFixed(0)}° ${gap < 0 ? 'colder' : 'warmer'} than usual`);
    if (Math.abs(bias) >= 0.05) parts.push(`bed ${bias > 0 ? '+' : '−'}${Math.abs(bias).toFixed(1)}°F for it`);
    if (room.offset_f != null && room.calibrated_n)
      parts.push(`Pod reads ${room.raw_f?.toFixed(0)}°, corrected ${room.offset_f > 0 ? '+' : '−'}${Math.abs(room.offset_f).toFixed(1)}°`);
    const stale = room.age_min != null && room.age_min >= 30 ? ` (${Math.round(room.age_min)} min ago)` : '';
    line = parts.join(' · ') + stale;
  }

  return (
    <div className="mt-2 text-center">
      <p className="text-[11px] text-gray-500 tabular-nums" title={room.reason ?? undefined}>
        {line}{' '}
        <button onClick={() => setOpen((o) => !o)} className="underline text-gray-400">
          {room.calibrated_n ? 'check again' : 'check with thermometer'}
        </button>
      </p>
      {open && (
        <div className="flex items-center justify-center gap-2 mt-2">
          <input
            inputMode="decimal"
            value={value}
            onChange={(e) => setValue(e.target.value)}
            placeholder="Thermometer °F"
            className="w-32 px-2 py-1 rounded-lg bg-surface-raised border border-surface-border text-sm text-gray-100"
          />
          <button onClick={submit} className="px-3 py-1 rounded-lg bg-brand text-surface text-sm font-medium">
            Save
          </button>
        </div>
      )}
      {msg && <p className="text-[11px] text-gray-500 mt-1">{msg}</p>}
    </div>
  );
}
