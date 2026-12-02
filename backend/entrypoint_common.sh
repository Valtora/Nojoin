# Shared start-up for backend/entrypoint.sh and backend/worker_entrypoint.sh.
#
# The api and worker images run as uid 10001 (appuser) from the first process:
# nothing in them starts as root, so nothing can repair the ownership of a
# mounted directory either. These checks find a directory the service cannot
# write and stop the container with the one command that fixes it, rather than
# fail later on the first upload or model download.

NOJOIN_UID=10001

# The data root. NOJOIN_DATA_DIR is the same override the application honours
# (backend/utils/path_manager.py::_get_container_data_directory).
nojoin_data_root() {
    if [ -n "${NOJOIN_DATA_DIR:-}" ]; then
        case "$NOJOIN_DATA_DIR" in
            /*) printf '%s\n' "$NOJOIN_DATA_DIR" ;;
            *) printf '/app/%s\n' "$NOJOIN_DATA_DIR" ;;
        esac
        return
    fi
    printf '/app/data\n'
}

# Every directory under the data root a container writes to. Missing ones are
# created; one that exists but cannot be written stops the start, as the root
# does. Keep this list in step with the paths the application creates.
NOJOIN_WRITE_CRITICAL_DIRS="recordings
recordings/temp
recordings/failed
logs
documents
backups
temp_uploads
temp_restores
restore_staging
cli-oauth
tls"

nojoin_writable_dir() {
    [ -d "$1" ] && [ -w "$1" ] && [ -x "$1" ]
}

nojoin_stop_data_unwritable() {
    echo "nojoin: $1 is not writable by uid $NOJOIN_UID, the user Nojoin runs as." >&2
    echo "nojoin: From the directory that holds docker-compose.yml, give the data directory to that user, then start Nojoin again:" >&2
    echo "nojoin:   sudo chown -R $NOJOIN_UID:$NOJOIN_UID ./data" >&2
    echo "nojoin: That is the host directory bound to $(nojoin_data_root); see \"Data Directory Ownership\" in docs/DEPLOYMENT.md." >&2
    exit 1
}

# The data root and every write-critical directory under it.
nojoin_require_writable_data() {
    root="$(nojoin_data_root)"
    nojoin_writable_dir "$root" || nojoin_stop_data_unwritable "$root"
    echo "$NOJOIN_WRITE_CRITICAL_DIRS" | while IFS= read -r relative; do
        [ -n "$relative" ] || continue
        mkdir -p "$root/$relative" 2>/dev/null || true
        nojoin_writable_dir "$root/$relative" || nojoin_stop_data_unwritable "$root/$relative"
    done || exit 1
}

# The model cache volume the workers download into ($XDG_CACHE_HOME).
nojoin_require_writable_cache() {
    cache="${XDG_CACHE_HOME:-$HOME/.cache}"
    mkdir -p "$cache" 2>/dev/null || true
    nojoin_writable_dir "$cache" && return 0
    echo "nojoin: $cache, the model_cache volume, is not writable by uid $NOJOIN_UID, the user Nojoin runs as." >&2
    echo "nojoin: From the directory that holds docker-compose.yml, run this once. It runs as root, for this one command only:" >&2
    echo "nojoin:   docker compose run --rm --no-deps --user root --cap-add CHOWN --cap-add DAC_OVERRIDE --entrypoint chown worker-cpu -R $NOJOIN_UID:$NOJOIN_UID $cache" >&2
    echo "nojoin: then start Nojoin again; see \"Data Directory Ownership\" in docs/DEPLOYMENT.md." >&2
    exit 1
}

# Re-runs the entrypoint under backend.log_tee, which copies every line the
# service prints into data/logs/<name>.log for the admin log viewer.
# NOJOIN_LOG_NAME overrides the name. Returns only when already running under it.
nojoin_run_with_log_file() {
    name="$1"
    shift
    [ -z "${NOJOIN_LOG_TEE:-}" ] || return 0
    export NOJOIN_LOG_TEE=1
    exec python -m backend.log_tee "$(nojoin_data_root)/logs/${NOJOIN_LOG_NAME:-$name}.log" -- "$@"
}

# The log name of a worker started with "-Q <queue>": worker-<queue>, the
# Compose lane's service name, or "worker" for several queues or none.
nojoin_worker_log_name() {
    queue=""
    previous=""
    for argument in "$@"; do
        case "$previous" in -Q|--queues) queue="$argument" ;; esac
        case "$argument" in --queues=*) queue="${argument#--queues=}" ;; esac
        previous="$argument"
    done
    case "$queue" in
        "" | *,*) printf 'worker\n' ;;
        *) printf 'worker-%s\n' "$queue" ;;
    esac
}
