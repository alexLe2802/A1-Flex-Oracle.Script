import pathlib
import signal
import subprocess
import sys
import time

SCRIPT_DIR = pathlib.Path(__file__).resolve().parent
WORKERS = [
    SCRIPT_DIR / "run_4c24g200g.py",
    SCRIPT_DIR / "run_2c12g50g.py",
    SCRIPT_DIR / "run_3c6g50g.py",
]


def main() -> None:
    lock_file = SCRIPT_DIR / "winner.lock"
    if lock_file.exists():
        print(
            f"[ERROR] {lock_file.name} already exists from a previous successful run. "
            "Delete it before starting a new run."
        )
        sys.exit(1)

    procs: list[subprocess.Popen] = []

    def shutdown(signum=None, frame=None):
        for p in procs:
            if p.poll() is None:
                p.terminate()
        sys.exit(0)

    signal.signal(signal.SIGINT, shutdown)
    signal.signal(signal.SIGTERM, shutdown)

    print("Starting 3 staggered A1.Flex workers (4C/24G/200G, 2C/12G/50G, 3C/6G/50G)...")
    for script in WORKERS:
        procs.append(subprocess.Popen([sys.executable, "-u", str(script)]))

    try:
        while True:
            alive = [p for p in procs if p.poll() is None]
            if not alive:
                break
            time.sleep(2)
    except KeyboardInterrupt:
        shutdown()

    print("All workers have exited.")


if __name__ == "__main__":
    main()
