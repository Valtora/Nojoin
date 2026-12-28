# Nojoin Deployment & Configuration Guide

This is the operator reference for running Nojoin. For a first install, follow [GETTING_STARTED.md](GETTING_STARTED.md) and come back here for detail.

## Recommended Hardware

- **Recommended:** Linux or Windows with an NVIDIA GPU from the Turing generation or later (GTX 16 or RTX 20 series and newer) and NVIDIA driver 580 or newer. See [GPU Requirements](#gpu-requirements).
- **Practical minimum:** 8 GB VRAM for Whisper Turbo and Pyannote. Without a GPU, Nojoin runs on the CPU, more slowly ([CPU-Only Deployment](#cpu-only-deployment)).
- **macOS hosting:** Not recommended, because Docker on macOS cannot give containers Apple Silicon GPU acceleration.
- **Capture browsers:** See [CAPTURE.md](CAPTURE.md#supported-environments).

## Core Requirements

- Docker Desktop or Docker Engine with Compose.
- Disk space for recordings, derived files and models.
- For a GPU on Linux, the NVIDIA driver and the NVIDIA Container Toolkit.

## Quick Deployment

`docker-compose.example.yml` is the deployment template and pulls the published GHCR images. `.env.example` is the configuration template. Copy them to `docker-compose.yml` and `.env` as [GETTING_STARTED.md](GETTING_STARTED.md) describes, then before the first start:

1. Set `FIRST_RUN_PASSWORD`, `POSTGRES_PASSWORD` and `REDIS_PASSWORD` in `.env` ([Always Set](#always-set)). `DATA_ENCRYPTION_KEY` can stay empty: Nojoin generates one ([DATA_ENCRYPTION_KEY Guidance](#data_encryption_key-guidance)).
2. Set `WEB_APP_URL` if anyone will reach Nojoin from another machine ([Remote Access](#remote-access-and-trusted-public-origin)).
3. Keep private or machine-specific changes in `docker-compose.yml`. The repository ships no other compose override.
4. Create `data/` owned by uid 10001, the user Nojoin runs as: `mkdir -p data && sudo chown 10001:10001 data` ([Data Directory Ownership](#data-directory-ownership)).
5. Run `docker compose up -d` and open `https://localhost:14443/setup`.

Compose stops with `Set FIRST_RUN_PASSWORD in .env` while that variable is unset or empty. After changing it, run `docker compose up -d` again so the `api` container receives it. [SECURITY.md](SECURITY.md#first-run-bootstrap-protection) describes how setup reports a denial.

First-run setup refuses the example `FIRST_RUN_PASSWORD` from `.env.example`, and the wizard asks for your own. If `FIRST_RUN_PASSWORD`, `DATA_ENCRYPTION_KEY`, `POSTGRES_PASSWORD` or `REDIS_PASSWORD` still holds its example value, the api and workers also log a warning at startup and the web app shows one to administrators. The warnings block nothing, and an install that is already set up is unaffected. The one value to leave alone is an example `DATA_ENCRYPTION_KEY` already in use: changing it loses the stored calendar and subscription sign-ins ([DATA_ENCRYPTION_KEY Guidance](#data_encryption_key-guidance)).

`frontend` waits for a healthy `api`, and `nginx` waits for both. Compose does not start a dependent service you leave out, so name `nginx` in a partial start:

```bash
docker compose up -d api frontend nginx
```

To work from source instead, see [DEVELOPMENT.md](DEVELOPMENT.md).

## GPU Support

The compose template is set up for GPU inference.

### GPU Requirements

The worker image is built on CUDA 13.2, which needs:

- **NVIDIA driver 580 or newer** on the host, Linux or Windows. Every CUDA 13 release runs on a 580 driver, so the image does not need the newer driver that CUDA 13.2 itself shipped with.
- **A Turing-generation GPU or later** (compute capability 7.5 or higher): GTX 16 and RTX 20 series and newer, including RTX 50 series. Maxwell, Pascal and Volta cards (GTX 900 and 10 series, TITAN V, Tesla P4, P40, P100 and V100) are not supported.

Check both with:

```bash
nvidia-smi --query-gpu=name,compute_cap,driver_version --format=csv
```

On Linux, `worker-gpu` checks both when it starts. If the driver is too old or the card predates Turing, it logs a `[gpu-preflight]` line saying which, hides that GPU and processes on the CPU.

### Linux

1. Install the proprietary NVIDIA driver and check that `nvidia-smi` lists the GPU.
2. Install the NVIDIA Container Toolkit.
3. Configure Docker for the NVIDIA runtime:

   ```bash
   sudo nvidia-ctk runtime configure --runtime=docker && sudo systemctl restart docker
   ```

`.env.example` sets `NVIDIA_VISIBLE_DEVICES=all` and `NVIDIA_DRIVER_CAPABILITIES=compute,utility` for `worker-gpu`.

### Windows

Use Docker Desktop with the WSL 2 backend and NVIDIA Windows driver 580 or newer.

### GPU Acceleration

`worker-gpu` is the only container with GPU access. Whisper and Pyannote run on PyTorch, and the image includes Triton so Whisper's word timestamps run on the GPU. Parakeet runs on ONNX Runtime's CUDA provider. The text embedding model behind search and meeting chat runs on `worker-io` and `worker-parse`, which have no GPU.

Parakeet loads fp32 weights on a GPU and on a CPU, a download of about 2.5 GB.

A GPU never loads int8: ONNX Runtime has no CUDA kernels for most quantised operations, so an int8 graph runs mostly on the CPU even with the CUDA provider loaded. Parakeet's int8 weights drop stretches of clear speech, so Parakeet loads fp32 on a CPU as well. Preparation fetches the precision the lane will load and validates the model on the CPU, so it briefly needs that much host memory but no VRAM.

Parakeet transcribes in windows of 15 to 30 seconds that close at a pause, on every host, because longer windows lost speech. A window with no signal, such as a stretch VAD muted, is skipped. A GPU out-of-memory failure in final processing is retried once with GPU memory freed. Diarisation runs first and its pipeline is released before ASR loads, and the ASR models are released before voiceprint extraction: ONNX Runtime's memory arena never shrinks, so on a small card a stage that follows ASR without the release fails with CUDA out of memory.

#### Diagnosing a CPU Fallback

If ONNX Runtime cannot load its CUDA provider, it builds the session on the CPU and reports success. The symptom is slow transcription, with `worker-gpu` using several cores while `nvidia-smi` shows 0% GPU utilisation. PyTorch loads CUDA separately, so `torch.cuda.is_available()` and a working `nvidia-smi` in the container say nothing about ONNX Runtime. Nor does `onnxruntime.get_available_providers()`, which lists the providers the build includes even on a host with no GPU.

Check what each model got:

```bash
docker compose logs worker-gpu | grep -iE "execution provider|are on CPU"
```

`is using the ONNX Runtime CUDA execution provider` means the model is on the GPU. A warning ending `despite a GPU being present` means its sessions fell back to the CPU, usually because a shared library failed to load, logged nearby as:

```
Failed to load library libonnxruntime_providers_cuda.so with error: libcudnn_*.so.9: cannot open shared object file
```

The image registers cuDNN with `ldconfig` at build time. Confirm the loader sees it:

```bash
docker compose exec worker-gpu ldconfig -p | grep libcudnn_adv
```

An empty result means the base image moved cuDNN and the image needs rebuilding against the new path. A handful of memcpy nodes in ONNX Runtime's log is normal. Hundreds or thousands mean the graph is running on the CPU.

Whisper's word timestamps fall back the same way. When its Triton kernels cannot launch, it aligns words with slower CPU kernels, and `worker-gpu` logs a warning the first time, once per worker process, beginning `Whisper could not launch its Triton GPU kernels`. The image build fails if Triton does not import, so on a released image the warning means Triton loaded but could not compile or launch its kernels on this GPU.

## Data Directory Ownership

The `api` and `worker-*` containers run as uid 10001 (`appuser`, a system account with no login shell) from their first process, and so does the bundled `nginx`. Nothing runs as root, so no container can take ownership of a directory it is given: the host directory bound to `/app/data` must belong to uid 10001 before the first start.

```bash
mkdir -p data && sudo chown 10001:10001 data
```

On every start the api and worker entrypoints check that the data directory and each directory Nojoin writes under it (created when missing) are writable, and the workers check the model cache too. Redis checks it can read and write every file in its volume. If one cannot, the container stops with a message naming the path and the command that fixes it, and Compose restarts it until the fix is made:

- **`./data`:** `sudo chown -R 10001:10001 ./data`, from the directory that holds `docker-compose.yml`.
- **The `model_cache` volume:** a one-off command that runs as root, for that one command only:

  ```bash
  docker compose run --rm --no-deps --user root --cap-add CHOWN --cap-add DAC_OVERRIDE \
    --entrypoint chown worker-cpu -R 10001:10001 /home/appuser/.cache
  ```

- **The `redis_data` volume:** a one-off command of the same kind, which gives it to the `redis` user of the Redis image:

  ```bash
  docker compose run --rm --no-deps --user root --cap-add CHOWN --cap-add DAC_OVERRIDE \
    --entrypoint chown redis -R redis:redis /data
  ```

A fresh `model_cache` or `redis_data` volume takes the ownership its image gives the mount point, so only an install from before 4.0.0 needs these ([Upgrading From Before 4.0.0](#upgrading-from-before-400)). Until 4.0.0 Redis ran as root, because the example's `command:` skips the image's own switch to its `redis` user, and Redis writes `dump.rdb` readable by its owner alone. `postgres_data` needs nothing: PostgreSQL's entrypoint has always switched to its `postgres` user, which owns the database files. Some bind-mount backends, such as a Windows drive under Docker Desktop, ignore ownership and let any user write; the check passes there.

The application under `/app`, the entrypoint scripts included, belongs to root and is read-only to `appuser`, which can write only to `/app/data`, the model cache, `/tmp` and its home directory. The images give every file there mode 644 and every directory 755 as they copy it in, whatever modes the checkout has, so an image built from a checkout made under a strict umask such as `077` still starts. `docker compose exec` runs as `appuser` too, unless given `--user`.

The bundled nginx reads `nginx/` and `docker/init-ssl.sh` from the checkout itself, as uid 10001. Under a strict umask, `git pull` writes them readable by your own user alone, and nginx stops with `open() "/etc/nginx/nginx.conf" failed (13: Permission denied)`. Make them readable again after each pull: `chmod a+rx nginx docker/init-ssl.sh && chmod a+r nginx/*.conf`.

## Container Privileges

No process in the stack runs as root, and no service mounts the Docker socket. Each service runs as its own unprivileged user from its first process, with `cap_drop: [ALL]`, no added capability and `no-new-privileges`:

| Service | User | Root file system |
| --- | --- | --- |
| `api`, `worker-*` | `appuser`, uid 10001 | Writable: `/tmp` holds upload spools and pipeline scratch audio, which a tmpfs would keep in memory. Everything else in it belongs to root. |
| `nginx` | uid 10001, to read the TLS key the api writes | Read-only, `tmpfs` of 256 MB at `/tmp`, where it collects request bodies ([Request body size](#streaming-websocket-and-upload-forwarding)) |
| `frontend` | `nextjs`, uid 1001 | Read-only, `tmpfs` at `/tmp` and `.next/cache` |
| `db` | `postgres`, uid 999 | Read-only, `tmpfs` at `/tmp` and `/var/run/postgresql` |
| `redis` | `redis`, uid 999 | Read-only, `tmpfs` at `/tmp` |

`worker-gpu` reaches the GPU as uid 10001 through the device nodes the NVIDIA Container Toolkit mounts. The driver creates `/dev/nvidia*` world-readable and writable (`crw-rw-rw-`), so no group or capability is needed.

`worker-parse` opens the documents people attach, so it gets less than the other workers:

- **Settings:** its own `x-parse-environment` block holds the database and queue addresses, the AI provider keys and URLs that visual parsing uses, and `DATA_ENCRYPTION_KEY`, which it needs to read the sign-in of a user whose AI runs on their own Claude or ChatGPT subscription. The setup password, the Hugging Face token and the transcription endpoint keys stay with the services that use them.
- **Folders:** an empty `tmpfs` covers `recordings`, `backups`, `temp_uploads`, `temp_restores`, `restore_staging` and `tls` under `/app/data`. It still sees `documents`, `cli-oauth`, `logs` and the files directly in `data/`, including `config.json`, `.secret_keys.json` and a generated `.data_encryption_key`.

PostgreSQL and Redis sit on a network of their own, `data_net`, which only the api and the workers join. nginx and the frontend cannot reach them. It is an `internal` network, so neither service has a route out, and Docker does not publish a port for a service on it alone. To use a database tool, run `docker compose exec db psql -U postgres nojoin`, or attach the tool's container to `data_net`.

The limit: Docker's default setup maps uid 10001 in a container to uid 10001 on the host. A process that escaped a container would be that user on the host, with no capability, not root. To map container users to unprivileged host ranges as well, run Docker with user namespace remapping (`userns-remap` in `daemon.json`) or in rootless mode; both are host-wide choices outside Compose, and Docker's documentation covers them.

## Service Logs

**Settings > System and logs** shows the logs of the `api` and the four worker lanes ([ADMIN.md](ADMIN.md#system-and-logs)). Each of those containers runs its service under `backend/log_tee.py`, which passes every line on to `docker compose logs` unchanged and also appends it, with the time it arrived, to `data/logs/<service>.log` (`api.log`, `worker-gpu.log` and so on). A file is kept under 10 MB, with two older copies, `.1` and `.2`, the budget Compose gives Docker's own log. Each service writes only its own file, and only the services that write one mount `./data`.

The viewer reads those files, so no container needs the Docker API. PostgreSQL, Redis, nginx and the frontend write no such file and are not in the viewer: read theirs with `docker compose logs <service>`. A log file that cannot be written is reported once in the service's own output, and the service runs on.

## Host Firewall for the Stack

Compose gives the stack a bridge network, `nojoin_net`, with a route to the internet, which the AI providers, calendar sync, model downloads and the update check need. That network can also reach your LAN and other private ranges. To keep the stack off them while it still reaches the internet, add rules to Docker's `DOCKER-USER` chain on the host. This example is for iptables, run as root; it lets replies through, keeps traffic inside the stack's own network, allows one Ollama server you name, and rejects the private and link-local ranges. The database network, `data_net`, has no route out and needs no rule:

```bash
SUBNET=$(docker network inspect nojoin_nojoin_net --format '{{(index .IPAM.Config 0).Subnet}}')
OLLAMA=192.168.1.20   # your Ollama server, or leave the rule out

iptables -I DOCKER-USER 1 -s "$SUBNET" -m conntrack --ctstate ESTABLISHED,RELATED -j RETURN
iptables -I DOCKER-USER 2 -s "$SUBNET" -d "$SUBNET" -j RETURN
iptables -I DOCKER-USER 3 -s "$SUBNET" -d "$OLLAMA" -p tcp --dport 11434 -j RETURN
iptables -I DOCKER-USER 4 -s "$SUBNET" -d 10.0.0.0/8 -j REJECT
iptables -I DOCKER-USER 5 -s "$SUBNET" -d 172.16.0.0/12 -j REJECT
iptables -I DOCKER-USER 6 -s "$SUBNET" -d 192.168.0.0/16 -j REJECT
iptables -I DOCKER-USER 7 -s "$SUBNET" -d 100.64.0.0/10 -j REJECT
iptables -I DOCKER-USER 8 -s "$SUBNET" -d 169.254.0.0/16 -j REJECT
```

- The network's name is your Compose project's name plus `_nojoin_net`; `docker network ls` lists it. Its subnet can change when the network is recreated, so run the rules again after `docker compose down`, or pin the subnet under `networks:` in `docker-compose.yml`.
- `DOCKER-USER` filters traffic Docker forwards. A connection to the host itself, such as an Ollama server on the same machine through `host.docker.internal`, goes through the host's `INPUT` chain instead, which these rules leave alone.
- An identity provider, calendar server or proxy on your LAN needs a `RETURN` rule of its own, as the Ollama one has.
- The rules last until the host reboots unless you save them with your distribution's tool, such as `iptables-persistent` or `netfilter-persistent`. On an nftables host, write the same rules for its `DOCKER-USER` equivalent, and add matching `ip6tables` rules if the network has IPv6.

## Temporary Files and the Data Directory

Each container keeps a private `/tmp`, discarded when the container is recreated. The pipeline removes its own scratch files and periodic cleanup tasks remove any a killed worker left behind.

A finished backup archive, built by a worker and served by the API, is the one file that passes between containers. It goes through `data/backups` on the `./data` mount, and stays until a newer one replaces it ([BACKUP_RESTORE.md](BACKUP_RESTORE.md#the-saved-backup)). An uploaded archive is assembled in `data/temp_uploads`, waits for its restore in `data/temp_restores`, the only folder a restore reads an archive from, and is unpacked in `data/restore_staging`. `BACKUP_EXPORT_DIR` moves exports elsewhere. The api and every worker but `worker-parse` must see the same path, so a directory outside `/app/data` has to be mounted into all of them.

## Storage Hygiene

A file in `data/documents/` or `data/recordings/` can outlive every row that names it: a process killed between a delete's commit and its unlink, a failed unlink, or a write whose row never committed. Once a day, `cleanup_temp_recordings` on `worker-io` logs a line counting, for documents, audio, proxies, partial uploads (`.upload-tmp`, `.part`, and a proxy conversion's `.tmp`) and unrecognised files, the files that no row names and their bytes, and the rows whose file is missing. It also lists up to 50 of the files a removal would take. Rows are never changed, and a failure here is logged without failing the rest of the cleanup.

`NOJOIN_STORAGE_HYGIENE=delete` makes the daily run remove those files, logging each one with its size, modification time and category. To see the report and the files, or to remove them now:

```sh
docker compose exec --user appuser worker-io python -m backend.storage_hygiene           # report only
docker compose exec --user appuser worker-io python -m backend.storage_hygiene --delete  # remove them
```

`exec` runs the command as `appuser`, the image's own user, and `--user appuser` keeps it so under an older image that started as root. Stored paths are relative to `/app`, where `exec` starts.

The CLI lists each flagged file with its size above the table, so you can check them before `--delete`: up to 100, or all of them with `--show 0`. A run that removes files, daily or from the CLI, logs each one it removes.

Only names Nojoin writes are ever removed: a lowercase uuid4 with or without an extension, `<name>__<uuid4>` from a restore, `demo_welcome_<id>`, `.restored` audio, and the `.part`, `.upload-tmp` or `.<8 hex>.tmp` a killed write leaves beside one of those. Any other file in these directories is counted as unrecognised and left alone; even so, keep nothing of your own in `data/documents/` or `data/recordings/`. Every run also keeps:

- anything modified in the last 24 hours, and any file that changed between the listing and its unlink;
- any file a row names, soft-deleted recordings included: by its device and inode, or by its file name in any case, wherever the stored path points;
- every file sharing its base name with a recording still uploading or paused, such as the capture master that finalize writes before its row names it;
- `temp/` and `failed/`, which the existing 24-hour sweep owns, and dotfiles and symlinks.

The rows are read once more just before the first file is removed. The circuit breaker removes nothing when any of these holds:

- the `recordings` table is empty while the directories hold files;
- a directory is the data directory, contains it, or holds `config.json`;
- more than half of one column's stored paths (audio, proxies or documents) name missing files, as when `data/` belongs to another database. Recordings still uploading or paused, or in error or cancelled, are not counted, because those can lack their file by design;
- more than half of the paths stored relative to the working directory name missing files, because the run is not where the app runs;
- more than half of a directory's recognised files older than 24 hours are named by no row. The database may not belong to this data directory, and no option lifts this. It is logged as an error when the run would remove files, and as a warning otherwise;
- the run would remove more than 10% of one directory's files, or of its bytes. On a small install one large orphan can trip the bytes share alone. `--allow-bulk <directory> --expect <count>` lifts this rule for that directory only, and only when `<count>` is the "files to remove" count the dry run printed for that directory. One directory over the limit stops the whole run, so give a pair for each;
- the restore lock is set, or Redis cannot be reached to read it. The lock is read before the listing, before the first removal and again every 25 flagged files. It expires after 6 hours, so a restore still running after that is not seen;
- in a run that would remove files and that every rule above lets through, the clock of a directory it would remove files from is more than an hour behind the worker's, or the run cannot check it. The 24-hour grace compares each file's modification time with the worker's clock, but on a network data directory that time may come from another clock: an NFS server stamps it itself (nfs(5), "File timestamp maintenance"), and the Linux SMB client may write its own back when a file is closed. A server clock a day behind would make a file written a moment ago look old. So, after reading the restore lock once more, the run writes a probe, `.nojoin-hygiene-clock`, in each such directory, stamped the same way as Nojoin's own files, reads its modification time back and removes it. On a full volume the empty probe's creation time is used. A directory where the probe cannot be created trips the rule too, and so does one where a probe is already there: another deleting run is under way, or an earlier one could not remove its probe, which you then delete by hand. This is logged as an error: sync the server's clock (NTP), or make the directory writable for `appuser`. A directory with nothing to remove is not probed, a clock running ahead only keeps files longer, and a report-only run, or one another rule stops, writes nothing.

Storage hygiene can only compare the files with the rows of the database it reads, and files that database doesn't know about are removed while they stay under these limits. Keep `NOJOIN_STORAGE_HYGIENE` at `flag` after restoring the database from an older dump, and never share a data directory between installs.

A trip is logged as a warning naming its rules, or as an error where noted above. The CLI exits 0 when the run finished and nothing was refused, 1 when the breaker tripped, 2 on a usage error, 3 when a file could not be removed, and 4 when the run failed with an error.

## Worker Container Startup

Once an account exists, the API queues model preparation at startup for Pyannote diarisation, voice embeddings and the install's transcription engine (**Settings > Transcription**). Whisper is prepared only when the engine is Whisper. A new install downloads nothing until the setup wizard creates the Owner account, which queues preparation for the transcription model chosen in the wizard. Preparation loads each model once to check it, caches it on disk and releases it, so the GPU stays idle until there is work.

A later start skips that load while nothing about a model has changed: its files, the choice of model, the precision, Nojoin's version and the libraries that load it. A record of the last check that passed is kept beside the models, in `$HF_HOME/hub/.locks/nojoin-checked`. **Download** and **Retry** in **Model downloads** always check in full. A model file damaged without a change in its size or date is found when the model is first used: the worker's log names the model, and the next start checks it in full.

Models live in the `model_cache` volume (`XDG_CACHE_HOME` and `HF_HOME` on the workers), so they survive container recreation. The text embedding model is cached in `$XDG_CACHE_HOME/fastembed`. Set `FASTEMBED_CACHE_PATH` on the workers to keep it elsewhere.

Changing the transcription model downloads nothing by itself. **Settings > Transcription** offers to fetch the new model, and **Model downloads**, under **Advanced** in **Settings > AI providers**, has a **Download** action with progress. A model that was never prepared is fetched on first use, which holds up live transcription and Meeting Edge. One preparation runs at a time, and a second request gets a 409. Deleting a cached model runs on a worker too, because the API mounts `model_cache` read-only, so both actions need running workers. **Model downloads** also lists the speech models left in `model_cache` that nothing loads, each with its size and a **Delete** button. If the worker may not write to one, nothing is deleted and the message points to [Data Directory Ownership](#data-directory-ownership).

After each task, workers release cached models and CUDA memory. The exception is while a capture is recording, not paused, when every cached model stays loaded between segments. Final processing releases any live model before it loads diarisation. When it lets a capture's live work run between its stages, it releases every model before and after that work ([ARCHITECTURE.md](ARCHITECTURE.md#live-work-between-stages)). What the process keeps after a release, the imported ML libraries and what a first inference leaves behind, goes only when `worker-gpu` restarts itself after an idle spell ([Idle Worker Restart](#idle-worker-restart)).

`worker-io` runs Celery Beat (`-B`) for the periodic jobs, among them calendar sync, cleanup, search index backfill and telemetry. Beat records each job's last run in `data/celerybeat-schedule.json`, the `-s` path plus `.json`, and replaces the whole file after every task it sends, so the cadence survives restarts, even when Docker has to kill a busy `worker-io`. Give `-B` to one lane only, or every periodic job runs twice. Calendar live sync also needs the instance reachable from the internet over HTTPS at `WEB_APP_URL` ([CALENDAR.md](CALENDAR.md)). Proton Calendar needs nothing in Compose: the `nojoin-proton` helper ships in the `api` and `worker-io` images, and with a Proton account connected both make outbound HTTPS requests to `mail.proton.me`.

The AI notes of finished meetings join the search index ten at a time every five minutes, newest first, about 120 meetings an hour, so after an upgrade a library of 10,000 meetings takes three and a half days to fill. Each tick also hashes every finished meeting's notes in PostgreSQL, about 0.15 ms a meeting. To fill a large library sooner, index more per call; it needs no AI provider:

```bash
docker compose exec worker-io \
  celery -A backend.celery_app.celery_app call \
  backend.worker.tasks.index_outdated_notes_task --kwargs '{"batch_size": 200}'
```

### Forced Aligner Assets

The [transcription endpoint](ADMIN.md#transcription-endpoint) can answer without word timings for some segments. Final transcription times those with a separate **Qwen3 forced aligner**, a download of about **1.8 GB** that takes about 3.7 GB more worker RAM while it is loaded. Whisper and Parakeet supply their own word timings and never request it, and live captions are not aligned. The aligner always downloads on `worker-cpu`, so live transcription on `worker-gpu` is not held up behind it. The first final transcript that needs it queues its preparation there, and keeps those segments without word timings. If a preparation fails, for example on an offline server, these requests wait ten minutes before queueing it again; the aligner's own **Download** in **Model downloads** retries at once. Prepare it ahead through **Settings > AI providers > Advanced > Model downloads** so the first endpoint transcript has word timings. The aligner takes 11 languages, seven of them among the 25 a user can set (English, French, German, Italian, Portuguese, Russian and Spanish); a segment in another language keeps the endpoint's text without word timings. Preparation uses the existing progress path and does not evict resident transcription or speaker models.

The checkpoint is pinned to revision `c7cbfc2048c462b0d63a45797104fc9db3ad62b7` of `Qwen/Qwen3-ForcedAligner-0.6B`. Its manifest and SHA-256 checks cover all required assets in the existing `model_cache` volume. Loading uses verified local safetensors and native Transformers classes with remote code disabled. No checkpoint conversion is needed.

Alignment is **CPU only for now**, including on GPU workers, with one cached fp32 model and about **3.7 GB of RAM resident while loaded** for weights, plus inference workspace. It allocates no GPU memory and cannot compete with live ASR or Nemotron for VRAM. GPU placement may follow after hardware measurement of their maximum inference working sets. The CPU profile accepts at most 60 seconds and 4,096 prepared tokens. It uses the worker's existing Torch intra-op thread count, supplied by `OMP_NUM_THREADS=2` in Compose, and logs that count once per load.

An earlier Intel Core i7-13700K measurement with two intra-op threads found offline warm alignment cost **2.81 seconds per 30-second reference window**, or about **5.6 added minutes per hour of audio**; 10- and 20-second windows took 1.01 and 1.87 seconds. Each median covers ten warm passes after one excluded warm-up, including local audio reading, preprocessing, inference and the previous strict decoding policy, excluding model loading. This sparse eight-word sample does not establish speech-dense or target-host throughput.

The native Qwen feature extractor now supplies the encoder's mel padding for arbitrary window lengths, without changing checkpoint files. Invalid individual predictions leave the affected original words untimed; valid observed timings survive. Partial alignment is successful and does not set `alignment_error`. Untimed words keep their exact text and punctuation inside the preceding timed word's segment; leading untimed words join the following timed word. Segment bounds use observed timings only, including after splitting. Canonical confidence evidence preserves their null timings. Only a window with no usable timings, missing lexical tokens or an alignment failure keeps the full wordless window and records an error; no word time is invented.

### Optional Native Speaker Assets

The native Nemotron runtime supplies live speaker labels on eligible CUDA captures when `speaker_engine` is `auto` and live labels are enabled ([Live Speaker Labels](#live-speaker-labels)). The same install-level engine setting also enables the offline final speaker pass on CUDA captures, imports and reprocessing with verified assets. A recording with a speaker cap keeps the combined result, with its smallest extra speakers merged into their nearest voices when it has more speakers than the cap ([Final Speaker Pass](ARCHITECTURE.md#final-speaker-pass)). The live-label master switch does not control final processing.

An administrator can prepare it ahead of the first recording, or repair it, through **Settings > AI providers > Advanced > Model downloads > Nemotron**, or `POST /api/v1/system/models/prepare` with `{"target":"nemotron"}`. This prepares only Nemotron, regardless of the transcription engine. The existing `active` and `core` targets retain their meaning. `GET /api/v1/system/models/status` reports its download `state` (`absent`, `downloading`, `ready`, `failed` or `retry_wait`), manifest-derived `size_bytes`, `verification_state` (`missing`, `partial`, `verified` or `invalid`), revision and manifest identity. The row stays visible when unused and explains the CUDA/automatic-engine requirement. `DELETE /api/v1/system/models/nemotron` removes its managed cache through a worker, using the same shared-blob safeguards as other models. These operations require running workers; explicit preparation and deletion require an administrator.

The three official files occupy **396,956,673 bytes**, including **396,954,592 bytes** of safetensors weights, under `$HF_HOME/hub/models--nvidia--Nemotron-3-Diarization/snapshots/f667ed73aee57d40cc39428eb768b4fd87a0a29e/`. `HF_HUB_CACHE` overrides the hub root when set. Keep that directory on the existing `model_cache` volume. Its `nojoin-verification.json` receipt sits in the repository directory, outside the upstream snapshot. A completed receipt and unchanged file metadata indicate completed preparation; the worker rehashes the actual files before its first model load. An interrupted download or a changed file is never reported as verified. Explicit preparation repairs it.

The worker pins Transformers in `requirements/worker.txt`, loads only the verified local safetensors snapshot with remote code disabled, and uses fp32/SDPA on CUDA. No checkpoint is baked into an image or fetched by settings saves or health polling, and startup never makes a first download. The clean worker build adds **55,894,050 bytes** of installed package payload, excluding bytecode and console scripts; this is not a compressed image-layer measurement. The API has no Transformers dependency, and CPU-only workers do not import the native runtime's ML dependencies.

If verified assets are missing when live labels start, the worker uses clustering for the whole capture without requesting preparation. After a capture ends, an eligible CUDA final pass requests preparation when assets are absent and keeps community-1 for that recording. Imports and reprocessing use the same final-pass request, independently of the live-label setting. Requests are deduplicated: another recording does not queue a second download while one is pending. The final pass does not wait for the download; a later eligible capture can use Nemotron for live labels, and a later eligible final pass can use the union once preparation completes. CPU processing and `classic` mode do not request final-pass preparation. A recording with a speaker cap requests it as any other does. After a failed preparation, other recordings' requests wait ten minutes before queueing it again, and its row says **Waiting to retry** meanwhile; **Retry** in **Model downloads** runs at once. Preparation runs on `worker-cpu`, and administrators can prepare ahead to avoid first-use fallback. Native packet timing measures neither the complete live lane nor final processing.

An installed copy that no longer verifies is prepared again at startup. An upgrade that changes the asset manifest, such as a new checkpoint revision, leaves a receipt naming the old manifest, which reads as `invalid`. A Transformers update leaves the manifest unchanged; only the upgrade that removed the Transformers version from it re-verifies once this way. The preparation the API queues when it starts sees that once the transcription engine is ready and queues Nemotron's preparation on `worker-cpu`. That task re-hashes the unchanged files and writes a new receipt without downloading them, so live labels and the final pass use Nemotron again once it finishes. It is queued only for a copy prepared before, with `speaker_engine` on `auto` and `processing_device` other than `cpu`; a missing or interrupted copy still waits for a final pass or an administrator, as above.

### Worker Concurrency Lanes

Worker tasks are split across four Celery queues, each drained by its own container, so a long recording finalise cannot block live transcription, notes, chat or calendar sync:

| Service | Queue | Shipped pool | Work |
| --- | --- | --- | --- |
| `worker-gpu` | `gpu` | `--pool=solo --concurrency=1` | Final processing, live ASR, speaker embeddings, overlap analytics, transcription and Pyannote speaker model preparation. The only lane with GPU access. |
| `worker-cpu` | `cpu` | `--pool=prefork --autoscale=3,1 --max-memory-per-child=400000` | ffmpeg transcodes, playback proxies, imported audio, delivery analytics, backups, all Nemotron and forced aligner downloads. |
| `worker-io` | `io` | `--pool=prefork --autoscale=4,1 --max-memory-per-child=400000`, plus Celery Beat | Meeting Edge, notes, chat, transcript and notes indexing, calendar sync, restores, cleanup, model deletion, telemetry. |
| `worker-parse` | `parse` | `--pool=prefork --autoscale=2,1 --max-memory-per-child=400000 --max-tasks-per-child=25` | Document parsing and search index rebuilds. |

`worker-parse` runs the `worker-io` image, because visual parsing can use a subscription CLI that ships only there. It is a separate lane because a parse has no page cap, and one large upload on the IO lane could slow Meeting Edge during a live meeting. Routing is `TASK_ROUTES` in `backend/celery_app.py`, and an unrouted task goes to the GPU lane.

Tune the pools in `docker-compose.yml` to your host: `--autoscale=<most>,<fewest>` children on a prefork lane, or a fixed `--concurrency`. Keep the GPU lane at `--concurrency=1` unless you have several GPUs or one card that can hold two pipelines. With the shipped `--pool=solo`, [live transcription during final processing](#live-transcription-during-final-processing) has a process of its own where the card has room. A prefork GPU lane does not get one, and says so in its log. PostgreSQL's default `max_connections` (100) covers the shipped sizing, so raise it if you widen the lanes a lot.

Keep `--pool` at `solo` or `prefork`. Worker code queues follow-on tasks with a blocking call, which is safe only while each task has an operating-system process to itself. A pool that runs several tasks in one process, such as `gevent`, `eventlet` or `threads`, lets one blocked dispatch stall the others, and no test catches the change.

#### Live Transcription During Final Processing

While one recording is processed, another meeting may still be recording. Where both fit, `worker-gpu` transcribes that meeting in a second process, and its live transcript keeps up. Otherwise final processing pauses between its stages to let live transcription catch up, and the live transcript falls behind for one stage at a time, which for a 90-minute recording can be minutes.

The worker decides each time somebody starts to record, on what is free at that moment, and writes one line to its log with the reason. Two processes need:

| Speech model | Free GPU memory | Free host memory |
| --- | --- | --- |
| Parakeet `parakeet-tdt-0.6b-v3` | 6.9 GiB, so an 8 GB card with little else on it | 8.8 GiB |
| Whisper `turbo` | 6.3 GiB, so an 8 GB card | 10.9 GiB |

Any other model, and a host without a GPU, keeps one process. About 6 GiB of the host memory is kept for final processing, with one process or two, and more for a recording longer than 90 minutes, which is checked again before its processing starts. Only one processor has been measured, with AVX2 and without AVX-512: 90 minutes with Parakeet took 2.7 GiB there. The rest is for a processor on which the worker cannot save memory without changing the result, and the worker's log says when it is one. A memory limit on the container counts as the host's.

What the worker itself still holds counts as taken. After other work it keeps about 200 MiB of the card until its [idle restart](#idle-worker-restart), 15 minutes after its last task. So an 8 GB card with a desktop on it can get two processes for one meeting, and one process for a meeting that starts soon after other work. That begins at about 1.1 GB in use elsewhere with Whisper, and 0.5 GB with Parakeet. From about 1.3 GB and 0.7 GB it always keeps one.

While nobody records, the second process uses no GPU memory and about 20 MB of host memory. Soon after other work it is about 600 MB, until the worker's [idle restart](#idle-worker-restart). If final processing still runs out of GPU memory, it finishes alone, with live transcription between its stages, and nothing is lost.

There is nothing to set. To keep one process, add `NOJOIN_LIVE_GPU_PROCESS: "off"` to `worker-gpu`'s `environment:` block.

#### Worker Child Recycling

The prefork lanes autoscale. `worker-io` keeps one child while it is idle, adds children up to four while tasks wait, and removes the extra ones once the lane has been quiet for about a minute. `worker-cpu` grows to three children and `worker-parse` to two. An idle install then runs three prefork children instead of nine.

`--max-memory-per-child=400000` replaces a child after its task once the child has used more than 400,000 KiB (about 390 MiB) of resident memory. Celery measures the child's peak, not what it holds when the task ends, so one heavy task, such as a long backup, a large document or a model preparation, is enough. The task always finishes first.

Prefork children are also replaced after 500 tasks (`worker_max_tasks_per_child` in `backend/celery_app.py`). A lane's `--max-tasks-per-child` flag overrides that, as `worker-parse` does with 25, because one document can leave a child far heavier than any other task. None of these settings affects `worker-gpu`, whose solo pool has no children, or Celery Beat.

A recycle never interrupts or loses a task, and the new child re-imports what its first task needs. The task limit bounds how far an undetected leak can grow, and the memory limit hands back what a heavy task left behind. Raise either limit for a lane whose tasks are slow to warm up, and lower it for one whose tasks are memory-hungry.

A `docker-compose.yml` from before 4.0.0 keeps fixed pools. To adopt autoscaling, replace `--concurrency=<n>` with `--autoscale=<n>,1` and add `--max-memory-per-child=400000` on `worker-cpu`, `worker-io` and `worker-parse`, as `docker-compose.example.yml` has them.

### Idle Worker Restart

`worker-gpu` releases its models after every task, but its process keeps what importing the ML libraries and running a first inference leave behind: about 1.5 GB of host memory on a CUDA install, and the GPU's CUDA context, with no model loaded. Only a process exit returns that memory, so once the worker has been idle long enough it restarts itself in place. It finishes a warm shutdown and then runs its own command line again in the same process: the container, process ID and environment stay the same, and nothing depends on the restart policy.

It restarts once all of these hold:

- `NOJOIN_WORKER_IDLE_RECYCLE_MINUTES`, 15 by default, have passed since its last task finished.
- It has run at least one task since it started, so a worker that has just restarted waits for work first.
- No capture is recording or paused. While one is, the idle time does not count, and it starts counting when the capture stops or is discarded.
- No task is running or waiting on the worker.

It logs one line as it goes, `Idle for 15.4 minutes: restarting this worker in place to free memory. Models load again on the next task.`, followed by its usual startup lines. A task sent during the few seconds it takes waits in the queue and runs once the worker is back. The restarted worker skips the startup sweep that sends waiting recordings to the queue again ([Runs Lost With A Worker](ARCHITECTURE.md#runs-lost-with-a-worker)): it held no task, so each one still has its task queued, and a second would process the recording twice. A container restart or a crash still runs the sweep.

The next task loads its models again. The first live caption of a capture that starts after a restart arrives about 14 seconds after its segment, against about 12.5 seconds when the models were only released, and about 20 seconds with live speaker labels. Final transcripts are unaffected.

Set `NOJOIN_WORKER_IDLE_RECYCLE_MINUTES` in `.env` in minutes, or `0` to turn the restart off. The shipped compose file passes it to `worker-gpu` alone. A `docker-compose.yml` from before 4.0.0 does not pass it, so the worker restarts after the default 15 minutes until you add `NOJOIN_WORKER_IDLE_RECYCLE_MINUTES: ${NOJOIN_WORKER_IDLE_RECYCLE_MINUTES:-}` to `worker-gpu`'s `environment:` block.

Only a solo pool restarts this way; the prefork lanes shed children instead ([Worker Child Recycling](#worker-child-recycling)). While **Settings > System and logs** is open, it asks `worker-gpu` for its processing device every 30 seconds, and each of those requests is a task, so close the page to see the worker restart.

## CPU-Only Deployment

1. Remove the `deploy` block under `worker-gpu` in `docker-compose.yml`.
2. Start the stack with `docker compose up -d`.

All four lanes then run on the CPU. Processing is slower but everything works. To keep transcription fast without a GPU, an administrator can send final transcripts, live captions or both to OVHcloud AI Endpoints, Cloudflare Workers AI or another OpenAI-compatible speech-to-text service instead ([Transcription Endpoint](ADMIN.md#transcription-endpoint)); meeting audio then leaves the server, and speaker separation still runs on the CPU.

### Limiting the Workers' CPUs

ONNX Runtime runs Parakeet (on `worker-gpu`, in a CPU install) and the text embedding model (on `worker-io` and `worker-parse`, in every install). By default it starts one thread per host core, pinned to that core, and it cannot see a container's CPU limit. A worker capped with `cpus:` or `cpuset:` would then run more threads than it has CPUs, which made transcription and embedding 1.5 to 3.6 times slower in testing, and with a cpuset the log fills with `pthread_setaffinity_np failed`.

Nojoin sizes the pool to the limit instead: the CPUs in the worker's affinity mask (`cpuset:`), capped by any cgroup v2 quota (`cpus:`) on the worker or a parent group, rounded up, so `cpus: 1.5` gives two threads. The worker logs `Sizing ONNX Runtime thread pools to N CPU(s)` when it does this. A worker with no limit keeps ONNX Runtime's default. A cgroup v1 host has no quota to read, so limit the worker with `cpuset:` there. Each prefork child on `worker-io` and `worker-parse` loads its own copy of the embedding model and takes the full count.

To set the count yourself, set `ORT_INTRA_OP_NUM_THREADS` in the service's `environment:` in `docker-compose.yml`. `0` restores ONNX Runtime's default. `worker-io` uses the shared `*worker-environment` block unchanged and `worker-parse` uses `*parse-environment`, so give the one you change its own block that merges it, as `worker-gpu` does. `OMP_NUM_THREADS` has no effect on ONNX Runtime, which is built without OpenMP.

PyTorch does read `OMP_NUM_THREADS`. On a CPU install it runs diarisation and voice embeddings on `worker-gpu`, and the shipped file sets the variable to 2 on every worker. Diarisation speed scales with it, so to use a larger CPU allowance, set `OMP_NUM_THREADS` to match in `worker-gpu`'s own `environment:` block.

## Configure .env

`.env`, copied from `.env.example`, is the operator configuration. Compose derives the internal PostgreSQL, Redis and Celery URLs itself. A variable reaches a container only if that container's compose service declares it under `environment:`. The shipped template declares every variable in this section unless a table says otherwise. If you maintain your own compose file, a variable set in `.env` but not declared is discarded without a warning and the application default applies.

Nojoin generates its JWT signing keyring at `data/.secret_keys.json` ([JWT Signing Key Rotation](SECURITY.md#jwt-signing-key-rotation)). If that file is empty or unreadable, the api still starts but nobody can sign in, and the api log names the file. While `DATA_ENCRYPTION_KEY` is empty, Nojoin also generates `data/.data_encryption_key` ([DATA_ENCRYPTION_KEY Guidance](#data_encryption_key-guidance)).

Restart after changing `.env` (`docker compose up -d`). The LLM provider, Ollama URL and Ollama context window variables take precedence over the same settings in `data/config.json`.

Put each comment on a line of its own. Compose strips a comment that follows a value, so `KEY=value # note` sets `value`, but with nothing before the `#` it keeps the comment: `KEY= # note` sets the variable to `# note`. The `.env.example` of earlier releases had up to nine lines of that shape, and for those nine variables Nojoin reads a value that starts with `#` as empty, and the api and each worker log a warning naming them when they start ([Version Notes](#upgrading-from-before-300)). Any other variable takes the comment as its value.

### Always Set

Every variable here needs a value of your own except `DATA_ENCRYPTION_KEY`.

| Variable | Purpose |
| --- | --- |
| `FIRST_RUN_PASSWORD` | Password for the setup wizard at `/setup` on an uninitialised system. Setup refuses the example value from `.env.example`. Unused once setup is done. |
| `DATA_ENCRYPTION_KEY` | Empty by default, so that each install generates its own key. Encrypts calendar OAuth client secrets, users' calendar tokens, a Proton connection's session and key passphrase, and subscription (CLI OAuth) credentials. See [DATA_ENCRYPTION_KEY Guidance](#data_encryption_key-guidance). |
| `POSTGRES_PASSWORD` | Database password. Set it before the first start: PostgreSQL keeps the password its data directory was initialised with. |
| `REDIS_PASSWORD` | Redis password. |

`POSTGRES_USER` and `POSTGRES_DB` (`postgres` and `nojoin`) can also be changed before the first start.

### Change for Remote or Reverse-Proxy Deployments

| Variable | Default | Purpose |
| --- | --- | --- |
| `WEB_APP_URL` | `https://localhost:14443` | The exact public browser origin. Used for invitation links, calendar OAuth callbacks and webhooks, the CORS allowlist and the trusted host list. |
| `NOJOIN_TRUSTED_PROXIES` | `127.0.0.1,::1,nginx` | IPs, CIDR blocks or hostnames of proxies whose `X-Forwarded-For` is trusted when identifying clients for rate limiting. Add your edge proxy ([Trusted Proxy IPs](#trusted-proxy-ips-for-rate-limiting)). |
| `NOJOIN_BIND_ADDRESS` | `127.0.0.1` | Host address the bundled proxy publishes ports `14141` and `14443` on ([Loopback Port Binding](#loopback-port-binding)). |

### Common Optional Values

AI providers:

| Variable | Default | Purpose |
| --- | --- | --- |
| `LLM_PROVIDER` | `gemini` | The install's default provider: `gemini`, `openai`, `anthropic` or `ollama`. Empty means the provider of the only key set among `GEMINI_API_KEY`, `OPENAI_API_KEY` and `ANTHROPIC_API_KEY`, and `gemini` when none or several are set. Shown read-only in **Settings > AI providers**. |
| `GEMINI_API_KEY`, `OPENAI_API_KEY`, `ANTHROPIC_API_KEY` | | Keys for the hosted providers. |
| `OLLAMA_API_URL` | `http://host.docker.internal:11434` | Ollama endpoint. |
| `OLLAMA_CONTEXT_WINDOW` | `32768` | Ollama `num_ctx` for full-meeting prompts. See below. |
| `SECONDARY_LLM_PROVIDER` | Empty | Fallback provider used when the primary fails. Same values as `LLM_PROVIDER`. Empty turns the fallback off. |
| `SECONDARY_GEMINI_API_KEY`, `SECONDARY_OPENAI_API_KEY`, `SECONDARY_ANTHROPIC_API_KEY`, `SECONDARY_OLLAMA_API_URL`, `SECONDARY_OLLAMA_CONTEXT_WINDOW` | As the primary | The same settings for the fallback provider. |
| `HF_TOKEN` | Empty | Only needed to refresh the bundled Pyannote assets from Hugging Face. |
| `OVH_AI_ENDPOINTS_TOKEN` | Empty | The [transcription endpoint](ADMIN.md#transcription-endpoint)'s OVHcloud AI Endpoints access token, read while OVHcloud is the provider. The model is set in **Settings > Transcription**. |
| `CF_WORKERS_AI_TOKEN` | Empty | The [transcription endpoint](ADMIN.md#transcription-endpoint)'s Cloudflare API token with Workers AI Read and Edit, read while Cloudflare Workers AI is the provider. The account ID and model are set in **Settings > Transcription**. |
| `TRANSCRIPTION_ENDPOINT_API_KEY` | Empty | The [transcription endpoint](ADMIN.md#transcription-endpoint)'s key for an OpenAI-compatible service, sent as a bearer token. Empty sends none, for a server that needs no key. The address and model are set in **Settings > Transcription**. |

`OLLAMA_CONTEXT_WINDOW` covers about a two-hour meeting (25,000 to 30,000 tokens) at its default. Size it against VRAM, not the model's advertised maximum: the KV cache costs roughly 190 KiB per token on a 14B model, so `32768` needs about 6 GB on top of the weights and `131072` about 24 GB. Ollama refuses to load a model whose cache does not fit. Nojoin treats the value as a ceiling and lowers it to the model's trained context length when that is smaller. The window holds prompt and answer together, and a truncated result is never saved. [Long Meetings And Ollama](USAGE.md#long-meetings-and-ollama) describes what happens to a longer meeting; with Ollama as the primary, a hosted fallback provider receives such a meeting whole. This needs Ollama 0.12.6 or later. On older servers truncation is detected only after the call, so a streamed chat answer is withdrawn after it was shown.

Calendar ([CALENDAR.md](CALENDAR.md)):

| Variable | Default | Purpose |
| --- | --- | --- |
| `GOOGLE_OAUTH_CLIENT_ID`, `GOOGLE_OAUTH_CLIENT_SECRET` | | Google calendar OAuth client. |
| `MICROSOFT_OAUTH_CLIENT_ID`, `MICROSOFT_OAUTH_CLIENT_SECRET` | | Microsoft calendar OAuth client. |
| `MICROSOFT_OAUTH_TENANT_ID` | `common` | Microsoft tenant. Use `common` only when the app registration supports that sign-in model. |

MCP and telemetry:

| Variable | Default | Purpose |
| --- | --- | --- |
| `MCP_ENABLED` | `true` | `false` turns off the built-in [MCP connector](MCP.md): `/mcp`, its OAuth discovery documents and the connector authorisation endpoints all return 404. |
| `MCP_ANONYMOUS_DISCOVERY` | `false` | `false` answers every unauthenticated `/mcp` request with `401`, so clients such as Claude detect that sign-in is required. `true` answers the MCP handshake and tool listing without authentication, for Codex Desktop setups that cannot start OAuth from a `401`. Only generic tool metadata is exposed and no tool runs without a signed-in user, but Claude then no longer detects that sign-in is required ([MCP.md](MCP.md#anonymous-discovery)). |
| `NOJOIN_TELEMETRY_ENABLED` | Empty | Empty sends the daily install heartbeat and leaves usage diagnostics to **Settings > Privacy**. `false` stops both, and `true` opts in to both. Either value makes the setup wizard's checkbox and the Settings toggle read-only, and suppresses the one-time admin notice. The heartbeat goes out within fifteen minutes of starting, so set `false` before the first start if nothing may ever be sent. See [TELEMETRY.md](TELEMETRY.md). |
| `NOJOIN_TELEMETRY_ENDPOINT` | Empty | Test override for the diagnostics ingest URL. The heartbeat goes to `heartbeat` beside it. Not in `.env.example`. |

Operations:

| Variable | Default | Purpose |
| --- | --- | --- |
| `DEFAULT_TIMEZONE` | `UTC` | Timezone for users who have not saved their own. |
| `BACKUP_EXPORT_DIR` | `data/backups` | Where exported backup archives are written ([Temporary Files](#temporary-files-and-the-data-directory)). |
| `NOJOIN_UMASK` | `0077` | Umask for the application processes. The default gives owner-only files (`0600`) and directories (`0700`). |
| `NOJOIN_STORAGE_HYGIENE` | `flag` | What the daily cleanup does with document, audio and proxy files that no row names: `flag` logs them, `delete` removes them ([Storage Hygiene](#storage-hygiene)). |
| `NOJOIN_STALL_WATCHDOG_ENABLED` | `true` | Logs API stalls and host pressure ([Stall Detection](#stall-detection)). |
| `WHISPER_ENABLE_WORD_TIMESTAMPS` | `true` | Whisper word timestamps, which let the merge assign speakers word by word. |
| `NVIDIA_VISIBLE_DEVICES`, `NVIDIA_DRIVER_CAPABILITIES` | `all`, `compute,utility` | GPU passthrough for `worker-gpu`. |
| `NOJOIN_WORKER_IDLE_RECYCLE_MINUTES` | `15` | Minutes `worker-gpu` stays idle before it restarts itself in place to free memory. `0` turns it off ([Idle Worker Restart](#idle-worker-restart)). |
| `NOJOIN_CODEX_PATH` | `/usr/local/bin/codex` | Codex CLI path on the workers ([CLI OAuth](#cli-oauth-worker-io-image)). Not in `.env.example`. |

Not in `.env.example` and not passed by the shipped compose file. Set them in the service's `environment:` block:

| Variable | Service | Purpose |
| --- | --- | --- |
| `SECRET_KEY` | `api` | Replaces the JWT keyring with one static key ([SECURITY.md](SECURITY.md#jwt-signing-key-rotation)). |
| `ORT_INTRA_OP_NUM_THREADS` | Workers | ONNX Runtime thread count ([Limiting the Workers' CPUs](#limiting-the-workers-cpus)). |
| `NOJOIN_LIVE_GPU_PROCESS` | `worker-gpu` | `off` keeps live transcription and final processing in one process ([Live Transcription During Final Processing](#live-transcription-during-final-processing)). |
| `FASTEMBED_CACHE_PATH` | `worker-io`, `worker-parse` | Text embedding model cache. |
| `NOJOIN_SKIP_STARTUP_CANONICAL_CUTOVER`, `NOJOIN_STARTUP_CANONICAL_CUTOVER_BATCH_SIZE` | `api` | Debugging only ([DEVELOPMENT.md](DEVELOPMENT.md)). |

### DATA_ENCRYPTION_KEY Guidance

- **Leave it empty on a new install.** The first time Nojoin encrypts a secret it generates a key, writes it to `data/.data_encryption_key` and uses it from then on. The api and every worker read that file, and it survives restarts and upgrades. Nojoin never replaces the file.
- **If the file is empty or damaged,** for example after a disk filled up, calendars and subscriptions stop working, a backup of an install with a connected Google or Microsoft calendar fails, and the log of the api or the worker names the file. Meetings and the calendar events already synced stay available, and Nojoin removes nothing it has stored. Put the key back from your copy. If you have none, delete the file and restart: Nojoin makes a new key and removes the calendar credentials it can no longer read. An administrator then enters the Google and Microsoft client IDs and secrets again, unless they are set in `.env`, and people connect their calendars and subscriptions again. Meetings lose their links to the events of a calendar removed this way.
- **Leave it alone on an existing install.** If `.env` already holds a value, keep that value, even if it is the `change_this_to_a_long_random_secret` of earlier `.env.example` files. Clearing or changing it makes the stored calendar credentials and subscription sign-ins unreadable, and people have to connect them again.
- **To keep the key in `.env` instead,** set a long random value before anyone connects a calendar or a subscription, or an admin stores calendar provider secrets. If `data/.data_encryption_key` already exists, copy its value into `DATA_ENCRYPTION_KEY` rather than choosing a new one: the variable wins over the file.
- **Keep a copy with your other secrets.** A backup archive does not contain the key and does not need it, because a restore encrypts the secrets again with the target's own key. Moving an install by copying `data/` and the database does need it: take `data/.data_encryption_key`, a dotfile that a copy of `data/*` misses, or the value in `.env`.

### Custom Frontend Build Value

`NEXT_PUBLIC_API_URL` is a frontend build argument. Set it only when building your own frontend image whose API is not at the same-origin `/api` path. The app's Content-Security-Policy then allows that URL's origin for API requests, the log viewer, recording playback and the images of notes' files.

## Stall Detection

The API watches its own process for stalls and logs them as pipeline metrics. A stall during a live recording loses that stretch of audio, because the browser keeps counting time while nothing reaches the server. [ARCHITECTURE.md](ARCHITECTURE.md#stall-detection) explains how it works.

Two events appear in `docker compose logs api`:

- **`event_loop_stalled`** carries `lag_s`, the seconds by which a fixed sleep overshot, and `pressure_avg10` where the kernel provides it. More than a second or two means requests were queueing behind something. A high `memory_some` or `io_some` alongside it means the host was the cause, not the API.
- **`host_pressure_high`** means the host spent a large share of the last ten seconds with tasks blocked, without the API stalling. Treat it as an early warning that the host is under-resourced. It is logged at most once a minute.

Both are quiet on a healthy deployment. If either appears during meetings, check host memory and swap first. Pressure figures need `/proc/pressure`, which only Linux kernels built with PSI provide. Without it, lag is still detected but not attributed.

| Variable | Default | Purpose |
| --- | --- | --- |
| `NOJOIN_STALL_WATCHDOG_ENABLED` | `true` | `false` turns stall detection off. |
| `NOJOIN_STALL_WATCHDOG_INTERVAL_SECONDS` | `5` | How often event-loop lag is measured. |
| `NOJOIN_STALL_WATCHDOG_LAG_THRESHOLD_SECONDS` | `1` | Overshoot above which a stall is reported. Below a second, ordinary scheduling produces noise. |
| `NOJOIN_STALL_WATCHDOG_PRESSURE_THRESHOLD` | `20` | Percentage of the last ten seconds spent blocked above which host pressure is reported on its own. |

Set any of them in `.env`. Only `NOJOIN_STALL_WATCHDOG_ENABLED` is listed in `.env.example`.

## Configuration Model

User settings live in the database. Install-wide settings an administrator changes in the UI, such as AI models, the transcription engine and model, the transcription endpoint's provider and its settings, the install glossary, the default notes structure and export branding, are written to `data/config.json`, so `data/` must be writable by uid 10001. If it is not, saving them fails with an error. Workers re-read `config.json` before every task, so a hand edit reaches the next task. Restart the api to be sure it sees the edit too.

First-run setup can pre-fill values from environment variables, and that prefill is also locked behind `FIRST_RUN_PASSWORD`. Setup writes the wizard's Whisper model size to `config.json`, except that the wizard default (`turbo`) does not replace a different size already in a pre-seeded file.

### Processing Tuning Defaults

Speech and speaker tuning is per user (**Settings > Recording > Advanced**, **Speech and speaker tuning**), and each value inherits by default. Set an installation default for any key as a flat entry in `data/config.json`. It applies to every user who has not set their own:

| Key | Field on the settings page | Shipped default | Accepted range |
| --- | --- | --- | --- |
| `vad_threshold` | Speech detection threshold | 0.5 | 0.15 to 0.90 |
| `asr_word_length_cap_s` | Longest word (Parakeet only) | 0.4 | 0.2 to 0.45 |
| `phantom_max_duration_s` | Speakers heard only briefly: Check speakers under (seconds) | 3.0 | 0 to 10 |
| `phantom_max_segments` | Speakers heard only briefly: And up to (turns) | 3 | 0 to 20 (whole number) |
| `phantom_embedding_floor` | Speakers heard only briefly: Treat as noise below (voice match) | 0.35 | 0 to 0.95, below `phantom_merge_threshold` |
| `phantom_merge_threshold` | Speakers heard only briefly: Merge from (voice match) | 0.60 | 0.05 to 1.0 |
| `phantom_filter_off` | Speakers heard only briefly: Check speakers heard only briefly (unticked sets it) | unset (the check runs) | `true` skips the check; unset, `null` or `false` runs it |
| `word_flip_max_duration_s` | Stray one-word speaker changes: Words up to (seconds) | 0.45 | 0 to 2.0 |
| `word_flip_max_gap_s` | Stray one-word speaker changes: Pause up to (seconds) | 0.25 | 0 to 1.0 |
| `line_break_pause_s` | Line break pause, under **Settings > Transcription > Transcript lines** | 1.0 | 0.5 to 5.0 |

`asr_word_length_cap_s` is the longest a Parakeet word can last. Its maximum is the default `word_flip_max_duration_s`, so at default smoothing every capped word is short enough to smooth. It replaces the retired `asr_word_end_padding_s` ([Version Notes](#version-notes)).

The legacy `vad_parameters.threshold` in `config.json` still applies, below both a user's `vad_threshold` and a flat one. The worker logs and ignores a value outside its range, or a phantom floor that is not below the phantom merge threshold, and uses the shipped default instead (for the VAD threshold, `vad_parameters.threshold`), so a typo never fails a recording.

A user's own value replaces the flat key entirely, so an unusable per-user value (edited by hand, restored from an older backup, or stored before a range narrowed) falls back to the shipped default, not the installation's. The settings page shows it as empty and the user's next save clears it. The page shows only a user's own values, with the shipped default as the placeholder. A user's save of either phantom similarity is checked against the pair processing will use, counting an empty half as the installation's value. A conflict between the installation's own two values blocks no one's save.

### Live Speaker Labels

`live_speaker_labels` in `data/config.json` turns on provisional speaker labels in the live transcript ([USAGE.md](USAGE.md#live-transcription), [ARCHITECTURE.md](ARCHITECTURE.md#live-transcription-lane)). There is no settings page for it.

- `auto`, the shipped default: labels run on `worker-gpu` when it is on CUDA (`processing_device` is `auto` or a `cuda` device, and a GPU is present). On a CPU-only host, or with `processing_device=cpu`, they stay off for both speaker engines, because the model pass alone needs about a third of real time on 16 CPU threads.
- `off`: live speaker-label work stays off. Final processing selects its speaker engine independently.

An existing `config.json` without `live_speaker_labels` inherits `auto`; a stored `off` stays off. CPU workers may import the label engine, but do no label-model inference or live clustering.

Any other value is off. Workers re-read `config.json` before each task, so changing the master switch reaches the next live segment. Turning labels on after a capture has begun uses clustering if the earlier audio is unavailable to the label engine.

`sentence_start_correction` (`true` by default, with no setting on the page) moves the first words of a reply from the previous speaker to the person replying, in live labels and in processed transcripts ([ADMIN.md](ADMIN.md#transcription)). `false` turns it off; a configuration without the key keeps it on.

The install-wide `speaker_engine` key selects the speaker engine independently of that master switch:

- `auto`, the default: use verified Nemotron on CUDA, with clustering running alongside it. Missing assets, model failure or two seconds of activity on each of its eight channels switch live labels to clustering for the rest of the capture. Settled labels and manual assignments stay authoritative; matching earlier voices is best-effort. Final processing runs community-1, releases it, then runs offline Nemotron. If Nemotron uses its eighth speaker channel and each of its eight channels holds at least 10 seconds of speech, keep community-1; otherwise combine native turns with community speech outside them. With **Max Speakers** set, merge the combination's smallest extra speakers into their nearest voices until it fits the limit; community-1 with the limit is used only when there is no combination. Live labels ignore **Max Speakers**.
- `classic`: use live clustering and final community-1, without native loading or preparation.

Set these keys in `data/config.json`; neither has a settings-page control. Owners and administrators can also save them through the settings API. Other users cannot change them or supply personal overrides. `speaker_engine` is resolved when labels first start for a capture and retained across worker restarts; a later change applies to subsequent captures. Final processing reads the current install selection on each run. An invalid stored engine value is logged and uses `auto`. Neither key enables live speaker labels on CPU-only hosts. CPU final processing retains community-1.

Missing assets or a catchable native failure keep the completed community-1 result, without retry or remote fallback. Missing assets also queue the shared first-use preparation for a subsequent eligible recording. `pipeline_metric` logs record the route and reason in `final_diarization_invocation.payload.speaker_pass`, including an interrupted native pass. Native memory is released before ASR and voiceprints. Offline inference processes the full meeting even if a full Nemotron causes community-1 to be kept. The [evaluation](evaluation/nemotron-710.md#final-speaker-pass) reports ICSI's false-alarm rise and DER regression alongside aggregate gains.

On one 2.5-hour development meeting, the complete speaker wrapper took 194.4 seconds, including about 10.4 seconds for native load and inference. Community-1 peaked at 1628.8 MiB allocated / 2008 MiB reserved by PyTorch; release reduced the process to 8.1 / 20 MiB before native loading. Native peaked at 1487.6 / 1576 MiB and returned to 8.1 / 20 MiB after release. These sequential peaks do not add together. CUDA context and other processes use additional VRAM, and meeting length also increases host memory for the full-waveform offline frontend. This is one measured meeting, not a capacity or latency guarantee.

Native audio uses its own sample cursor and chronological two-second packets. Repeated ASR prefixes are counted once; backlogs preserve the same model calls and switch to clustering as paced input. The native CPU cache is about 1.04 MiB per capture, excluding retained audio, probabilities and clustering history. Both engines add work and memory. **Live timing measures Nemotron alone**, excluding production validation and the rest of the lane ([evaluation](evaluation/nemotron-710.md)). Final jobs share the GPU queue with live work and can delay it; Nemotron's preparation runs on the CPU lane.

Earlier measurements of the classic engine alone on a 12 GB RTX 4070 Ti were about 32 ms per 2 s of audio (p95 about 90 ms, including re-clustering) and about 450 MiB of additional VRAM; these exclude native inference. Label state sits in the recording's `temp/<id>/live/` and is deleted at finalise. Each atomic snapshot is synced alongside the append-only bank, which stores 1 KB per closed speaker turn. A re-cluster considers at most 1,000 recent turns plus 10 older anchors per speaker; total retained history and snapshot size can still grow with the meeting.

## CLI OAuth (worker-io image)

The per-user CLI OAuth AI mode routes a user's inference through their own Claude or ChatGPT subscription. It needs Node.js, the Claude Code CLI and the OpenAI Codex CLI, which ship only in the `worker-io` image (`docker/Dockerfile.worker-io`, built on the shared worker image). The shipped compose file runs `worker-io` and `worker-parse` on that image, including for the first-run wizard's AI step, and `worker-gpu` and `worker-cpu` on the base image. If your compose file runs `worker-io` on the base image, users can still connect a Claude subscription, but inference through it fails and falls back to the server's providers. The stored credential is encrypted with `DATA_ENCRYPTION_KEY`, and no other variable is needed.

The Codex CLI is a stripped native binary the image scanner cannot inspect, so its version is checked against the GitHub advisory database instead ([SECURITY.md](SECURITY.md#cli-oauth-subscription-access)). If you need an image whose contents were all scanned, leave the ChatGPT route unused, or run `worker-io` on the base image and do without subscription inference.

## Remote Access and Trusted Public Origin

Read this to reach Nojoin from another device: a computer on the LAN, a laptop over a VPN or tailnet, or a phone. [Reverse Proxy Requirements](#reverse-proxy-requirements) covers the proxy itself.

- Set `WEB_APP_URL` to the exact origin users will visit and restart the stack. The API adds that origin to its CORS allowlist.
- Keep the browser origin, the proxy's public origin and the OAuth callback origin the same.
- Serve the remote origin over HTTPS, which live capture requires.
- Prefer a VPN or tailnet to exposing Nojoin on the internet. If you do expose it, treat `FIRST_RUN_PASSWORD` as a secret and do not log request headers during setup.

### HTTPS Is Required for Live Capture

Browsers expose the microphone and screen-sharing APIs only to a secure context: an HTTPS origin or `localhost`. On a plain HTTP origin anywhere else, `navigator.mediaDevices` is absent and Nojoin reports the browser as unsupported for capture. Reviewing recordings, playback, transcript editing, search and administration still work. Starting a live recording does not.

Any remote arrangement must therefore terminate TLS in front of Nojoin. The bundled proxy's HTTP port, `14141`, only redirects to HTTPS on the standard port 443. The API enforces HTTPS as well: a GET, HEAD or OPTIONS request it cannot recognise as proxied HTTPS is redirected to `WEB_APP_URL`, and any other method is rejected with `400 Plain HTTP requests are not allowed. Use HTTPS.`

## Reverse Proxy Requirements

These apply to Nginx, Caddy, Traefik, Tailscale Serve or any other proxy in front of Nojoin.

### Loopback Port Binding

The bundled proxy publishes ports `14141` and `14443` on `127.0.0.1` by default (`NOJOIN_BIND_ADDRESS`). An edge proxy on the same host can reach it, and nothing on the network can bypass that edge proxy's authentication, rate limiting or filtering. Without an edge proxy, set `NOJOIN_BIND_ADDRESS=0.0.0.0` (or one host address) in `.env` and restart to let other hosts reach the bundled proxy directly, and restrict the ports with host firewall rules such as `ufw` or `iptables`.

### Forwarding Checklist

1. Proxy to the bundled proxy's HTTPS port, `14443` by default, not the HTTP port.
2. Skip upstream certificate verification, because the internal certificate is self-signed.
3. Set `WEB_APP_URL` to the public origin.
4. Forward the public hostname: the upstream `Host` and `X-Forwarded-Host` must match the hostname in `WEB_APP_URL`.
5. Send `X-Forwarded-Proto: https`.
6. Serve the whole site through that one origin, including `/mcp` and `/.well-known/oauth-*` for the [MCP connector](MCP.md). The bundled proxy already routes those paths to the API.
7. Stream responses without buffering, forward WebSocket upgrades, and allow long-lived connections and large request bodies ([below](#streaming-websocket-and-upload-forwarding)).
8. Add the edge proxy to `NOJOIN_TRUSTED_PROXIES` ([below](#trusted-proxy-ips-for-rate-limiting)).
9. If the proxy keeps an access log, mask the one-time codes some request URLs carry ([SECURITY.md](SECURITY.md#operator-rules)). Nginx's default log records them, and Caddy logs nothing unless a `log` directive is set.

### Why the Host and Proto Headers Matter

The API is reached over plain HTTP inside the Docker network, so it treats a request as HTTPS only when all of these hold:

- The immediate peer is a private, loopback or link-local address, as the bundled proxy is.
- `X-Forwarded-Proto` is `https`.
- The `Host` hostname matches the hostname in `WEB_APP_URL`.
- The `X-Forwarded-Host` hostname matches the hostname in `WEB_APP_URL`.

Getting this wrong fails in one of two ways:

- **`400 Invalid host header`** means the `Host` hostname is not trusted. Only `localhost`, `127.0.0.1`, `::1` and the hostname in `WEB_APP_URL` are. The usual cause is an edge proxy forwarding an internal host such as `nojoin-nginx:443`, or `WEB_APP_URL` not updated to the public hostname and the stack not restarted.
- **A redirect loop on page loads, with `400 Plain HTTP requests are not allowed. Use HTTPS.` on saves,** means the host is trusted but another condition fails, most often a rewritten `Host` or a missing `X-Forwarded-Proto`. Reads are redirected to `WEB_APP_URL`, which the proxy rewrites the same way again, and writes are rejected. Check these headers first.

`/health` and `/api/health` are exempt, so health checks work over plain HTTP.

### HSTS and Other Security Headers

The bundled proxy sends `Strict-Transport-Security: max-age=31536000` on every HTTPS response, without `includeSubDomains`, so it covers Nojoin's own hostname only. Browsers ignore it over the self-signed internal certificate and apply it once an edge proxy with a trusted certificate passes it on. Caddy and Nginx pass upstream response headers through, so the examples below need nothing extra, and the same goes for the CSP and other security headers listed in [SECURITY.md](SECURITY.md#browser-session-request-protection).

Do not add a second `Strict-Transport-Security` header at the edge, because a browser reads only the first. To set `includeSubDomains` or preload for your whole domain, set it at the edge and remove the upstream one with `header_down -Strict-Transport-Security` in Caddy or `proxy_hide_header Strict-Transport-Security;` in Nginx.

### Compression

The bundled proxy compresses the API's JSON with gzip, so a long transcript downloads at about a sixth of its size. It sends replies that can hold a password, token, code or private link uncompressed, because the size of a compressed reply can give a secret away ([SECURITY.md](SECURITY.md#browser-session-request-protection)). An edge proxy passes compressed replies on as they are, so it needs no setting. Leave its own compression off for `/api/`, or it compresses the replies the bundled proxy left alone.

### Streaming, WebSocket, and Upload Forwarding

Browser capture uploads its segments as ordinary HTTP requests. Three things need proxy support:

- **Server-sent events.** Meeting chat answers stream as `text/event-stream`. A buffering proxy holds the whole answer until it ends, so replies arrive all at once or time out. Turn off response buffering and allow read timeouts of several minutes. The bundled proxy uses `proxy_buffering off` and 300 second timeouts.
- **WebSocket upgrades.** Only `/api/v1/system/logs/live`, the live log viewer in **Settings > System and logs**, uses a WebSocket. Without upgrades, that panel fails to connect and nothing else is affected. Pass the browser's `Origin` header through unchanged: the API refuses a handshake signed in with the session cookie unless it comes from `WEB_APP_URL`.
- **Request body size.** An edge proxy needs a limit of 500 MB, the most the bundled proxy accepts on any route. A smaller limit at the edge rejects uploads with `413`. Nginx defaults to 1 MB, below the 15 MB live capture segment limit and far below document and backup uploads.

The bundled proxy sets its own limit for each route, in `nginx/nginx.conf`:

| Requests | Limit |
| --- | --- |
| A recording or a backup sent in one request | 500 MB (the API accepts 250 MB for a recording) |
| Documents, and files on notes | 255 MB (the API accepts 250 MB) |
| A whole transcript, saved with `PUT /api/v1/transcripts/{id}/segments` | 40 MB |
| Capture segments, and the 10 MB parts in which the web app sends imports and backups | 16 MB (the API accepts 15 MB for each) |
| The MCP connector, `/mcp` | 4 MB |
| Everything else | 2 MB |

The API's own limits for a segment, for a document and for a recording sent in one request are `UPLOAD_LIMIT_SEGMENT`, `UPLOAD_LIMIT_DOCUMENT` and `UPLOAD_LIMIT_LEGACY_RECORDING`, in bytes. The limit for a part is fixed. The proxy does not read them. If you raise one, also raise the `client_max_body_size` of the same route in `nginx/nginx.conf` above it, and the limit of any edge proxy, or the proxy refuses the upload with `413`. `docker-compose.example.yml` does not pass them through from `.env`, so add the one you change under the `api` service's `environment:`.

The bundled proxy checks the sign-in of an upload or a whole transcript before it accepts the body, then passes the body to the API as it arrives. Other request bodies wait in its `/tmp`, 256 MB of memory shared by all requests. While that is full, a request too large for nginx's own buffers gets a `500` and the rest carry on.

Caddy streams responses, forwards upgrades and has no body limit by default. Nginx needs all three configured.

### Caddy Example

```caddy
nojoin.yourdomain.com {
    reverse_proxy localhost:14443 {
        header_up Host nojoin.yourdomain.com
        header_up X-Forwarded-Host nojoin.yourdomain.com
        header_up X-Forwarded-Proto https

        transport http {
            tls_insecure_skip_verify
        }
    }
}
```

### Nginx Example

Put the `map` block in the `http` context, outside `server`. It sends `Connection: upgrade` only on WebSocket requests.

```nginx
map $http_upgrade $connection_upgrade {
    default upgrade;
    ''      close;
}
```

```nginx
location / {
    proxy_pass https://localhost:14443;
    proxy_ssl_verify off;

    # Nginx defaults to 1 MB, which is below Nojoin's capture segment size.
    client_max_body_size 500M;

    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-Host $host;
    proxy_set_header X-Forwarded-Proto https;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;

    # WebSocket upgrades for the admin live log viewer.
    proxy_http_version 1.1;
    proxy_set_header Upgrade $http_upgrade;
    proxy_set_header Connection $connection_upgrade;

    # Server-sent events: stream chat responses instead of buffering them.
    proxy_buffering off;
    proxy_read_timeout 300s;
    proxy_send_timeout 300s;
    proxy_connect_timeout 300s;
}
```

### Tailscale Serve

Tailscale Serve publishes Nojoin to your tailnet over HTTPS with a Tailscale-issued certificate for the node's MagicDNS name, without opening router ports. It suits a GPU workstation at home that you reach from a laptop elsewhere. Serve runs on the host in front of the stack like any edge proxy, and Nojoin does not manage it.

- **Same tailnet only.** The accessing device must be signed in to your tailnet. A device that cannot run Tailscale cannot reach Serve. Funnel, which publishes to the whole internet, is not recommended: for public access, follow [Remote Access and Trusted Public Origin](#remote-access-and-trusted-public-origin) as for any internet-exposed deployment.
- **Leave `NOJOIN_BIND_ADDRESS` at `127.0.0.1`.** Serve runs on the host, so it reaches the loopback port and the bundled proxy stays off the LAN.
- **Target `https+insecure://` on port `14443`.** That form accepts the self-signed internal certificate (checklist items 1 and 2).
- **Set `WEB_APP_URL` to `https://<node>.<tailnet>.ts.net`** and restart the stack. Until then the API answers `400 Invalid host header`.
- **No header changes.** Serve preserves `Host` and sets `X-Forwarded-Host`, `X-Forwarded-Proto: https` and `X-Forwarded-For`, and the bundled proxy passes `Host` through and handles streaming, upgrades and body size.
- **Trust the Docker bridge gateway** for rate limiting ([Host-Run Edge Proxies](#host-run-edge-proxies-tailscale-serve-and-similar)).
- **Tailnet identity is not sign-on.** Nojoin ignores Serve's `Tailscale-User-*` headers and supports no proxy-header authentication, so users sign in to Nojoin as usual.

The tailnet certificate is browser-trusted, so the origin is a secure context and live capture works from the remote device. Serve needs HTTPS certificates enabled for the tailnet in the Tailscale admin console.

### Proxies With Their Own Sign-In

An edge proxy can ask people to sign in before it passes their requests on, as Cloudflare Access, Authelia and oauth2-proxy do. Nojoin does not read the proxy's identity, so people sign in to Nojoin as well.

[Installing Nojoin as an app](USAGE.md#installing-nojoin-as-an-app) needs the browser to fetch the app manifest and its icons in the background. The web app links the manifest with `crossorigin="use-credentials"`, so Chrome and Edge send the proxy's session cookie with that request, and Chromium sends cookies with icon requests too. A browser that fetched them without the cookie would get the proxy's sign-in page in their place and never offer the install.

If **Install Nojoin** does not appear in the address bar behind such a proxy, open DevTools, then **Application > Manifest**. A manifest that fails to parse, or icons that fail to load, usually mean the proxy answered with its sign-in page. Let these paths through without sign-in. They hold only the app's name, colours and icons:

- `/manifest.webmanifest`
- `/assets/app-icons/`

In Cloudflare Access, that is a second self-hosted application for those paths on the same hostname, with a **Bypass** policy. A more specific path takes precedence over the application that covers the whole site.

### Trusted Proxy IPs for Rate Limiting

Nojoin finds each client's address by walking the `X-Forwarded-For` chain back through the proxies in `NOJOIN_TRUSTED_PROXIES` ([Change for Remote or Reverse-Proxy Deployments](#change-for-remote-or-reverse-proxy-deployments)). By default only the bundled proxy is trusted.

A hostname entry works only if the API container can resolve it, and Docker resolves container names only on networks the API is attached to. Trust an edge proxy on a different Docker network by its IP or subnet. For example, for Caddy on a shared `proxy_net` in `172.18.0.0/16`:

```dotenv
NOJOIN_TRUSTED_PROXIES=127.0.0.1,::1,nginx,172.18.0.0/16
```

An entry that does not resolve, such as a bare `caddy` from another network, is dropped. The walk then stops at the proxy's own address, and every remote client shares one bucket for the per-IP limits on sign-in, invitations, `/setup` and MCP registration. If an entry still does not resolve two minutes after the API starts, the API logs a warning with the number of such entries. The wait is for the bundled proxy, which starts only once the API and the web app report healthy, so `nginx` cannot resolve while the API is starting.

#### Host-Run Edge Proxies (Tailscale Serve and Similar)

A proxy running on the host rather than in a container, such as Tailscale Serve, a system Nginx or Caddy, or an SSH tunnel, reaches the stack through the published loopback port. Docker's port publishing rewrites the source address, so the bundled proxy usually records the **Docker bridge gateway** of Nojoin's network as the peer, and every remote client again shares one rate-limit bucket.

Look up the gateway address:

```bash
docker inspect nojoin-nginx \
  --format '{{ range $name, $net := .NetworkSettings.Networks }}{{ $name }} {{ $net.Gateway }}{{ printf "\n" }}{{ end }}'
```

On a stock deployment that prints one line, for Nojoin's network. Trust that address, or its subnet:

```dotenv
NOJOIN_TRUSTED_PROXIES=127.0.0.1,::1,nginx,172.19.0.1
```

The subnet form (`172.19.0.0/16`) survives a new gateway address if the network is recreated, and the range holds only Nojoin's containers and the gateway. The bundled proxy's access log shows the address it records for a remote request:

```bash
docker compose logs --tail 20 nginx
```

If Nojoin sits behind an edge proxy, tunnel or other gateway, set this. Otherwise the limits on sign-in and the other limited requests count all your remote users as one client, so one person's failed sign-ins can hold up everyone's. List only your own proxies, because Nojoin believes the client address they pass on. It reads that address with or without a port, and counts each private IPv6 address, such as a Tailscale device's, by itself ([SECURITY.md](SECURITY.md#passwords-sign-in-and-rate-limits)).

## Image Trust and Supply Chain

Nojoin publishes `ghcr.io/valtora/nojoin-api`, `nojoin-worker`, `nojoin-worker-io` and `nojoin-frontend`. Each release is tagged with its version (`2.10.0`) and commit (`sha-<7 characters>`), and the rolling `major.minor` (`2.10`) and `latest` tags then move to it.

- **Pinned inputs:** Base images, including the BuildKit image that builds the release and the uv image that fetches the worker's Python, are pinned by `@sha256:` digest, and the release workflow's actions by commit SHA. uv checks that Python download against a checksum it carries. The api image installs its Python packages from a lock that names each one's version and hashes; the worker images resolve theirs when they are built. Dependabot proposes updates weekly. Each passes CI before merging, and reaches published images only in a new release.
- **FFmpeg:** The api and worker images carry an FFmpeg compiled from a pinned upstream release, not the distribution's package, with only the formats, codecs and filters Nojoin uses and no network protocols. The build checks the release's signature against FFmpeg's signing key, pinned by fingerprint, and its SHA-256, and fails on a mismatch. It is LGPL; the licence files are in `/usr/local/share/doc/ffmpeg` in each image. Leaving out the distribution package's Mesa, LLVM and video libraries makes the api image about 430 MB smaller and the worker images about 290 MB smaller ([DEVELOPMENT.md](DEVELOPMENT.md#the-ffmpeg-build)).
- **Checks before publishing:** Every image passes a Trivy vulnerability scan; the whole stack boots from `docker-compose.example.yml`, every service healthy or ready, with no process in any container running as root and no container mounting the Docker socket; and the worker-io image's Codex CLI is checked to offer no tools, before anything is pushed.
- **Signed images:** Every image is signed with keyless [cosign](https://github.com/sigstore/cosign), bound to the release workflow's GitHub identity for the release tag. The workflow runs only for a pushed `vX.Y.Z` tag, and signs an image only after checking that its revision label names the tag's commit. From 4.3.0 it also checks, before it signs anything, that this commit is on `main` with a passing CI gate.
- **Provenance and SBOM:** Every image carries BuildKit provenance and SBOM attestations. Images are built on the maintainer's release host, so the provenance records the source commit, build arguments and pinned bases, with no GitHub runner identity.

[ARCHITECTURE.md](ARCHITECTURE.md#release-model) describes the release pipeline.

### Verifying an Image Before Deploying

Verify the cosign signature, replacing the version as needed. Use cosign 3.0 or later: cosign 2 reports `no signatures found` for these images. A release image is signed by the release workflow running for that release's tag, so require that tag and the `push` that started the run:

```bash
cosign verify ghcr.io/valtora/nojoin-api:4.0.0 \
  --certificate-identity "https://github.com/Valtora/Nojoin/.github/workflows/release.yml@refs/tags/v4.0.0" \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com \
  --certificate-github-workflow-trigger push
```

For a rolling tag such as `latest`, accept any release tag:

```bash
cosign verify ghcr.io/valtora/nojoin-api:latest \
  --certificate-identity-regexp '^https://github\.com/Valtora/Nojoin/\.github/workflows/release\.yml@refs/tags/v[0-9]+\.[0-9]+\.[0-9]+$' \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com \
  --certificate-github-workflow-trigger push
```

The provenance and SBOM are BuildKit attestations in the image index, not cosign attestations, so read them with `docker buildx imagetools` rather than `cosign verify-attestation`:

```bash
docker buildx imagetools inspect ghcr.io/valtora/nojoin-api:latest --format '{{ json .Provenance }}'
docker buildx imagetools inspect ghcr.io/valtora/nojoin-api:latest --format '{{ json .SBOM }}'
```

Pin a deployment to the digest you verified (`ghcr.io/valtora/nojoin-api@sha256:...`) to run exactly that image.

## Updating a Deployment

[Back up](BACKUP_RESTORE.md) first. Then update your checkout, pull the new images, stop the stack and start it again:

```bash
git pull
docker compose pull
docker compose down
docker compose up -d
```

Stopping the stack before the new version starts keeps a worker from the old release off the migrated database. The release notes and **Settings > Updates** give the same steps.

`git pull` updates the bundled proxy's configuration in `nginx/`, which the images do not carry. It leaves your `docker-compose.yml` and `.env` alone, since they are your own untracked copies, so compare them with `docker-compose.example.yml` and `.env.example` when the release notes say a template changed. If you have edited a tracked file such as `nginx/nginx.conf`, `git pull` stops and names it: commit or stash the edit first.

The api runs database migrations when it starts. Check the release notes for breaking changes and [Upgrading and Migration](#upgrading-and-migration) for notes on your version, and make a short test recording afterwards.

If your `docker-compose.yml` has its own `build:` directives, run `docker compose build` in place of `pull`. Building needs Docker Engine 28 or later (BuildKit 0.20), for the Dockerfile syntax the api and worker images use. `worker-io` is built `FROM` the shared worker image through a named build context, `worker_base`, so Compose builds the base first and rebuilds `worker-io` when it changes. The example file points that context at the published `nojoin-worker:latest`. A full source build points it at `service:worker-gpu` and gives the worker services `build:` stanzas.

**Settings > Updates** shows the installed and latest published versions ([ADMIN.md](ADMIN.md#updates)). The installed version comes from build metadata in the API image, and a local source build falls back to `docs/VERSION`.

## Upgrading and Migration

### File Permissions

- **TLS key:** the api creates `data/tls/cert.key` with mode `600`, owned by uid 10001, which the bundled nginx also runs as. A certificate of your own goes in `data/tls` as `cert.crt` and `cert.key`, owned by that uid.
- **Data files:** Recordings, keys, logs, documents and configuration default to owner-only permissions, and a startup pass secures existing files under the data directory, skipping symbolic links. To match on the host, run `chmod -R 700 ./data`. If a host integration needs group or world read access, set `NOJOIN_UMASK`, for example `0022` or `0002`.

### Version Notes

These run on the first start after the upgrade and need no action unless a note says so.

#### Upgrading From Before 4.4.0

- **The working data of live transcription is cleared.** Every line live transcription replaced kept the words and timings it was decided from, about 20 MB for each hour recorded live, and nothing read them once the final transcript was there. Processing now clears them as it finishes, and Alembic revision `c4e7a1d95b30` clears them for the meetings already processed. No line, word, speaker or edit you can see changes, and a meeting whose processing failed or is waiting to run again keeps its data until a run succeeds. The api's first start took about 6 seconds longer with 155 meetings and under two minutes longer with 1,550, and an interrupted upgrade carries on where it stopped. If your library is larger or your disk slow, `docker compose up -d` may stop waiting and call the api unhealthy while it still works: wait until `docker compose ps` shows it healthy, then run the command again to start the web app. A downgrade cannot bring the data back, and earlier versions work without it.

  PostgreSQL reuses the freed space for new meetings but does not give it back to the disk by itself. To shrink the database once, after the upgrade, stop everything that uses it and rewrite the table. It needs as much free disk as the table takes afterwards, and took about a second in a library of 155 meetings, where it brought the table from 500 MB to 75 MB. Use your own user and database names if you changed `POSTGRES_USER` or `POSTGRES_DB`:

  ```bash
  docker compose stop api worker-gpu worker-cpu worker-io worker-parse
  docker compose exec db vacuumdb -U postgres --full --table=transcript_utterances nojoin
  docker compose up -d
  ```
- **Health checks cost less.** The api's check no longer starts Python, and `db`, `redis` and `nginx` are checked less often once they are healthy, which about halves what an idle Nojoin uses of the CPU. Your own `docker-compose.yml` keeps the old checks, and nothing breaks without the new ones. To take them, copy the `healthcheck` blocks of `db`, `redis`, `api` and `nginx` from `docker-compose.example.yml`.
- **nginx compresses the API's JSON.** The change arrives in `nginx/nginx.conf` with `git pull`, and the usual upgrade commands restart nginx with it. If you keep your own `nginx.conf`, everything works as before without it, and long meetings open more slowly over a slow connection. To add it, copy the `gzip` lines and the `gzip off` location from `location /api/`, and keep that location above the upload ones ([Compression](#compression)).

#### Upgrading From Before 4.3.0

An install that keeps its old `docker-compose.yml` and `.env` works as before. The new request limits arrive with `git pull`, and the other changes need an edit by hand:

1. **nginx.** `git pull` brings `nginx/nginx.conf` and the new `nginx/upload.conf`, and the usual upgrade commands restart nginx with them. If you keep your own `nginx.conf`, copy both files or carry the changes over. Without `git`, copy both files from the release into `nginx/`. If you pull under a strict umask, make them readable as [Data Directory Ownership](#data-directory-ownership) shows.
2. **`docker-compose.yml`: the database network.** Add the network at the end of the file, under the existing `networks:`:

   ```yaml
   networks:
     nojoin_net:
       driver: bridge
     data_net:
       driver: bridge
       internal: true
   ```

   Then change the `networks:` list of `db` and `redis` from `nojoin_net` to `data_net`, and add `- data_net` below `- nojoin_net` in the shared `x-worker-base` block and in `api`. Leave `frontend` and `nginx` as they are. A port you published on `db` or `redis` stops working, and a container of your own that uses either must join `data_net` ([Container Privileges](#container-privileges)).
3. **`docker-compose.yml`: nginx's memory.** Under `nginx`, change `tmpfs: [/tmp]` to `tmpfs: ["/tmp:size=256m"]`.
4. **`docker-compose.yml`: `worker-parse`.** Copy the `x-parse-environment` block and the whole `worker-parse` service from `docker-compose.example.yml`, and carry over anything you had changed in that service. `worker-parse` no longer reads the shared environment blocks, so if you added a variable there that reading documents needs, such as a proxy or certificate setting or `FASTEMBED_CACHE_PATH`, add it to `x-parse-environment` too. If your file has `build:` directives, keep your own `image:` and `build:` lines.
5. **`.env`.** Change nothing. In particular, do not clear `DATA_ENCRYPTION_KEY`, although `.env.example` now leaves it empty ([DATA_ENCRYPTION_KEY Guidance](#data_encryption_key-guidance)).
6. Run `docker compose config -q` to check the file, then `docker compose up -d`. To see the separation at work, `docker compose exec nginx nc -z -w 2 db 5432` should fail and `docker compose exec worker-parse ls /app/data/backups` should list nothing.

#### Upgrading From Before 4.0.0

- **No root and no Docker socket (#1113).** The api and worker images run as uid 10001 from their first process, where they started as root and switched to uid 1000; nginx, PostgreSQL and Redis run as unprivileged users too, and the socket proxy is gone, because the log viewer now reads log files ([Container Privileges](#container-privileges), [Service Logs](#service-logs)). nginx listens on 8080 and 8443 inside its container; the host ports stay 14141 and 14443, but a proxy that reaches `nojoin-nginx` on Docker's network must move to the new ports. The bundled nginx's certificate moves from `nginx/` to `data/tls/`, which the api fills on its first start if it is empty. An existing install needs, once, with the stack stopped and in the directory that holds `docker-compose.yml`:
  1. `git pull`, for the new `nginx/nginx.conf` and `docker/init-ssl.sh`. Under a strict umask, make them readable to nginx's uid as [Data Directory Ownership](#data-directory-ownership) shows.
  2. To keep your certificate, and the browser exceptions made for it: `mkdir -p data/tls && sudo mv nginx/cert.crt nginx/cert.key data/tls/`.
  3. `sudo chown -R 10001:10001 data`.
  4. The changes to `docker-compose.yml` that the release notes give as a diff, then `docker compose pull`.
  5. `docker compose run --rm --no-deps --user root --cap-add CHOWN --cap-add DAC_OVERRIDE --entrypoint chown worker-cpu -R 10001:10001 /home/appuser/.cache`, which runs once as root to give the `model_cache` volume to uid 10001.
  6. `docker compose run --rm --no-deps --user root --cap-add CHOWN --cap-add DAC_OVERRIDE --entrypoint chown redis -R redis:redis /data`, which runs once as root to give the `redis_data` volume to Redis' own user. Redis ran as root until now and wrote `dump.rdb` readable by root alone, so without this it stops on the file.
  7. `docker compose up -d`. The PostgreSQL volume needs nothing: PostgreSQL already ran as its image's own user.

  Until then a container that cannot use its directory or volume stops and names the command it needs ([Data Directory Ownership](#data-directory-ownership)).
- **Transcription endpoint (#1086, #1150, #1143).** An administrator can send final transcripts, live captions or both to OVHcloud AI Endpoints, Cloudflare Workers AI or another OpenAI-compatible speech-to-text service ([Transcription Endpoint](ADMIN.md#transcription-endpoint)). Both switches are off by default and an upgrade changes nothing. Each provider reads its own key, so to use one, add its line to the shared `x-shared-app-environment` block of your `docker-compose.yml`, as `docker-compose.example.yml` has them: `OVH_AI_ENDPOINTS_TOKEN: ${OVH_AI_ENDPOINTS_TOKEN:-}`, `CF_WORKERS_AI_TOKEN: ${CF_WORKERS_AI_TOKEN:-}` or `TRANSCRIPTION_ENDPOINT_API_KEY: ${TRANSCRIPTION_ENDPOINT_API_KEY:-}`. Then set the key in `.env` and run `docker compose up -d`.
- **Idle restart and autoscaling lanes (#1054).** `worker-gpu` now restarts itself in place 15 minutes after its last task, never while a capture is recording or paused, to hand back the memory its process keeps ([Idle Worker Restart](#idle-worker-restart)). An existing `docker-compose.yml` gets this without a change; to set `NOJOIN_WORKER_IDLE_RECYCLE_MINUTES`, or `0` to turn it off, add the variable to `worker-gpu` as that section shows. The example's `worker-cpu`, `worker-io` and `worker-parse` now autoscale from one child and replace a child that has used more than 400,000 KiB, while an existing `docker-compose.yml` keeps its fixed pools until you copy those commands ([Worker Child Recycling](#worker-child-recycling)).
- **Each user accepts the terms of use (#1004).** Alembic revision `ed5d42732014` adds the nullable `users.legal_accepted_at`, a naive UTC timestamp like the schema's others, with no backfill. From the upgrade, every account except the setup account is shown the terms of use once, at its next page load, and the API refuses it a new capture or import until it accepts ([SECURITY.md](SECURITY.md#terms-of-use-acceptance)). A capture or import already under way finishes normally. The setup account is not asked again and keeps an empty date, since none was recorded when it accepted during setup. A downgrade drops the column and every recorded acceptance. A newer worker fails on the missing column until the API has migrated, so upgrade the API and the workers together.
- **Notes progress and Cancel (#939).** Alembic revisions `e3c9a7b15d42` and `f1a6c9d2e743` add the nullable `transcripts.notes_progress`, the step a long meeting's notes are on, and `transcripts.notes_run_id`, which fences every write a notes run makes. The second ends any notes run still marked generating: a meeting with notes keeps them and reads as completed, one without reads as pending, and both offer **Generate Notes** again. A notes task queued before the upgrade exits without writing, so restart the workers with the API, as the upgrade commands do. A downgrade drops both columns.

#### Upgrading From Before 3.1.0

- **Live speaker name suggestions (#803).** A new per-user setting, `suggest_live_speaker_names`, on by default, shown as **Suggest speaker names during a meeting** under **Settings > Notes and live assistance** ([USAGE.md](USAGE.md#live-transcription)). From the first capture after the upgrade, Nojoin checks unnamed live speakers for a self-introduction and, with an AI provider set up, sends recent transcript lines to it whether Meeting Edge is on or off. A user who does not want that turns the setting off before recording.
- **Reply starts and the brief-speaker check (#922).** A new install-wide key, `sentence_start_correction` in `data/config.json`, `true` by default, has no setting on the page ([ADMIN.md](ADMIN.md#transcription)). On, processing and live Nemotron labels move the first words of a reply that the speaker model gave to the previous speaker to the person replying. A new per-user setting, `phantom_filter_off`, empty by default, shows as **Check speakers heard only briefly**, ticked while it is empty or `false`; unticking it stores `true` and skips the check ([USAGE.md](USAGE.md#tuning-speech-detection-and-speaker-separation)). A speaker the check folds into another now keeps their words. Reprocess a recording to apply both to it.
- **Muting for transcription is no longer a setting (#961).** **Mute non-speech for transcription** (`vad_mute_transcription`) is retired and fixed at its default: with voice activity detection on, transcription always hears what it kept plus what speaker separation heard as speech. Anyone who had turned it off gets the default from the next recording processed or reprocessed. To have transcription hear the whole recording again, turn off **Voice activity detection** under **Settings > Recording > Advanced**. A stored value is ignored, dropped from a user's settings on their next save, and dropped from `config.json` like any key it no longer reads. An older settings page that still sends it is ignored. **Mute non-speech for speaker separation** kept its key, `vad_mute_diarization`, and its default, off, as **Faster speaker separation**, until #1211 retired it in the same way: speaker separation always hears the whole recording.
- **Settings renamed (#961).** **Live word settling** is now **Refine live words**, with **Off**, **On with a GPU** (`auto`) and **On, also without a GPU (heavy)** (`always`), and its two timing values sit under **Fine-tune**. The tuning rows **Word length cap**, **Phantom speaker filter** and **Single-word flip smoothing** are now **Longest word (Parakeet only)**, **Speakers heard only briefly** and **Stray one-word speaker changes**. No key, value or default changes.
- **Ollama thinking (#937).** New install-wide keys `ollama_think` and `secondary_ollama_think`, `false` by default, set as **Thinking** on the default and fallback provider cards in **Settings > AI providers** ([ADMIN.md](ADMIN.md#ai-providers)), with no environment variable. Ollama makes every model that can think do so unless told not to, so from the upgrade a thinking model answers without reasoning until an administrator turns **Thinking** on.
- **Model files checked again (#868, #896).** The worker moves to Transformers 5.21.0, and the Nemotron and forced aligner asset manifests no longer name a Transformers version, so a copy prepared on 3.0.0 no longer matches its manifest. On the first start the API queues a repair that hashes the unchanged files again and downloads nothing.
- **Beat schedule kept in a JSON file (#917).** Celery Beat on `worker-io` now keeps its schedule in `data/celerybeat-schedule.json`. It used to be a Berkeley DB file, `data/celerybeat-schedule.db`, which a `worker-io` killed at the end of `docker stop`'s grace period could leave unreadable; beat then deleted it and every periodic job waited a full interval again. The first start carries each job's last run over from the old file and deletes it. If the old file is unreadable, every interval starts again this once, and the `worker-io` log says so. The `-s /app/data/celerybeat-schedule` argument in `docker-compose.yml` stays as it is. A downgrade ignores the JSON file and starts a new schedule.
- **Chosen meeting names (#889).** Alembic revision `bb518dd1f469` adds `recordings.title_user_edited`, `false` by default and set by a rename or a name given at import or capture start; processing writes the AI title over a recording's name only while it is false. Nothing recorded which existing names were chosen, so the revision sets it on every recording whose name is not a default one such as `Monday 2nd Nov, Morning Meeting`. A meeting renamed before the upgrade then keeps its name through a reprocess, at the cost of an older AI title staying where a reprocess would have written a new one. Restoring an archive from an earlier release applies the same rule. A downgrade drops the column, and 3.0.0 writes the AI title over every name again.

#### Upgrading From Before 3.0.0

- **Live word settling (#735).** Alembic revision `f2a6e1d9c735` adds `transcripts.change_sequence`, `0` by default, which a finished recording's page checks every 15 s, while its tab is visible, to notice edits made elsewhere, and the nullable `transcripts.settling_state`, with no backfill: existing recordings keep their usual behaviour. A downgrade drops both. A newer worker fails on the missing columns until the API has migrated, so upgrade the API and the workers together.
- **Settling on by default on GPU (#735).** New `live_text_settling` (`off`, `auto` or `always`), `live_text_settling_k` (3) and `live_text_settling_window_s` (10) keys in `data/config.json` ([ADMIN.md](ADMIN.md#transcription)). An installation without a stored mode inherits `auto`, so from the next capture a CUDA worker settles live words, and a CPU worker keeps whole-line live transcription. A stored `off` stays off. `always` settles on a CPU worker too, decoding the recent audio again at every step, which needs a lot of CPU and RAM.
- **Transcript lines (#735).** Final transcript lines now split at about 30 s rather than 10 s, and the `live_max_segment_s` default rises from 20 to 30 s. Lines by different speakers that overlap stay separate lines, each with its own words, instead of joining the first speaker's line. The new `line_break_pause_s` tuning setting (default 1 s, range 0.5 to 5 s) replaces the fixed 1 s pause that started a new line in diarised transcripts and limited short-segment folding, so at its default nothing changes there. Reprocess a recording to apply these changes to it.
- **An empty `LLM_PROVIDER` follows a single key (#724).** With `LLM_PROVIDER` empty and exactly one of `GEMINI_API_KEY`, `OPENAI_API_KEY` and `ANTHROPIC_API_KEY` set, the api and workers now use that key's provider. Until now they used `gemini`, so an install with only an OpenAI or Anthropic key sent every AI request to Gemini with no key, and each one failed. Such an install changes provider on the first start: choose a model for it in **Settings > AI providers** if the page reads **No model selected**. An install with no key, with a Gemini key alone or with several keys keeps `gemini`, and a set `LLM_PROVIDER` still decides. The rule needs the variable to reach the containers empty. A `docker-compose.yml` copied from an earlier example passes `${LLM_PROVIDER:-gemini}`, which turns an empty `LLM_PROVIDER=` into `gemini`, so on such an install set `LLM_PROVIDER` to the provider you want, or change that line to `${LLM_PROVIDER:-}` (#477, below).
- **Companion pairing tables on a new install (#724).** Alembic revision `4a8e2f5b6c71` now drops `companion_pairings` and `companion_pairing_requests` without `NOJOIN_ALLOW_COMPANION_DROP` when both are empty, as they are on every new install, and no longer logs `Skipping companion table drop` there. An install that has already run the revision keeps the tables it had, which nothing reads.
- **Removing a note's file (#734).** Alembic revision `7bb9c74f9946` adds `timeline_notes.file_removed`, `false` by default, set when a note's file is removed and the note kept, so a late upload cannot bring the file back. A downgrade drops it, and with it that fence. A newer worker fails on the missing column until the API has migrated, so upgrade the API and the workers together.
- **Files on notes (#653).** Alembic revision `c4d81e6a2f90` adds `documents.note_id`, unique, a foreign key to `timeline_notes` with `ON DELETE CASCADE`, and `documents.use_in_notes`, `false` by default. Every existing row keeps `note_id` empty, so attached documents behave as before. A downgrade drops both columns, and files on notes stay on their meetings as ordinary documents, read by every notes run from then on. A newer worker fails on the missing columns until the API has migrated, so upgrade the API and the workers together.
- **Speaker names with sources (#487).** Alembic revision `0f3b502561a6` adds the table `speaker_name_events` and the nullable column `recording_speakers.name_source`, with no backfill: names given before the upgrade show as they did, with no "?", and their links to People still teach voiceprints. A downgrade drops both, and backups leave the table out ([BACKUP_RESTORE.md](BACKUP_RESTORE.md#what-is-not-included)). Every user starts with `voiceprint_learning` at `confirmed` and `confirm_suggested_names` off, so from the first run after the upgrade, a suggested name waits for **Confirm** and only confirmed names update a person's voiceprint ([USAGE.md](USAGE.md#speaker-management)). A newer worker fails on the missing column until the API has migrated, so upgrade the API and the workers together.
- **Language detection notice (#671).** Alembic revision `b13e4912f23a` adds the nullable column `transcripts.language_detection`, with no backfill, so recordings processed earlier never show the notice. A downgrade drops it. With Whisper and VAD on, every run now detects a language, also when one is set: one more `detect_language` call per recording, about 0.14 s on a GPU and a few seconds on a CPU. As with the next note, upgrade the API and the workers together.
- **A language per recording (#671).** Alembic revision `76243f67da02` adds the nullable column `recordings.transcription_language`, with no backfill: every existing recording follows its owner's transcription language as before. A downgrade drops it. A newer worker fails on the missing column until the API has migrated, so upgrade the API and the workers together.
- **Each tag held once on a meeting (#592).** Alembic revision `fb5a849e7f5b` deletes every repeated link between a meeting and a recording tag, keeping the oldest, then adds the unique constraint `unique_recording_tag` on `recording_tags (recording_id, tag_id)`. The api log gives the number of links deleted. A downgrade drops the constraint and leaves the deleted links deleted.
- **Each tag name held once per user (#578).** Alembic revision `edb5059e5d68` merges each user's repeated recording tag or people tag names, compared exactly, into the oldest tag of that name. The other copies' meetings, tasks, people and sub-tags move to it and the copies are deleted. The oldest tag keeps its colour and its place, unless it sits beneath one of the copies, when it takes that copy's place. The revision then adds a unique index on `(user_id, name)` to `tags` and `p_tags`. The api log lists the merged ids, never names. A downgrade drops the indexes and leaves the tags merged.
- **Live speaker labels (#487).** A new `live_speaker_labels` key in `data/config.json`, `auto` by default ([Live Speaker Labels](#live-speaker-labels)). `requirements/worker.txt` now pins scipy, which the worker image already carried.
- **Your notes became timeline notes (#494).** Alembic revision `63005cac6492` turns each non-blank `transcripts.user_notes` into a head note authored by the recording's owner and drops the column. A downgrade folds every note back into that column in timeline order, losing each note's kind, time, quote and author. The `/transcripts/{recording_id}/user-notes` routes are removed; clients use `/transcripts/{recording_id}/timeline-notes` ([Timeline Notes](ARCHITECTURE.md#timeline-notes)). MCP `get_meeting_notes` returns a `timeline_notes` list in place of `user_notes`, and `append_meeting_notes` adds one tail note per call and returns it as `note`. Backups are written in format 3, which earlier releases refuse; restoring an older archive turns its notes into a head note, as the migration does. Stop the stack before upgrading, as in [Updating a Deployment](#updating-a-deployment): a worker from an earlier release still reads the dropped column.
- **Bundled proxy sends HSTS (#493).** `nginx/nginx.conf` now sends `Strict-Transport-Security` on every HTTPS response ([HSTS and Other Security Headers](#hsts-and-other-security-headers)). On app pages it no longer adds a CSP and other security headers alongside the web app's own, so each header arrives once. The effective policy is unchanged. The new configuration reaches an existing install only through the `git pull` step in [Updating a Deployment](#updating-a-deployment).
- **Parakeet word length capped, word end padding retired (#473).** A Parakeet word now ends at the earliest of the next word's start, its window's end and its start plus `asr_word_length_cap_s` (default 0.4 s, range 0.2 to 0.45). The retired `asr_word_end_padding_s` (default 0.2) set how long a word lasted before a long pause. It is not converted, because the same number means something else as a cap. A stored value is ignored, dropped from a user's settings on their next save, and dropped from `config.json` when an administrator next saves an install-wide setting. An older settings page that still sends it is ignored. Anyone who had set it gets the new default until they set the cap. Reprocess a recording to apply the change to it.
- **Voiceprints measured on extraction (#498).** Migration `7c3e5a91d2f4` adds the nullable column `recording_speakers.embedding_speech_seconds`, with no backfill; a downgrade drops it. The voiceprint dialog's extract actions, recalibration and person split now call `extract_measured_embedding_task`, which an older worker fails with `NotRegistered`, and a newer worker fails on the missing column until the API has migrated, so upgrade the API and the workers together. Voiceprints extracted earlier have no speech figure and work as before until they are extracted again ([USAGE.md](USAGE.md#when-a-voiceprint-is-not-saved)).
- **Drift guard refusals remembered (#499).** Migration `7ff0bbdadad8` adds the table `recording_speaker_drift_refusals`, one row for each person the guard refused a recording speaker for, so a rebuild of a person's voiceprint leaves out a speaker the guard refused for them. It starts empty, since earlier refusals were never recorded. Deleting the speaker or the person deletes its rows, backups carry them, and a downgrade drops the table. As with the note above, a newer worker fails on the missing table until the API has migrated.
- **`LLM_PROVIDER` reaches the containers empty (#477).** `docker-compose.example.yml` passes `LLM_PROVIDER` as `${LLM_PROVIDER:-}` in place of `${LLM_PROVIDER:-gemini}`, so the setup wizard can report that no AI provider is configured. Nojoin reads an empty value as `gemini`, ahead of any provider in `data/config.json`, as the old default did, unless exactly one provider key is set (#724, above). Without such a key the api and the workers keep the same provider with either line, and an existing `docker-compose.yml` needs no change. `.env.example` also moves the comment off its `LLM_PROVIDER=` line, because Compose read `LLM_PROVIDER= #One of: gemini, openai, anthropic, ollama` as the provider's name, and every call to the default provider failed. A `.env` that still has that line is now read as an empty `LLM_PROVIDER`, as the next note describes.
- **Comments in `.env` no longer reach the containers as values (#520).** Compose reads `KEY= # note` as the value `# note`, and `.env.example` had eight more lines of that shape: `NOJOIN_TELEMETRY_ENABLED`, `BACKUP_EXPORT_DIR`, `NOJOIN_UMASK`, `NOJOIN_STALL_WATCHDOG_ENABLED`, `HF_TOKEN`, `OLLAMA_CONTEXT_WINDOW`, `SECONDARY_LLM_PROVIDER` and `SECONDARY_OLLAMA_CONTEXT_WINDOW`. The template now keeps every comment on its own line. A `.env` copied from an earlier one keeps the old lines, so Nojoin reads a value of any of these variables or `LLM_PROVIDER` that starts with `#` as empty, and the api and each worker log `Reading <variables> as empty` once as they start. Before this, `BACKUP_EXPORT_DIR` sent exports to a directory inside the worker container, which the API could not serve and which was lost when the container was recreated, so export again any archive you still need. `HF_TOKEN` also showed as set in **Settings**, and `SECONDARY_LLM_PROVIDER` named no provider, so the fallback never ran. To clear the warning, move each comment in `.env` to its own line or delete it, then run `docker compose up -d`.
- **Stall detection settings reach the API (#476).** `docker-compose.example.yml` now passes the four `NOJOIN_STALL_WATCHDOG_*` variables to `api`. A `docker-compose.yml` copied from an earlier example does not, so a value set in `.env` has no effect until you copy those four lines into its `api` service's `environment:` block ([Stall Detection](#stall-detection)).
- **Storage hygiene (#516).** The daily cleanup now logs the document, audio and proxy files that no row names, and removes them only when `NOJOIN_STORAGE_HYGIENE` is `delete` ([Storage Hygiene](#storage-hygiene)). A `docker-compose.yml` copied from an earlier example does not pass the variable, so a value set in `.env` has no effect until you add `NOJOIN_STORAGE_HYGIENE: ${NOJOIN_STORAGE_HYGIENE:-}` to its `x-shared-app-environment` block. The CLI needs no change.

#### Upgrading From Before 2.10.0

- **ASR window result ledger removed.** Alembic revision `3b804f4435a1` drops the `recording_asr_window_results` table, an unread log of transcription attempts that no transcript, utterance, speaker or backup refers to. A downgrade recreates it empty. The `enable_asr_window_result_ledger` setting and the `ENABLE_ASR_WINDOW_RESULT_LEDGER` variable are ignored. Stop the stack before upgrading, as in [Updating a Deployment](#updating-a-deployment): a worker from an earlier release still running after the migration fails every final pass.
- **Parakeet windows shortened, GPU transcription window retired (#445).** Parakeet transcribes in windows of at most 30 seconds on every host, and loads fp32 on a CPU too ([GPU Acceleration](#gpu-acceleration)). A CPU host running Parakeet downloads the fp32 weights, about 2.5 GB, on the first start. The int8 files, about 0.7 GB, stay beside them until you delete **Parakeet int8 files** in **Model downloads** under **Settings > AI providers > Advanced**. The `gpu_asr_window_s` setting is retired: a stored value is ignored and dropped from `config.json` on the next save. Reprocess a recording to transcribe it with the shorter windows.
- **fp32 ASR weights downloaded again (#448).** huggingface_hub 1.32 and later can store a model's fp32 graph and its external weights in different directories, which ONNX Runtime 1.31 (Nojoin 2.8.0 and later) refuses to load. The worker now sets `HF_HUB_DISABLE_SHARED_BLOBS=1`. A copy already in the shared store shows as not downloaded, and startup preparation deletes it and downloads it again: about 2.5 GB for Parakeet. A repo directory that is a link elsewhere is not deleted. The worker log says so, and you remove it by hand.

#### Upgrading From Before 2.6.0

- **Transcription engine made install-wide.** The engine (`transcription_backend`) and its model (`whisper_model_size`, `parakeet_model`) live in `data/config.json` and apply to every user. On the first start, the API copies the owner's choice into `config.json` and removes it from the owner's account, with Parakeet in place of Canary, which has since been removed. An owner value equal to the shipped default does not replace a different value already in `config.json`, and choices stored on other accounts are ignored. The api log names every value carried, kept or rejected. If `config.json` cannot be written, the next start tries again.

#### Upgrading From Before 2.3.0

- **Search index rebuilt (destructive).** The search and meeting chat embedding model changed from `all-MiniLM-L6-v2` to `jina-embeddings-v2-small-en`. The migration widens `context_chunks.embedding` from 384 to 512 dimensions and deletes every row, so search and meeting chat return nothing until the index is rebuilt. Take a database backup first. Downgrading is equally destructive.

  Periodic tasks re-index transcripts and AI notes a few at a time. Documents wait for this command. Each call queues up to 50 recordings that hold a parsed document without current vectors, whatever their transcript and notes already hold. Each rebuild re-embeds every document of its recording and queues its transcript too. A recording stays on the list until its rebuild has run, so a call made before then queues it again: wait for the queue to empty between calls, and run it until it reports zero:

  ```bash
  docker compose exec worker-parse \
    celery -A backend.celery_app.celery_app call \
    backend.worker.tasks.rebuild_text_embeddings_task
  ```

  Re-indexing runs locally and costs nothing. Documents parsed before 2.3.0 have no stored pages, so they are re-parsed structurally, never visually, and spend no AI provider quota. Use **Parse again** on a document to run visual analysis on it. The new model, about 120 MB, downloads the first time a worker embeds anything, so on an air-gapped host the rebuild fails until the model cache holds it.

#### Upgrading From 1.x

- **Shared /tmp volume.** Deployments created before 2.0.0 mounted a `backup_temp` volume at `/tmp` in the api and workers. Nothing uses it now and it holds nothing durable, so remove it. An export in flight during the upgrade is lost.

  ```bash
  docker compose down
  docker volume rm nojoin_backup_temp
  docker compose up -d
  ```

- **Recordings bind mount.** Remove any `./data/recordings:/app/recordings` bind left in a compose file derived from an older example. Nothing reads it, and Docker can recreate the recordings directory owned by root through it.

## Related Docs

- [GETTING_STARTED.md](GETTING_STARTED.md)
- [CAPTURE.md](CAPTURE.md)
- [CALENDAR.md](CALENDAR.md)
- [ADMIN.md](ADMIN.md)
- [SECURITY.md](SECURITY.md)
- [BACKUP_RESTORE.md](BACKUP_RESTORE.md)
- [DEVELOPMENT.md](DEVELOPMENT.md)
