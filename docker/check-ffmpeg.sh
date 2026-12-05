#!/bin/sh
# Checks the FFmpeg build the api and worker images copy from their ffmpeg
# stage (#1055). Each runtime stage runs it as root, from a bind mount, so it
# never lands in an image. It registers the libraries with the loader, puts a
# WAV through every encoder and filter Nojoin uses and back, joins two files
# as a batch import does, pipes raw samples out as Whisper reads them, and
# fails if a library does not load, a step fails, or the build reads any
# protocol other than file and pipe.
set -eu

ldconfig

work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT

python3 - "$work/in.wav" <<'EOF'
import math
import struct
import sys
import wave

with wave.open(sys.argv[1], "wb") as out:
    out.setnchannels(2)
    out.setsampwidth(2)
    out.setframerate(48000)
    tone = (int(8000 * math.sin(2 * math.pi * 440 * n / 48000)) for n in range(48000))
    out.writeframes(b"".join(struct.pack("<hh", s, s) for s in tone))
EOF

run() {
    ffmpeg -nostdin -v error -protocol_whitelist file "$@"
}

run -i "$work/in.wav" -c:a flac "$work/a.flac"
run -i "$work/a.flac" -c:a libopus -b:a 160k "$work/a.webm"
run -i "$work/a.webm" -c:a libmp3lame -b:a 128k "$work/a.mp3"
run -i "$work/a.mp3" -af loudnorm -ar 16000 -ac 1 -c:a pcm_s16le "$work/a.wav"

# Whisper reads raw samples from ffmpeg's stdout: 1 s at 16 kHz is 32000 bytes.
bytes="$(ffmpeg -nostdin -v error -i "$work/a.webm" -f s16le -ac 1 -ar 16000 - | wc -c)"
case "$bytes" in
    3[12]???) ;;
    *) echo "check-ffmpeg: the s16le pipe gave $bytes bytes, not about 32000" >&2; exit 1 ;;
esac

# A batch import measures each file with astats into the null muxer, then
# concatenates them into Opus (backend/utils/import_join.py).
norm="asetpts=PTS-STARTPTS,aresample=48000:async=1:first_pts=0"
run -i "$work/a.mp3" -af "$norm,astats=measure_perchannel=none:measure_overall=Number_of_samples" \
    -f null -
run -i "$work/a.flac" -i "$work/a.mp3" -filter_complex \
    "[0:0]$norm,aformat=sample_fmts=fltp:sample_rates=48000:channel_layouts=stereo[a0];[1:0]$norm,aformat=sample_fmts=fltp:sample_rates=48000:channel_layouts=stereo[a1];[a0][a1]concat=n=2:v=0:a=1[joined]" \
    -map "[joined]" -c:a libopus -b:a 160k "$work/joined.webm"
joined="$(ffprobe -v error -protocol_whitelist file \
    -show_entries format=duration -of csv=p=0 "$work/joined.webm")"
case "$joined" in
    1.9*|2.0*) ;;
    *) echo "check-ffmpeg: two joined 1 s files last $joined s, not 2 s" >&2; exit 1 ;;
esac

for file in a.flac a.webm a.mp3 a.wav; do
    duration="$(ffprobe -v error -protocol_whitelist file \
        -show_entries format=duration -of csv=p=0 "$work/$file")"
    case "$duration" in
        0.9*|1.0*) ;;
        *) echo "check-ffmpeg: $file lasts $duration s, not 1 s" >&2; exit 1 ;;
    esac
done

protocols="$(ffmpeg -hide_banner -protocols | sed -n 's/^  *//p' | sort -u | tr '\n' ' ')"
if [ "$protocols" != "file pipe " ]; then
    echo "check-ffmpeg: the build reads protocols other than file and pipe: $protocols" >&2
    exit 1
fi

ffmpeg -hide_banner -version | head -n 1
