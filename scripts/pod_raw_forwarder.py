#!/usr/bin/env python3
"""Runs ON the Pod (free-sleep installed): forward its raw sensor records to the controller.

Reads the Pod's own sensor stream and posts one batch a second to the controller computer's
``POST /api/pod/raw`` on the home network, where ``sleepctl.adapters.pod_raw`` turns it into
second-by-second movement and bed/water/room temperatures. Nothing leaves the home network.

Sources, first that works:
  1. the Pod's local NATS server (current firmware): subjects raw.sens.piezo, raw.sens.capsense,
     raw.sens.bedtemp, raw.frz.temp -- needs the ``nats-py`` package free-sleep's biometrics use;
  2. the newest ``/persistent/*.RAW`` file, followed as it grows (older firmware). As free-sleep
     notes, the Pod keeps these only while it cannot reach Eight Sleep (its internet blocked).

Only the chosen side's piezo channels are sent (about 1,000 numbers a second).

Install (on the Pod, over free-sleep's SSH):
  copy this file to /home/dac/pod_raw_forwarder.py, then create the service in
  docs/POD3_UPGRADE.md ("Raw stream"). Settings come from the environment:
    SLEEPCTL_URL   http://192.168.1.163:3000/api   (the controller computer)
    SLEEPCTL_SIDE  right
    SLEEPCTL_TOKEN optional ingest token (BCG_INGEST_TOKEN on the controller)

Standard library + cbor2 (both in free-sleep's /home/dac/venv). Python 3.9 compatible.
"""

import asyncio
import glob
import json
import os
import sys
import time
import urllib.request

URL = os.environ.get("SLEEPCTL_URL", "http://192.168.1.163:3000/api").rstrip("/")
SIDE = os.environ.get("SLEEPCTL_SIDE", "right")
TOKEN = os.environ.get("SLEEPCTL_TOKEN", "")
RAW_GLOB = os.environ.get("SLEEPCTL_RAW_GLOB", "/persistent/*.RAW")
SUBJECTS = ("raw.sens.piezo", "raw.sens.capsense", "raw.sens.bedtemp", "raw.frz.temp")
KEEP = {"piezo-dual", "capSense", "capSense2", "bedTemp", "frzTemp"}


def log(msg):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


def slim(rec):
    """JSON-safe copy keeping only what the controller uses (this side's piezo channels)."""
    if not isinstance(rec, dict) or rec.get("type") not in KEEP:
        return None
    out = {}
    for k, v in rec.items():
        if rec.get("type") == "piezo-dual" and k in ("left1", "left2", "right1", "right2") \
                and not k.startswith(SIDE):
            continue
        if isinstance(v, bytes):
            continue
        if hasattr(v, "tolist"):
            v = v.tolist()
        out[k] = v
    return out


class Poster:
    def __init__(self):
        self.batch, self.last, self.fail_until, self.sent, self.errors = [], time.time(), 0.0, 0, 0

    def add(self, rec):
        r = slim(rec)
        if r is not None:
            self.batch.append(r)
        if time.time() - self.last >= 1.0 or len(self.batch) >= 300:
            self.flush()

    def flush(self):
        batch, self.batch, self.last = self.batch, [], time.time()
        if not batch or time.time() < self.fail_until:
            return                                  # real time: a missed second is dropped
        url = URL + "/pod/raw" + (("?token=" + TOKEN) if TOKEN else "")
        body = json.dumps({"side": SIDE, "records": batch}).encode()
        req = urllib.request.Request(url, data=body, method="POST",
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=3) as resp:
                resp.read()
            self.sent += 1
            if self.sent % 600 == 1:
                log("forwarding: %d batches sent" % self.sent)
        except Exception as exc:
            self.errors += 1
            self.fail_until = time.time() + min(60, 5 * self.errors)
            log("post failed (%r); pausing %.0fs" % (exc, self.fail_until - time.time()))
            return
        self.errors = 0


async def from_nats(poster):
    import cbor2
    import nats
    nc = await nats.connect("nats://127.0.0.1:4222", connect_timeout=3)
    log("reading the Pod's NATS stream")

    async def handler(msg):
        try:
            poster.add(cbor2.loads(msg.data))
        except Exception:
            pass

    for s in SUBJECTS:
        await nc.subscribe(s, cb=handler)
    while True:
        await asyncio.sleep(1.0)
        poster.flush()


def from_raw_files(poster):
    import cbor2
    log("reading the Pod's RAW files (%s)" % RAW_GLOB)
    path, fh = None, None
    while True:
        files = sorted(glob.glob(RAW_GLOB), key=os.path.getmtime)
        if files and files[-1] != path:
            if fh:
                fh.close()
            path = files[-1]
            fh = open(path, "rb")
            fh.seek(0, os.SEEK_END)                  # live only: start at the end
            log("following %s" % path)
        if fh is None:
            time.sleep(2)
            continue
        pos = fh.tell()
        try:
            wrapper = cbor2.CBORDecoder(fh).decode()
        except Exception:
            fh.seek(pos)                             # partial write: wait for the rest
            poster.flush()
            time.sleep(0.2)
            continue
        payload = wrapper.get("data") if isinstance(wrapper, dict) else None
        if isinstance(payload, bytes) and payload:
            try:
                poster.add(cbor2.loads(payload))
            except Exception:
                pass


def main():
    poster = Poster()
    log("pod raw forwarder: side %s -> %s" % (SIDE, URL))
    try:
        asyncio.run(from_nats(poster))
    except Exception as exc:
        log("NATS unavailable (%r); falling back to RAW files" % (exc,))
    from_raw_files(poster)


if __name__ == "__main__":
    sys.exit(main())
