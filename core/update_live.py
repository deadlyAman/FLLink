
"""Load the newest fllink_core*.dll into every running FL64 (it takes over from the older copy)."""
import glob, os, subprocess, sys
here = os.path.dirname(os.path.abspath(__file__))
src = open(os.path.join(here, "launch.py"), encoding="utf-8").read().split("here = os.path")[0]
exec(src)
dll = max(glob.glob(os.path.join(here, "fllink_core*.dll")), key=os.path.getmtime)
out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq FL64.exe", "/FO", "CSV", "/NH"], capture_output=True, text=True).stdout
for line in out.splitlines():
    parts = line.strip('"').split('","')
    if len(parts) > 1 and parts[0].lower() == "fl64.exe":
        inject(int(parts[1]), dll)
        print("updated", parts[1], os.path.basename(dll))
