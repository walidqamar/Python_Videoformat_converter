import os
import sys
import time
import queue
import shutil
import subprocess
from pathlib import Path
from threading import Thread, Event

# Optional dependency (for development). Will be bundled into EXE with PyInstaller.
from watchdog.observers import Observer
from watchdog.events import FileSystemEventHandler

# ===================== CONFIG =====================
WATCH_DIR = r"D:\Recordings"     # <-- change
RECURSIVE = True

OUTPUT_DIR = None               # None => same folder as input
OVERWRITE = False               # True => re-create mp4 even if exists
DELETE_SOURCE = False           # True => delete .webm after successful convert

STABLE_SECONDS = 2.0            # file size must stay unchanged for this long
STABLE_TIMEOUT = 10 * 60        # max seconds to wait for file to finish writing

FFMPEG_RELATIVE = r"ffmpeg\ffmpeg.exe"  # expected near the EXE/script

# Encoding preset: fast + widely playable (Android/VLC/etc.)
FFMPEG_ARGS = [
    "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
    "-c:a", "aac", "-b:a", "128k",
    "-movflags", "+faststart"
]
# ==================================================


def is_frozen():
    return getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS")


def app_base_dir() -> Path:
    # When running as EXE (PyInstaller), sys.executable is the EXE path.
    if is_frozen():
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def find_ffmpeg() -> str:
    # 1) Env override
    env = os.environ.get("FFMPEG_PATH")
    if env and Path(env).exists():
        return env

    # 2) Portable next to app
    p = app_base_dir() / FFMPEG_RELATIVE
    if p.exists():
        return str(p)

    # 3) Fallback to PATH
    which = shutil.which("ffmpeg")
    if which:
        return which

    raise FileNotFoundError(
        f"ffmpeg not found. Put it at: {p} or set FFMPEG_PATH or add ffmpeg to PATH."
    )


def wait_until_stable(path: Path, stable_seconds: float, timeout_s: int) -> bool:
    """Return True when file stops growing for stable_seconds."""
    start = time.time()
    last_size = -1
    last_change = time.time()

    while True:
        if not path.exists():
            return False

        size = path.stat().st_size
        if size != last_size:
            last_size = size
            last_change = time.time()

        if (time.time() - last_change) >= stable_seconds and size > 0:
            return True

        if (time.time() - start) >= timeout_s:
            return False

        time.sleep(0.25)


def mp4_output_path(src: Path) -> Path:
    out_dir = Path(OUTPUT_DIR) if OUTPUT_DIR else src.parent
    out_dir.mkdir(parents=True, exist_ok=True)
    return out_dir / (src.stem + ".mp4")


def convert_one(ffmpeg: str, src: Path) -> bool:
    dst = mp4_output_path(src)
    if dst.exists() and not OVERWRITE:
        print(f"[SKIP] MP4 exists: {dst}")
        return True

    # temp output for atomic replace
    tmp = dst.with_suffix(".mp4.tmp")

    cmd = [ffmpeg, "-y" if OVERWRITE else "-n",
           "-hide_banner", "-loglevel", "error",
           "-i", str(src),
           "-map", "0:v:0", "-map", "0:a?",  # audio optional
           *FFMPEG_ARGS,
           str(tmp)]

    print(f"[RUN ] {src.name} -> {dst.name}")
    try:
        r = subprocess.run(cmd, capture_output=True, text=True)
        if r.returncode != 0:
            print(f"[ERR ] ffmpeg failed for {src}: {r.stderr.strip()}")
            if tmp.exists():
                tmp.unlink(missing_ok=True)
            return False

        # Replace final
        if dst.exists() and OVERWRITE:
            dst.unlink(missing_ok=True)
        tmp.replace(dst)

        print(f"[OK  ] {dst}")
        if DELETE_SOURCE:
            src.unlink(missing_ok=True)
        return True

    except Exception as e:
        print(f"[ERR ] Exception converting {src}: {e}")
        if tmp.exists():
            tmp.unlink(missing_ok=True)
        return False


class WebmHandler(FileSystemEventHandler):
    def __init__(self, q: queue.Queue):
        self.q = q

    def on_created(self, event):
        if event.is_directory:
            return
        p = Path(event.src_path)
        if p.suffix.lower() == ".webm":
            self.q.put(p)

    def on_moved(self, event):
        if event.is_directory:
            return
        p = Path(event.dest_path)
        if p.suffix.lower() == ".webm":
            self.q.put(p)


def scan_existing(q: queue.Queue, root: Path):
    pattern = "**/*.webm" if RECURSIVE else "*.webm"
    for p in root.glob(pattern):
        q.put(p)


def worker_loop(ffmpeg: str, q: queue.Queue, stop_evt: Event):
    in_progress = set()

    while not stop_evt.is_set():
        try:
            src = q.get(timeout=0.5)
        except queue.Empty:
            continue

        src = Path(src)
        key = str(src.resolve()).lower()

        if key in in_progress:
            q.task_done()
            continue
        in_progress.add(key)

        try:
            # file might still be writing
            stable = wait_until_stable(src, STABLE_SECONDS, STABLE_TIMEOUT)
            if not stable:
                print(f"[WARN] Not stable / timeout: {src}")
                continue

            convert_one(ffmpeg, src)

        finally:
            in_progress.discard(key)
            q.task_done()


def main():
    ffmpeg = find_ffmpeg()
    watch_root = Path(WATCH_DIR).resolve()
    if not watch_root.exists():
        raise FileNotFoundError(f"WATCH_DIR does not exist: {watch_root}")

    print("========================================")
    print(" WebM -> MP4 Watcher (Python)")
    print(f" Watch : {watch_root} (recursive={RECURSIVE})")
    print(f" ffmpeg: {ffmpeg}")
    print("========================================")

    q = queue.Queue()
    stop_evt = Event()

    # Initial scan
    scan_existing(q, watch_root)

    # Worker thread
    t = Thread(target=worker_loop, args=(ffmpeg, q, stop_evt), daemon=True)
    t.start()

    # Watchdog observer
    handler = WebmHandler(q)
    obs = Observer()
    obs.schedule(handler, str(watch_root), recursive=RECURSIVE)
    obs.start()

    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        print("\nStopping...")
    finally:
        stop_evt.set()
        obs.stop()
        obs.join()


if __name__ == "__main__":
    main()
