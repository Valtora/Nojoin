#!/bin/bash
set -e

# The image runs as uid 10001 (appuser) from the start; nothing here is root.
# Stops with the command that fixes it when the data directory or the model
# cache is not writable, then runs under backend.log_tee so the worker's output
# also reaches data/logs/worker-<queue>.log. See backend/entrypoint.sh.
. /app/backend/entrypoint_common.sh
if [ -z "${NOJOIN_LOG_TEE:-}" ]; then
    nojoin_require_writable_data
    nojoin_require_writable_cache
fi
nojoin_run_with_log_file "$(nojoin_worker_log_name "$@")" "$0" "$@"

# Hide any GPU this image's CUDA build cannot drive (driver older than 580, or a
# card older than Turing), so torch and ONNX Runtime run on the CPU instead of
# failing every recording. Exit 3 means "use the CUDA_VISIBLE_DEVICES printed";
# any other failure leaves the environment as it was.
gpu_visible="$(python -m backend.processing.gpu_preflight)" && gpu_status=0 || gpu_status=$?
if [ "$gpu_status" -eq 3 ]; then
    export CUDA_VISIBLE_DEVICES="$gpu_visible"
fi

exec "$@"
