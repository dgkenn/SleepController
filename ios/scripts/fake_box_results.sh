#!/bin/bash
# CI only: the button-by-button results as annotations, and the box's own errors.
python3 ios/scripts/ui_report.py "$FAKEBOX_DIR/results.jsonl" || true
echo "--- box API log (tail) ---"
tail -40 "$FAKEBOX_DIR/api.log" 2>/dev/null || true
echo "--- box daemon errors ---"
grep -iE "traceback|error" "$FAKEBOX_DIR/daemon.log" 2>/dev/null | sort | uniq -c | sort -rn | head -20 || true
