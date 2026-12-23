# A temperature you set goes on the bed and stays there (2026-12-23)

## The lock (`dashboard/daemon/app_hold.py`)

A change from the iPhone app, the Watch or the dashboard is locked for its window
(`user_override_hold_min`, 60 min; the night in Simple mode):

- the bed is read every 5 s until it shows your temperature, then every 20 s;
- anything else it shows is overwritten with yours: an outside change (the Eight Sleep app, its
  schedule or phases, Autopilot), the side switched off, a write that was lost, an error;
- it never gives up inside the window. After 5 tries the app and a notification say the bed is not
  taking it, and it goes on trying every 30 s;
- nothing in the controller writes another level: not the cold limit, the steady hold's
  corrections, "Going to sleep", a nap, a restart, or the night being judged over.

Ended early only by you, in our app: another change, Auto/Manual, power off, pause, away, stop or
ending the night. So during the window a change made in the EIGHT SLEEP app is put back too: the
Pod reports a person there and its own automation alike.

`extra.app_hold` (also in `/status` and the health snapshot): `state` sending / on /
not_following, `until`, `taken_s` (seconds until the bed showed it), `defended` (times put back).

## Every other write is checked too (`sleepctl/controller/bed_delivery.py`)

The controller's own levels are confirmed on the bed, sent again after 45 s if lost, and reported
(`bed_not_following`) when three repeats fail. A bed still showing what it showed BEFORE our write
has not heard us; that is no longer read as a person's change.

## Which side

2026-12-21 the Eight Sleep account moved from both sides to the left one. Writes go to the
account's side; reads stayed on the right, which was off. The side is now read from every device
reply. While the account holds both sides, the side you sleep on (a setting) is the one read.

## Split sides (`/bed/sides`, `sleepctl/controller/split_sides.py`)

The other side gets its own temperature, on/off and nightly times; switched off again, it follows
yours. Eight Sleep sets temperatures per person, so the other person needs their own Eight Sleep
profile on that side (`needs_person` until then; `refused` if Eight Sleep does not let this
account set it). A change made on that side by hand is left alone.

## Nights that teach nothing (`sleepctl/learning/bed_faults.py`)

A night in which the side read off for a fifth of the session, or the bed would not take its
temperatures, is left out of every comfort and Autopilot learner.
