/**
 * The Eight Sleep dial (-10 ... +10) <-> the Pod's device level (-100 ... +100) <-> water °F.
 *
 * Mirrors sleepctl/controller/calibration.py (and ios/Shared/Dial.swift): Eight Sleep's own
 * non-linear level -> °F table, interpolated between whole-degree anchors. The dial is level/10.
 * The app leads with the dial because °F is the WATER in the cover, not what you feel (75 °F
 * water reads as a mildly cool -2.6).
 */
const RAW: [number, number][] = [
  [-100, 55], [-99, 56], [-97, 57], [-95, 58], [-94, 59], [-92, 60], [-90, 61], [-86, 62],
  [-81, 63], [-77, 64], [-72, 65], [-68, 66], [-63, 67], [-58, 68], [-54, 69], [-49, 70],
  [-44, 71], [-40, 72], [-35, 73], [-31, 74], [-26, 75], [-21, 76], [-18, 77], [-17, 77],
  [-12, 78], [-7, 79], [-3, 80], [1, 81], [4, 82], [7, 83], [10, 84], [14, 85], [16, 86],
  [17, 86], [20, 87], [23, 88], [26, 89], [29, 90], [32, 91], [35, 92], [38, 93], [41, 94],
  [44, 95], [48, 96], [51, 97], [54, 98], [57, 99], [60, 100], [63, 101], [66, 102], [69, 103],
  [72, 104], [75, 105], [78, 106], [80, 107], [81, 107], [85, 108], [88, 109], [92, 110],
  [100, 111],
];

/** (level, °F) anchors, strictly increasing in °F. */
const ANCHORS: [number, number][] = RAW.reduce<[number, number][]>((out, [l, f]) => {
  if (!out.length || f > out[out.length - 1][1]) out.push([l, f]);
  return out;
}, []);

export const MIN_F = 55;
export const MAX_F = 110;

export function levelToF(level: number): number {
  const first = ANCHORS[0];
  const last = ANCHORS[ANCHORS.length - 1];
  if (level <= first[0]) return first[1];
  if (level >= last[0]) return last[1];
  for (let i = 0; i < ANCHORS.length - 1; i++) {
    const [l0, t0] = ANCHORS[i];
    const [l1, t1] = ANCHORS[i + 1];
    if (l0 <= level && level <= l1) {
      const frac = l1 === l0 ? 0 : (level - l0) / (l1 - l0);
      return Math.round((t0 + frac * (t1 - t0)) * 100) / 100;
    }
  }
  return last[1];
}

export function fToLevel(f: number): number {
  const v = Math.min(MAX_F, Math.max(MIN_F, f));
  const first = ANCHORS[0];
  const last = ANCHORS[ANCHORS.length - 1];
  if (v <= first[1]) return first[0];
  if (v >= last[1]) return last[0];
  for (let i = 0; i < ANCHORS.length - 1; i++) {
    const [l0, t0] = ANCHORS[i];
    const [l1, t1] = ANCHORS[i + 1];
    if (t0 <= v && v <= t1) {
      const raw = l0 + ((v - t0) / (t1 - t0)) * (l1 - l0);
      return Math.floor(raw + 0.5); // the same rounding as calibration.py
    }
  }
  return last[0];
}

/** The Eight Sleep app's number: level / 10, one decimal. */
export const levelToDial = (level: number) => Math.round(level) / 10;
export const fToDial = (f: number) => levelToDial(fToLevel(f));
export const dialToF = (dial: number) => levelToF(dial * 10);

/** "−4.4" / "+2.0" / "0.0" with a real minus sign, like the Eight Sleep app. */
export function formatDial(dial: number | null | undefined): string {
  if (dial == null || !Number.isFinite(dial)) return '--';
  const v = Math.round(dial * 10) / 10;
  if (v > 0) return `+${v.toFixed(1)}`;
  if (v < 0) return `−${Math.abs(v).toFixed(1)}`;
  return '0.0';
}

/** °F change for `steps` dial steps (10 levels each) from a level: the Eight Sleep +/- button. */
export function stepDeltaF(fromLevel: number, steps: number): number {
  const target = Math.max(-100, Math.min(100, fromLevel + steps * 10));
  return levelToF(target) - levelToF(fromLevel);
}
