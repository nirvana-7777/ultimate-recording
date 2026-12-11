# Befunde am echten Stream (M1)

Mit `UR_DEBUG_DUMP_DIR` gesetzt legt der Dienst beim Sessionstart die Origin-Master-Playlist bzw. das MPD und die
ersten Media-Playlists ab (Tokens geschwärzt). Damit diese Fragen beantworten und hier eintragen:

| # | Frage | Befund |
|---|---|---|
| 1 | TS- oder fMP4-Segmente (`EXT-X-MAP`)? | |
| 2 | Wie viele Segmente / Sekunden führt die Origin-Playlist? | |
| 3 | Gibt es `EXT-X-PROGRAM-DATE-TIME`? (sonst `pdt_synthesized`) | |
| 4 | Liegt Audio in getrennten Renditions? | |
| 5 | Läuft URL/Token ab, nach wie langer Zeit? | |
| 6 | Erlaubt der Provider einen zweiten Stream parallel zum Zuschauer? | |
| 7 | DASH: Timeline oder feste Dauer, mehrere Perioden, `timeShiftBufferDepth`, `minimumUpdatePeriod`? | |
