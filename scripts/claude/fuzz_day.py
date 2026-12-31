"""Random and broken days through the daytime analyses, against rules that must always hold.

    python scripts/claude/fuzz_day.py SEED        # 45 s; prints "clean" or the days that broke
"""
import os, random, sqlite3, sys, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from datetime import datetime, timedelta, timezone
from sleepctl.insight import synthetic, wiring
from sleepctl.learning import workouts, training_load, evening_recap, disruptors, passive_factors, morning, drivers, mood_insights, fitness_trend
seed = int(sys.argv[1]); R = random.Random(seed); bad = {}; n = 0; t0 = time.time()
def fail(k, d): bad.setdefault(k, []).append(d)
while time.time() - t0 < 45:
    n += 1; c = sqlite3.connect(':memory:'); synthetic.tables(c)
    c.execute("CREATE TABLE IF NOT EXISTS health_sleep (start TEXT, end TEXT, stage TEXT, source TEXT, received TEXT)")
    now = datetime(2026, R.choice([3, 11, 6]), R.randint(5, 25), R.randint(0, 23), R.randint(0, 59))   # clock changes nearby
    iso = lambda t: t.astimezone(timezone.utc).isoformat(timespec='seconds')
    put = lambda t, m, v: c.execute("INSERT OR REPLACE INTO apple_health (ts,metric,value,extra,received) VALUES (?,?,?,'{}','')", (iso(t), m, v))
    real = []; nights = []; stuck = R.random() < .4; hrdata = R.random() < .8
    for d in range(40):
        day = (now - timedelta(days=d)).replace(hour=0, minute=0)
        b = day + timedelta(hours=23, minutes=R.randint(-90, 120)); e = b + timedelta(hours=R.uniform(4, 9))
        if e < now and R.random() < .9:
            nights.append((b, e)); x = b
            while x < e:
                y = min(e, x + timedelta(minutes=R.randint(5, 60)))
                for src in R.sample(['apple', 'autosleep', 'eight'], R.randint(1, 3)):
                    c.execute("INSERT INTO health_sleep VALUES (?,?,?,?,'')", (iso(x), iso(y), R.choice(['core', 'deep', 'rem']), src))
                x = y
        if R.random() < .5:
            a = day + timedelta(hours=R.randint(6, 20), minutes=R.randint(0, 59)); m = R.randint(10, 100)
            if a + timedelta(minutes=m) < now:
                left = stuck and R.random() < .3
                real.append((a, m)); put(a, 'workout_minutes', m if not left else m + R.randint(300, 900))
                if R.random() < .4: put(a + timedelta(minutes=R.randint(1, 4)), 'workout_minutes', max(6, m - R.randint(1, 4)))
                if hrdata:
                    for i in range(m): put(a + timedelta(minutes=i, seconds=7), 'heart_rate', R.uniform(110, 175))
        if hrdata:
            for i in range(0, 1440, 12):
                t = day + timedelta(minutes=i, seconds=31)
                if t < now and not any(a <= t < a + timedelta(minutes=m) for a, m in real): put(t, 'heart_rate', R.uniform(48, 80))
    for junk in R.sample([('2026-13-45T99:00:00', 5), ('', 5), (iso(now + timedelta(days=3)), 60), (iso(now - timedelta(days=2)), -20), (iso(now - timedelta(days=3)), 0), (iso(now - timedelta(days=4)), None), (iso(now - timedelta(days=9)), 1e9)], R.randint(0, 7)):
        c.execute("INSERT OR REPLACE INTO apple_health (ts,metric,value,extra,received) VALUES (?,'workout_minutes',?,'{}','')", junk)
        c.execute("INSERT OR REPLACE INTO apple_health (ts,metric,value,extra,received) VALUES (?,'apple_exercise_time',?,'{}','')", junk)
    before = c.execute("SELECT COUNT(*), TOTAL(value) FROM apple_health").fetchone()
    try:
        ss = workouts.sessions(c)
        for i, s in enumerate(ss):
            if not (s['min'] > 0 and s['end'] > s['start']): fail('bad_length', (seed, n, s))
            for o in ss[i+1:]:
                ov = workouts._overlap_min(s['start'], s['end'], o['start'], o['end'])
                if ov >= .5 * min(s['min'], o['min']): fail('double', (seed, n, s, o))
            asleep = sum(workouts._overlap_min(s['start'], s['end'], a, b) for a, b in nights)
            if asleep >= 20: fail('asleep_exercise', (seed, n, s, round(asleep)))
        if hrdata:
            for a, m in real:
                if any(workouts._overlap_min(a, a + timedelta(minutes=m), x, y) > 0 for x, y in nights): continue
                got = sum(workouts._overlap_min(a, a + timedelta(minutes=m), s['start'], s['end']) for s in ss)
                if got < .8 * m: fail('lost_real', (seed, n, a, m, round(got)))
        v = training_load.view(c, now=now)
        if v:
            if v['ratio'] is not None and not (0 <= v['ratio'] < 1e4 and v['level'] and v['text']): fail('ratio', (seed, n, v))
            if v['easy_min'] + v['moderate_min'] + v['hard_min'] > v['week_min'] + 2: fail('zones_over', (seed, n, v))
            if v['week_min'] > 7 * 1440: fail('week_over', (seed, n, v))
        for f in ('workout_minutes', 'apple_exercise_time'):
            for k, x in disruptors._health_by_day(c, f).items():
                if x < 0 or x > 1440: fail('day_over', (seed, n, f, k, x))
        passive_factors.late_exertion(c); morning.readiness(c, now.date()); fitness_trend.trend(c, now.date()); mood_insights._by_day(c, 'workout_minutes')
        ctx = wiring.tonight_context(c, now, debt_h=R.choice([None, 0, 3.0]), illness_level=R.choice([None, 'likely', 'watch']), use_cache=False) if n % 5 == 0 else {'factors': [{'factor': k, 'active_tonight': R.random() < .5, 'evidence_status': R.choice(['unknown', 'refuted', 'confirmed'])} for k in wiring.CONTEXT_FACTORS]}
        bed = R.choice(['22:30', '00:15', '23:45', None, '', 'junk', '21:00'])
        r = evening_recap.build(ctx['factors'], bed)
        if not r['text'].endswith('.') or 'None' in r['text'] or (r['quiet'] and r['reasons']): fail('recap', (seed, n, r))
        if c.execute("SELECT COUNT(*), TOTAL(value) FROM apple_health").fetchone() != before: fail('changed_data', (seed, n))
    except Exception as e:
        import traceback; fail('exception', (seed, n, repr(e), traceback.format_exc()[-300:]))
    c.close()
print('seed', seed, 'rounds', n, 'clean' if not bad else '')
for k, v in bad.items(): print(' ', k, len(v), *map(str, v[:2]), sep='\n     ')
