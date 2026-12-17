"""The insight spine: the five shared pieces every feature reads the data center through.

* ``baselines``  -- ONE definition of "normal for you" for any night / day metric or biomarker;
* ``outcomes``   -- ONE definition of a good night: the outcome vector, the composite night
                    score, the coverage flag;
* ``evidence``   -- the gate: does this factor have a confirmed personal effect, none, or is it
                    still unknown (from ``learning.drivers`` and finished experiments);
* ``feed``       -- every module's findings, ranked, de-duplicated, dismissible;
* ``loop``       -- the closed loop: strongest confirmed driver -> a proposed experiment -> its
                    result back into the gate and the feed;
* ``wiring``     -- what the modules read from the spine (readiness drivers, illness support,
                    tonight's advice and context, the one marker needing attention);
* ``tunables``   -- the switches.

docs/INSIGHT_SPINE.md has the contracts. Nothing here steers the bed: the only learner whose
reward changes is Autopilot's (``outcomes.autopilot_reward``), inside its existing bounds.
"""
