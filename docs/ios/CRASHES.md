# When the app crashes

1. **The app reports it itself.** On the next launch, MetricKit hands the app the crash
   (`ios/App/CrashReporter.swift`): exception type, signal, the Objective-C exception message
   (iOS 17+), and the crashing thread's frames as `binary +offset`. The app keeps the last 10
   (Settings > About > *Share N recent crashes*) and sends each to the box (`POST /app/crash`,
   `dashboard/api/app/app_crashes.py`).
2. **The box publishes a safe summary** in the health snapshot (`app_crashes`: count in the
   last 7 days, the last three crashes' build, exception, a shortened reason with paths,
   addresses and emails removed, and frame offsets). Read it from anywhere:
   `git show origin/health:latest.json | python3 -c "import json,sys; print(json.load(sys.stdin)['app_crashes'])"`.
3. **Apple's own report** (symbolicated, when the build uploaded its symbols): App Store Connect >
   the app > TestFlight > Crashes, or on the iPhone: Settings > Privacy & Security > Analytics &
   Improvements > Analytics Data > `SleepCtl-…`. Never paste those into the repository (it is
   public); share them in a chat.

Frame offsets are into the binary named; to turn them into code lines you need that build's
dSYM (the TestFlight upload sends symbols to Apple).

Known crash classes and their guards: NaN/infinity or a non-JSON value in a request body
(`JSONSafe.clean`, every request), a notification answered through the `async` delegate method
(finished off the main thread: signal 6, UIKitCore > Foundation > objc throw;
`tests/test_ios_callbacks.py`, `testAnsweringANotificationKeepsTheAppRunning`), the microphone tap with no input format or a double start
(`NightstandMonitor`), an unsupported camera frame rate (`PulseCheckView`), a second workout
session on the Watch (`HeartStreamer`).
