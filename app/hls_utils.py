"""Small shared helpers for HLS HTTP response negotiation."""
import gzip
import math


def accepts_gzip(headers):
    """Return whether an HTTP request explicitly allows gzip transfer coding."""
    try:
        value = headers.get("Accept-Encoding", "") or ""
    except AttributeError:
        return False
    explicit_gzip = None
    wildcard = None
    for item in str(value).split(","):
        fields = [field.strip() for field in item.split(";")]
        coding = fields[0].lower()
        quality = 1.0
        for field in fields[1:]:
            if field.lower().startswith("q="):
                try:
                    quality = float(field[2:])
                except ValueError:
                    quality = 0.0
        if coding == "gzip":
            explicit_gzip = quality
        elif coding == "*":
            wildcard = quality
    return (explicit_gzip if explicit_gzip is not None else (wildcard or 0.0)) > 0


def gzip_bytes(payload):
    """Return deterministic gzip bytes suitable for an HLS playlist response."""
    return gzip.compress(payload, mtime=0)


def webvtt_text(value):
    """Normalize generated cue payload text and escape WebVTT/HTML references."""
    lines = str(value or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    text = "\n".join(part.strip() for part in lines if part.strip())
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def webvtt_segment(text, duration, mpegts):
    """Build one UTF-8 WebVTT HLS segment with a valid timestamp map."""
    try:
        duration = float(duration)
    except (TypeError, ValueError):
        duration = 0.001
    if not math.isfinite(duration):
        duration = 0.001
    duration_ms = max(1, int(round(duration * 1000)))
    hours, remainder = divmod(duration_ms, 3_600_000)
    minutes, remainder = divmod(remainder, 60_000)
    seconds, milliseconds = divmod(remainder, 1000)
    cue_end = "%02d:%02d:%02d.%03d" % (hours, minutes, seconds, milliseconds)
    try:
        timestamp = int(mpegts) % (1 << 33)
    except (TypeError, ValueError):
        timestamp = 0
    payload = webvtt_text(text)
    return ("WEBVTT\r\n"
            "X-TIMESTAMP-MAP=LOCAL:00:00:00.000,MPEGTS:%d\r\n\r\n"
            "00:00:00.000 --> %s\r\n%s\r\n" % (timestamp, cue_end, payload))
