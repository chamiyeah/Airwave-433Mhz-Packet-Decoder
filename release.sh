#!/bin/sh
set -eu

SOURCE_DIR=$(CDPATH= cd -P "$(dirname "$0")" && pwd)
VERSION=${AIRWAVE_VERSION:-$(cat "$SOURCE_DIR/VERSION")}
OUTPUT=${1:-"$SOURCE_DIR/dist/airwave-$VERSION.tar.gz"}

for file in app.py index.html requirements.txt README.md install.sh start.sh; do
    if [ ! -f "$SOURCE_DIR/$file" ]; then
        printf 'Cannot build release: missing %s\n' "$file" >&2
        exit 1
    fi
done

mkdir -p "$(dirname "$OUTPUT")"
tar -czf "$OUTPUT" -C "$SOURCE_DIR" \
    app.py index.html requirements.txt README.md install.sh start.sh VERSION \
    src/screenshots

printf 'Release archive created: %s\n' "$OUTPUT"