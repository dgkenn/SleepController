"""Personal biomarkers computed nightly/daily from what the box already stores.

Heart (deceleration capacity, heart-rate fragmentation, DFA alpha1, HRV stability, stage-specific
HRV, nocturnal dip and nadir, resting HR, HR recovery, VO2max), heart + breathing
(cardiopulmonary coupling, overnight respiratory rate, breathing disturbances, SpO2), rhythm
(sleep regularity, rest-activity RA/IS/IV, 24-h heart-rate cosinor, wrist temperature, social jet
lag) and daytime passive markers (gait, walking heart rate, daylight, night noise), each judged
against the user's own 30/90-day baseline. See docs/BIOMARKERS.md.

* ``estimators`` -- pure signal maths, tested on synthetic signals;
* ``sources``    -- fail-soft readers of the stored data;
* ``catalog`` / ``evidence`` -- definitions, units, good direction, verified references;
* ``baseline``   -- personal baselines, status and trend;
* ``engine``     -- compute + store (``biomarkers`` table), API views, public snapshot.
"""

from sleepctl.biomarkers.engine import (detail, refresh_in_background, run, snapshot,  # noqa: F401
                                        summary, trend_series)
