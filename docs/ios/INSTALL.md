# Installing SleepCtl on your iPhone and Apple Watch (no Mac)

GitHub builds the app on its Macs every time `ios/` changes. You sign and install it from the
Windows box with **Sideloadly** and your free Apple ID. Claude never signs in for you.

## One-time setup on the Windows box

1. Install **iTunes** (the version from apple.com, not the Microsoft Store one) and **iCloud**
   (apple.com). Sideloadly needs their Apple device drivers.
2. Install **Sideloadly** from sideloadly.io.
3. Connect your iPhone by USB once, unlock it, and tap **Trust This Computer**.
4. On the iPhone: **Settings > Privacy & Security > Developer Mode > On** (it restarts).
   On the Watch: **Settings > Privacy & Security > Developer Mode > On** too.

## Each new build

1. Open the latest run of **iOS app** under the repo's **Actions** tab (signed in to GitHub),
   and download the **SleepCtl-ipa** artifact. Unzip it to get `SleepCtl.ipa`.
2. In Sideloadly: drag in `SleepCtl.ipa`, pick your iPhone, type **your Apple ID** in the
   Apple ID box, press **Start**, and enter your password / 2-factor code when Sideloadly asks.
   (The app password stays between you, Sideloadly and Apple.)
3. First launch only: **Settings > General > VPN & Device Management > your Apple ID > Trust**.
4. The Watch app installs with it; if it doesn't appear, open the **Watch** app on the iPhone >
   **My Watch** > scroll to SleepCtl > **Install**.

## Every 7 days (free account)

The free signature expires after 7 days. In Sideloadly turn on **automatic refresh** (it runs
on the always-on box and re-signs over Wi-Fi), or repeat step 2. The $99/year developer program
removes this.

## In the app

- There is no sign-in: the box has its login switched off by default. (If you turned it on with
  `SLEEPCTL_NO_LOGIN=0`, the app shows a sign-in screen on the first 401.) On home Wi-Fi the
  address is pre-filled; for away-from-home add your Tailscale address in Settings.
- **Health** tab > **Allow Health access** (once).
- **Settings** > **Allow notifications** (for the Snooze / I'm awake alarm).
- Add the **Bed** widget to the lock screen (long-press the lock screen > Customize).
- On the Watch: open SleepCtl once with the phone nearby so it receives its settings. At
  bedtime press **Going to sleep**: it starts the fall-asleep program and sends your heart rate
  to the bed all night (this replaces the HDS app).

## If something is wrong

Tell Claude what you see; it reads the build results from GitHub and fixes the code. Known
risks with a free account: some capabilities may be refused at signing (Sideloadly says which),
and Watch apps can need a second install attempt.
