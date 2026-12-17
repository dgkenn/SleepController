import Foundation

/// What every button is for: the request(s) it must send to the bed's computer, the command
/// the daemon must apply, or the screen it must open. The crawler presses every button it can
/// see and checks it against this table; a button that isn't here is still pressed (it must
/// not crash, and nothing it sends may be refused) and is listed as "not in the catalog".
/// docs/ios/BUTTONS.md is the readable version of this table.
struct Call {
    let method: String
    let path: String
    var command: String? = nil
    /// Keys that must be in the JSON body, with their value ("*": any value).
    var body: [String: String] = [:]
}

struct Intent {
    let does: String
    var calls: [Call] = []
    /// A navigation title or element identifier that must appear.
    var opens: String? = nil
    /// Opens another app (Settings, Safari, the share sheet): fine to leave.
    var leavesApp = false
    /// Asks first (a confirmation dialog): its buttons are pressed too.
    var dialog = false
    /// Changes the screen for good (ends the night, ...): pressed after the others, each on a
    /// fresh screen.
    var last = false
    /// Never pressed, and why (it needs a real account or hardware).
    var skip: String? = nil
    /// A picker: opens a menu, and one of its options is chosen.
    var menu = false
}

enum Catalog {
    static let nudge = Call(method: "POST", path: "/tonight/temp/nudge", command: "nudge_temp",
                            body: ["delta_f": "*"])

    /// Phone. Keys: the accessibility identifier, else the label; a trailing * matches a prefix.
    static let phone: [String: Intent] = [
        // Bed: the temperature control
        "dial.plus": Intent(does: "One dial step warmer: shown at once, sent 0.7 s after the last tap, held 60 min in Auto",
                            calls: [nudge]),
        "dial.minus": Intent(does: "One dial step cooler: shown at once, sent 0.7 s after the last tap, held 60 min in Auto",
                             calls: [nudge]),
        "send.retry": Intent(does: "Sends the change that didn't reach the bed again"),
        "bed.retry": Intent(does: "Asks the bed's computer for its status again"),
        // Bed: the hero card (the box's GET /insights/now, else the day's own card)
        "hero.action": Intent(does: "Does what the box's \"now\" suggests (opens its screen or tab)"),
        "hero.checkin": Intent(does: "Opens the morning check-in", opens: "Check-in"),
        "hero.plan": Intent(does: "Opens today's plan", opens: "Today's plan"),
        "hero.lastNight": Intent(does: "Opens last night's stages, heart rate and temperatures",
                                 opens: "screen.nightDetail"),
        "hero.today": Intent(does: "Opens the Today tab to log something", opens: "Today"),
        "hero.windDown": Intent(does: "Opens the evening's wind-down", opens: "Wind down"),
        "hero.cantSleep": Intent(does: "Opens what helps when lying awake", opens: "screen.cantSleep"),
        "day.sleep": Intent(does: "Going to sleep (the hero's button in the hour before bed)",
                            calls: [Call(method: "POST", path: "/tonight/induce", command: "induce_sleep")],
                            last: true),
        // Bed: Alarm and Control (sheets)
        "home.alarmCard": Intent(does: "Opens the alarm editor", opens: "Alarm"),
        "bed.control": Intent(does: "Opens Control: Auto / Manual / View, a Manual temperature, power",
                              opens: "Control"),
        // Bed: the insight feed (GET /insights/feed)
        "insight.why.*": Intent(does: "Shows why: the reason, the evidence, how sure"),
        "insight.action.*": Intent(does: "Does what the insight suggests (opens its screen, starts its experiment)"),
        // after the row's other buttons (the row goes), each on a fresh screen
        "insight.dismiss.*": Intent(does: "Dismisses the insight: tomorrow, a week, or for good",
                                    calls: [Call(method: "POST", path: "/insights/feed/*")], last: true,
                                    menu: true),
        // Bed: More (rows opening a screen each)
        "home.lastNight": Intent(does: "Opens last night's stages, heart rate and temperatures",
                                 opens: "screen.nightDetail"),
        "more.checkin": Intent(does: "Opens the morning check-in", opens: "Check-in"),
        "more.session": Intent(does: "Opens tonight's session: Going to sleep / I'm awake / End",
                               opens: "Tonight"),
        "more.windDown": Intent(does: "Opens the evening's wind-down checklist", opens: "Wind down"),
        "more.plan": Intent(does: "Opens today's plan and the day's card", opens: "Today's plan"),
        "more.breathe": Intent(does: "Opens the breathing coach", opens: "screen.breathe"),
        "more.cantSleep": Intent(does: "Opens what helps when lying awake", opens: "screen.cantSleep"),
        "more.setup": Intent(does: "Opens the setup checklist", opens: "Set up"),
        // Bed > More > Tonight
        "session.sleep": Intent(does: "Going to sleep: bedtime curve, Watch stream, nightstand sensors",
                                calls: [Call(method: "POST", path: "/tonight/induce", command: "induce_sleep")],
                                last: true),
        "session.awake": Intent(does: "I'm awake: ends the night, starts the morning light",
                                calls: [Call(method: "POST", path: "/tonight/wake-up", command: "woke_up")],
                                last: true),
        "session.end": Intent(does: "Ends the night without the morning light",
                              calls: [Call(method: "POST", path: "/tonight/session/end", command: "end_session")],
                              last: true),
        "Back to night mode": Intent(does: "Back to the black night screen", last: true),
        // Bed: the alarm while it rings or the lights come up (takes the top over)
        "alarm.snooze": Intent(does: "Snooze: bed, lights and phone quiet, then again",
                               calls: [Call(method: "POST", path: "/tonight/snooze", command: "snooze")]),
        "alarm.lightsOff": Intent(does: "Wake lights and lamp off for this wake-up",
                                  calls: [Call(method: "POST", path: "/wake/light", command: "light_off",
                                               body: ["on": "false"])]),
        "alarm.off": Intent(does: "Alarm off, keep sleeping (night goes on)",
                            calls: [Call(method: "POST", path: "/tonight/alarm-off", command: "alarm_off")],
                            last: true),
        "alarm.awake": Intent(does: "I'm awake: ends the night, starts the morning light",
                              calls: [Call(method: "POST", path: "/tonight/wake-up", command: "woke_up")],
                              last: true),
        "morning.lightsOff": Intent(does: "Morning light off",
                                    calls: [Call(method: "POST", path: "/wake/light", command: "light_off")]),
        // Bed > More: setup, check-in, wind-down
        "setup.turnon.health": Intent(does: "Asks for Apple Health access and syncs"),
        "setup.turnon.notify": Intent(does: "Asks to allow alarm notifications"),
        "setup.turnon.watch": Intent(does: "Sends the box address to the Watch"),
        "Hide": Intent(does: "Hides the setup row on the Bed tab", last: true),
        "checkin.rested.*": Intent(does: "Check-in: how rested (1-5)"),
        "checkin.groggy.*": Intent(does: "Check-in: grogginess"),
        "checkin.wakes.*": Intent(does: "Check-in: wake-ups remembered"),
        "checkin.onset.*": Intent(does: "Check-in: how fast you fell asleep"),
        "checkin.factor.*": Intent(does: "Check-in: what was unusual yesterday"),
        "checkin.save": Intent(does: "Saves the check-in for the learners",
                               calls: [Call(method: "POST", path: "/checkin", body: ["rested": "*"])]),
        "winddown.*": Intent(does: "Ticks a wind-down step (kept on the phone)"),
        "Breathe for 5 minutes": Intent(does: "Opens the breathing coach", opens: "screen.breathe"),
        "Alarm *": Intent(does: "Sets the alarm for tomorrow's early meeting",
                          calls: [Call(method: "POST", path: "/tonight/wake", command: "set_wake")]),
        // Bed: offline
        "Check Local Network access for SleepCtl": Intent(does: "Opens Settings for Local Network access",
                                                          leavesApp: true),
        "Open the Eight Sleep app": Intent(does: "Opens the Eight Sleep app (or its website)", leavesApp: true),
        // Night screen (Bed while a night runs: black, no bars)
        "Full app": Intent(does: "Shows the full Bed tab for five minutes", last: true),
        "night.red": Intent(does: "Red light: takes the blue out of the night buttons (kept on the phone)"),
        "night.plus": Intent(does: "Night: one step warmer", calls: [nudge]),
        "night.minus": Intent(does: "Night: one step cooler", calls: [nudge]),
        "Can't sleep?": Intent(does: "Opens what helps when lying awake", opens: "screen.cantSleep"),
        "night.awake": Intent(does: "Asks to end the night", dialog: true, last: true),
        "dialog:I'm awake": Intent(does: "Ends the night",
                                   calls: [Call(method: "POST", path: "/tonight/wake-up", command: "woke_up")]),
        "dialog:Cancel": Intent(does: "Keeps the night going"),
        "Start breathing": Intent(does: "Opens the night breathing coach", opens: "screen.breathe"),
        "Cool one step": Intent(does: "One step cooler for an hour", calls: [nudge]),
        "Begin": Intent(does: "Starts paced breathing (4 s in, 6 s out)"),
        "Stop": Intent(does: "Stops breathing; logs it when 30 s or more"),
        "*:Increment": Intent(does: "One more"),
        "*:Decrement": Intent(does: "One less"),
        // Alarm editor (sheet)
        "Set": Intent(does: "Saves the alarm",
                      calls: [Call(method: "POST", path: "/tonight/wake", command: "set_wake",
                                   body: ["wake_time": "*"])], last: true),
        "Cancel": Intent(does: "Closes without saving", last: true),
        "Clear alarm": Intent(does: "Removes the alarm",
                              calls: [Call(method: "DELETE", path: "/tonight/wake", command: "clear_wake")],
                              last: true),
        "Smart window*": Intent(does: "Picks the smart wake window", menu: true),
        "Vibration*": Intent(does: "Picks the vibration strength", menu: true),
        // Control (sheet; it was the Tonight tab)
        "Auto": Intent(does: "Autopilot steers the bed",
                       calls: [Call(method: "POST", path: "/tonight/mode", command: "set_mode", body: ["mode": "auto"])]),
        "Manual": Intent(does: "You set the temperature",
                         calls: [Call(method: "POST", path: "/tonight/mode", command: "set_mode", body: ["mode": "manual"])]),
        "View": Intent(does: "Nothing is sent to the bed",
                       calls: [Call(method: "POST", path: "/tonight/mode", command: "set_mode", body: ["mode": "view"])]),
        "Apply": Intent(does: "Sets the manual temperature",
                        calls: [Call(method: "POST", path: "/tonight/temp", command: "set_temp", body: ["target_f": "*"])]),
        "Bed on": Intent(does: "Turns the bed off / on",
                         calls: [Call(method: "POST", path: "/control/power-*")]),
        // Data (the data center; the old Sleep tab's cards live inside its sections)
        "sleep.dashboard": Intent(does: "Opens the web dashboard (Advanced: what is still web-only)", opens: "Dashboard"),
        "night.row.*": Intent(does: "Opens that night: summary, aligned timeline, awakenings, body, bed",
                              opens: "screen.nightDetail"),
        // Data: the aligned night timeline (App/Views/NightTimelineView.swift)
        "timeline.marker.*": Intent(does: "Moves the timeline's readout to that awakening / bed action / logged event"),
        "timeline.markers.more": Intent(does: "Shows every marker of the night (or the first eight again)"),
        // Data > System (App/Views/SystemView.swift): health, the Pod, learning, every night
        "data.system": Intent(does: "Opens System: health checks, the Pod, what has been learned, nights",
                              opens: "System"),
        "system.checks": Intent(does: "Opens every health check with its detail and fix", opens: "Health checks"),
        "system.nights": Intent(does: "Opens the list of every night on the box", opens: "Nights"),
        "system.advanced": Intent(does: "Opens the web dashboard for what is still web-only", opens: "Dashboard"),
        "history.night.*": Intent(does: "Opens that night's aligned timeline", opens: "screen.nightDetail"),
        "data.tab.summary": Intent(does: "Shows the summary: last night in a sentence, what is outside your usual, what is waiting and why",
                                   opens: "data.section.summary"),
        "data.tab.lastNight": Intent(does: "Shows last night: verdict, what differs from usual, hypnogram, awakenings, body, bed",
                                     opens: "data.section.lastNight"),
        "data.tab.rhythms": Intent(does: "Shows your usual level by hour with last night's on top, per signal",
                                   opens: "data.section.rhythms"),
        "data.tab.trends": Intent(does: "Shows trends against your own ranges, the week, the month and your records",
                                  opens: "data.section.trends"),
        "data.tab.biomarkers": Intent(does: "Shows biomarkers: outside your range, in your range, still waiting",
                                      opens: "data.section.biomarkers"),
        "data.tab.drivers": Intent(does: "Shows what moves your nights (effects with 95% ranges)",
                                   opens: "data.section.drivers"),
        "data.summary.notable.*": Intent(does: "Opens the section with the detail for that item (biomarkers, trends, last night or what moves you)"),
        "data.patterns.grid.row.*": Intent(does: "Opens that measure: 90 days, your baseline, what moves it",
                                           opens: "screen.metricDetail"),
        "data.patterns.grid.more": Intent(does: "Shows every measure in the grid, or the first few again",
                                          opens: "data.patterns.grid"),
        "data.driver.*": Intent(does: "Opens that finding as a dot plot: each night with and without the factor",
                                opens: "screen.driverDots"),
        "data.rhythm.*": Intent(does: "Picks that signal for the rhythm chart (reads only)",
                                opens: "data.rhythm.chart"),
        "data.rhythms.days.*": Intent(does: "Rhythms over 14 / 30 / 90 days (reads only)",
                                      opens: "data.section.rhythms"),
        "data.biomarkers.waiting": Intent(does: "Folds or unfolds the biomarkers still waiting for data, each with its reason",
                                          opens: "data.section.biomarkers"),
        "data.lastNight.showAll": Intent(does: "Switches last night's tiles between only what differs from usual and all of them",
                                         opens: "data.section.lastNight"),
        "data.trends.days.*": Intent(does: "Trends over 30 days / 90 days / a year (reads only)",
                                     opens: "data.section.trends"),
        "data.trend.*": Intent(does: "Opens that measure: 90 days, your baseline, what moves it",
                               opens: "screen.metricDetail"),
        "data.biomarker.*": Intent(does: "Opens that biomarker: 90 days, evidence, baseline, what moves it",
                                   opens: "screen.metricDetail"),
        "data.record.*": Intent(does: "Opens that record night", opens: "screen.nightDetail"),
        "data.insights": Intent(does: "Opens mood & alcohol insights", opens: "What moves your sleep"),
        "data.ref.*": Intent(does: "Opens the study on PubMed / doi.org", leavesApp: true),
        "Try it as an experiment": Intent(does: "Starts the week's suggested experiment",
                                          calls: [Call(method: "POST", path: "/experiments/from-template")]),
        "Started: two weeks, alternating": Intent(does: "Already started (disabled)"),
        "reports.monthly.experiment": Intent(does: "Starts next month's focus as an experiment",
                                             calls: [Call(method: "POST", path: "/experiments/from-template")]),
        // Today: the day's coach (App/Views/DayCoachViews.swift)
        "today.nap.arm": Intent(does: "Arms a 20-min nap on the bed (the existing nap session)",
                                calls: [Call(method: "POST", path: "/day/nap-coach/arm", command: "start_nap")],
                                last: true),
        "today.nap.override": Intent(does: "Asks first, then naps after 15:00 anyway", dialog: true, last: true),
        "Nap 20 min anyway": Intent(does: "Arms the late nap",
                                    calls: [Call(method: "POST", path: "/day/nap-coach/arm", command: "start_nap")],
                                    last: true),
        "Tips for tonight": Intent(does: "Shows the sleep-window tips"),
        // Today
        "Coffee · 95 mg": Intent(does: "Logs 95 mg caffeine to Apple Health (the box reads Health)"),
        "Espresso · 63 mg": Intent(does: "Logs 63 mg caffeine to Apple Health"),
        "Tea · 47 mg": Intent(does: "Logs 47 mg caffeine to Apple Health"),
        "Cola · 34 mg": Intent(does: "Logs 34 mg caffeine to Apple Health"),
        "Energy drink · 80 mg": Intent(does: "Logs 80 mg caffeine to Apple Health"),
        "One drink": Intent(does: "Logs 1 alcoholic drink to Apple Health"),
        "Two drinks": Intent(does: "Logs 2 alcoholic drinks to Apple Health"),
        "I just ate": Intent(does: "Logs a meal (late meals count against the night)",
                             calls: [Call(method: "POST", path: "/meal", body: ["kind": "meal"])]),
        "Snack": Intent(does: "Logs a snack", calls: [Call(method: "POST", path: "/meal", body: ["kind": "snack"])]),
        "Movement breaks": Intent(does: "Movement-break nudges on/off (asks for Health steps + notifications)"),
        "Walk after meals": Intent(does: "Walk-after-a-meal reminder on/off"),
        "😣": Intent(does: "Saves a low mood to Health (State of Mind)"),
        "🙁": Intent(does: "Saves a lowish mood to Health"),
        "😐": Intent(does: "Saves a neutral mood to Health"),
        "🙂": Intent(does: "Saves a good mood to Health"),
        "😄": Intent(does: "Saves a great mood to Health"),
        "Plan a trip or a schedule change": Intent(does: "Opens the jet-lag planner", opens: "Travel"),
        "Your experiments": Intent(does: "Opens your experiments", opens: "Experiments"),
        "Pulse check (60 s, fingertip)": Intent(does: "Opens the camera pulse check", opens: "Pulse check"),
        "Apple Health sync": Intent(does: "Opens Health sync", opens: "Health"),
        "Make my plan": Intent(does: "Makes and saves the light/sleep plan",
                               calls: [Call(method: "POST", path: "/circadian/shift-plan", body: ["shift_h": "*"])]),
        "Planning…": Intent(does: "Busy (disabled)"),
        "Clear plan": Intent(does: "Removes the travel plan",
                             calls: [Call(method: "DELETE", path: "/circadian/shift-plan")], last: true),
        "experiment.start.*": Intent(does: "Starts that experiment",
                                     calls: [Call(method: "POST", path: "/experiments/from-template", body: ["key": "*"])],
                                     last: true),
        "Stop and keep the result": Intent(does: "Stops the running experiment",
                                           calls: [Call(method: "POST", path: "/experiments/*")], last: true),
        "Start": Intent(does: "Starts the 60 s camera pulse reading (the simulator has no camera)"),
        "Allow Health access": Intent(does: "Asks for Apple Health access"),
        "Sync now": Intent(does: "Sends new Health data to the box"),
        "Syncing…": Intent(does: "Busy (disabled)"),
        // Settings
        "Save addresses": Intent(does: "Saves the box addresses, tells the Watch, refreshes",
                                 calls: [Call(method: "GET", path: "/status")]),
        "Allow notifications": Intent(does: "Asks to allow alarm notifications"),
        "Send settings to the Watch": Intent(does: "Sends the box address to the Watch"),
        "Sonar breathing on nights without the Watch": Intent(does: "Allows the 19 kHz sonar (kept on the phone)"),
        "Stale bedroom air (evening)": Intent(does: "Air nudge on/off",
                                              calls: [Call(method: "PUT", path: "/nudges/config")]),
        "No daylight by late morning": Intent(does: "Daylight nudge on/off",
                                              calls: [Call(method: "PUT", path: "/nudges/config")]),
        "Sunday: your week of sleep": Intent(does: "Weekly nudge on/off",
                                             calls: [Call(method: "PUT", path: "/nudges/config")]),
        "This is home": Intent(does: "Marks home for arrive/leave (asks for location)"),
        "Clear home": Intent(does: "Forgets home", last: true),
        "Bedroom sensor*": Intent(does: "Picks the HomeKit bedroom sensor", menu: true),
        "Work room sensor*": Intent(does: "Picks the HomeKit work room (its air shows in Today)", menu: true),
        "settings.workRoom": Intent(does: "Picks the HomeKit work room (its air shows in Today)", menu: true),
        "Full dashboard (web)": Intent(does: "Opens the web dashboard", opens: "Dashboard"),
        "Show the setup checklist again": Intent(does: "Shows the setup checklist on Home again"),
        "Share diagnostics": Intent(does: "Shares a diagnostics report (no tokens)", leavesApp: true),
        "Sign in": Intent(does: "Signs in to Eight Sleep for backup control",
                          skip: "needs your Eight Sleep account (never typed by a test)"),
        "Sign out of Eight Sleep": Intent(does: "Signs out of Eight Sleep", skip: "needs an Eight Sleep sign-in"),
        "Sign out": Intent(does: "Signs out of the box", skip: "only with the box login on"),
        // Today: the one-tap logging bar (App/Views/QuickLogBar.swift)
        "log.coffee": Intent(does: "Logs a coffee (95 mg) to Apple Health now; hold for espresso, tea, cola, energy drink"),
        "log.drink": Intent(does: "Logs one drink to Apple Health now; hold for two"),
        "log.meal": Intent(does: "Logs a meal now; hold for a snack",
                           calls: [Call(method: "POST", path: "/meal", body: ["kind": "meal"])]),
        "log.mood": Intent(does: "Shows the five mood faces"),
        "log.mood.*": Intent(does: "Saves that mood to Health (State of Mind)"),
        "log.undo": Intent(does: "Takes the last log back: the meal (DELETE /meal/last), or the Health sample and the box's copy (POST /log/undo)"),
        "today.caffeine": Intent(does: "Opens caffeine: what is in you now and today's curve", opens: "Caffeine"),
        "today.clock.details": Intent(does: "Shows the body clock's times"),
        // Settings: the three ways in
        "settings.yourData": Intent(does: "Opens Your data: sources, permissions, the coverage meter", opens: "Your data"),
        "settings.notifications": Intent(does: "Opens the notification centre", opens: "Notifications"),
        "settings.rooms": Intent(does: "Opens home, the bedroom sensor and the work room", opens: "Home and rooms"),
        "Change addresses": Intent(does: "Shows / hides the box addresses"),
        "setup.summary": Intent(does: "Finish setup (n left): opens Your data", opens: "Your data"),
        // Settings > Your data (App/Views/YourDataView.swift)
        "data.ask.health": Intent(does: "Asks for Apple Health access and syncs"),
        "data.open.health": Intent(does: "Opens Health sync and history", opens: "Health"),
        "data.open.notifications": Intent(does: "Opens the notification centre", opens: "Notifications"),
        "data.open.eight": Intent(does: "Opens the Eight Sleep sign-in", opens: "Eight Sleep"),
        "data.ask.microphone": Intent(does: "Asks for the microphone (the nightstand's sound labels)"),
        "data.open.rooms": Intent(does: "Opens the bedroom sensor picker", opens: "Home and rooms"),
        "data.open.home": Intent(does: "Opens \"This is home\" (arriving / leaving with the app closed)",
                                 opens: "Home and rooms"),
        "data.waiting": Intent(does: "Shows the biomarkers still waiting for data, each with why"),
        "Open iOS Settings": Intent(does: "Opens this app's page in iOS Settings", leavesApp: true),
        // Settings > Notifications (App/Views/NotificationCentreView.swift)
        "notify.quiet": Intent(does: "Quiet hours on / off",
                               calls: [Call(method: "PUT", path: "/notifications/prefs", body: ["quiet": "*"])]),
        "notify.digest": Intent(does: "Coaching as two summaries a day on / off",
                                calls: [Call(method: "PUT", path: "/notifications/prefs", body: ["digest": "*"])]),
        "notify.openSettings": Intent(does: "Opens this app's page in iOS Settings", leavesApp: true),
        "notify.local.*": Intent(does: "A notification this phone schedules itself, on / off (kept on the phone)"),
        "notify.*": Intent(does: "One kind of push from the box, on / off",
                           calls: [Call(method: "PUT", path: "/notifications/prefs", body: ["kinds": "*"])]),
        // Dashboard (web)
        "Refresh": Intent(does: "Reloads the web dashboard"),
        "arrow.clockwise": Intent(does: "Reloads the web dashboard"),
        "Done": Intent(does: "Closes", last: true),
    ]

    /// Apple Watch.
    static let watch: [String: Intent] = [
        "watch.dial.plus": Intent(does: "Hotter: one dial step warmer (also the Digital Crown)", calls: [nudge]),
        "watch.dial.minus": Intent(does: "Colder: one dial step cooler (also the Digital Crown)", calls: [nudge]),
        "watch.sleep": Intent(does: "Going to sleep: overnight heart rate + movement stream, bedtime curve",
                              calls: [Call(method: "POST", path: "/tonight/induce", command: "induce_sleep")],
                              last: true),
        "watch.heart.stop": Intent(does: "Stops the overnight heart-rate stream", last: true),
        "watch.awake": Intent(does: "I'm awake: ends the night",
                              calls: [Call(method: "POST", path: "/tonight/wake-up", command: "woke_up")],
                              last: true),
        "watch.morning.lightsOff": Intent(does: "Morning light off",
                                          calls: [Call(method: "POST", path: "/wake/light", command: "light_off")]),
        "watch.rested.*": Intent(does: "Check-in: how rested (then grogginess)"),
        "watch.groggy.*": Intent(does: "Check-in: grogginess, sends the check-in",
                                 calls: [Call(method: "POST", path: "/checkin", body: ["rested": "*", "grogginess": "*"])]),
        "watch.checkin.skip": Intent(does: "Sends the check-in without grogginess",
                                     calls: [Call(method: "POST", path: "/checkin", body: ["rested": "*"])]),
        "watch.mood.*": Intent(does: "Saves today's mood to Health (State of Mind)"),
        "watch.mood.skip": Intent(does: "Skips the mood"),
        "watch.alarm.snooze": Intent(does: "Snooze: bed, lights, phone and wrist quiet, then again",
                                     calls: [Call(method: "POST", path: "/tonight/snooze", command: "snooze")]),
        "watch.alarm.off": Intent(does: "Alarm off, keep sleeping",
                                  calls: [Call(method: "POST", path: "/tonight/alarm-off", command: "alarm_off")],
                                  last: true),
        "watch.alarm.up": Intent(does: "I'm up: ends the night, morning light on",
                                 calls: [Call(method: "POST", path: "/tonight/wake-up", command: "woke_up")], last: true),
        "watch.alarm.lightsOff": Intent(does: "Wake lights and lamp off",
                                        calls: [Call(method: "POST", path: "/wake/light", command: "light_off")]),
        "watch.night.hot": Intent(does: "Colder: one step cooler, held an hour, counted as a too-warm awakening",
                                  calls: [nudge]),
        "watch.night.cold": Intent(does: "Hotter: one step warmer, held an hour, counted as a too-cold awakening",
                                   calls: [nudge]),
        "watch.night.awake": Intent(does: "Asks why you're awake (the night goes on)", opens: "watch.why.noise"),
        "watch.night.breathe": Intent(does: "Opens slow breathing", opens: "Breathe"),
        "watch.why.noise": Intent(does: "Awake because of a noise: counted, night goes on",
                                  calls: [Call(method: "POST", path: "/night/awake", command: "declared_awake",
                                               body: ["reason": "noise"])]),
        "watch.why.bathroom": Intent(does: "Awake for the bathroom: counted, not blamed on the bed",
                                     calls: [Call(method: "POST", path: "/night/awake", command: "declared_awake",
                                                  body: ["reason": "bathroom"])]),
        "watch.why.mind": Intent(does: "Mind racing: counted, then slow breathing",
                                 calls: [Call(method: "POST", path: "/night/awake", command: "declared_awake",
                                              body: ["reason": "mind"])]),
        "watch.why.unexplained": Intent(does: "Not sure why: counted",
                                        calls: [Call(method: "POST", path: "/night/awake", command: "declared_awake",
                                                     body: ["reason": "unexplained"])]),
        "watch.caffeine.coffee": Intent(does: "Logs a coffee to Health"),
        "watch.caffeine.espresso": Intent(does: "Logs an espresso to Health"),
        "watch.caffeine.tea": Intent(does: "Logs a tea to Health"),
        "watch.drink": Intent(does: "Logs a drink to Health"),
        // one-tap logging row and the check-in cards (Watch/WatchQuickLog.swift)
        "watch.meal": Intent(does: "Logs a meal", calls: [Call(method: "POST", path: "/meal", body: ["kind": "meal"])]),
        "watch.log.undo": Intent(does: "Takes the last log back (the Health sample, or DELETE /meal/last)"),
        "watch.log.more": Intent(does: "Opens the other sizes", opens: "watch.log.espresso"),
        "watch.log.snack": Intent(does: "Logs a snack", calls: [Call(method: "POST", path: "/meal", body: ["kind": "snack"])]),
        "watch.log.*": Intent(does: "Logs that size to Health"),
        "watch.comfort.*": Intent(does: "How the bed felt last night",
                                  calls: [Call(method: "POST", path: "/checkin/comfort", body: ["temperature": "*"])]),
        "watch.evening.drinks.*": Intent(does: "Evening check-in: drinks today",
                                         calls: [Call(method: "POST", path: "/checkin/evening", body: ["drinks": "*"])]),
        "watch.evening.meal.*": Intent(does: "Evening check-in: finished eating",
                                       calls: [Call(method: "POST", path: "/checkin/evening", body: ["last_meal_done": "*"])]),
        "watch.evening.stress.*": Intent(does: "Evening check-in: how stressful the day was",
                                         calls: [Call(method: "POST", path: "/checkin/evening", body: ["stress": "*"])]),
        "watch.track.start": Intent(does: "Away: tracks the night without the bed", last: true),
        "watch.track.stop": Intent(does: "Stops tracking", last: true),
        "Bed at home": Intent(does: "Away: the bed's dial and night buttons", opens: "watch.dial.plus"),
        // It starts the evening's wind-down (and the bed's program) and opens its own screen:
        // pressed after the others, so the evening's dial is judged on the evening it shows.
        "Breathe": Intent(does: "Opens or starts slow breathing (6 a minute, haptics)", last: true),
        "Stop": Intent(does: "Stops breathing; logs it when 30 s or more"),
        "Warm the bed": Intent(does: "Breathing also starts the bed's fall-asleep warmth"),
        "watch.day.breathe": Intent(does: "Opens daytime breathing (2 min, no bed warmth)", opens: "Breathe"),
        "watch.day.nap": Intent(does: "Arms a 20-min nap on the bed",
                                calls: [Call(method: "POST", path: "/day/nap-coach/arm", command: "start_nap")],
                                last: true),
        "Offer when my heart rate is up": Intent(does: "Daytime stress prompt on / off (on the Watch only)"),
        "Increment": Intent(does: "One more minute"),
        "Decrement": Intent(does: "One less minute"),
        "Add": Intent(does: "One more minute"),
        "Remove": Intent(does: "One less minute"),
        "plus": Intent(does: "One more minute"),
        "minus": Intent(does: "One less minute"),
        "*:Increment": Intent(does: "One more minute"),
        "*:Decrement": Intent(does: "One less minute"),
    ]

    static func intent(_ key: String, in table: [String: Intent]) -> Intent? {
        if let i = table[key] { return i }
        // "Label:Increment" inside a stepper
        if let r = key.range(of: ":") {
            let tail = String(key[r.upperBound...])
            if let i = table["*:" + tail] { return i }
        }
        var best: (Int, Intent)?
        for (k, v) in table where k.hasSuffix("*") {
            let p = String(k.dropLast())
            if key.hasPrefix(p), p.count > (best?.0 ?? -1) { best = (p.count, v) }
        }
        return best?.1
    }
}
