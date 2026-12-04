"""PreToolUse guard: never write an Xcode project file by hand.

The project is generated from ios/project.yml by XcodeGen (in CI). Hand edits to .pbxproj are
the single most common way agents break an iOS project, so Write/Edit/MultiEdit/NotebookEdit on
anything inside a .xcodeproj (or a .pbxproj) is refused. Exit code 2 blocks the tool call and
shows the message to Claude."""
import json
import sys

try:
    data = json.load(sys.stdin)
except Exception:
    sys.exit(0)
inp = data.get("tool_input") or {}
paths = [inp.get("file_path"), inp.get("notebook_path"), inp.get("path")]
for p in paths:
    if not p:
        continue
    s = str(p).replace("\\", "/")
    if s.endswith(".pbxproj") or ".xcodeproj/" in s or s.endswith(".xcodeproj"):
        print("Blocked: the Xcode project is generated from ios/project.yml (XcodeGen). "
              "Edit project.yml instead; never edit .pbxproj/.xcodeproj.", file=sys.stderr)
        sys.exit(2)
sys.exit(0)
