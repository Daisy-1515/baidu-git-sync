# /// script
# requires-python = ">=3.12"
# dependencies = [
#     "requests>=2.31,<3",
#     "python-dateutil>=2.9,<3",
#     "mcp>=1.27.1,<2",
# ]
# ///
"""Local web page for Sync-ResearchGit.py. Standard library only, one command at a time.

The page never talks to Baidu itself. Each button runs the command line tool as a child
process, so locks, receipts and safety checks stay in one place.
"""
import argparse
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import signal
import subprocess
import sys
import threading
import time
import webbrowser

HERE = Path(__file__).resolve().parent
ENGINE = HERE / "Sync-ResearchGit.py"
PAGE = HERE / "webui.html"
SETTINGS = Path.home() / ".baidu-git-sync" / "webui.json"
TOKEN = "BAIDU_NETDISK_ACCESS_TOKEN"
MODES = {
    "check": ["--check", "--details"],
    "upload": ["--upload-only"],
    "verify": ["--verify"],
    "pack-check": ["--pack-small", "--check"],
    "pack": ["--pack-small", "--upload-only"],
}
# An online write must follow a preview of the same sources and destination.
REQUIRES = {"upload": "check", "pack": "pack-check"}
PICKER = """
import sys, tkinter
from tkinter import filedialog
if sys.platform == "win32":
    import ctypes
    ctypes.windll.shcore.SetProcessDpiAwareness(1)
top = tkinter.Tk()
top.withdraw()
top.attributes("-topmost", True)
if sys.argv[1] == "file":
    print(filedialog.askopenfilename(parent=top, filetypes=[("fileupload_tool.py", "*.py")]))
else:
    print(filedialog.askdirectory(parent=top, mustexist=True))
"""


class Rejected(ValueError):
    """A request that cannot be carried out. The message is a key the page translates."""


class Runner:
    def __init__(self):
        self.lock = threading.RLock()
        self.config = self.load()
        self.token = ""
        self.previews = {}
        self.plan = None
        self.job = None
        self.last = None  # latest finished online job, kept while a new preview runs
        self.process = None

    @staticmethod
    def load():
        config = {"roots": [], "remote": "", "uploader": "", "workers": 4}
        try:
            saved = json.loads(SETTINGS.read_text(encoding="utf-8"))
            return Runner.clean({**config, **saved})
        except (OSError, ValueError, TypeError, AttributeError):
            return config

    @staticmethod
    def clean(raw):
        roots, workers = raw.get("roots"), raw.get("workers")
        if (not isinstance(roots, list) or not all(isinstance(r, str) for r in roots)
                or not isinstance(raw.get("remote"), str) or not isinstance(raw.get("uploader"), str)
                or type(workers) is not int or not 1 <= workers <= 16):
            raise Rejected("bad_settings")
        # File managers copy paths with surrounding quotes.
        roots = [r.strip().strip('"') for r in roots]
        return {"roots": list(dict.fromkeys(r for r in roots if r)),
                "remote": raw["remote"].strip().rstrip("/"),
                "uploader": raw["uploader"].strip().strip('"'), "workers": workers}

    def configure(self, raw):
        config = self.clean(raw)
        with self.lock:
            if self.running():
                raise Rejected("busy")
            self.config = config
            SETTINGS.parent.mkdir(parents=True, exist_ok=True)
            SETTINGS.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8")

    def running(self):
        return bool(self.job and self.job["exit"] is None)

    def target(self):
        return json.dumps([self.config["roots"], self.config["remote"]])

    def command(self, mode, repair=False):
        # "--root=value" keeps a path that starts with a dash from becoming an option.
        command = [sys.executable, "-B", "-X", "utf8", str(ENGINE), "--events", *MODES[mode],
                   *(f"--root={root}" for root in self.config["roots"]),
                   f"--remote={self.config['remote']}"]
        if mode == "upload":
            command.append(f"--workers={self.config['workers']}")
            if self.config["uploader"]:
                uploader = Path(self.config["uploader"])
                if not uploader.is_absolute() or not uploader.is_file():
                    raise Rejected("uploader_missing")
                command.append(str(uploader))
        if mode == "verify" and repair:
            command.append("--repair-receipts")
        return command

    def start(self, mode, repair=False):
        with self.lock:
            if mode not in MODES:
                raise Rejected("bad_mode")
            if self.running():
                raise Rejected("busy")
            if not self.config["roots"] or not self.config["remote"]:
                raise Rejected("incomplete")
            online = mode in ("upload", "verify", "pack")
            if online and not self.has_token():
                raise Rejected("no_token")
            if mode in REQUIRES and self.previews.get(REQUIRES[mode]) != self.target():
                raise Rejected("preview_first")
            command = self.command(mode, repair)
            environment = {**os.environ, "PYTHONUTF8": "1"}
            environment.pop(TOKEN, None)
            if online:
                environment[TOKEN] = self.token or os.environ[TOKEN]
            self.process = subprocess.Popen(
                command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                encoding="utf-8", errors="replace", env=environment, cwd=HERE,
                **({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt"
                   else {"start_new_session": True}))
            self.job = {"mode": mode, "started": time.time(), "finished": None, "exit": None,
                        "stopping": False, "summary": None, "result": None, "parts": {},
                        "log": deque(maxlen=300), "target": self.target()}
            threading.Thread(target=self.follow, args=(self.process, self.job), daemon=True).start()

    def follow(self, process, job):
        for line in process.stdout:
            with self.lock:
                self.read(job, line.rstrip("\r\n"))
        code = process.wait()
        with self.lock:
            job["parts"].clear()
            if job["mode"] in ("check", "pack-check") and code == 0:
                self.previews[job["mode"]] = job["target"]
            elif job["mode"] in REQUIRES:
                # Whatever happened, the earlier preview no longer describes the pending files.
                self.previews.pop(REQUIRES[job["mode"]], None)
            job.update(exit=code, finished=time.time())
            if job["mode"] not in ("check", "pack-check"):
                self.last = job

    def read(self, job, line):
        if line.startswith("{"):
            try:
                data = json.loads(line)
            except ValueError:
                data = None
            if isinstance(data, dict):
                event = data.get("event")
                if event == "summary":
                    job["summary"] = data["summary"]
                    self.drop_finished_parts(job)
                elif event == "part":
                    job["parts"][data["path"]] = [data["sent"], data["size"]]
                elif job["mode"] == "check" and "files" in data:
                    self.plan = {**data, "target": job["target"], "made": time.time()}
                else:
                    job["result"] = data
                return
        if line:
            job["log"].append(line)

    @staticmethod
    def drop_finished_parts(job):
        # Fully sent files are counted by the summary that follows them.
        job["parts"] = {p: v for p, v in job["parts"].items() if v[0] < v[1]}

    def stop(self):
        with self.lock:
            if not self.running():
                return
            if self.job["stopping"]:
                self.process.kill()
                return
            self.job["stopping"] = True
            # Receipts are committed per file and parts per block, so stopping loses little.
            self.process.send_signal(signal.CTRL_BREAK_EVENT if os.name == "nt" else signal.SIGINT)

    def has_token(self):
        return bool(self.token or os.environ.get(TOKEN, "").strip())

    def state(self):
        with self.lock:
            def view(job):
                return job and {**{k: v for k, v in job.items() if k != "target"}, "log": list(job["log"]), "parts": dict(job["parts"]),
                                "running": job["exit"] is None,
                                "seconds": (job["finished"] or time.time()) - job["started"]}

            target = self.target()
            return {"config": self.config, "job": view(self.job), "last": view(self.last),
                    "token": "page" if self.token else "env" if self.has_token() else None,
                    "plan": self.plan["made"] if self.plan and self.plan["target"] == target else None,
                    "ready": {mode: self.previews.get(need) == target
                              for mode, need in REQUIRES.items()}}


def pick(kind):
    try:
        done = subprocess.run([sys.executable, "-X", "utf8", "-c", PICKER, kind], capture_output=True,
                              encoding="utf-8", stdin=subprocess.DEVNULL)
    except OSError:
        raise Rejected("no_picker") from None
    if done.returncode:
        raise Rejected("no_picker")
    chosen = done.stdout.strip()
    return str(Path(chosen)) if chosen else ""


class Handler(BaseHTTPRequestHandler):
    server_version = "baidu-git-sync"
    sys_version = ""

    def log_message(self, *_):
        pass

    def reply(self, body, kind="application/json", status=200, **headers):
        if not isinstance(body, bytes):
            body = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(status)
        for name, value in {"Content-Type": kind + "; charset=utf-8", "Content-Length": len(body),
                            "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
                            "Referrer-Policy": "no-referrer", **headers}.items():
            self.send_header(name, str(value))
        self.end_headers()
        self.wfile.write(body)

    def allowed(self):
        # The Host check stops DNS rebinding, the key stops other pages and local users.
        port = self.server.server_address[1]
        if self.headers.get("Host") not in (f"127.0.0.1:{port}", f"localhost:{port}"):
            self.reply({"error": "forbidden"}, status=403)
            return False
        if self.path == "/" and self.command == "GET":
            return True
        if not secrets.compare_digest(self.headers.get("X-Key", "").encode(), self.server.key.encode()):
            self.reply({"error": "forbidden"}, status=403)
            return False
        return True

    def do_GET(self):
        if not self.allowed():
            return
        runner = self.server.runner
        if self.path == "/":
            nonce = secrets.token_urlsafe(12)
            page = PAGE.read_text(encoding="utf-8").replace("__NONCE__", nonce)
            policy = (f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; "
                      "img-src data:; connect-src 'self'; base-uri 'none'; form-action 'none'; "
                      "frame-ancestors 'none'")
            self.reply(page.encode(), "text/html", **{"Content-Security-Policy": policy})
        elif self.path == "/api/state":
            self.reply(runner.state())
        elif self.path == "/api/plan":
            self.reply(runner.plan)
        else:
            self.reply({"error": "not_found"}, status=404)

    def do_POST(self):
        if not self.allowed():
            return
        runner = self.server.runner
        try:
            length = int(self.headers.get("Content-Length", 0))
            if not 0 <= length <= 65536:
                raise Rejected("bad_request")
            data = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(data, dict):
                raise Rejected("bad_request")
            answer = {}
            if self.path == "/api/config":
                runner.configure(data)
            elif self.path == "/api/token":
                value = str(data.get("token", "")).strip()
                if re.search(r"\s", value):
                    raise Rejected("bad_token")
                runner.token = value
            elif self.path == "/api/start":
                runner.start(data.get("mode"), data.get("repair") is True)
            elif self.path == "/api/stop":
                runner.stop()
            elif self.path == "/api/pick":
                answer["path"] = pick("file" if data.get("kind") == "file" else "folder")
            else:
                self.reply({"error": "not_found"}, status=404)
                return
            self.reply({**answer, **runner.state()})
        except Rejected as exc:
            self.reply({"error": str(exc)}, status=400)
        except ValueError:
            self.reply({"error": "bad_request"}, status=400)


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, port=0):
        super().__init__(("127.0.0.1", port), Handler)
        self.key = secrets.token_urlsafe(24)
        self.runner = Runner()

    @property
    def url(self):
        # The fragment is never sent over HTTP, so the key stays out of request lines.
        return f"http://127.0.0.1:{self.server_address[1]}/#{self.key}"


def main():
    parser = argparse.ArgumentParser(description="Open the local page for Baidu Git Sync")
    parser.add_argument("--port", type=int, default=0, help="Fixed port, default picks a free one")
    parser.add_argument("--no-browser", action="store_true", help="Only print the address")
    args = parser.parse_args()
    with Server(args.port) as server:
        print(f"界面地址：{server.url}\n按 Ctrl+C 退出。", flush=True)
        if not args.no_browser:
            webbrowser.open(server.url)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        if server.runner.running():
            print("正在停止上传，已完成的文件会保留记录……", flush=True)
            server.runner.stop()
            try:
                server.runner.process.wait(30)
            except (subprocess.TimeoutExpired, KeyboardInterrupt):
                server.runner.process.kill()


if __name__ == "__main__":
    main()
