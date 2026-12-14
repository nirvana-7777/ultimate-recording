"""Prometheus-Metriken im Textformat, ohne zusätzliche Abhängigkeit."""
from __future__ import annotations

import shutil
import threading
from collections import Counter

HELP = {
    "ur_segments_mirrored_total": ("counter", "Segmente, die in /timeshift gespiegelt wurden"),
    "ur_segments_skipped_total": ("counter", "Segmente, die nach Wiederholungen übersprungen wurden"),
    "ur_origin_errors_total": ("counter", "Fehlgeschlagene Abrufe beim Origin (Timeshift)"),
    "ur_sessions_created_total": ("counter", "Angelegte Timeshift-Sessions"),
    "ur_sessions_failed_total": ("counter", "Timeshift-Sessions, die als failed endeten"),
    "ur_recordings_finished_total": ("counter", "Beendete Aufnahmen nach Modus und Ergebnis"),
    "ur_recorded_bytes_total": ("counter", "Aufgenommene Bytes nach Modus"),
}


class Metrics:
    def __init__(self) -> None:
        self._c: Counter = Counter()
        self._lock = threading.Lock()

    def inc(self, name: str, value: float = 1, **labels) -> None:
        with self._lock:
            self._c[(name, tuple(sorted(labels.items())))] += value

    def snapshot(self) -> dict:
        with self._lock:
            return dict(self._c)

    def get(self, name: str, **labels) -> float:
        return self.snapshot().get((name, tuple(sorted(labels.items()))), 0)


METRICS = Metrics()


def _esc(v) -> str:
    return str(v).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _line(name: str, labels: dict | tuple, value: float) -> str:
    items = labels.items() if isinstance(labels, dict) else labels
    lab = ",".join(f'{k}="{_esc(v)}"' for k, v in items)
    return f"{name}{{{lab}}} {value:g}" if lab else f"{name} {value:g}"


def render(app) -> str:
    out: list[str] = []
    counters = METRICS.snapshot()
    for name, (kind, text) in HELP.items():
        out += [f"# HELP {name} {text}", f"# TYPE {name} {kind}"]
        rows = [(lab, v) for (n, lab), v in sorted(counters.items()) if n == name]
        out += [_line(name, lab, v) for lab, v in rows] or [_line(name, {}, 0)]

    st = app.state
    gauges: list[tuple[str, str, list[tuple[dict, float]]]] = []
    sessions = st.manager.sessions.values()
    gauges.append(("ur_sessions_active", "Laufende Timeshift-Sessions", [({}, float(len(st.manager.sessions)))]))
    gauges.append(("ur_timeshift_bytes", "Belegte Bytes in /timeshift", [({}, float(st.store.total_bytes()))]))
    gauges.append(("ur_session_viewers", "Zuschauer in allen Sessions", [({}, float(sum(len(s.viewers) for s in sessions)))]))
    by_status = Counter(r["status"] for r in st.recordings.db.list())
    gauges.append(("ur_recordings", "Aufnahmen und Timer nach Status",
                   [({"status": k}, float(v)) for k, v in sorted(by_status.items())] or [({"status": "none"}, 0.0)]))
    free = []
    for label, path in (("timeshift", st.settings.timeshift_dir), ("recordings", st.settings.recordings_dir)):
        try:
            free.append(({"volume": label}, float(shutil.disk_usage(path).free)))
        except OSError:
            pass
    gauges.append(("ur_disk_free_bytes", "Freier Platz je Volume", free))
    for name, text, rows in gauges:
        out += [f"# HELP {name} {text}", f"# TYPE {name} gauge"] + [_line(name, lab, v) for lab, v in rows]
    return "\n".join(out) + "\n"
