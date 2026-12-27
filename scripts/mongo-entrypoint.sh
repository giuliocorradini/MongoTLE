#!/usr/bin/env bash
# Custom entrypoint: run mongod as a single-node replica set WITH authentication.
#
# A replica set with auth requires internal keyfile authentication even for a
# single member, so we generate a keyfile, then idempotently initiate the set
# and create the root + application users using the localhost exception on the
# very first boot. Re-runs detect the already-bootstrapped state and skip init.
set -Eeuo pipefail

KEYFILE="/etc/mongo-keyfile/keyfile"
RS="${MONGO_REPLICA_SET:-rs0}"
ADV_HOST="${MONGO_ADVERTISED_HOST:-localhost}"

log() { echo "[entrypoint] $*"; }

# 1) Ensure the keyfile exists with correct ownership / permissions.
if [[ ! -f "$KEYFILE" ]]; then
  log "generating replica-set keyfile"
  mkdir -p "$(dirname "$KEYFILE")"
  openssl rand -base64 756 > "$KEYFILE"
fi
chmod 400 "$KEYFILE"
chown mongodb:mongodb "$KEYFILE" "$(dirname "$KEYFILE")"

# Ensure data directories are writable by the mongodb user (fresh named volumes
# are created owned by root).
chown -R mongodb:mongodb /data/db /data/configdb

# 2) Start mongod in the background, dropping privileges to the mongodb user.
# Pin the WiredTiger cache so the cache/RAM boundary is a controlled, reproducible variable
# for the benchmark (default 2 GB on the ~8 GB Docker VM; override with WT_CACHE_GB).
WT_CACHE_GB="${WT_CACHE_GB:-2}"
log "starting mongod (replSet=$RS, wiredTigerCacheSizeGB=$WT_CACHE_GB)"
gosu mongodb mongod \
  --replSet "$RS" \
  --keyFile "$KEYFILE" \
  --wiredTigerCacheSizeGB "$WT_CACHE_GB" \
  --bind_ip_all &
MONGOD_PID=$!

# Forward termination signals so the container shuts mongod down cleanly.
term() { log "received signal, shutting down mongod"; kill -TERM "$MONGOD_PID" 2>/dev/null || true; }
trap term SIGTERM SIGINT

# 3) Wait for mongod to accept local connections.
log "waiting for mongod to accept connections"
until mongosh --quiet --host 127.0.0.1 --eval "db.adminCommand('ping').ok" >/dev/null 2>&1; do
  sleep 1
done

# 4) Bootstrap exactly once. Detect prior bootstrap via an authenticated ping.
if mongosh --quiet --host 127.0.0.1 \
     -u "$MONGO_ROOT_USERNAME" -p "$MONGO_ROOT_PASSWORD" --authenticationDatabase admin \
     --eval "db.adminCommand('ping').ok" >/dev/null 2>&1; then
  log "already bootstrapped — skipping init"
else
  log "bootstrapping replica set + users (first run)"

  # 4a) Initiate the replica set (localhost exception is valid: no users yet).
  mongosh --quiet --host 127.0.0.1 --eval "
    try { rs.status() }
    catch (e) {
      try { rs.initiate({ _id: '$RS', members: [{ _id: 0, host: '$ADV_HOST:27017' }] }) }
      catch (e2) { print('rs.initiate: ' + e2) }
    }
  "

  # 4b) Wait until this node is PRIMARY.
  log "waiting for PRIMARY"
  until mongosh --quiet --host 127.0.0.1 --eval "db.hello().isWritablePrimary" 2>/dev/null | grep -q true; do
    sleep 1
  done

  # 4c) Create the root user (last use of the localhost exception).
  log "creating root user '$MONGO_ROOT_USERNAME'"
  mongosh --quiet --host 127.0.0.1 admin --eval "
    db.createUser({
      user: '$MONGO_ROOT_USERNAME',
      pwd:  '$MONGO_ROOT_PASSWORD',
      roles: [{ role: 'root', db: 'admin' }]
    })
  "

  # 4d) Create the application user scoped to the app database.
  log "creating app user '$MONGO_APP_USERNAME' on db '$MONGO_DB'"
  mongosh --quiet --host 127.0.0.1 \
    -u "$MONGO_ROOT_USERNAME" -p "$MONGO_ROOT_PASSWORD" --authenticationDatabase admin \
    --eval "
      db.getSiblingDB('$MONGO_DB').createUser({
        user: '$MONGO_APP_USERNAME',
        pwd:  '$MONGO_APP_PASSWORD',
        roles: [{ role: 'readWrite', db: '$MONGO_DB' }]
      })
    "
  log "bootstrap complete"
fi

# 5) Hand control back to mongod in the foreground.
log "mongod is up; waiting on pid $MONGOD_PID"
# A signal interrupts "wait" at once: wait again, until mongod has closed its files.
while kill -0 "$MONGOD_PID" 2>/dev/null; do
  wait "$MONGOD_PID" || true
done
