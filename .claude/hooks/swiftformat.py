"""PostToolUse: run swiftformat on a .swift file Claude just wrote, when swiftformat exists.

No-op everywhere swiftformat is not installed (the Linux cloud sessions, the Windows box): CI
lints with it instead. Never blocks."""
import json
import shutil
import subprocess
import sys

try:
    data = json.load(sys.stdin)
except Exception:
    sys.exit(0)
path = str((data.get("tool_input") or {}).get("file_path") or "")
exe = shutil.which("swiftformat")
if path.endswith(".swift") and exe:
    try:
        subprocess.run([exe, path, "--quiet"], timeout=30, check=False)
    except Exception:
        pass
sys.exit(0)
