#!/usr/bin/env bash
# Erzeugt echtes Testmaterial (60 s, 2-s-Segmente, 1 Video + 2 Audiospuren) mit ffmpeg.
set -euo pipefail
cd "$(dirname "$0")"
rm -rf media && mkdir -p media/hls media/dash
V=(-f lavfi -i "testsrc2=size=640x360:rate=25")
X264=(-c:v libx264 -preset ultrafast -g 50 -keyint_min 50 -sc_threshold 0 -pix_fmt yuv420p -b:v 800k)
AAC=(-c:a aac -b:a 64k -ar 48000)
# --- HLS: Video und zwei Audio-Renditions getrennt (MPEG-TS) ---
ffmpeg -loglevel error -y "${V[@]}" -t 60 "${X264[@]}" -f hls -hls_time 2 -hls_list_size 0 \
  -hls_flags independent_segments -hls_segment_filename media/hls/v_%03d.ts media/hls/v.m3u8
ffmpeg -loglevel error -y -f lavfi -i "sine=frequency=440:sample_rate=48000" -t 60 "${AAC[@]}" -f hls -hls_time 2 \
  -hls_list_size 0 -hls_segment_filename media/hls/a_de_%03d.ts media/hls/a_de.m3u8
ffmpeg -loglevel error -y -f lavfi -i "sine=frequency=880:sample_rate=48000" -t 60 "${AAC[@]}" -f hls -hls_time 2 \
  -hls_list_size 0 -hls_segment_filename media/hls/a_en_%03d.ts media/hls/a_en.m3u8
# --- DASH: fMP4, SegmentTemplate + SegmentTimeline ---
ffmpeg -loglevel error -y "${V[@]}" -f lavfi -i "sine=frequency=440:sample_rate=48000" \
  -f lavfi -i "sine=frequency=880:sample_rate=48000" -t 60 -map 0:v -map 1:a -map 2:a \
  "${X264[@]}" "${AAC[@]}" -metadata:s:a:0 language=deu -metadata:s:a:1 language=eng \
  -f dash -seg_duration 2 -use_template 1 -use_timeline 1 \
  -adaptation_sets "id=0,streams=0 id=1,streams=1 id=2,streams=2" media/dash/manifest.mpd
ls media/hls | head -4; ls media/dash | head -6
