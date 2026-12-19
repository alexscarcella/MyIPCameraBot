#!/usr/bin/env python3
"""
MyIPCameraBot 5 - motion snapshots from your IP cameras to Telegram.

The cameras upload a JPEG to a local folder (FTP, SMB, NFS...) when they
detect motion. The bot watches that folder and sends each new picture to the
Telegram users listed in the configuration. Users can also ask for a live
snapshot, switch motion detection and night mode, and pause notifications.

Nothing is exposed to the Internet: the bot only makes outbound HTTPS
requests to api.telegram.org (long polling), no incoming port is needed.

Requirements: Python 3.11+, requests, watchdog.
Configuration: config.toml (see config.example.toml).
More info: https://www.ccworld.it/2016/08/videosorveglianza-casalinga-via-telegram/
"""
from __future__ import annotations

import argparse
import io
import logging
import logging.handlers
import os
import socket
import sys
import threading
import time
import tomllib
from datetime import datetime
from pathlib import Path

import requests
from requests.auth import HTTPBasicAuth, HTTPDigestAuth
from watchdog.events import FileSystemEventHandler
from watchdog.observers import Observer

__version__ = "5.0"

IMAGE_EXT = {".jpg", ".jpeg"}
log = logging.getLogger("MyIPCameraBot")


# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------
def load_config(path: Path) -> dict:
    with open(path, "rb") as f:
        cfg = tomllib.load(f)
    tg = cfg.setdefault("telegram", {})
    # the token can also come from the environment, so config.toml holds no secret
    tg["token"] = os.environ.get("MYIPCAMERABOT_TOKEN", tg.get("token", ""))
    if not tg["token"]:
        sys.exit("Missing Telegram token: set [telegram] token or MYIPCAMERABOT_TOKEN")
    tg.setdefault("api_url", "https://api.telegram.org")
    g = cfg.setdefault("general", {})
    g.setdefault("images_path", "./images")
    g.setdefault("recursive", True)
    g.setdefault("min_seconds_between_alerts", 10)
    g.setdefault("keep_days", 0)  # 0 = never delete old pictures automatically
    g.setdefault("log_file", "")
    cfg.setdefault("users", [])
    cfg.setdefault("cameras", [])
    if not cfg["users"]:
        sys.exit("No [[users]] in the configuration")
    for u in cfg["users"]:
        u["chat_id"] = int(u["chat_id"])
        u.setdefault("push", True)
    return cfg


# --------------------------------------------------------------------------
# Telegram Bot API (plain HTTPS calls, no framework to go out of date)
# --------------------------------------------------------------------------
class Telegram:
    def __init__(self, token: str, api_url: str):
        self.base = f"{api_url.rstrip('/')}/bot{token}/"
        self.http = requests.Session()

    def call(self, method: str, http_timeout: float = 30, files=None, **params):
        for attempt in range(5):
            try:
                r = self.http.post(self.base + method, data=params if files else None,
                                   json=None if files else params, files=files, timeout=http_timeout)
                data = r.json()
            except (requests.RequestException, ValueError) as e:
                log.warning("Telegram %s failed (%s), retrying", method, e)
                time.sleep(min(2 ** attempt, 30))
                if files:
                    for f in files.values():
                        f[1].seek(0)
                continue
            if data.get("ok"):
                return data["result"]
            retry = data.get("parameters", {}).get("retry_after")
            if retry:  # flood control: Telegram tells us how long to wait
                time.sleep(retry)
                continue
            raise RuntimeError(f"Telegram {method}: {data.get('description')}")
        raise RuntimeError(f"Telegram {method}: no answer after 5 attempts")

    def send_message(self, chat_id: int, text: str, keyboard=None, remove_keyboard=False):
        params = {"chat_id": chat_id, "text": text}
        if keyboard:
            params["reply_markup"] = {"keyboard": [[{"text": t} for t in row] for row in keyboard],
                                      "resize_keyboard": True, "one_time_keyboard": True}
        elif remove_keyboard:
            params["reply_markup"] = {"remove_keyboard": True}
        return self.call("sendMessage", **params)

    def send_photo(self, chat_id: int, photo: Path | bytes, caption: str = ""):
        content = photo.read_bytes() if isinstance(photo, Path) else photo
        files = {"photo": ("snapshot.jpg", io.BytesIO(content), "image/jpeg")}
        return self.call("sendPhoto", http_timeout=60, files=files, chat_id=chat_id, caption=caption)


# --------------------------------------------------------------------------
# Cameras
# --------------------------------------------------------------------------
class Camera:
    """A camera driven through the HTTP URLs of its own web interface or API."""

    def __init__(self, c: dict):
        self.name = c["name"]
        self.urls = c
        user, pwd = c.get("user", ""), c.get("password", "")
        mode = c.get("auth", "basic").lower()
        self.auth = None if mode == "none" else (
            HTTPDigestAuth(user, pwd) if mode == "digest" else HTTPBasicAuth(user, pwd))
        self.verify = c.get("verify_tls", True)

    def get(self, key: str) -> requests.Response | None:
        url = self.urls.get(key)
        if not url:
            return None
        r = requests.get(url, auth=self.auth, timeout=10, verify=self.verify)
        r.raise_for_status()
        return r

    def snapshot(self) -> bytes:
        r = self.get("snapshot_url")
        if r is None:
            raise RuntimeError("snapshot_url not configured")
        if not r.content.startswith(b"\xff\xd8"):
            raise RuntimeError("the camera did not answer with a JPEG")
        return r.content


# --------------------------------------------------------------------------
# The bot
# --------------------------------------------------------------------------
HELP = ("My commands:\n"
        "/jpg - a snapshot from every camera now\n"
        "/motion - switch motion detection on the cameras\n"
        "/night - set night mode (infrared)\n"
        "/pause - stop my alerts to you\n"
        "/resume - send me alerts again\n"
        "/status - how I am doing\n"
        "/rep - pictures stored in the folder\n"
        "/help - this list")

KEY_MOTION = [["Motion detection ON", "Motion detection OFF"], ["Cancel"]]
KEY_NIGHT = [["IR auto"], ["IR on", "IR off"], ["Cancel"]]
KEY_REP = [["Clear repository", "Cancel"]]


class Bot:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.tg = Telegram(cfg["telegram"]["token"], cfg["telegram"]["api_url"])
        self.users = {u["chat_id"]: u for u in cfg["users"]}
        self.cameras = [Camera(c) for c in cfg["cameras"]]
        self.images = Path(cfg["general"]["images_path"]).expanduser()
        self.images.mkdir(parents=True, exist_ok=True)
        self.started = datetime.now()
        self.last_alert = 0.0
        self.alert_lock = threading.Lock()
        self.sent: set[str] = set()  # files already sent (created + closed events)
        self.stop = threading.Event()

    # ---- outgoing ---------------------------------------------------------
    def broadcast(self, text: str):
        for u in self.users.values():
            if u["push"]:
                self._safe(self.tg.send_message, u["chat_id"], text)

    def alert(self, path: Path):
        """Send a picture saved by a camera to every user with push enabled."""
        key = str(path)
        with self.alert_lock:
            if key in self.sent:
                return
            now = time.monotonic()
            wait = self.cfg["general"]["min_seconds_between_alerts"]
            if now - self.last_alert < wait:
                log.info("Skipped %s: less than %ss since the last alert", path.name, wait)
                self.sent.add(key)
                return
            self.last_alert = now
            self.sent.add(key)
            if len(self.sent) > 1000:
                self.sent.clear()
        if not wait_until_complete(path):
            log.warning("File %s never became a complete JPEG", path)
            return
        caption = f"Motion: {path.parent.name if path.parent != self.images else ''} {path.name}".replace("  ", " ")
        for u in self.users.values():
            if u["push"]:
                self._safe(self.tg.send_photo, u["chat_id"], path, caption)
        log.info("Alert sent: %s", path)

    def _safe(self, fn, *args):
        try:
            return fn(*args)
        except Exception:
            log.exception("Telegram call failed")

    # ---- incoming ---------------------------------------------------------
    def handle(self, msg: dict):
        chat_id = msg["chat"]["id"]
        text = (msg.get("text") or "").strip()
        user = self.users.get(chat_id)
        if user is None:  # never answer strangers: they would learn the bot exists
            log.warning("Ignored message from unknown chat %s", chat_id)
            return
        log.info("%s: %s", user["name"], text)
        cmd = text.split("@")[0].lower() if text.startswith("/") else text
        tg = self.tg
        if cmd in ("/start", "/help"):
            tg.send_message(chat_id, f"Hi {user['name']}!\n\n{HELP}")
        elif cmd == "/jpg":
            self.cmd_jpg(chat_id)
        elif cmd == "/motion":
            tg.send_message(chat_id, "Motion detection:", keyboard=KEY_MOTION)
        elif cmd in ("Motion detection ON", "Motion detection OFF"):
            self.cmd_camera_url(chat_id, "motion_on_url" if cmd.endswith("ON") else "motion_off_url",
                                f"{cmd} (by {user['name']})", notify_all=True)
        elif cmd == "/night":
            tg.send_message(chat_id, "Night mode:", keyboard=KEY_NIGHT)
        elif cmd in ("IR auto", "IR on", "IR off"):
            key = {"IR auto": "ir_auto_url", "IR on": "ir_on_url", "IR off": "ir_off_url"}[cmd]
            self.cmd_camera_url(chat_id, key, cmd)
        elif cmd == "/pause":
            user["push"] = False
            tg.send_message(chat_id, "Alerts paused for you. /resume to get them again.")
        elif cmd == "/resume":
            user["push"] = True
            tg.send_message(chat_id, "Alerts are on.")
        elif cmd == "/status":
            hours = (datetime.now() - self.started).total_seconds() / 3600
            tg.send_message(chat_id, (
                f"Hi {user['name']}, I run on {socket.gethostname()} and all is well.\n"
                f"Up for {hours:.1f} hours, watching {len(self.cameras)} cameras.\n"
                f"Your alerts are {'ON' if user['push'] else 'OFF'}.\n"
                f"MyIPCameraBot {__version__}"))
        elif cmd == "/rep":
            n = sum(1 for _ in self.iter_images())
            tg.send_message(chat_id, f"The folder holds {n} pictures.", keyboard=KEY_REP)
        elif cmd == "Clear repository":
            n = 0
            for p in self.iter_images():
                try:
                    p.unlink()
                    n += 1
                except OSError:
                    log.exception("Cannot delete %s", p)
            tg.send_message(chat_id, f"Deleted {n} pictures.", remove_keyboard=True)
        elif cmd == "Cancel":
            tg.send_message(chat_id, "OK.", remove_keyboard=True)
        else:
            tg.send_message(chat_id, "Sorry, I do not understand. /help")

    def cmd_jpg(self, chat_id: int):
        if not self.cameras:
            self.tg.send_message(chat_id, "No camera configured.")
        for cam in self.cameras:
            try:
                data = cam.snapshot()
            except Exception as e:
                log.warning("Snapshot from %s failed: %s", cam.name, e)
                self.tg.send_message(chat_id, f"Oops! Unable to reach camera {cam.name}")
                continue
            self.tg.send_photo(chat_id, data, f"{cam.name} {datetime.now():%H:%M:%S}")

    def cmd_camera_url(self, chat_id: int, key: str, label: str, notify_all=False):
        self.tg.send_message(chat_id, "Wait...", remove_keyboard=True)
        for cam in self.cameras:
            if not cam.urls.get(key):
                self.tg.send_message(chat_id, f"{cam.name}: command not configured")
                continue
            try:
                cam.get(key)
            except Exception as e:
                log.warning("%s on %s failed: %s", key, cam.name, e)
                self.tg.send_message(chat_id, f"Oops! Unable to reach camera {cam.name}")
                continue
            text = f"{cam.name}: {label}"
            if notify_all:
                self.broadcast(text)
            else:
                self.tg.send_message(chat_id, text)

    def iter_images(self):
        pattern = "**/*" if self.cfg["general"]["recursive"] else "*"
        return (p for p in self.images.glob(pattern) if p.is_file() and p.suffix.lower() in IMAGE_EXT)

    # ---- loops ------------------------------------------------------------
    def poll(self):
        offset = None
        while not self.stop.is_set():
            try:
                params = {"timeout": 50, "allowed_updates": ["message"]}
                if offset:
                    params["offset"] = offset
                updates = self.tg.call("getUpdates", http_timeout=60, **params)
            except Exception:
                log.exception("getUpdates failed")
                time.sleep(10)
                continue
            for up in updates:
                offset = up["update_id"] + 1
                if "message" in up:
                    try:
                        self.handle(up["message"])
                    except Exception:
                        log.exception("Error handling %s", up["message"].get("text"))

    def housekeeping(self):
        keep = self.cfg["general"]["keep_days"]
        while keep and not self.stop.wait(3600):
            limit = time.time() - keep * 86400
            for p in self.iter_images():
                try:
                    if p.stat().st_mtime < limit:
                        p.unlink()
                except OSError:
                    pass

    def run(self):
        me = self.tg.call("getMe")
        log.info("Bot @%s started, watching %s", me["username"], self.images)
        self.tg.call("setMyCommands", commands=[
            {"command": c[1:], "description": d} for c, d in
            (line.split(" - ", 1) for line in HELP.splitlines()[1:])])
        observer = Observer()
        observer.schedule(FolderHandler(self), str(self.images), recursive=self.cfg["general"]["recursive"])
        observer.start()
        threading.Thread(target=self.housekeeping, daemon=True).start()
        self.broadcast(f"I'm on and watching {len(self.cameras)} cameras. /help")
        try:
            self.poll()
        except KeyboardInterrupt:
            pass
        finally:
            self.stop.set()
            observer.stop()
            observer.join()


def wait_until_complete(path: Path, timeout: float = 15) -> bool:
    """FTP uploads create the file before writing it: wait for a complete JPEG."""
    deadline = time.monotonic() + timeout
    last = -1
    while time.monotonic() < deadline:
        try:
            size = path.stat().st_size
            if size > 0 and size == last:
                with open(path, "rb") as f:
                    head = f.read(2)
                    f.seek(-2, os.SEEK_END)
                    tail = f.read(2)
                if head == b"\xff\xd8" and tail == b"\xff\xd9":
                    return True
            last = size
        except OSError:
            pass
        time.sleep(0.5)
    return False


class FolderHandler(FileSystemEventHandler):
    def __init__(self, bot: Bot):
        self.bot = bot

    def _new(self, path: str):
        p = Path(path)
        if p.suffix.lower() in IMAGE_EXT:
            threading.Thread(target=self.bot.alert, args=(p,), daemon=True).start()

    def on_created(self, event):
        if not event.is_directory:
            self._new(event.src_path)

    def on_moved(self, event):  # many FTP servers upload to a temp name, then rename
        if not event.is_directory:
            self._new(event.dest_path)


def setup_logging(log_file: str, debug: bool):
    handlers = [logging.StreamHandler(sys.stdout)]
    if log_file:
        handlers.append(logging.handlers.RotatingFileHandler(log_file, maxBytes=500_000, backupCount=5))
    logging.basicConfig(level=logging.DEBUG if debug else logging.INFO, handlers=handlers,
                        format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("urllib3").setLevel(logging.WARNING)


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    ap.add_argument("-c", "--config", default=Path(__file__).with_name("config.toml"), type=Path)
    ap.add_argument("--debug", action="store_true")
    args = ap.parse_args()
    cfg = load_config(args.config)
    setup_logging(cfg["general"]["log_file"], args.debug)
    Bot(cfg).run()


if __name__ == "__main__":
    main()
