"""One heavy background computation at a time (the Data tab's analyses, the brief's), so two of
them never fight for the interpreter lock and starve the reads the app is waiting for."""

import threading

HEAVY = threading.Lock()
