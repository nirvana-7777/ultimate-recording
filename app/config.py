"""Konfiguration über Umgebungsvariablen mit Präfix UR_."""
import re
from pathlib import Path

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_UNITS = {"": 1, "k": 1024, "m": 1024**2, "g": 1024**3, "t": 1024**4}


def parse_size(value) -> int:
    """'40GB', '512MB', '1024' -> Bytes."""
    if isinstance(value, (int, float)):
        return int(value)
    m = re.fullmatch(r"\s*([\d.]+)\s*([kmgt]?)i?b?\s*", str(value), re.I)
    if not m:
        raise ValueError(f"ungültige Größe: {value!r}")
    return int(float(m.group(1)) * _UNITS[m.group(2).lower()])


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="UR_", extra="ignore")

    backend_url: str = "http://backend:8080"
    public_url: str = "http://localhost:8100"

    timeshift_dir: Path = Path("/timeshift")
    recordings_dir: Path = Path("/recordings")
    config_dir: Path = Path("/config")

    timeshift_default_window_s: int = 7200
    timeshift_max_sessions: int = 3
    timeshift_max_bytes: int = parse_size("40GB")
    timeshift_grace_s: int = 300
    viewer_timeout_s: int = 45
    origin_dead_s: int = 120
    ready_timeout_s: float = 5.0
    max_parallel_downloads: int = 4

    # Aufnahmen (M2)
    converter_token: str = ""                 # Bearer-Token des hls-converter (MPEGTS_AUTH_TOKEN)
    catchup_delay_s: int = 120                # Wartezeit nach Sendungsende bis zum ersten Versuch
    catchup_poll_s: float = 60.0              # Abstand der Wiederholungen
    catchup_safety_s: int = 600               # Reserve zum Ende des Catchup-Fensters
    catchup_window_s: int = 7200              # Fenster, wenn das Backend keins meldet
    max_parallel_recordings: int = 2
    # Live-Capture (M3)
    padding_start_s: int = 120                # Standard-Vorlauf (nur live)
    padding_end_s: int = 300                  # Standard-Nachlauf (nur live)
    max_parallel_captures: int = 2            # gleichzeitige Sender mit Live-Capture
    live_reconnect_s: float = 2.0
    live_giveup_s: float = 120.0              # so lange ohne Daten, dann Abbruch
    live_stall_s: float = 30.0                # Stream ohne Bytes gilt als abgerissen
    recording_retries: int = 3                # Versuche bei abgebrochenem Download
    converter_read_timeout_s: float = 60.0
    # Aufräumen (M5)
    failed_keep_days: int = 7                 # fehlgeschlagene Einträge nach so vielen Tagen löschen (0 = nie)
    recordings_keep_days: int = 0             # fertige Aufnahmen samt Dateien löschen (0 = nie)
    housekeeping_interval_s: float = 3600.0
    min_free_bytes: int = parse_size("2GB")

    cors_origins: str = ""
    debug_dump_dir: str = ""
    log_level: str = "INFO"

    # Nur für Tests: feste Poll-Intervalle und schneller Janitor
    poll_interval_override_s: float = 0.0
    janitor_interval_s: float = 5.0

    @field_validator("timeshift_max_bytes", "min_free_bytes", mode="before")
    @classmethod
    def _size(cls, v):
        return parse_size(v)

    @property
    def cors_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]
