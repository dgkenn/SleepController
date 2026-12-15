// ---------------------------------------------------------------------------
// API types
// ---------------------------------------------------------------------------

export interface Alert {
  id: string;
  type: string;
  severity: 'info' | 'warning' | 'error';
  message: string;
}

export interface Recommendation {
  action: string;
  reason: string;
  confidence: number;
  low_confidence?: boolean;
}

export interface PerfectSleep {
  score: number;
  mode: string;
  components: Record<string, number>;
  targets_met: string[];
  rationale: string;
}

export interface LastNight {
  date: string;
  total_sleep_min: number;
  deep_min: number;
  rem_min: number;
  wake_events: number;
  sleep_efficiency: number;
  avg_hrv: number;
  outcome_score: number;
  perfect_sleep?: PerfectSleep | null;
}

export interface SleepPlanTargets {
  sol_max_min: number;
  efficiency_min: number;
  waso_max_min: number;
  awakenings_max: number;
  deep_pct_min: number;
  deep_pct_ideal: number;
  rem_pct_min: number;
  rem_pct_ideal: number;
  total_sleep_target_min: number;
  rationale: string;
}

export interface SleepPlan {
  mode: 'normal' | 'constrained' | 'recovery';
  objective: string;
  sleep_opportunity_min: number | null;
  est_onset_latency_min: number;
  est_sleep_min: number | null;
  est_cycles: number | null;
  sleep_debt_min: number;
  smart_wake_window_min: number;
  required_wake_time: string | null;
  deep_bias_delta_f: number;
  rem_warm_delta_f: number;
  thermal_phases: Array<{ name: string; intent: string; note: string }>;
  targets: SleepPlanTargets;
  strategy: string;
  bedtime: BedtimeGuidance | null;
  last_night_index: PerfectSleep | null;
}

export interface BedtimeGuidance {
  recommended_lights_out: string;
  target_in_bed: string;
  need_min: number;
  need_h: number;
  est_onset_latency_min: number;
  habitual_bedtime: string | null;
  achievable_sleep_min: number | null;
  structural_shortfall_min: number | null;
  go_earlier_min: number | null;
  avg_tst_min: number | null;
  is_chronic_short: boolean;
  message: string;
}

export interface Schedule {
  required_wake_time: string;
  sleep_opportunity_min: number;
  is_short_sleep_day: boolean;
}

export interface WakeInfo {
  wake_time: string;
  window_min: number;
  vibration_power: number | null;
  thermal_level: number | null;
  night_type?: string;
}

/** Where the bed is right now and where it is heading (the Eight Sleep app's "now -> target"). */
export interface CurveStatus {
  active: boolean;
  /** ISO local time the controller assumed you fell asleep, when it had to */
  onset_assumed?: string | null;
  latency_min?: number | null;
}

export interface BedNow {
  now_f: number | null;
  now_level: number | null;
  /** true when now_f is a measured bed temperature, false when it is read off the Pod's level */
  now_measured: boolean;
  heading_f: number | null;
  heading_level: number | null;
  trend: 'warming' | 'cooling' | 'steady' | null;
}

/** The bedroom temperature (the Pod's room sensor) and how the bed is compensating for it. */
export interface RoomInfo {
  f: number | null;
  usual_f: number | null;
  bias_f: number | null;
  age_min: number | null;
  source: 'sensor' | 'pod' | 'water' | 'saved' | 'pod_unreliable' | 'hue' | null;
  reason: string | null;
  /** what the Pod's room sensor said, before the thermometer correction */
  raw_f?: number | null;
  offset_f?: number | null;
  calibrated_n?: number;
}

/** A ringing wake, or one on snooze (drives the Snooze / I'm awake bar). */
export interface WakeAlert {
  ringing: boolean;
  snoozed_until: string | null;
  snooze_count: number;
  snooze_min: number;
}

export interface StatusResponse {
  state: string;
  objective: string;
  mode: 'auto' | 'manual' | 'view' | 'paused' | 'away';
  target_temp_f: number;
  bed_temp_f: number;
  room_temp_f: number;
  stage: string;
  confidence: number;
  power_on: boolean;
  away: boolean;
  wake: WakeInfo | null;
  daemon_alive: boolean;
  stale: boolean;
  updated: string;
  bed_now?: BedNow | null;
  room?: RoomInfo | null;
  wake_alert?: WakeAlert | null;
  /** Simple mode: your temperature + a bedtime warm start + a rise for the alarm, nothing else */
  simple_control?: boolean;
  /** No live heart rate: the night follows the learned curve (docs/NO_SIGNAL_CURVE.md) */
  curve?: CurveStatus | null;
  /** your learned comfortable water temperature (°F) */
  comfort_f?: number | null;
  recommendation: Recommendation;
  last_night: LastNight | null;
  alerts: Alert[];
  schedule: Schedule | null;
}

export interface NapPlan {
  strategy: 'power' | 'cycle' | 'trap';
  window_min: number;
  target_sleep_min: number;
  keep_light: boolean;
  late_day: boolean;
  inertia_buffer_min: number;
  headline: string;
  advice: string;
}

export interface DeviceStatus {
  online?: boolean | null;
  has_water?: boolean | null;
  priming?: boolean | null;
  needs_priming?: boolean | null;
  temp_available?: boolean | null;
  simulated?: boolean;
}

export interface ThermalHealth {
  state: 'ok' | 'ramping' | 'stalled' | 'unknown';
  responding: boolean;
  reason: string;
  device_level: number | null;
  target_level: number | null;
  gap: number | null;
}

export interface AutopilotInfo {
  enabled: boolean;
  tonight: Record<'early' | 'middle' | 'late', number> | null;
  best: Record<'early' | 'middle' | 'late', number> | null;
  explore_phase: 'early' | 'middle' | 'late' | null;
  why: string | null;
  nights: number;
  night_date: string | null;
  phases: Record<'early' | 'middle' | 'late', string>;
  neutral_f?: number | null;
}

export interface SmartWakeStatus {
  vibration: boolean;
  ringing_since: string | null;
  room_lights: boolean;
  lamp: boolean;
  last: { fire: string; why: string; stage: string | null } | null;
}

export interface TonightResponse {
  mode: 'auto' | 'manual' | 'view' | 'paused' | 'away';
  state: string;
  target_temp_f: number;
  power_on: boolean;
  away: boolean;
  wake: WakeInfo | null;
  smart_wake?: SmartWakeStatus | null;
  session_mode: 'night' | 'induce' | 'nap';
  nap: NapPlan | null;
  nap_deadline: string | null;
  device?: DeviceStatus | null;
  thermal_health?: ThermalHealth | null;
  bed_now?: BedNow | null;
  stale?: boolean;
  daemon_alive?: boolean;
  schedule: Schedule | null;
  recommendation: Recommendation;
  setpoint: SetpointInfo | null;
}

export interface SetpointInfo {
  version: string;
  source: string;
  neutral_f: number;
  deep_bias_f: number;
  rem_warm_offset_f: number;
  wake_ramp_f: number;
  composite_bed_weight: number;
}

export interface NightSummary {
  date: string;
  total_sleep_min: number;
  // Physiology-derived fields: null when neither the Pod nor the watch reported them, rather
  // than a real 0 -- never render these as if they were measured zeros.
  deep_min: number | null;
  rem_min: number | null;
  wake_events: number;
  sleep_efficiency: number;
  avg_hrv: number | null;
  outcome_score: number;
}

export interface NightSample {
  ts: string;
  stage: string;
  // Absent (null) rather than 0 when neither the Pod nor the watch reported it.
  heart_rate: number | null;
  hrv: number | null;
  bed_temp_f: number;
  room_temp_f: number;
}

export interface Intervention {
  ts: string | null;
  state: string;
  action: string;
  magnitude_f: number;
  reason: string;
}

export interface Note {
  date: string;
  text: string;
}

export interface MLOverview {
  baselines: Record<string, number>;
  setpoint: SetpointInfo;
  model_confidence: number;
  clean_nights: number;
  min_nights: number;
  recommendation: Recommendation;
  actions: Array<{
    date: string;
    action: string;
    source: string;
    confidence: number;
    reward: number | null;
  }>;
  phenotype: Array<{ feature: string; r: number; n: number }>;
}

export interface TrendPoint {
  date: string;
  value: number;
}

export interface TrendsResponse {
  metric: string;
  points: TrendPoint[];
}

export interface EffectivenessResponse {
  by_action: Array<{ action: string; n: number; mean_reward: number }>;
}

export interface SettingsResponse {
  stored: Record<string, number | string | boolean>;
  defaults: {
    neutral_temp_f: number;
    deep_bias_temp_f: number;
    wake_ramp_temp_f: number;
    wake_window_min: number;
    wake_vibration_power: number;
    max_step_f: number;
    hrv_target_ms: number;
    wake_events_max: number;
    pod_guard?: boolean;
    thermal_trial?: boolean;
  };
}

export interface PhoneSensor {
  updated?: string;
  source?: string;
  age_seconds?: number | null;
  movement?: number | null;
  hr?: number | null;
  hrv?: number | null;
  streaming: boolean;
  fusing: boolean;
  in_bed?: boolean;
}

export interface CardiacSensor {
  updated?: string;
  source?: string;
  age_seconds?: number | null;
  hr?: number | null;
  hrv?: number | null;
  streaming: boolean;
}

export interface ActigraphySensor {
  age_seconds?: number | null;
  source?: string;
  pim?: number | null;
  movement_index?: number | null;
  n?: number | null;
  fs?: number | null;
  streaming: boolean;
}

export interface SensorFusion {
  hr_source?: string | null;
  movement_source?: string | null;
  movement_index?: number | null;
  stage?: string | null;
  stage_confidence?: number | null;
  stage_source?: string | null;
  bed_presence?: boolean | null;
  phone_fused: boolean;
}

export interface AdminHealth {
  daemon: { alive: boolean; updated: string; stale: boolean; live?: boolean; dry_run?: boolean };
  sources: Record<string, { ok: boolean; last_ok?: string; error?: string }>;
  phone_sensor?: PhoneSensor | null;
  cardiac?: CardiacSensor | null;
  actigraphy?: ActigraphySensor | null;
  sensor_fusion?: SensorFusion | null;
  pending_commands: number;
}

export interface LogEntry {
  ts: string;
  level: string;
  message: string;
}

export interface AuthUser {
  username: string;
  display_name?: string;
}

export interface CommandResponse {
  queued: boolean;
  command_id: string;
}

export interface MaintenanceSummary {
  recurring_wake_times: string[];
  personal_warm_threshold_f: number | null;
  avg_wake_events: number | null;
  avg_waso_min: number | null;
  recent: Array<{ date: string; wake_events: number; waso_min: number | null }>;
  profile_source?: string;
  response_lag_min?: number;
  lead_times_min?: Record<string, number>;
  lead_source?: string;
  precool_efficacy?: Record<string, { n: number; prevented: number; rate: number | null; mean_lead: number | null }>;
  strategy: string;
}

// ---- wake review: the "I'm awake" flow ----
export interface SuspectedAwakening {
  ts: string;
  minutes: number;
  n_ticks: number;
  stages: string[];
}

export type WakeVerdictValue = 'yes' | 'no' | 'unsure';

export interface WakeVerdict {
  ts: string;
  verdict: WakeVerdictValue;
}

export interface WakeReview {
  night_date: string;
  ts: string;
  rested: number | null;
  temperature: string | null;
  onset_feel: string | null;
  note: string | null;
  verdicts: WakeVerdict[];
}

export interface WakeReviewPayload {
  night_date: string;
  awakenings: SuspectedAwakening[];
  review: WakeReview | null;
}

export interface WakeReviewSubmission {
  night_date: string;
  rested?: number | null;
  temperature?: string | null;
  onset_feel?: string | null;
  note?: string | null;
  verdicts?: WakeVerdict[];
}

export interface CheckInStatus {
  due: boolean;
  date: string | null;
  last_night: NightSummary | null;
  perfect_sleep: PerfectSleep | null;
}

export interface CheckInPayload {
  date?: string;
  rested?: number;
  grogginess?: number;
  daytime_energy?: number;
  awakenings_felt?: number;
  onset_feel?: string;
  factors?: Record<string, boolean>;
}

export interface CheckInResult {
  date: string;
  subjective: Record<string, number | string | null>;
  perfect_sleep?: PerfectSleep;
  objective?: Record<string, number | null>;
  insights?: string[];
}

export interface PreemptionResponse {
  preempting: boolean;
  wake_risk: number | null;
  risk_reasons: string[];
  precursor_score: number | null;
  precursor_reasons: string[];
  recurring_wake_times: string[];
  precool_efficacy: Record<string, { n: number; prevented: number; rate: number | null; mean_lead: number | null }>;
  prevention?: {
    acted: number;
    withheld: number;
    wake_rate_acted: number | null;
    wake_rate_withheld: number | null;
    prevented_share: number | null;
    verdict: string;
    by_dose: Record<string, { episodes: number; wake_rate: number | null }>;
    recall: { awakenings: number; caught: number; recall: number | null } | null;
  };
  stale: boolean;
}

export interface ReadinessFlag {
  flag: string;
  severity: 'low' | 'medium' | 'high';
  message: string;
}

export interface ReadinessResponse {
  available: boolean;
  score?: number;
  band?: 'impaired' | 'compromised' | 'adequate' | 'prime';
  components?: { sleep_quality: number; recovery: number; continuity: number };
  debt_min?: number;
  flags?: ReadinessFlag[];
  recommendation?: string;
  date?: string;
  mode?: string;
}

export interface WeatherForecastDetail {
  start_f: number;
  end_f: number;
  low_f: number;
  high_f: number;
  trend: string;
  hours: Array<{ hour: string; temp_f: number }>;
}

export interface WeatherForecast {
  source: string;
  bias_f: number;
  pre_cool: boolean;
  trend: 'warming' | 'cooling' | 'stable' | null;
  overnight_low_f: number | null;
  overnight_high_f: number | null;
  overnight_mean_f?: number | null;
  reason: string;
  forecast?: WeatherForecastDetail;
}

export interface AwakeningCause {
  factor: string;
  weight: number;
  detail: string;
}

export interface AwakeningEvent {
  night_date: string;
  time: string | null;
  bed_temp_f: number | null;
  room_temp_f: number | null;
  heart_rate: number | null;
  hrv: number | null;
  stage_before: string | null;
  likely_causes: AwakeningCause[];
  top_cause: string;
}

export interface SuggestedExperiment {
  name: string;
  hypothesis: string;
  variable: string;
  metric: string;
  min_nights_per_arm: number;
  washout_nights: number;
  arm_a: { label: string; params: Record<string, unknown> };
  arm_b: { label: string; params: Record<string, unknown> };
  reason: string;
}

export interface ForensicsResponse {
  events: AwakeningEvent[];
  summary: {
    n_awakenings: number;
    top_factors: Array<{ factor: string; count: number }>;
  };
  suggested_experiment?: SuggestedExperiment | null;
}

export interface Analysis {
  metric: string;
  lower_better: boolean;
  control: { n: number; mean: number | null; sd: number | null };
  treatment: { n: number; mean: number | null; sd: number | null };
  diff: number | null;
  effect_size: number | null;
  winner: string | null;
  enough_data: boolean;
  // paired multi-cycle analysis (optional; older results may omit)
  n_cycles?: number;
  cycle_diffs?: number[];
  ci?: [number, number] | null;
  washout_nights?: number;
  recommendation: string;
}

export interface Experiment {
  id: number;
  name: string;
  hypothesis: string;
  variable: string;
  arm_a: { label: string; params: Record<string, unknown> };
  arm_b: { label: string; params: Record<string, unknown> };
  metric: string;
  min_nights_per_arm: number;
  status: 'active' | 'complete' | 'stopped';
  created: string;
  assignments: Record<string, 'a' | 'b'>;
  result: Analysis | null;
}

export interface CreateExperimentBody {
  name: string;
  hypothesis: string;
  variable: string;
  metric: string;
  min_nights_per_arm: number;
  washout_nights?: number;
  arm_a: { label: string; params: Record<string, unknown> };
  arm_b: { label: string; params: Record<string, unknown> };
}

export interface ExperimentAnalyzeResponse {
  experiment: Experiment;
  analysis: Analysis;
}

export interface VapidKeyResponse {
  public_key: string | null;
  configured: boolean;
}

export interface PushSubscribeBody {
  endpoint: string;
  keys: { p256dh: string; auth: string };
}

// ---------------------------------------------------------------------------
// Interpretability ("why did it do that?" / "what's it learned?")
// ---------------------------------------------------------------------------

export interface InsightDecision {
  ts: string | null;
  night_date: string | null;
  state: string | null;
  objective: string | null;
  intent: string | null;
  action: string | null;
  target_temp_f: number | null;
  target_level: number | null;
  confidence: number | null;
  reason: string | null;
  moved: boolean;
  magnitude_f: number | null;
}

export interface InsightsDecisionsResponse {
  decisions: InsightDecision[];
  n: number;
}

export interface InsightParameter {
  name: string;
  value: number | number[] | string | null;
  source: string | null;
  confidence: number | null;
  version?: number | null;
  what: string;
}

export interface InsightsParametersResponse {
  parameters: InsightParameter[];
  n: number;
}

// ---- Standing efficacy trial: "does the controller help?" -----------------

export interface EfficacyConfig {
  enabled: boolean;
  block_nights: number;
}

export interface EfficacyMetricStat {
  n: number;
  mean: number | null;
  sd: number | null;
}

export interface EfficacyMetricComparison {
  controlled: EfficacyMetricStat;
  held: EfficacyMetricStat;
  diff_held_minus_controlled: number | null;
  ci: [number, number] | null;
  p_value: number | null;
  lower_better: boolean;
}

export interface EfficacyAnalysis {
  enough_data: boolean;
  min_n_per_arm: number;
  n_controlled: number;
  n_held: number;
  metrics: {
    wake_events: EfficacyMetricComparison;
    deep_pct: EfficacyMetricComparison;
    efficiency: EfficacyMetricComparison;
  };
  verdict: string;
}

export interface EfficacyStatusResponse {
  config: EfficacyConfig;
  analysis: EfficacyAnalysis;
}

// ---- n-of-1 thermal dose-response trial: "what maintenance offset works best for ME?" ----
// Mirrors sleepctl.ml.thermal_trial.analyze_dose_response(). Disabled by default -- unlike the
// efficacy trial above, this changes what temperature the bed actually runs at overnight.

export interface ThermalTrialConfig {
  enabled: boolean;
  offset_ladder_f: number[];
  control_offset_f: number;
  comfort_band_f: number;
  experimental_fraction: number;
  min_nights_before_verdict: number;
}

export interface ThermalTrialArmStat {
  offset_f: number;
  n: number;
  mean_wake_events: number | null;
  se_wake_events: number | null;
  mean_deep_min: number | null;
  mean_sleep_efficiency: number | null;
  mean_hrv: number | null;
  mean_subjective_rating: number | null;
}

export interface ThermalTrialComparison {
  offset_f: number;
  diff_vs_control: number | null;
  ci_low: number | null;
  ci_high: number | null;
  p: number | null;
  n: number;
  n_control: number;
}

export interface ThermalTrialTrendPoint {
  offset_f: number;
  mean_wake_events: number;
}

export interface ThermalTrialTrend {
  direction: 'insufficient_data' | 'warmer_is_better' | 'cooler_is_better' | 'no_clear_trend';
  note: string;
  points: ThermalTrialTrendPoint[];
}

export interface ThermalTrialAnalysis {
  control_arm: string;
  min_nights_per_arm: number;
  confident: boolean;
  arms: Record<string, ThermalTrialArmStat>;
  comparisons: Record<string, ThermalTrialComparison>;
  trend: ThermalTrialTrend;
  verdict: string;
}

export interface ThermalDoseResponseResponse {
  config: ThermalTrialConfig;
  n_nights_planned: number;
  n_eligible: number;
  n_ineligible: number;
  n_resolved: number;
  analysis: ThermalTrialAnalysis;
}

// ---- Advisory CBT-I sleep-window guidance: never changes controller behavior -----------------
// Mirrors app/services.cbti_advice() (sleepctl.cbti.recommend_sleep_window +
// stimulus_control_tips).

export type CBTIDirection = 'compress' | 'expand' | 'hold';

export interface CBTIAdviceResponse {
  direction: CBTIDirection;
  recommended_tib_min: number;
  change_min: number;
  rationale: string;
  confidence: number;
  safety_notes: string[];
  baseline_tib_min: number | null;
  mean_efficiency: number | null;
  mean_total_sleep_min: number | null;
  eligible_nights: number;
  upcoming_high_stakes: boolean;
  tips: string[];
  advisory_only: true;
}

// ---------------------------------------------------------------------------
// Fetch wrapper
// ---------------------------------------------------------------------------

class ApiError extends Error {
  constructor(public status: number, message: string) {
    super(message);
    this.name = 'ApiError';
  }
}

async function apiFetch<T>(
  path: string,
  options: RequestInit = {}
): Promise<T> {
  const res = await fetch(path, {
    credentials: 'include',
    headers: {
      'Content-Type': 'application/json',
      ...(options.headers as Record<string, string>),
    },
    ...options,
  });

  if (res.status === 401) {
    if (typeof window !== 'undefined') {
      window.location.href = '/login';
    }
    throw new ApiError(401, 'Unauthorized');
  }

  if (!res.ok) {
    const text = await res.text().catch(() => res.statusText);
    throw new ApiError(res.status, text);
  }

  // 204 No Content
  if (res.status === 204) {
    return undefined as unknown as T;
  }

  return res.json() as Promise<T>;
}

// ---------------------------------------------------------------------------
// API methods
// ---------------------------------------------------------------------------

export interface GymConfig {
  enabled: boolean;
  early_offset_min: number;
  sufficient_sleep_h: number;
  min_safe_sleep_h: number;
  opportunity_value: number;
  lean: 'protect' | 'balanced' | 'push';
  gym_days: number[] | null;
}

export interface GymAdvice {
  recommend: 'go' | 'sleep_in' | 'off' | 'rest_day';
  go_score: number;
  confidence: number;
  headline: string;
  early_wake_time: string | null;
  normal_wake_time: string | null;
  projected_gym_sleep_h: number | null;
  projected_sleepin_sleep_h: number | null;
  reasons: string[];
  enabled: boolean;
}

export interface WakePlan {
  gym_enabled: boolean;
  recommend: 'go' | 'sleep_in' | 'off' | 'rest_day';
  normal_wake: string | null;
  effective_wake: string | null;
  moved_earlier: boolean;
  smart_window_min: number;
  thermal_dawn_min: number;
  silent_only: boolean;
  vibration_ladder: number[];
  headline: string | null;
  live: { phase: string; vibration_power: number; reason: string; vibration_pulse?: string } | null;
  dawn_light?: {
    enabled: boolean;
    sunrise: boolean;
    therapy: boolean;
    dawn_ramp_min: number;
    post_wake_hold_min: number;
  };
  cold_snap?: {
    available: boolean;
    enabled: boolean;
    active: boolean;
    note: string;
  };
  readiness?: {
    buffer_min: number;
    minutes_earlier_than_usual: number;
    sleep_debt_min: number;
    note: string;
    caffeine: {
      recommend: boolean;
      dose_mg: number;
      onset: string;
      strength: string;
      note: string;
    };
  };
  learned?: {
    window_min: number;
    p_wake_liftable: number;
    n: number;
    is_personalized: boolean;
    rationale: string;
    thermal?: {
      wake_f: number;
      direction: string;
      n: number;
      is_personalized: boolean;
      rationale: string;
    };
  };
}

export interface HueConfig {
  enabled: boolean;
  bridge_ip: string | null;
  target_ids: string[];
  therapy_ids: string[];
  kind: string;
  wind_down?: boolean;
  path_light?: boolean;
  paired: boolean;
}

export interface PlugConfig {
  enabled: boolean;
  backend: string; // "tuya" (local Wi-Fi) | "http" (on/off URLs)
  max_on_min: number;
  config: Record<string, string>; // local_key comes back masked as "***"
  configured: boolean;
}

export interface PlugScan {
  ok: boolean;
  devices: { kind?: 'wiz' | 'tuya'; ip: string; device_id?: string; version?: string; module?: string }[];
  configured?: boolean;
  error?: string;
  hint?: string | null;
}

export interface PlugCloudSetup {
  ok: boolean;
  error?: string;
  choose?: { device_id: string; name?: string; on_lan: boolean }[];
  plug?: { name: string; device_id: string; ip: string | null; version: string };
  found_on_lan?: boolean;
}

/** The phone alarm (ntfy or Pushover) that rings at the wake until "I'm awake". Secrets come
 *  back masked as "***"; the ntfy topic is only ever shown by `phoneAlarmSetup`. */
export interface PhoneAlarmConfig {
  enabled: boolean;
  backend: 'ntfy' | 'pushover';
  configured: boolean;
  ntfy: { server: string; topic: string };
  pushover: { user_key: string; app_token: string };
  click_url: string;
}

export interface PhoneAlarmUpdate {
  enabled?: boolean;
  backend?: 'ntfy' | 'pushover';
  ntfy?: { server?: string };
  pushover?: { user_key?: string; app_token?: string };
  generate_topic?: boolean;
}

export interface PhoneAlarmSetup {
  backend: string;
  server: string;
  topic: string;
  subscribe_url: string;
}

export interface Backtest {
  nights: number;
  controller: Record<string, number>;
  baseline: Record<string, number>;
  delta: Record<string, number>;
  safety: { max_step_f: number; max_step_limit: number; out_of_bounds_ticks: number };
  improved: boolean;
}

export interface ShiftNap {
  type: string;
  when: string;
  duration_min: number;
  reason: string;
}

interface PhaseLearned {
  is_personalized: boolean;
  n: number;
  rationale: string;
  [k: string]: unknown;
}
export interface LearningPhases {
  onset: {
    label: string;
    knob: string;
    n: number;
    per_mode: Record<string, PhaseLearned>;
  };
  maintenance: {
    label: string;
    knob: string;
    settle_nudge_f: number;
    settle_direction: string;
    precool_events: number;
    is_personalized: boolean;
  };
  wake: {
    label: string;
    knob: string;
    n: number;
    window_per_mode: Record<string, PhaseLearned>;
    thermal_per_mode: Record<string, PhaseLearned>;
  };
}

export interface ShiftPlan {
  debt_min: number;
  debt_h: number;
  debt_band: 'none' | 'mild' | 'moderate' | 'severe';
  tonight_target_min: number;
  tonight_target_h: number;
  naps: ShiftNap[];
  anchor_window: string | null;
  warnings: string[];
  strategy: string;
  rationale: string;
  banking: string | null;
  shift_enabled: boolean;
  next_shift: string | null;
  next_shift_kind: string;
  // Calendar-driven shifts: which source produced next_shift, the shift's end (if known), and
  // (for a day shift only) the auto-wake time the daemon will arm — null for a night shift.
  next_shift_source?: 'manual' | 'calendar' | null;
  shift_end?: string | null;
  recommended_wake?: string | null;
}

export interface ShiftConfig {
  enabled: boolean;
  next_shift: string | null;
  kind: string;
  source?: 'manual' | 'calendar';
  shift_end?: string | null;
}

export interface SelfTestCheck {
  name: string;
  passed: boolean | null;
  detail: string;
  metrics?: Record<string, unknown>;
}

export interface SelfTestReport {
  mode: string;
  running: boolean;
  aborted: boolean;
  phase: string;
  overall_passed: boolean | null;
  n_fail: number;
  checks: SelfTestCheck[];
  calibration: {
    cool_levels_per_min: number | null;
    heat_levels_per_min: number | null;
    cool_f_per_min: number | null;
    heat_f_per_min: number | null;
    cool_lag_min: number | null;
    heat_lag_min: number | null;
    warmback_levels_per_min?: number | null;
    warmback_lag_min?: number | null;
  } | null;
  resting_baseline: {
    hr: number | null;
    hrv: number | null;
    rr: number | null;
    movement: number | null;
    n_samples: number | null;
  } | null;
  simulated?: boolean;
}

export interface ComfortProfile {
  neutral_f: number | null;
  cool_edge_f: number | null;
  warm_edge_f: number | null;
}

export interface ComfortCalState {
  running: boolean;
  cancelled: boolean;
  step?: number;
  n_steps?: number;
  current_target_f?: number | null;
  ratings?: { f: number; rating: number }[];
  result?: ComfortProfile | null;
}

export interface ComfortStatus {
  comfort_cal: ComfortCalState | null;
  profile: (ComfortProfile & { ratings?: { f: number; rating: number }[] }) | null;
}

// ---- Circadian phase model + OAuth-free calendar ingest (#10) ----
export interface WakeMaintenanceZone {
  start_clock: string;
  end_clock: string;
}

export interface CircadianEstimate {
  n_nights_habitual: number;
  n_nights_recent: number;
  habitual_midpoint_clock: string | null;
  habitual_sleep_start_clock: string | null;
  habitual_sleep_end_clock: string | null;
  recent_midpoint_clock: string | null;
  phase_shift_hours: number | null;
  confidence: number;
  wake_maintenance_zone: WakeMaintenanceZone | null;
  note: string;
}

export interface CalendarConfig {
  enabled: boolean;
  configured: boolean;
  ics_url_masked: string | null;
}

export interface CalendarEvent {
  start: string;
  end: string | null;
  summary: string;
  all_day: boolean;
}

export interface CalendarEventsResponse {
  ok: boolean;
  configured: boolean;
  error?: string | null;
  events: CalendarEvent[];
  next_wake_time: string | null;
}

export interface SelfTestStatus {
  self_test: SelfTestReport | null;
  calibration: Record<string, number | string | null> | null;
}

export const api = {
  // Validation backtest
  runBacktest: () => apiFetch<Backtest>('/api/admin/backtest', { method: 'POST' }),

  // On-bed self-test / thermal calibration
  startSelfTest: (mode: 'full' | 'gentle' | 'sensing' = 'full') =>
    apiFetch<{ queued: string }>('/api/control/self-test', {
      method: 'POST',
      body: JSON.stringify({ mode }),
    }),
  cancelSelfTest: () =>
    apiFetch<{ queued: string }>('/api/control/self-test/cancel', { method: 'POST' }),
  selfTestStatus: () => apiFetch<SelfTestStatus>('/api/control/self-test'),

  // Interactive in-bed comfort mapping
  startComfortCal: (steps_f?: number[]) =>
    apiFetch<{ queued: string }>('/api/control/comfort-cal', {
      method: 'POST',
      body: JSON.stringify(steps_f ? { steps_f } : {}),
    }),
  rateComfort: (rating: number) =>
    apiFetch<{ queued: string }>('/api/control/comfort-cal/rate', {
      method: 'POST',
      body: JSON.stringify({ rating }),
    }),
  cancelComfortCal: () =>
    apiFetch<{ queued: string }>('/api/control/comfort-cal/cancel', { method: 'POST' }),
  comfortCalStatus: () => apiFetch<ComfortStatus>('/api/control/comfort-cal'),

  // Gym advisor
  gymAdvice: () => apiFetch<GymAdvice>('/api/gym/advice'),
  wakePlan: () => apiFetch<WakePlan>('/api/wake/plan'),
  learningPhases: () => apiFetch<LearningPhases>('/api/learning/phases'),

  // Cross-shift sleep plan (debt, banking, naps, anchor)
  shiftPlan: () => apiFetch<ShiftPlan>('/api/shift/plan'),
  shiftConfigUpdate: (values: Partial<ShiftConfig>) =>
    apiFetch<ShiftConfig>('/api/shift/config', { method: 'PUT', body: JSON.stringify(values) }),

  // Hue dawn light
  hueConfig: () => apiFetch<HueConfig>('/api/wake/light/config'),
  hueConfigUpdate: (values: Partial<Omit<HueConfig, 'paired'>>) =>
    apiFetch<HueConfig>('/api/wake/light/config', { method: 'PUT', body: JSON.stringify(values) }),
  huePair: (bridge_ip?: string) =>
    apiFetch<{ ok: boolean; error?: string; bridge_ip?: string; paired?: boolean }>(
      '/api/wake/light/pair',
      { method: 'POST', body: JSON.stringify({ bridge_ip: bridge_ip ?? null }) }
    ),
  hueLights: () => apiFetch<{ lights?: Record<string, string>; groups?: Record<string, string>; error?: string }>('/api/wake/light/lights'),
  hueTest: () => apiFetch<{ ok: boolean; error?: string }>('/api/wake/light/test', { method: 'POST' }),
  // Wake light on a Wi-Fi smart plug (10k-lux therapy lamp)
  plugConfig: () => apiFetch<PlugConfig>('/api/wake/plug/config'),
  plugConfigUpdate: (values: Partial<Omit<PlugConfig, 'configured'>>) =>
    apiFetch<PlugConfig>('/api/wake/plug/config', { method: 'PUT', body: JSON.stringify(values) }),
  plugScan: () => apiFetch<PlugScan>('/api/wake/plug/scan', { method: 'POST' }),
  plugTuyaCloud: (b: { region: string; api_key: string; api_secret: string; device_id?: string }) =>
    apiFetch<PlugCloudSetup>('/api/wake/plug/tuya-cloud', { method: 'POST', body: JSON.stringify(b) }),
  plugTest: (on: boolean) =>
    apiFetch<{ ok: boolean; backend: string; commanded: boolean }>(`/api/wake/plug/test?on=${on}`, {
      method: 'POST',
    }),
  // Phone alarm (ntfy / Pushover): rings at the wake until "I'm awake"
  phoneAlarmConfig: () => apiFetch<PhoneAlarmConfig>('/api/wake/phone-alarm/config'),
  phoneAlarmUpdate: (values: PhoneAlarmUpdate) =>
    apiFetch<PhoneAlarmConfig>('/api/wake/phone-alarm/config', { method: 'PUT', body: JSON.stringify(values) }),
  phoneAlarmSetup: () => apiFetch<PhoneAlarmSetup>('/api/wake/phone-alarm/setup'),
  phoneAlarmTest: () =>
    apiFetch<{ ok: boolean; backend: string; error?: string | null }>('/api/wake/phone-alarm/test', {
      method: 'POST',
    }),
  autopilotSet: (enabled: boolean) =>
    apiFetch<{ queued: string }>('/api/autopilot', { method: 'POST', body: JSON.stringify({ enabled }) }),
  wakeTest: (opts?: { vibration?: boolean; lamp?: boolean; hue?: boolean }) =>
    apiFetch<{ queued: string }>('/api/wake/test', { method: 'POST', body: JSON.stringify(opts ?? {}) }),
  wakeLight: (on: boolean, minutes?: number) =>
    apiFetch<{ queued: string }>('/api/wake/light', {
      method: 'POST',
      body: JSON.stringify({ on, minutes: minutes ?? null }),
    }),
  gymConfig: () => apiFetch<{ config: GymConfig }>('/api/gym/config'),
  gymConfigUpdate: (values: Partial<GymConfig>) =>
    apiFetch<{ config: GymConfig }>('/api/gym/config', {
      method: 'PUT',
      body: JSON.stringify(values),
    }),

  // Auth
  login: (username: string, password: string, remember = true) =>
    apiFetch<{ token: string; user: AuthUser; remember: boolean }>('/api/auth/login', {
      method: 'POST',
      body: JSON.stringify({ username, password, remember }),
    }),

  logout: () => apiFetch<void>('/api/auth/logout', { method: 'POST' }),

  me: () => apiFetch<{ user: AuthUser }>('/api/auth/me'),

  // Status
  status: () => apiFetch<StatusResponse>('/api/status'),

  // Tonight
  tonight: () => apiFetch<TonightResponse>('/api/tonight'),

  setTemp: (target_f: number) =>
    apiFetch<void>('/api/tonight/temp', {
      method: 'POST',
      // "web": only the web dashboard keeps the accidental-tap guard (app/Watch changes are exact)
      body: JSON.stringify({ target_f, source: 'web' }),
    }),

  // Realtime +/- adjustment (applies within ~1s via the daemon's fast command poll)
  nudgeTemp: (delta_f: number) =>
    apiFetch<void>('/api/tonight/temp/nudge', {
      method: 'POST',
      body: JSON.stringify({ delta_f, source: 'web' }),
    }),

  setMode: (mode: 'auto' | 'manual' | 'view') =>
    apiFetch<void>('/api/tonight/mode', {
      method: 'POST',
      body: JSON.stringify({ mode }),
    }),

  setWake: (
    wake_time: string,
    window_min?: number,
    vibration_power?: number,
    thermal_level?: number,
    night_type?: string
  ) =>
    apiFetch<void>('/api/tonight/wake', {
      method: 'POST',
      body: JSON.stringify({ wake_time, window_min, vibration_power, thermal_level, night_type }),
    }),

  clearWake: () => apiFetch<void>('/api/tonight/wake', { method: 'DELETE' }),

  plan: () => apiFetch<SleepPlan>('/api/tonight/plan'),

  maintenance: () => apiFetch<MaintenanceSummary>('/api/maintenance'),

  // On-demand onset induction + naps
  induceSleep: () => apiFetch<CommandResponse>('/api/tonight/induce', { method: 'POST' }),

  startNap: (duration_min?: number, wake_time?: string) =>
    apiFetch<CommandResponse>('/api/tonight/nap', {
      method: 'POST',
      body: JSON.stringify({ duration_min, wake_time }),
    }),

  napPreview: (duration_min?: number, wake_time?: string) =>
    apiFetch<NapPlan>('/api/tonight/nap/preview', {
      method: 'POST',
      body: JSON.stringify({ duration_min, wake_time }),
    }),

  endSession: () => apiFetch<CommandResponse>('/api/tonight/session/end', { method: 'POST' }),

  // "I'm awake": ends the session and hands back the night's suspected awakenings to review
  wakeUp: () => apiFetch<WakeReviewPayload>('/api/tonight/wake-up', { method: 'POST' }),
  calibrateRoom: (thermometerF: number) =>
    apiFetch<CommandResponse>('/api/room/calibrate', {
      method: 'POST',
      body: JSON.stringify({ thermometer_f: thermometerF }),
    }),
  snooze: (minutes?: number) =>
    apiFetch<CommandResponse>('/api/tonight/snooze', {
      method: 'POST',
      body: JSON.stringify(minutes ? { minutes } : {}),
    }),

  wakeReview: (date?: string) =>
    apiFetch<WakeReviewPayload>(
      date ? `/api/tonight/wake-review?date=${date}` : '/api/tonight/wake-review'),

  submitWakeReview: (payload: WakeReviewSubmission) =>
    apiFetch<{ ok: boolean; verdicts: number }>('/api/tonight/wake-review', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),

  // Wake-up exit survey (morning check-in)
  checkinStatus: () => apiFetch<CheckInStatus>('/api/checkin/status'),

  submitCheckin: (payload: CheckInPayload) =>
    apiFetch<CheckInResult>('/api/checkin', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),

  // Power / away / prime — parity with the Eight Sleep app's bed controls
  powerOn: () => apiFetch<CommandResponse>('/api/control/power-on', { method: 'POST' }),
  powerOff: () => apiFetch<CommandResponse>('/api/control/power-off', { method: 'POST' }),
  awayOn: () => apiFetch<CommandResponse>('/api/control/away-on', { method: 'POST' }),
  awayOff: () => apiFetch<CommandResponse>('/api/control/away-off', { method: 'POST' }),
  prime: () => apiFetch<CommandResponse>('/api/control/prime', { method: 'POST' }),

  // Control
  control: (cmd: 'start' | 'pause' | 'resume' | 'stop' | 'safe-default') =>
    apiFetch<CommandResponse>(`/api/control/${cmd}`, { method: 'POST' }),

  // Nights
  nights: (limit = 30) =>
    apiFetch<NightSummary[]>(`/api/nights?limit=${limit}`),

  night: (date: string) => apiFetch<NightSummary>(`/api/nights/${date}`),

  nightSamples: (date: string) =>
    apiFetch<NightSample[]>(`/api/nights/${date}/samples`),

  // Interventions
  interventions: (limit = 50) =>
    apiFetch<Intervention[]>(`/api/interventions?limit=${limit}`),

  // Notes
  notes: (date?: string) =>
    apiFetch<Note[]>(date ? `/api/notes?date=${date}` : '/api/notes'),

  saveNote: (date: string, text: string) =>
    apiFetch<Note>('/api/notes', {
      method: 'POST',
      body: JSON.stringify({ date, text }),
    }),

  // ML
  mlOverview: () => apiFetch<MLOverview>('/api/ml/overview'),

  // Analytics
  trends: (metric: string, window = 30) =>
    apiFetch<TrendsResponse>(
      `/api/analytics/trends?metric=${metric}&window=${window}`
    ),

  effectiveness: () =>
    apiFetch<EffectivenessResponse>('/api/analytics/effectiveness'),

  // Settings
  settings: () => apiFetch<SettingsResponse>('/api/settings'),

  saveSettings: (values: Record<string, number | string | boolean>) =>
    apiFetch<SettingsResponse>('/api/settings', {
      method: 'PUT',
      body: JSON.stringify({ values }),
    }),

  // Admin
  adminHealth: () => apiFetch<AdminHealth>('/api/admin/health'),

  adminLogs: (limit = 50) =>
    apiFetch<LogEntry[]>(`/api/admin/logs?limit=${limit}`),

  // Alerts
  alerts: () => apiFetch<Alert[]>('/api/alerts'),

  ackAlert: (id: string) =>
    apiFetch<void>(`/api/alerts/${id}/ack`, { method: 'POST' }),

  // Predictive pre-emption
  preemption: () => apiFetch<PreemptionResponse>('/api/predictive/preemption'),

  // Morning readiness
  readiness: () => apiFetch<ReadinessResponse>('/api/morning/readiness'),

  // Weather feed-forward
  weatherForecast: () => apiFetch<WeatherForecast>('/api/weather/forecast'),

  // Awakening forensics
  forensics: (limit = 20) =>
    apiFetch<ForensicsResponse>(`/api/forensics/awakenings?limit=${limit}`),

  // Experiments (A/B testing)
  experiments: () =>
    apiFetch<{ experiments: Experiment[] }>('/api/experiments'),

  createExperiment: (body: CreateExperimentBody) =>
    apiFetch<Experiment>('/api/experiments', {
      method: 'POST',
      body: JSON.stringify(body),
    }),

  analyzeExperiment: (id: number) =>
    apiFetch<ExperimentAnalyzeResponse>(`/api/experiments/${id}/analyze`),

  stopExperiment: (id: number) =>
    apiFetch<Experiment>(`/api/experiments/${id}/stop`, { method: 'POST' }),

  // Interpretability: "why did it do that?" / "what's it learned?"
  insightsDecisions: (limit = 50) =>
    apiFetch<InsightsDecisionsResponse>(`/api/insights/decisions?limit=${limit}`),

  insightsParameters: () =>
    apiFetch<InsightsParametersResponse>('/api/insights/parameters'),
  // Meta-learning ledger: what every learner currently reports + advisory contradictions
  learningLedger: () => apiFetch<LearningLedgerResponse>('/api/learning/ledger'),
  // Web Push (silent-outage alerts -> phone)
  vapidPublicKey: () => apiFetch<VapidKeyResponse>('/api/push/vapid-public-key'),

  pushSubscribe: (body: PushSubscribeBody) =>
    apiFetch<{ ok: boolean }>('/api/push/subscribe', {
      method: 'POST',
      body: JSON.stringify(body),
    }),

  pushUnsubscribe: (endpoint: string) =>
    apiFetch<{ ok: boolean }>('/api/push/unsubscribe', {
      method: 'POST',
      body: JSON.stringify({ endpoint }),
    }),
  // Circadian phase estimate + wake-maintenance zone
  circadian: () => apiFetch<CircadianEstimate>('/api/circadian'),

  // OAuth-free calendar (ICS) ingest
  calendarConfig: () => apiFetch<CalendarConfig>('/api/calendar/config'),
  calendarConfigUpdate: (values: { enabled?: boolean; ics_url?: string | null }) =>
    apiFetch<CalendarConfig>('/api/calendar/config', {
      method: 'PUT',
      body: JSON.stringify(values),
    }),
  calendarEvents: () => apiFetch<CalendarEventsResponse>('/api/calendar/events'),
  calendarRefresh: () =>
    apiFetch<CalendarEventsResponse>('/api/calendar/refresh', { method: 'POST' }),
  // Standing efficacy trial ("does the controller help?")
  efficacyStatus: () => apiFetch<EfficacyStatusResponse>('/api/efficacy'),

  efficacyConfig: () => apiFetch<EfficacyConfig>('/api/efficacy/config'),

  updateEfficacyConfig: (values: Partial<EfficacyConfig>) =>
    apiFetch<EfficacyConfig>('/api/efficacy/config', {
      method: 'PUT',
      body: JSON.stringify(values),
    }),
  // Data-quality gate (Feature #6)
  dataQuality: () => apiFetch<DataQualityResponse>('/api/safety/data-quality'),

  // Decision guardrail (Feature #8)
  guardrail: () => apiFetch<GuardrailResponse>('/api/safety/guardrail'),

  // n-of-1 thermal dose-response trial (personal maintenance-offset finder). Read-only —
  // enabled/disabled via config, not exposed as a dashboard toggle.
  thermalDoseResponse: () => apiFetch<ThermalDoseResponseResponse>('/api/thermal/dose-response'),

  // Advisory CBT-I sleep-window guidance. Read-only; never changes controller behavior.
  cbtiAdvice: () => apiFetch<CBTIAdviceResponse>('/api/cbti/advice'),
};

// ---------------------------------------------------------------------------
// Meta-learning ledger types (GET /learning/ledger)
// ---------------------------------------------------------------------------

export type LedgerSource = 'preset' | 'learned' | 'measured';
export type LedgerPhase = 'onset' | 'maintenance' | 'wake' | 'thermal';

export interface LedgerEntry {
  name: string;
  phase: LedgerPhase;
  value: number | null;
  unit: string;
  source: LedgerSource;
  maturity: number;
  confidence: number;
  note: string;
}

export interface LedgerContradiction {
  phase: string;
  a: string;
  b: string;
  combined_spread_f: number;
  message: string;
}

export interface LearningLedgerResponse {
  entries: LedgerEntry[];
  contradictions: LedgerContradiction[];
}

// SWR fetcher
export const fetcher = (url: string) =>
  fetch(url, { credentials: 'include' }).then((r) => {
    if (r.status === 401) {
      if (typeof window !== 'undefined') window.location.href = '/login';
      throw new Error('Unauthorized');
    }
    if (!r.ok) throw new Error(r.statusText);
    return r.json();
  });

// ---------------------------------------------------------------------------
// Data-quality gate (Feature #6) + decision guardrail (Feature #8) -- additive.
// ---------------------------------------------------------------------------

export interface DataQualityResponse {
  score: number | null;
  reasons: string[];
  top_reason: string | null;
  gating: boolean;
  stale: boolean;
}

export interface GuardrailFinding {
  code: string;
  severity: 'info' | 'warning' | 'critical';
  message: string;
}

export interface GuardrailResponse {
  triggered: boolean;
  critical: boolean;
  findings: GuardrailFinding[];
  stale: boolean;
}

// ---------------------------------------------------------------------------
// Diagnostics (web-facing): persistent health badge + /diagnostics page.
// Mirrors app/diagnostics.py's run_diagnostics() dict, served auth-gated at GET /diagnostics
// (session cookie, not the DIAG_TOKEN remote-access gate).
// ---------------------------------------------------------------------------

export type DiagStatus = 'ok' | 'warn' | 'fail' | 'info';
export type DiagVerdict = 'HEALTHY' | 'DEGRADED' | 'DOWN';

export interface DiagCheck {
  id: string;
  title: string;
  status: DiagStatus;
  detail: string;
  remedy: string | null;
}

export interface DiagnosticsReport {
  verdict: DiagVerdict;
  headline: string;
  primary_remedy: string | null;
  checks: DiagCheck[];
  generated_at: string;
  version: { sha: string | null; branch: string | null };
}

export interface DiagEvent {
  id: number;
  ts: string;
  category: string;
  severity: string;
  message?: string;
  data?: Record<string, unknown> | null;
  [k: string]: unknown;
}

/** GET /admin/tailscale-login. ``login_url`` is a CREDENTIAL (it lets whoever opens it join
 * the tailnet): render it as a link for the signed-in user and never log, copy or persist it. */
export interface TailscaleLogin {
  login_url: string | null;
}

export const diagnosticsApi = {
  summary: () => apiFetch<DiagnosticsReport>('/api/diagnostics'),
  events: (limit = 100) =>
    apiFetch<DiagEvent[]>(`/api/diagnostics/events?limit=${limit}`),
  tailscaleLogin: () => apiFetch<TailscaleLogin>('/api/admin/tailscale-login'),
};

// ---- wearable pipeline: connected / streaming / consumed, as three separate facts -----------
export type WearableVerdict =
  | 'streaming_full' | 'streaming_partial' | 'streaming_unused'
  | 'connected_silent' | 'refusing' | 'absent' | 'not_connected' | 'watch_idle' | 'unknown';

export interface WearablePipeline {
  verdict: WearableVerdict;
  headline: string;
  remedy?: string | null;
  streams: string[];
  link?: { state?: string | null; streams?: string[]; age_s?: number | null; shape?: string | null };
  hr?: { ok: boolean; age_s?: number | null; bpm?: number | null; hrv_ms?: number | null };
  ppi?: { ok: boolean; age_s?: number | null; intervals_5min?: number };
  acc?: { ok: boolean; age_s?: number | null; pim?: number | null; fs?: number | null };
  battery?: { pct?: number | null; age_h?: number | null };
  used?: {
    ticking?: boolean; in_session?: boolean; controller_state?: string | null;
    stage_source?: string | null; hr_source?: string | null; movement_source?: string | null;
    hr_history_n?: number; activity_history_n?: number; activity_units?: string | null;
    checks?: { id: string; ok: boolean; detail: string }[];
  };
}
