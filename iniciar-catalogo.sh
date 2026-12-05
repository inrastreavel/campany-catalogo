#!/bin/sh
set -eu
test -d /data
if [ ! -e /data/roblox_store.db ]; then
    cp /opt/backup/roblox_store.db /data/roblox_store.db.part
    cmp /opt/backup/roblox_store.db /data/roblox_store.db.part
    mv /data/roblox_store.db.part /data/roblox_store.db
    echo "Backup do catálogo restaurado e verificado."
fi
export DATABASE_URL=sqlite+aiosqlite:////data/roblox_store.db
exec python -u -m src.main
