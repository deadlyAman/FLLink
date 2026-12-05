import sys as _fllink_sys
_fllink_diag = "interp has channels: %s" % ("channels" in _fllink_sys.modules)

import json as _fllink_json, types as _fllink_types
_fllink_dev = _fllink_types.ModuleType("fllink_dev")
exec(compile(_fllink_src, "device_FLLink.py", "exec"), _fllink_dev.__dict__)
_fllink_dev.EXTERNAL = True
_fllink_dev.S.connected = False
del _fllink_src

def _fllink_ext(hexin):
    d = _fllink_dev
    if hexin:
        for line in bytes.fromhex(hexin).decode("utf-8").split("\n"):
            if line:
                try:
                    d.handle(_fllink_json.loads(line))
                except Exception as e:
                    d.log("FLLink: bad frame", repr(e))
    d.tick()
    out, d.S.outbox = d.S.outbox, []
    return "\n".join(out)
_fllink_out = "bridge ready"
