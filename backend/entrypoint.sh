#!/bin/bash
set -e

# The image runs as uid 10001 (appuser) from the start; nothing here is root.
# backend/entrypoint_common.sh stops the start, with the command that fixes it,
# when the data directory is not writable, and runs the rest of this script
# under backend.log_tee so its output also reaches data/logs/api.log.
. /app/backend/entrypoint_common.sh
if [ -z "${NOJOIN_LOG_TEE:-}" ]; then
    nojoin_require_writable_data
fi
nojoin_run_with_log_file api "$0" "$@"

# The bundled nginx serves this certificate unless one is already in data/tls.
python -m backend.utils.self_signed_tls "$(nojoin_data_root)/tls"

# Run migrations
echo "Running database migrations..."
python -m backend.startup_migrations

echo "Running startup canonical cutover..."
python -m backend.startup_canonical_cutover

# Avoid running the same Alembic upgrade a second time during FastAPI startup.
export NOJOIN_SKIP_APP_STARTUP_MIGRATIONS=1

# Execute the command passed to the docker container
exec "$@"
