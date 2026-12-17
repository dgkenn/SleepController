#!/usr/bin/env python3
"""Ask App Store Connect what became of the last uploads: processing state, TestFlight state,
and whether any tester group gets them. Prints GitHub notices only: states and counts, never
tester names, emails or the key (this repository is public).

Env: ASC_KEY_ID, ASC_ISSUER_ID, ASC_PRIVATE_KEY (the .p8 text), BUNDLE_ID.
"""
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

import jwt  # PyJWT with cryptography

API = "https://api.appstoreconnect.apple.com"


def key_pem(raw: str) -> str:
    body = raw.replace("\\n", "").replace("\r", "")
    body = body.replace("-----BEGIN PRIVATE KEY-----", "").replace("-----END PRIVATE KEY-----", "")
    body = re.sub(r"\s+", "", body)
    lines = [body[i:i + 64] for i in range(0, len(body), 64)]
    return "-----BEGIN PRIVATE KEY-----\n" + "\n".join(lines) + "\n-----END PRIVATE KEY-----\n"


def token() -> str:
    kid = re.sub(r"\s+", "", os.environ["ASC_KEY_ID"]).upper()
    iss = re.sub(r"\s+", "", os.environ["ASC_ISSUER_ID"]).lower()
    now = int(time.time())
    return jwt.encode({"iss": iss, "iat": now, "exp": now + 900, "aud": "appstoreconnect-v1"},
                      key_pem(os.environ["ASC_PRIVATE_KEY"]), algorithm="ES256",
                      headers={"kid": kid, "typ": "JWT"})


TOKEN = token()


def get(path: str, fatal: bool = True) -> dict:
    req = urllib.request.Request(API + path, headers={"Authorization": "Bearer " + TOKEN})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:300]
        print(f"::{'error' if fatal else 'warning'}::App Store Connect {e.code} on "
              f"{path.split('?')[0]}: {detail}")
        if fatal:
            sys.exit(1)
        return {}


def note(msg: str) -> None:
    print("::notice::" + msg)
    print(msg)


bundle = os.environ.get("BUNDLE_ID", "com.dgkenn.homebase")
apps = get(f"/v1/apps?filter[bundleId]={bundle}")["data"]
if not apps:
    print(f"::error::no app with bundle id {bundle} on App Store Connect")
    sys.exit(1)
app = apps[0]["id"]

groups = get(f"/v1/apps/{app}/betaGroups?limit=50")["data"]
internal = [g for g in groups if g["attributes"].get("isInternalGroup")]
all_builds = [g for g in internal if g["attributes"].get("hasAccessToAllBuilds")]
note(f"tester groups: {len(groups)} ({len(internal)} internal, "
     f"{len(all_builds)} internal with every build automatically)")

builds = get(f"/v1/builds?filter[app]={app}&sort=-uploadedDate&limit=6&include=buildBetaDetail")
details = {d["id"]: d["attributes"] for d in builds.get("included", []) if d["type"] == "buildBetaDetails"}
for b in builds["data"]:
    a = b["attributes"]
    rel = (b.get("relationships", {}).get("buildBetaDetail", {}) or {}).get("data") or {}
    bd = details.get(rel.get("id"), {})
    if not bd:
        # the include left it out (build 620, 2026-12-17): ask for it directly
        bd = (get(f"/v1/builds/{b['id']}/buildBetaDetail", fatal=False).get("data") or {}).get("attributes", {})
    note(f"build {a.get('version')}: uploaded {a.get('uploadedDate')}, processing {a.get('processingState')}, "
         f"expired {a.get('expired')}, encryption answered {a.get('usesNonExemptEncryption') is not None}, "
         f"TestFlight internal {bd.get('internalBuildState')} / external {bd.get('externalBuildState')}, "
         f"auto-notify {bd.get('autoNotifyEnabled')}, min iOS {a.get('minOsVersion')}")
