#!/bin/bash
# CI only: the button-by-button results as annotations, and the simulated box's own trouble.
python3 ios/scripts/ui_report.py "$FAKEBOX_DIR/results.jsonl" || true
esc() { sed -e 's/%/%25/g' | awk '{printf "%s%%0A", $0}'; }
if [ -s "$FAKEBOX_DIR/daemon_exits.log" ]; then
  echo "::error::the simulated box's daemon died during the tests:%0A$(tail -10 "$FAKEBOX_DIR/daemon_exits.log" | esc)"
fi
tb=$(grep -n -A12 "Traceback" "$FAKEBOX_DIR/daemon.log" 2>/dev/null | tail -60 | cut -c1-220)
if [ -n "$tb" ]; then echo "::warning::daemon tracebacks:%0A$(echo "$tb" | esc)"; fi
echo "::notice::daemon log tail:%0A$(tail -30 "$FAKEBOX_DIR/daemon.log" 2>/dev/null | cut -c1-200 | esc)"
tba=$(grep -n -A12 "Traceback" "$FAKEBOX_DIR/api.log" 2>/dev/null | tail -40 | cut -c1-220)
if [ -n "$tba" ]; then echo "::warning::API tracebacks:%0A$(echo "$tba" | esc)"; fi
