"""容器内探针只读取调度进程的本机进度。"""

from pathlib import Path
from tempfile import gettempdir
from time import monotonic

HEARTBEAT = Path(gettempdir()) / "makb-worker.heartbeat"
MAX_AGE = 15.0


def pulse() -> None:
    if not HEARTBEAT.parent.is_dir():
        return
    staging = HEARTBEAT.with_suffix(".pending")
    staging.write_text(str(monotonic()), encoding="ascii")
    staging.replace(HEARTBEAT)


def healthy() -> bool:
    try:
        age = monotonic() - float(HEARTBEAT.read_text(encoding="ascii"))
        return 0 <= age <= MAX_AGE
    except (OSError, ValueError):
        return False


if __name__ == "__main__":
    raise SystemExit(0 if healthy() else 1)
