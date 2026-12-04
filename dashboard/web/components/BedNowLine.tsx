'use client';

import type { BedNow, RoomInfo } from '@/lib/api';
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

/** "Room 63°F · 7° colder than usual · bed +2.0°F for it" */
function RoomLine({ room }: { room: RoomInfo }) {
  const gap = room.usual_f != null ? room.f - room.usual_f : null;
  const bias = room.bias_f ?? 0;
  const parts = [`Room ${room.f.toFixed(0)}°F`];
  if (gap != null && Math.abs(gap) >= 0.5) parts.push(`${Math.abs(gap).toFixed(0)}° ${gap < 0 ? 'colder' : 'warmer'} than usual`);
  if (Math.abs(bias) >= 0.05) parts.push(`bed ${bias > 0 ? '+' : '−'}${Math.abs(bias).toFixed(1)}°F for it`);
  const stale = room.age_min != null && room.age_min >= 30 ? ` (${Math.round(room.age_min)} min ago)` : '';
  return (
    <p className="text-[11px] text-gray-500 text-center mt-2 tabular-nums" title={room.reason ?? undefined}>
      {parts.join(' · ')}
      {stale}
    </p>
  );
}
