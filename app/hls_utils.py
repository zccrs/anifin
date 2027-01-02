"""Small shared helpers for HLS HTTP response negotiation."""
import gzip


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
