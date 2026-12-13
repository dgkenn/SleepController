from sleepctl.experiment_templates import TEMPLATES
from sleepctl.experiments import phase_offsets_for_tonight


def test_phase_arms_move_the_curve():
    offs = {"early": -0.5, "middle": 0.0, "late": 1.0}
    arm_b = {"arm": "b", "params": TEMPLATES["cooler_middle"]["arm_b"]["params"]}
    arm_a = {"arm": "a", "params": TEMPLATES["cooler_middle"]["arm_a"]["params"]}
    assert phase_offsets_for_tonight(arm_b, offs)["middle"] == -1.5
    assert phase_offsets_for_tonight(arm_a, offs) is None           # 0 delta: unchanged
    assert phase_offsets_for_tonight({"arm": "washout", "params": {}}, offs) is None
    assert phase_offsets_for_tonight(None, offs) is None
    late = {"arm": "b", "params": TEMPLATES["warmer_late"]["arm_b"]["params"]}
    assert phase_offsets_for_tonight(late, None) == {"early": 0.0, "middle": 0.0, "late": 1.5}


def test_new_templates_are_complete():
    for k in ("caffeine_cutoff", "cooler_middle", "warmer_late", "earlier_bedtime"):
        t = TEMPLATES[k]
        assert t["metric"] and t["arm_a"]["label"] and t["arm_b"]["params"] is not None
