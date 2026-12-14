#!/usr/bin/env python3
"""Check the App Store Connect API key BEFORE the long build (ios/scripts/testflight.sh).

Signs a short-lived token with the key (openssl, no extra packages) and asks App Store Connect
for the account's apps and certificates. Prints one plain line per check and never the key, the
key ID, the issuer ID or the token. Exit 1 with the likely fix when Apple refuses.

usage: asc_check.py <key.p8> ; env ASC_KEY_ID, ASC_ISSUER_ID
"""
import base64
import json
import os
import re
import subprocess
import sys
import time


def b64(x: bytes) -> bytes:
    return base64.urlsafe_b64encode(x).rstrip(b"=")


def token(path: str, kid: str, iss: str) -> str:
    now = int(time.time())
    msg = (b64(json.dumps({"alg": "ES256", "kid": kid, "typ": "JWT"}).encode()) + b"." +
           b64(json.dumps({"iss": iss, "iat": now, "exp": now + 600,
                           "aud": "appstoreconnect-v1"}).encode()))
    der = subprocess.run(["openssl", "dgst", "-sha256", "-sign", path], input=msg,
                         capture_output=True, check=True).stdout

    def rd(i):
        n = der[i + 1]
        return int.from_bytes(der[i + 2:i + 2 + n], "big"), i + 2 + n
    r, i = rd(2)
    s, _ = rd(i)
    return (msg + b"." + b64(r.to_bytes(32, "big") + s.to_bytes(32, "big"))).decode()


def get(tok: str, path: str, method: str = "GET"):
    """GET with curl (the Mac's own certificate store; Python's may have none). The token goes
    in through stdin, never on the command line."""
    cfg = f'header = "Authorization: Bearer {tok}"\n'
    r = subprocess.run(["curl", "-sS", "-g", "-X", method, "--max-time", "30", "--config", "-", "-o", "-",
                        "-w", "\n%{http_code}", "https://api.appstoreconnect.apple.com" + path],
                       input=cfg.encode(), capture_output=True)
    out = r.stdout.decode(errors="replace")
    body, _, code = out.rpartition("\n")
    try:
        code = int(code)
    except ValueError:
        print(f"::error::could not reach App Store Connect: {r.stderr.decode(errors='replace')[:200]}")
        return 0, {}
    try:
        return code, json.loads(body or "{}")
    except ValueError:
        return code, {}


def fingerprints(path: str, kid: str, iss: str) -> None:
    """Short hashes and shapes only (never the values), so the owner's copy of the key can be
    compared with the secrets without anyone seeing them."""
    import hashlib
    h = lambda v: hashlib.sha256(v.encode() if isinstance(v, str) else v).hexdigest()[:12]
    pub = subprocess.run(["openssl", "pkey", "-in", path, "-pubout", "-outform", "DER"],
                         capture_output=True).stdout
    team = os.environ.get("APPLE_TEAM_ID", "")
    print(f"::notice::key id: {len(kid)} chars, sha256 {h(kid)}")
    print(f"::notice::issuer id: {len(iss)} chars, {iss.count('-')} dashes, "
          f"{'uuid-shaped' if re.fullmatch(r'[0-9a-f-]{36}', iss) else 'NOT uuid-shaped'}, "
          f"sha256 {h(iss)}; same as team id: {iss.upper() == team}; same as key id: "
          f"{iss.upper() == kid}")
    print(f"::notice::team id: {len(team)} chars, sha256 {h(team)}")
    print(f"::notice::private key: {'parsed' if pub else 'DID NOT PARSE'}, public key sha256 {h(pub) if pub else '-'}")


def tidy_dev_certs(tok: str, keep: int = 1) -> None:
    """Each CI run signs in from a fresh Mac and Xcode makes a new Apple Development certificate
    ("Created via API"); its private key dies with the runner. They pile up until Apple refuses
    ("maximum number of certificates"). Revoke all but the newest of those. Certificates made in
    Xcode on a real Mac, and every distribution certificate, are left alone."""
    code, body = get(tok, "/v1/certificates?limit=200&filter[certificateType]=DEVELOPMENT,IOS_DEVELOPMENT"
                          "&fields[certificates]=displayName,expirationDate,certificateType")
    if code != 200:
        print(f"::warning::could not list development certificates ({code})")
        return
    api = [c for c in body.get("data", [])
           if "via API" in str(c.get("attributes", {}).get("displayName") or "")]
    api.sort(key=lambda c: str(c["attributes"].get("expirationDate") or ""))
    old = api[:-keep] if len(api) > keep else []
    gone = 0
    for c in old:
        code, _ = get(tok, f"/v1/certificates/{c['id']}", method="DELETE")
        gone += code in (200, 204)
    print(f"::notice::development certificates from earlier CI runs: {len(api)}; revoked {gone}")


def main() -> int:
    path = sys.argv[1]
    kid, iss = os.environ.get("ASC_KEY_ID", "").strip(), os.environ.get("ASC_ISSUER_ID", "").strip()
    fingerprints(path, kid, iss)
    probs = []
    if not re.fullmatch(r"[A-Z0-9]{10}", kid):
        probs.append("ASC_KEY_ID should be the 10-character Key ID (capital letters and digits), "
                     "the part after AuthKey_ in the .p8 file name")
    if not re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", iss):
        probs.append("ASC_ISSUER_ID should be the Issuer ID, a UUID like 57246542-96fe-1a63-e053-"
                     "0824d011072a, shown above the key list on App Store Connect > Users and "
                     "Access > Integrations > Team Keys (not the Key ID or the Team ID)")
    for p in probs:
        print("::error::" + p)
    try:
        tok = token(path, kid, iss)
    except Exception:
        print("::error::ASC_PRIVATE_KEY could not sign: paste the whole .p8 text, BEGIN to END lines")
        return 1
    code, body = get(tok, "/v1/apps?limit=200&fields[apps]=bundleId,name")
    if code == 401:
        print("::error::App Store Connect refused the key (401): the Key ID, Issuer ID and .p8 do "
              "not belong together, or the key was revoked. Check that ASC_KEY_ID matches the .p8 "
              "file name and ASC_ISSUER_ID is the Team Keys page's Issuer ID.")
        return 1
    if code != 200:
        print(f"::error::App Store Connect answered {code} to a list of apps")
        return 1
    ids = [a.get("attributes", {}).get("bundleId") for a in body.get("data", [])]
    for a in body.get("data", []):
        at = a.get("attributes", {})
        if re.search(r"home|sleep", f"{at.get('name')} {at.get('bundleId')}", re.I):
            print(f"::notice::app record: \"{at.get('name')}\" bundle {at.get('bundleId')}")
    print(f"::notice::API key accepted; {len(ids)} app record(s); "
          f"com.dgkenn.homebase {'registered' if 'com.dgkenn.homebase' in ids else 'NOT registered yet'}")
    tidy_dev_certs(tok)
    code, _ = get(tok, "/v1/certificates?limit=1")
    if code == 403:
        print("::error::The key can't manage certificates (403): cloud signing needs a Team Key "
              "with Admin access. Make a new Admin key and update the secrets.")
        return 1
    print("::notice::certificate access: " + ("ok" if code == 200 else f"answered {code}"))
    return 0 if not probs else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except Exception as exc:              # say what broke, never the secrets
        print(f"::error::key check crashed: {type(exc).__name__} at line "
              f"{exc.__traceback__.tb_next.tb_lineno if exc.__traceback__.tb_next else '?'}")
        sys.exit(1)
