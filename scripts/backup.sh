#!/bin/sh
# Run in WSL from the Compose project. Destination must be new and private.
set -eu
umask 077
dest=${1:?Usage: sh scripts/backup.sh NEW_BACKUP_DIRECTORY}
mkdir -m 700 -- "$dest"
docker compose exec -T gateway python - <<'PY' > "$dest/station.tar"
import os, sqlite3, sys, tarfile, tempfile
from pathlib import Path
root = Path("/state")
with tempfile.TemporaryDirectory() as tmp, tarfile.open(fileobj=sys.stdout.buffer,mode="w|") as tar:
    with sqlite3.connect(root/"telemetry.sqlite") as src, sqlite3.connect(Path(tmp)/"telemetry.sqlite") as dst:
        src.backup(dst)
    tar.add(Path(tmp)/"telemetry.sqlite",arcname="telemetry.sqlite")
    for path in root.iterdir():
        if path.is_file() or path.is_dir():
            if path.name.startswith("telemetry.sqlite"):
                continue
            tar.add(path,arcname=path.name)
PY
docker compose exec -T database pg_dump -Fc -U gateway gateway > "$dest/history.dump"
(cd "$dest" && sha256sum station.tar history.dump > SHA256SUMS)
