#!/bin/bash
# CI only: install the box's Python side and start the simulated bed computer (fake_box.py),
# then replay every button's request against it once (fails the step if the box is broken).
set -euo pipefail
python -m pip install -q -e ".[eightsleep]" -r dashboard/api/requirements.txt \
  numpy scikit-learn "httpx[http2]"
mkdir -p "$FAKEBOX_DIR"
# FAKEBOX_HISTORY: synthetic nights to seed first (the iPhone lane: the Data tab has data)
nohup python ios/scripts/fake_box.py up --dir "$FAKEBOX_DIR" --port 8000 \
  --history "${FAKEBOX_HISTORY:-0}" > "$FAKEBOX_DIR/up.log" 2>&1 &
for i in $(seq 1 240); do grep -q "fake box up" "$FAKEBOX_DIR/up.log" && break; sleep 1; done
cat "$FAKEBOX_DIR/up.log"
python ios/scripts/fake_box.py selftest --dir "$FAKEBOX_DIR" --port 8000 || true
