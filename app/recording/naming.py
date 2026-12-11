import re
import unicodedata
from datetime import datetime
from pathlib import Path


def slug(text: str, limit: int = 80) -> str:
    t = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode()
    t = re.sub(r"[^A-Za-z0-9]+", "-", t).strip("-")
    return (t[:limit].strip("-")) or "Aufnahme"


def recording_path(base: Path, provider: str, channel_id: str, title: str, start_ts: int, rid: str) -> Path:
    """<base>/<provider>/<kanal>/<yyyy-mm-dd_hhmm>_<titel>.ts (Zeit nach TZ des Containers)."""
    when = datetime.fromtimestamp(start_ts).strftime("%Y-%m-%d_%H%M")
    p = base / slug(provider, 40) / slug(str(channel_id), 60) / f"{when}_{slug(title)}.ts"
    return p.with_name(f"{p.stem}_{rid[:4]}.ts") if p.exists() else p
