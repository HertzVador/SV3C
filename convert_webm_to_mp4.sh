#!/usr/bin/env bash
set -euo pipefail

input_dir="/home/herve/Videos/Screencasts"
force=0

usage() {
    cat <<'EOF'
Usage: convert_webm_to_mp4.sh [--force] [INPUT_DIRECTORY]

Convert every .webm file in INPUT_DIRECTORY to a same-name .mp4 file.
Existing .mp4 files are skipped unless --force is supplied.
EOF
}

while (($# > 0)); do
    case "$1" in
        --force|-f)
            force=1
            shift
            ;;
        --help|-h)
            usage
            exit 0
            ;;
        -* )
            echo "Unknown option: $1" >&2
            usage >&2
            exit 2
            ;;
        *)
            input_dir="$1"
            shift
            ;;
    esac
done

if ! command -v ffmpeg >/dev/null 2>&1; then
    echo "Error: ffmpeg is required but was not found on PATH." >&2
    echo "Install it with: sudo apt update && sudo apt install ffmpeg" >&2
    exit 1
fi

if [[ ! -d "$input_dir" ]]; then
    echo "Error: input directory does not exist: $input_dir" >&2
    exit 1
fi

converted=0
skipped=0
found=0

while IFS= read -r -d '' input_file; do
    found=1
    output_file="${input_file%.webm}.mp4"

    if [[ -s "$output_file" && "$force" -eq 0 ]]; then
        echo "Skipping existing file: $output_file"
        skipped=$((skipped + 1))
        continue
    fi

    echo "Converting: $input_file"
    temporary_output="${output_file}.part"
    rm -f "$temporary_output"
    ffmpeg -hide_banner -loglevel warning -stats -nostdin -y \
        -i "$input_file" \
        -map 0:v:0 -map 0:a? \
        -vf "scale=trunc(iw/2)*2:trunc(ih/2)*2" \
        -c:v libx264 -preset veryfast -crf 18 \
        -c:a aac -b:a 192k \
        -movflags +faststart \
        -f mp4 \
        "$temporary_output"
    mv -f "$temporary_output" "$output_file"
    converted=$((converted + 1))
done < <(find "$input_dir" -maxdepth 1 -type f -iname '*.webm' -print0 | sort -z)

if [[ "$found" -eq 0 ]]; then
    echo "No .webm files found in: $input_dir"
else
    echo "Done: converted $converted file(s), skipped $skipped existing file(s)."
fi
