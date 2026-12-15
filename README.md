# ultimate-recording

Daten-Plane für Timeshift (und später Aufnahmen) im Ultimate-Stack. Stand: **M0 bis M5** (ohne Pin): lokales Timeshift für
ungeschütztes HLS und ungeschütztes DASH, Aufnahmen per Catchup-Download oder Live-Capture, Timer). Das Backend bleibt Control-Plane und kennt diesen Dienst nicht.
Die UI entscheidet über die Quelle (Backend-Timeshift oder lokal) und ruft diese API direkt auf.

## Ablauf

1. UI ruft bei Pause `POST /api/v1/sessions {provider, channel_id, paused_at}` auf.
2. Der Dienst fragt das Backend (`/manifest`, `/manifest/url`), lehnt geschützte Streams ab (`x-kodi-drm-configs`
   darf nur `none` enthalten) und spiegelt Segmente nach `/timeshift/<session>`: höchste Video-Variante und **alle**
   Audiospuren. Keine Konvertierung.
3. Antwort: `manifest_url` (`master.m3u8` oder `manifest.mpd`), `buffer_start`, `resume_epoch`. Die UI setzt auf
   `resume_epoch`, sendet alle 15 s `PUT .../heartbeat` und ruft bei Rückkehr zu Live `DELETE .../sessions/{id}?client_id=…`.
4. Ohne Zuschauer wird die Session nach `UR_TIMESHIFT_GRACE_S` samt Dateien gelöscht.

## Aufnahmen und Timer (M2 + M3)

`POST /api/v1/timers` (identisch: `POST /api/v1/recordings`) legt eine Aufnahme an (Epoch-Sekunden). Ein Timer ist ein
Datensatz in `/config/state.db`; `/timers` zeigt die aktiven, `/recordings` alle. Der Dienst holt sich beim Backend die
`ts_*`-URLs (setzt `TS_PROXY_URL` im Backend voraus), ruft den **hls-converter** mit Bearer-Token auf und schreibt den Stream
nach `/recordings/<provider>/<kanal>/<datum_zeit>_<titel>.ts` (+ `.json`). Ein eigener TS-Konverter existiert nicht.

**Modus** (`mode`, Default `auto`; `GET /api/v1/timers/plan` zeigt die Entscheidung samt Grund, ohne etwas anzulegen):
`auto` nimmt Catchup, wenn die Sendung dafür freigegeben ist (`catchup_enabled` nicht `false`) und samt Wartezeit und Reserve ins
Catchup-Fenster passt, sonst live. `catchup` und `live` erzwingen den Modus. Vor-/Nachlauf (`padding_start`/`padding_end`,
Standard `UR_PADDING_*`) gibt es nur bei live.

**Bild:** `thumbnail` (optional, http/https-URL der Sendung) wird nur gespeichert und in `/timers` und `/recordings` als
`thumbnail` ausgeliefert; der Dienst lädt das Bild nicht selbst. Ohne Angabe ist es `null`.

**Catchup:** wartet bis Sendungsende + `UR_CATCHUP_DELAY_S`, versucht es dann alle `UR_CATCHUP_POLL_S` Sekunden bis zur Frist
`start + Fenster − UR_CATCHUP_SAFETY_S`.

**Live-Capture:** `scheduled` bis `start − padding_start`, dann `recording` bis `end + padding_end`. Reißt der Stream ab (oder liefert
der Converter 5xx), verbindet der Dienst nach `UR_LIVE_RECONNECT_S` neu und hängt die Teile bytegenau aneinander (TS ist verkettbar),
Lücken stehen in `gaps`. Ohne Daten für `UR_LIVE_GIVEUP_S` endet die Aufnahme: ohne jede Aufnahme `failed`, sonst `done` mit
Hinweis „unvollständig“. `POST /timers/{id}/stop` beendet eine laufende Aufnahme und behält das Aufgenommene, `DELETE` bricht ab
und löscht die Dateien.

**Web-Wiedergabe (M5):** Beim Fertigstellen baut der Dienst neben der `.ts` einen Byte-Range-HLS-Index (`<name>.m3u8`):
`GET /api/v1/recordings/{id}/index.m3u8` ist eine VOD-Playlist mit `EXT-X-BYTERANGE` auf Stücke derselben Datei, jedes ab dem PAT
vor einem Keyframe (Ziel ca. 6 s). Browser-Player (Shaka, hls.js, Safari) spielen und seeken damit, die Datei bleibt unverändert.
Fehlt der Index (ältere Aufnahme), wird er beim ersten Abruf gebaut; Dateien ohne erkennbaren Stream antworten `409 not_indexable`.
`file.ts` bleibt für Download, VLC und Kodi.

**Neustart:** Laufende Live-Aufnahmen setzen nach einem Neustart fort. Die bis dahin geschriebenen Teile bleiben, die Lücke steht
in `gaps`. Ist das Aufnahmefenster inzwischen vorbei, wird das Vorhandene als `done` mit Hinweis „unvollständig“ fertiggestellt.
Halbe Catchup-Downloads beginnen von vorn.

**Aufräumen:** Stündlich werden fehlgeschlagene Einträge nach `UR_FAILED_KEEP_DAYS` (7) gelöscht, fertige Aufnahmen nach
`UR_RECORDINGS_KEEP_DAYS` (0 = nie), verwaiste `.part`-Dateien älter als 10 Minuten entfernt.

**Metriken:** `GET /metrics` (Prometheus-Textformat): Sessions, Zuschauer, belegte Bytes in `/timeshift`, freier Platz je Volume,
Aufnahmen nach Status, gespiegelte/übersprungene Segmente, Origin-Fehler, beendete Aufnahmen und aufgenommene Bytes.

**Konflikte:** Live-Timer auf mehr als `UR_MAX_PARALLEL_CAPTURES` verschiedenen Sendern gleichzeitig (inkl. Vor-/Nachlauf) werden
beim Anlegen mit `409 capture_conflict` abgelehnt, der früher angelegte gewinnt. Mehrere Timer auf demselben Sender zählen einmal.

- Statuswechsel: live `scheduled → recording → finalizing → done`, Catchup `waiting_catchup → downloading → done`, sonst `failed` mit Grund.
  Catchup-Fenster = `catchup_window_s` des Timers (der Client schickt `catchup_hours * 3600` des Kanals laut Backend mit). Fehlt es oder ist es 0, gibt es für den Kanal kein Catchup (`auto` nimmt dann live).
- Abgebrochene oder ungültige Downloads (kein ganzzahliges 188-Byte-TS mit Sync-Byte) werden bis zu `UR_RECORDING_RETRIES`-mal
  neu gestartet, `.part`-Dateien bleiben nie liegen. Dauerhafte Fehler (Widevine, falsches Converter-Token, Platte voll) enden sofort.
- Beim Anlegen abgelehnt (409): Widevine/PlayReady, Sendung länger als das Fenster (`catchup_not_possible`), schon außerhalb
  des Fensters (`catchup_window_expired`), kein Converter im Backend (`converter_not_configured`), `catchup_not_available`,
  Sendung schon vorbei bei `live` (`event_over`), Konflikte (`capture_conflict`).
- Offene Jobs überstehen einen Neustart (SQLite in `/config/state.db`). Halbe Downloads und Teilaufnahmen werden verworfen und neu
  gestartet. Eine Live-Aufnahme, deren Fenster beim Start schon vorbei ist, endet als `failed: missed`.
- Bei simpli ist `epg_id` der Programm-Codename. Ohne ihn liefert das Backend nur den Restart-Pfad.

```
POST   /api/v1/recordings              201 neu | 200 gleiche Sendung schon vorhanden
GET    /api/v1/recordings[?status=]    GET /{id}   DELETE /{id} (bricht ab und löscht Dateien)
GET    /api/v1/recordings/{id}/file.ts Range wird unterstützt, 409 solange nicht fertig
GET    /api/v1/recordings/{id}/index.m3u8  Byte-Range-HLS für Browser-Player (Seek)
POST   /api/v1/timers                  wie POST /recordings; GET /timers (aktive), GET /timers/{id}
GET    /api/v1/timers/plan             Modus-Entscheidung mit Grund, legt nichts an
POST   /api/v1/timers/{id}/stop        Live-Aufnahme jetzt beenden (202), Aufgenommenes bleibt
DELETE /api/v1/timers/{id}             Abbrechen, Dateien weg
```

## API Timeshift (v1)

```
POST   /api/v1/sessions                         201 neu | 200 vorhanden | 409 drm_not_supported, drm_unknown, format_not_supported
                                                503 sessions_exhausted, disk_quota | 502 origin_unavailable, backend_*
GET    /api/v1/sessions/{id}                    Status, buffer_start/-end, bytes, viewers
PUT    /api/v1/sessions/{id}/heartbeat          {client_id}
DELETE /api/v1/sessions/{id}?client_id=…
GET    /api/v1/sessions/{id}/master.m3u8        (HLS)    /manifest.mpd (DASH)
GET    /api/v1/sessions/{id}/t/{track}.m3u8     (nur HLS)
GET    /api/v1/sessions/{id}/t/{track}/{file}   Segmente und Init-Dateien (Range wird unterstützt)
GET    /health   GET /metrics
```

## Konfiguration (`UR_*`)

| Variable | Default | Bedeutung |
|---|---|---|
| `UR_BACKEND_URL` | `http://backend:8080` | Ultimate Backend |
| `UR_PUBLIC_URL` | `http://localhost:8100` | Basis für `manifest_url` an Clients |
| `UR_TIMESHIFT_DIR` / `UR_RECORDINGS_DIR` / `UR_CONFIG_DIR` | `/timeshift` `/recordings` `/config` | Volumes |
| `UR_TIMESHIFT_DEFAULT_WINDOW_S` | 7200 | Obergrenze des Fensters je Session |
| `UR_TIMESHIFT_MAX_SESSIONS` | 3 | gleichzeitige Sessions |
| `UR_TIMESHIFT_MAX_BYTES` | 40GB | Gesamtlimit, je Session `MAX_BYTES / MAX_SESSIONS` |
| `UR_TIMESHIFT_GRACE_S` / `UR_VIEWER_TIMEOUT_S` | 300 / 45 | Nachlauf ohne Zuschauer / Heartbeat-Timeout |
| `UR_ORIGIN_DEAD_S` | 120 | danach gilt die Session als `failed` |
| `UR_CORS_ORIGINS` | leer | kommagetrennte UI-Origins (der Browser-Player lädt direkt vom Dienst) |
| `UR_DEBUG_DUMP_DIR` | leer | legt Origin-Manifeste (Tokens geschwärzt) zur Analyse ab |
| `UR_CONVERTER_TOKEN` | leer | Bearer-Token des hls-converter (`MPEGTS_AUTH_TOKEN`) |
| `UR_CATCHUP_DELAY_S` / `UR_CATCHUP_POLL_S` / `UR_CATCHUP_SAFETY_S` | 120 / 60 / 600 | Wartezeit nach Sendungsende / Abstand der Versuche / Reserve zum Fensterende |
| `UR_MAX_PARALLEL_RECORDINGS` | 2 | gleichzeitige Downloads (zum Limit des Converters passend wählen) |
| `UR_RECORDING_RETRIES` | 3 | Versuche bei abgebrochenem Download |
| `UR_FAILED_KEEP_DAYS` / `UR_RECORDINGS_KEEP_DAYS` | 7 / 0 | Aufbewahrung fehlgeschlagener Einträge / fertiger Aufnahmen (0 = nie löschen) |
| `UR_HOUSEKEEPING_INTERVAL_S` | 3600 | Abstand des Aufräumens |
| `UR_PADDING_START_S` / `UR_PADDING_END_S` | 120 / 300 | Standard-Vor-/Nachlauf bei live |
| `UR_MAX_PARALLEL_CAPTURES` | 2 | Sender mit gleichzeitigem Live-Capture (zum Stream-Limit von Provider und Converter passend wählen) |
| `UR_LIVE_RECONNECT_S` / `UR_LIVE_GIVEUP_S` / `UR_LIVE_STALL_S` | 2 / 120 / 30 | Wartezeit vor Reconnect / Abbruch ohne Daten / Stream ohne Bytes gilt als abgerissen |
| `UR_MIN_FREE_BYTES` | 2GB | darunter schlägt ein Job mit `disk_full` fehl |

## Entwicklung

```bash
python -m venv .venv && . .venv/bin/activate && pip install -r requirements-dev.txt
python -m pytest -q                 # Tests laufen gegen Fake-Backend und Fake-Origin (HLS + DASH)

./dev/make_media.sh                 # echtes Testmaterial mit ffmpeg (60 s, 1 Video + 2 Audio, HLS + DASH)
./dev/smoke.sh hls dash             # Fake-Provider (Backend, Origin, Converter mit echtem ffmpeg-Remux) + Dienst; prüft mit ffprobe/ffmpeg
python -m dev.fake_provider         # nur den Fake-Provider (Backend :9001, Origin :9002) für manuelle Tests
```

## Grenzen

- **Kein Pin** (rückwirkend aus dem Timeshift-Puffer aufnehmen): Bei getrennten Audio-Renditionen (HLS) und bei fMP4/DASH lassen sich
  die Segmente ohne Remux nicht zu einer Datei vereinen, und einen eigenen Konverter gibt es bewusst nicht. Möglich wäre es nur für
  muxte TS-Segmente, das ist nicht umgesetzt.

- Nur ungeschützte Streams. Jedes `x-kodi-drm-configs` außer `none`, `EXT-X-KEY` und `ContentProtection` wird abgelehnt.
- Keine Untertitel im Puffer. Keine Serien-/Wiederholungs-Timer, keine Zuordnung von `epg_event_id`/`ultimate_epg_id` (werden nur gespeichert).
- Wie lange der Converter-Livestream hinter dem Live-Rand beginnt, bestimmt der Converter. Die Datei kann dadurch etwas länger sein als das Aufnahmefenster.
- Aufnahmen sind unverändert die Ausgabe des Converters: Untertitel entfallen, es gibt keine Prüfung der Dauer (kein ffprobe im Image).
- DASH: nur `SegmentTemplate` (Timeline oder `duration`). `SegmentBase`/`SegmentList` und statische MPDs werden abgelehnt.
- Zurückspulen vor die Pausenstelle geht nur so weit, wie die Origin-Playlist beim Sessionstart Segmente führte.
- Keine Authentifizierung (LAN/Tailscale). Siehe `docs/findings.md` für die am echten Stream zu klärenden Punkte.
