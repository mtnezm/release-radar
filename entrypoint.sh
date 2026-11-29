#!/bin/sh
# Starts as root only long enough to fix ownership of the mounted data folder,
# then runs the app as UID 1000 so everything it writes is non-root.
set -e
umask 077  # the database holds API keys and tokens: keep it private to the app user
if [ "$(id -u)" = "0" ]; then
  chown -R 1000:1000 /data
  chmod -R go-rwx /data
  exec setpriv --reuid=1000 --regid=1000 --init-groups "$@"
fi
exec "$@"
