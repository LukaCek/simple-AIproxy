"""Local Docker liveness hint, independent of model readiness and networking."""
import math
import os
import time
from pathlib import Path
from compute_worker_snapshot import read_snapshot, STATUS_FILE


def healthy(data: Path, *, now=None) -> bool:
    snapshot = read_snapshot(data / STATUS_FILE)
    if snapshot is None:
        return False
    updated = snapshot.get("updated_at")
    return (type(updated) in (int, float) and math.isfinite(updated)
            and 0 <= (time.time() if now is None else now) - updated <= 120)


if __name__ == "__main__":
    raise SystemExit(0 if healthy(Path(os.getenv("WORKER_DATA_DIR", "/data"))) else 1)
