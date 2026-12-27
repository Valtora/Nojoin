"""``python -m backend.live_gpu``: the live process. Started by ``worker``."""

import sys

from backend.live_gpu.watcher import main

if __name__ == "__main__":
    main(sys.argv[1:])
