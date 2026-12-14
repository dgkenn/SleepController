# SleepController on a free cloud server (Oracle Always Free)

The bed's controller, API and dashboard run on an always-on Linux server instead of the home PC.
It drives the Pod through Eight Sleep's cloud, so it keeps working when the PC is off. The
iPhone and Watch talk to it over HTTPS from anywhere.

**What moves:** bed control, the app and the Watch, Apple Health, every learner and your full
history. **What stays home:** the wake lights (Hue bridge, WiZ plug). They answer only on the
home network, so the PC keeps driving them if it's on. The bed doesn't need the PC.

**Cost:** $0 on Oracle's Always Free tier. A card is required at signup.

---

## 1. Sign up (you)

<https://www.oracle.com/cloud/free/> → Start for free. Pick a **home region** near you (US East /
Ashburn). A card and a phone number are needed for verification. Only you can do this.

## 2. Create the server (about 5 minutes; Claude can click through it in your browser)

Console → **Compute → Instances → Create instance**:

- **Image:** Canonical **Ubuntu 24.04** (aarch64).
- **Shape:** Ampere → **VM.Standard.A1.Flex, 1 OCPU, 3 GB memory**. Keep it small on purpose:
  Oracle treats a server as idle (and may reclaim it) only when CPU, network **and memory** stay
  under 20% for a week. This software uses about a third of 3 GB. `sleepctl status` shows it,
  and the server warns before it gets close. If it ever does, shrink the shape to 2 GB.
  "Out of capacity"? Try another availability domain, or later. Google Cloud is the fallback.
- **SSH key:** open **Cloud Shell** (the `>_` icon at the top of the console) and run
  `ssh-keygen -t ed25519 -N "" -f ~/.ssh/sleepctl && cat ~/.ssh/sleepctl.pub`, then choose
  *Paste public key* and paste that line.
- **Advanced options → Management → Paste cloud-init script:** the contents of
  [`cloud-init.yaml`](cloud-init.yaml).
- **Create.** The server installs itself in about 15 minutes.

## 3. On the server

From Cloud Shell: `ssh -i ~/.ssh/sleepctl ubuntu@<the instance's public IP>`, then:

```
sudo tail -f /var/log/sleepctl-install.log     # wait for "SleepController is installed" (Ctrl+C)
sudo sleepctl setup        # Tailscale: open the link it prints, approve -> prints the https address
sudo sleepctl import       # prints ONE line to run on the PC
```

## 4. On the PC

Paste the line `sleepctl import` printed into PowerShell. It sends a consistent copy of the
database, `deploy\.env`, the learned model files and the raw Eight Sleep archive **straight to
the server over HTTPS**, never through GitHub or a chat. It deletes its temporary copy afterwards.

The server now runs **read-only**: it reads the bed and learns, but the PC still drives it.
Let it watch a night.

## 5. Switch (in the daytime)

1. Server: `sudo sleepctl import` again (fresh token).
2. PC: the printed line **plus `-HandOver`**. The PC goes read-only first, then sends the
   freshest data.
3. Server: `sudo sleepctl go-live`. It checks the PC's published health and refuses while the
   PC still drives the bed. Two controllers must never write at once.
4. iPhone app → Settings → **Home address** and **Away address** = `https://<server>/api`
   (`sleepctl status` prints it). Sign in once with `sudo sleepctl password`'s user and password.
   A public address requires the login; the PC's home network didn't.

**Back to the PC:** server `sudo sleepctl read-only`, then on the PC delete `.run\readonly`.

---

## Living with it

| | |
|---|---|
| `sleepctl status` | services, read-only or live, address, memory vs Oracle's idle line, last update |
| `sleepctl logs daemon -f` | the controller's log (also `api`, `web`, `supervisor`) |
| Updates | automatic: a push to the deploy branch is live within ~2 min, never while you're falling asleep; smoke-tested; rolled back if it fails |
| Health | published to branch `health-cloud` every 5 min (uses the `GIT_PUSH_TOKEN` that comes over from the PC) |
| Backups | daily at 13:00, 7 kept on the server; `sudo sleepctl backup-key` once to also push an encrypted copy off the server (keep the key it prints) |

How it's built: [`install.sh`](install.sh) (idempotent; lays the server out like the PC),
[`systemd/`](systemd) (API, web, the daemon once data is imported, a 1-minute supervisor),
[`supervisor.py`](supervisor.py) (the Windows watchdog's jobs), [`import_receiver.py`](import_receiver.py),
[`sleepctl.py`](sleepctl.py). The hand-over switch is `.run/readonly`: while it exists, a daemon
writes nothing to the Pod (its Eight Sleep client refuses every write).
