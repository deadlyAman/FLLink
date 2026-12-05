
import sys
_fllink_r = []
def _fllink_t(name, f):
    try:
        _fllink_r.append("%s: %s" % (name, f()))
    except BaseException as e:
        _fllink_r.append("%s: ERR %r" % (name, e))
_fllink_t("version", lambda: sys.version.split()[0])
_fllink_t("sys.modules FL", lambda: sorted(m for m in sys.modules if m in ("mixer","channels","ui","ilmcp","flpianoroll","plugins","transport","general","patterns","playlist")))
_fllink_t("mixer.trackCount", lambda: __import__("mixer").trackCount())
_fllink_t("mixer vol 0", lambda: __import__("mixer").getTrackVolume(0))
_fllink_t("channels.count", lambda: __import__("channels").channelCount())
_fllink_t("channel0 name", lambda: __import__("channels").getChannelName(0))
_fllink_t("plugins valid m1s0", lambda: __import__("plugins").isValid(1, 0))
_fllink_t("ui.title", lambda: __import__("ui").getProgTitle())
_fllink_t("undo hint", lambda: __import__("general").getUndoLevelHint())
_fllink_t("ilmcp", lambda: [n for n in dir(__import__("ilmcp")) if not n.startswith("_")])
_fllink_t("flpianoroll", lambda: __import__("flpianoroll").score.noteCount)
_fllink_t("socket", lambda: (__import__("socket").socket().close(), "ok")[1])
_fllink_t("open temp", lambda: (open(__import__("os").path.join(__import__("os").environ["TEMP"], "fllink_probe.txt"), "w").write("x"), "ok")[1])
_fllink_t("ctypes", lambda: (__import__("ctypes").windll.kernel32.GetTickCount(), "ok")[1])
_fllink_out = "\n".join(_fllink_r)
