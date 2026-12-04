#!/usr/bin/env python3
"""
scdl_web.py - browser interface for scdl.py.

Run it, open http://localhost:8765, paste SoundCloud links, click Download.
Tracks are normalized to -14.5 LUFS, exported as 320 kbps MP3 and saved into
Apple Music's "Automatically Add to Music" folder.

Only download audio you have the right to keep.
"""
import json
import os
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import scdl  # noqa: E402

PORT = 8765
VERSION = os.environ.get("SCDL_VERSION", "dev")
REPO = os.environ.get("SCDL_REPO", "isaac-lax/soundcloud-downloader")
LATEST_URL = f"https://raw.githubusercontent.com/{REPO}/main/VERSION"
HERE = Path(__file__).resolve().parent


class Job:
    def __init__(self):
        self.lock = threading.Lock()
        self.running = False
        self.log: list[str] = []
        self.items: list[dict] = []      # one per track: title, artist, stage, pct, file, error
        self.resolving = False
        self.failed = 0
        self.outdir = scdl.default_outdir()
        self.apple_music = self.outdir == scdl.apple_music_dir()
        for name in scdl.rescue_hidden_files(self.outdir):      # fix files an older version hid
            self.add(f"Renamed hidden file so Apple Music can see it: {name}")
        self.latest = None          # newest version on GitHub, if we could check
        self.restarting = False
        threading.Thread(target=self._check_latest_loop, daemon=True).start()

    def _check_latest_loop(self):
        while True:
            try:
                with urllib.request.urlopen(LATEST_URL, timeout=8) as r:
                    self.latest = r.read().decode().strip() or None
            except Exception:  # noqa: BLE001  offline or blocked: just don't show it
                pass
            time.sleep(600)

    def restart(self):
        """Relaunch the app (which fetches the latest code) and exit this server."""
        with self.lock:
            if self.running:
                return False
            self.restarting = True

        def go():
            time.sleep(0.4)                       # let the HTTP reply go out
            boot = os.environ.get("SCDL_BOOTSTRAP")
            if boot and Path(boot).exists():
                relaunch = f'bash "{boot}"'
            elif sys.platform == "darwin":
                relaunch = 'open -a "SoundCloud Downloader"'
            else:
                relaunch = f'bash "{HERE / "launch.sh"}" --no-browser'
            # Relaunch after a short delay so this server is already gone when the launcher checks.
            subprocess.Popen(["bash", "-c", f"sleep 2; {relaunch}"], start_new_session=True,
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            time.sleep(0.3)
            os._exit(0)
        threading.Thread(target=go, daemon=True).start()
        return True

    # yt-dlp logger interface
    def debug(self, msg):
        if msg.startswith("[debug] "):
            return
        self.add(msg)

    def info(self, msg):
        self.add(msg)

    def warning(self, msg):
        if "ffprobe not found" in msg:     # harmless with the bundled ffmpeg
            return
        self.add("Warning: " + msg)

    def error(self, msg):
        self.failed += 1
        self.add("Error: " + msg)

    def add(self, line: str):
        line = line.strip()
        if not line:
            return
        with self.lock:
            # collapse progress updates onto one line
            if line.startswith("[download] ") and self.log and self.log[-1].startswith("[download] "):
                self.log[-1] = line
            else:
                self.log.append(line)

    def progress(self, d):
        if d["status"] == "downloading":
            self.add(f"[download] {d.get('_percent_str', '').strip():>6}  {Path(d.get('filename', '')).name}")
        elif d["status"] == "finished":
            self.add("[download] downloaded")

    def on_event(self, kind, i, **d):
        with self.lock:
            if kind == "queue":
                self.resolving = False
                self.items = [{"title": t["title"], "artist": t.get("artist", ""), "stage": "Queued",
                               "pct": 0, "file": None, "error": None} for t in d["tracks"]]
                return
            it = self.items[i]
            if kind == "start":
                it.update(stage="Starting", pct=2)
            elif kind == "progress":
                it.update(stage=d["stage"], pct=max(it["pct"], round(d["pct"])))
                for k in ("file", "title", "artist"):
                    if d.get(k):
                        it[k] = d[k]
            elif kind == "done":
                it.update(stage="Added to Apple Music" if self.apple_music else "Saved", pct=100)
            elif kind == "failed":
                it.update(stage="Failed", error=d["error"], pct=100)

    def start(self, urls, lufs, normalize, trim):
        with self.lock:
            if self.running:
                return False
            self.running = True
            self.resolving = True
            self.log, self.items, self.failed = [], [], 0
            self.outdir = scdl.default_outdir()       # re-check: Music may have been opened since launch
            self.apple_music = self.outdir == scdl.apple_music_dir()
        threading.Thread(target=self._run, args=(urls, lufs, normalize, trim), daemon=True).start()
        return True

    def _run(self, urls, lufs, normalize, trim):
        try:
            self.add(f"Saving to {self.outdir}")
            self.add("Looking up tracks…")
            scdl.run_download(urls, self.outdir, lufs, normalize,
                              progress_hook=self.progress, logger=self, trim=trim, on_event=self.on_event)
            n_ok = sum(1 for it in self.items if it["error"] is None)
            n_bad = sum(1 for it in self.items if it["error"] is not None)
            if n_ok and self.apple_music and sys.platform == "darwin":
                # Music only imports from its folder while it is running: make sure it is.
                subprocess.Popen(["open", "-g", "-a", "Music"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if n_bad:
                self.add(f"Finished: {n_ok} added, {n_bad} failed.")
            elif not self.items:
                self.add("Finished, but no tracks were found at that link.")
            else:
                self.add("Done.")
        except Exception as e:  # noqa: BLE001
            self.add(f"Error: {e}")
        finally:
            self.running = False
            self.resolving = False

    def status(self):
        with self.lock:
            done = sum(1 for it in self.items if it["pct"] >= 100)
            return {"running": self.running, "resolving": self.resolving, "log": self.log[-200:],
                    "items": self.items, "done_count": done, "outdir": str(self.outdir),
                    "apple_music": self.apple_music,
                    "apple_music_dir_now": scdl.apple_music_dir() is not None,
                    "version": VERSION, "certifi": scdl.CERTIFI,
                    "latest": self.latest, "restarting": self.restarting}


job = Job()
PAGE = (Path(__file__).resolve().parent / "index.html").read_text()
SUPPORT_DIR = Path.home() / "Library/Application Support/SoundCloud Downloader"


def _list_dir(folder: Path, limit=40):
    if not folder.is_dir():
        return None
    out = []
    try:
        for f in sorted(folder.iterdir(), key=lambda f: f.stat().st_mtime, reverse=True)[:limit]:
            st = f.stat()
            out.append({"name": f.name, "hidden": f.name.startswith("."), "dir": f.is_dir(),
                        "size_mb": round(st.st_size / 1e6, 2), "modified": time.strftime("%Y-%m-%d %H:%M", time.localtime(st.st_mtime))})
    except OSError as e:
        out.append({"name": f"(could not list: {e})", "hidden": False, "dir": False, "size_mb": 0, "modified": ""})
    return out


def _tail(path: Path, n=40):
    try:
        return path.read_text(errors="replace").splitlines()[-n:]
    except OSError:
        return None


def diagnostics():
    import platform
    yt_version = getattr(getattr(yt_dlp_mod(), "version", None), "__version__", "?")
    return {
        "version": VERSION, "latest": job.latest, "python": platform.python_version(), "os": platform.platform(),
        "ffmpeg": scdl.FFMPEG, "yt_dlp": yt_version, "certifi": scdl.CERTIFI,
        "apple_music_candidates": [{"path": str(p), "exists": p.is_dir()} for p in scdl.APPLE_MUSIC_CANDIDATES],
        "saving_to": str(job.outdir), "saving_to_is_apple_music": job.apple_music,
        "saving_to_files": _list_dir(job.outdir),
        "fallback_dir": str(scdl.FALLBACK_DIR), "fallback_files": _list_dir(scdl.FALLBACK_DIR),
        "music_app_installed": Path("/System/Applications/Music.app").exists() or Path("/Applications/Music.app").exists(),
        "app_dir": str(HERE), "support_dir": str(SUPPORT_DIR),
        "app_log": _tail(SUPPORT_DIR / "app.log"), "server_log": _tail(SUPPORT_DIR / "server.log"),
    }


def yt_dlp_mod():
    import yt_dlp
    return yt_dlp


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):  # silence request logging
        pass

    def _send(self, code, body, ctype="application/json"):
        data = body.encode() if isinstance(body, str) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/":
            self._send(200, PAGE, "text/html")
        elif self.path == "/status":
            self._send(200, job.status())
        elif self.path == "/diag":
            self._send(200, diagnostics())
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self):
        if self.path == "/update":
            if job.restart():
                return self._send(200, {"ok": True})
            return self._send(409, {"error": "Wait for the current download to finish, then try again."})
        if self.path != "/download":
            return self._send(404, {"error": "not found"})
        length = int(self.headers.get("Content-Length", 0))
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError:
            return self._send(400, {"error": "bad request"})
        urls = [u.strip() for u in body.get("urls", "").split() if u.strip()]
        bad = [u for u in urls if "soundcloud.com" not in u]
        if not urls:
            return self._send(400, {"error": "Paste at least one SoundCloud link."})
        if bad:
            return self._send(400, {"error": "Not a SoundCloud link: " + ", ".join(bad)})
        try:
            lufs = float(body.get("lufs", -14.5))
        except (TypeError, ValueError):
            return self._send(400, {"error": "Loudness must be a number."})
        if not job.start(urls, lufs, bool(body.get("normalize", True)), bool(body.get("trim", True))):
            return self._send(409, {"error": "A download is already running."})
        self._send(200, {"ok": True})


def main():
    if not scdl.FFMPEG:
        sys.exit("ffmpeg not found. Run:  pip3 install imageio-ffmpeg")
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    url = f"http://localhost:{PORT}"
    print(f"SoundCloud Downloader running at {url}  (Ctrl+C to stop)")
    if "--no-browser" not in sys.argv:
        threading.Timer(0.5, webbrowser.open, [url]).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
