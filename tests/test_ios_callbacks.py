"""A system callback answered from a background thread stops the iPhone app (builds 680, 690, 800)."""
import glob
import os
import re

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def test_notification_answers_are_not_the_async_form():
    """Swift finishes the ``async`` forms off the main thread; UIKit aborts the app for it."""
    seen = 0
    for p in glob.glob(os.path.join(ROOT, "ios", "**", "*.swift"), recursive=True):
        with open(p, encoding="utf-8") as fh:
            text = fh.read()
        for m in re.finditer(r"func userNotificationCenter\((.*?)\{", text, re.S):
            seen += 1
            assert "withCompletionHandler" in m.group(1), f"{p}: {m.group(0)[:160]}"
    assert seen >= 4
