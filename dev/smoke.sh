#!/usr/bin/env bash
# End-to-End-Smoke gegen den Fake-Provider mit echtem Material. Braucht ffmpeg/ffprobe und `./dev/make_media.sh`.
set -uo pipefail
cd "$(dirname "$0")/.."
. .venv/bin/activate 2>/dev/null || true
TMP=$(mktemp -d); trap 'kill $(jobs -p) 2>/dev/null; rm -rf "$TMP"' EXIT
python -m dev.fake_provider > "$TMP/fake.log" 2>&1 &
sleep 1.5
UR_BACKEND_URL=http://127.0.0.1:9001 UR_PUBLIC_URL=http://127.0.0.1:8100 UR_TIMESHIFT_DIR="$TMP/ts" \
UR_RECORDINGS_DIR="$TMP/rec" UR_CONFIG_DIR="$TMP/cfg" UR_TIMESHIFT_DEFAULT_WINDOW_S=60 UR_DEBUG_DUMP_DIR="$TMP/dump" \
UR_CONVERTER_TOKEN=dev UR_CATCHUP_DELAY_S=0 UR_CATCHUP_POLL_S=1 UR_CATCHUP_SAFETY_S=0 UR_MIN_FREE_BYTES=1 \
  uvicorn app.main:app --port 8100 --log-level warning > "$TMP/svc.log" 2>&1 &
sleep 2
API=http://127.0.0.1:8100/api/v1
for CH in "${@:-hls dash}"; do
  for C in $CH; do
    echo "=== Kanal $C"
    R=$(curl -s -XPOST $API/sessions -H 'content-type: application/json' -d "{\"provider\":\"fake\",\"channel_id\":\"$C\",\"client_id\":\"smoke\"}")
    echo "$R"
    SID=$(echo "$R" | python3 -c "import sys,json;print(json.load(sys.stdin)['session_id'])")
    URL=$(echo "$R" | python3 -c "import sys,json;print(json.load(sys.stdin)['manifest_url'])")
    sleep 14                                    # Puffer wachsen lassen (Origin tickt alle 2 s)
    curl -s -XPUT $API/sessions/$SID/heartbeat -H 'content-type: application/json' -d '{"client_id":"smoke"}' > /dev/null
    echo "--- Manifest"; curl -s "$URL" | head -40
    echo "--- ffprobe"; ffprobe -v error -show_entries stream=index,codec_type,codec_name:stream_tags=language -of compact "$URL"
    OPT=""; [ "$C" = hls ] && OPT="-live_start_index 0"    # HLS: ab dem ältesten Segment des Puffers
    echo "--- Dekodieren (Anfang des Puffers, 8 s)"; ffmpeg -v warning $OPT -i "$URL" -map 0:v:0 -map 0:a -t 8 -f null - && echo DECODE_OK
    echo "--- Erster Zeitstempel"; ffprobe -v error $OPT -select_streams v:0 -show_entries packet=pts_time -read_intervals "%+#1" -of csv=p=0 "$URL" | head -1
    echo "--- Info"; curl -s $API/sessions/$SID | python3 -c "import sys,json;d=json.load(sys.stdin);print({k:d[k] for k in ('state','bytes','buffer_start','buffer_end','segments_skipped')})"
  done
done
echo "=== Aufnahme per Catchup (M2): Origin -> Fake-Converter (ffmpeg) -> /recordings"
NOW=$(date +%s)
R=$(curl -s -XPOST $API/recordings -H 'content-type: application/json' \
  -d "{\"provider\":\"fake\",\"channel_id\":\"hls\",\"start\":$((NOW-300)),\"end\":$((NOW-240)),\"epg_id\":\"prog-1\",\"title\":\"Smoke Test\"}")
echo "$R"
RID=$(echo "$R" | python3 -c "import sys,json;print(json.load(sys.stdin)['id'])")
for i in $(seq 1 40); do
  ST=$(curl -s $API/recordings/$RID | python3 -c "import sys,json;print(json.load(sys.stdin)['status'])")
  [ "$ST" = done ] || [ "$ST" = failed ] && break; sleep 1
done
curl -s $API/recordings/$RID; echo
F=$(find "$TMP/rec" -name '*.ts' | head -1); echo "Datei: $F ($(stat -c %s "$F" 2>/dev/null) Bytes)"
ffprobe -v error -show_entries stream=index,codec_type,codec_name:stream_tags=language -show_entries format=duration -of compact "$F"
echo "--- Dekodieren der Aufnahme"; ffmpeg -v warning -i "$F" -f null - && echo DECODE_OK
echo "--- Byte-Range-Index (Web-Wiedergabe): Playlist, Dauer, Seek"
IDX=$API/recordings/$RID/index.m3u8
curl -s $IDX | head -12
ffprobe -v error -show_entries format=duration -of csv=p=0 "$IDX" | sed 's/^/Dauer laut Index: /'
ffprobe -v error -show_entries format=duration -of csv=p=0 "$F" | sed 's/^/Dauer der Datei:  /'
ffmpeg -v warning -ss 30 -i "$IDX" -t 4 -f null - && echo SEEK_DECODE_OK
echo "=== Live-Capture mit Vor-/Nachlauf (M3): Timer -> Fake-Converter (ffmpeg, Live-HLS) -> /recordings"
NOW=$(date +%s)
T=$(curl -s -XPOST $API/timers -H 'content-type: application/json' \
  -d "{\"provider\":\"fake\",\"channel_id\":\"hls\",\"start\":$((NOW+4)),\"end\":$((NOW+10)),\"title\":\"Live Smoke\",\"mode\":\"live\",\"padding_start\":2,\"padding_end\":2}")
echo "$T"
TID=$(echo "$T" | python3 -c "import sys,json;print(json.load(sys.stdin)['id'])")
for i in $(seq 1 40); do
  ST=$(curl -s $API/timers/$TID | python3 -c "import sys,json;print(json.load(sys.stdin)['status'])")
  echo -n "$ST "; [ "$ST" = done ] || [ "$ST" = failed ] && break; sleep 1
done; echo
curl -s $API/timers/$TID; echo
F=$(find "$TMP/rec" -name '*Live-Smoke*.ts' | head -1); echo "Datei: $F ($(stat -c %s "$F" 2>/dev/null) Bytes)"
python3 -c "import json,sys;d=json.load(open('$F'.replace('.ts','.json')));print('aufgenommen von/bis (s):',round(d['captured_to']-d['captured_from'],1),'| Teile:',d['parts'],'| Lücken:',d['gaps'])"
ffprobe -v error -show_entries stream=index,codec_type,codec_name:stream_tags=language -show_entries format=duration -of compact "$F"
echo "--- Dekodieren der Live-Aufnahme"; ffmpeg -v warning -i "$F" -f null - && echo DECODE_OK
echo "--- Service-Log"; cat "$TMP/svc.log" | tail -20
