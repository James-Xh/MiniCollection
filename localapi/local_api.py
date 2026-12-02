#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""MiniCollection 本地数据服务（EG628 侧，只读 + ACK + 清理）。

供 Windows 使用端在网桥局域网内主动拉取：
  - 事件 mseed 清单/下载/确认
  - 电池最新快照
  - 通道/站台状态、内存/磁盘/待传文件统计
  - 按 ACK + 云端 done + 保留期自动清理 picker

只依赖 Python 标准库，建议用 systemd 守护：
  /opt/MiniCollection/local_api.py --base /opt/MiniCollection

配置（data/Config.ini）：
  [Cloud] enabled=0|1
  [Config] datacompletion=0|1
  [LocalApi]
    enabled=1
    port=9100
    token=change-me
    deviceId=01
    retentionHours=72
    minFreePercent=10
"""

import argparse
import configparser
import hashlib
import hmac
import json
import logging
import logging.handlers
import mimetypes
import os
import re
import shutil
import socket
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

VERSION = "1.0.0"
MANIFEST_MIN_AGE_SEC = 1.0        # 清单里跳过刚创建的文件
CLEANUP_MIN_AGE_SEC = 60.0        # 清理时至少这么旧，避免删正在读/写的文件
DEFAULT_RETENTION_HOURS = 72.0
DEFAULT_MIN_FREE_PERCENT = 10.0
MANIFEST_DEFAULT_LIMIT = 500
CHUNK = 256 * 1024

NAME_RE = re.compile(r"^[A-Za-z0-9._-]+\.mseed$")


class State:
    def __init__(self, base: Path):
        self.base = base
        self.data = base / "data"
        self.picker = self.data / "picker"
        self.status = self.data / "status"
        self.upload = self.data / "upload"
        self.state_dir = self.data / "localapi"
        self.config_path = self.data / "Config.ini"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.picker.mkdir(parents=True, exist_ok=True)
        self.status.mkdir(parents=True, exist_ok=True)
        self.acks_path = self.state_dir / "acks.json"
        self.sha_path = self.state_dir / "sha.json"
        self.lock = threading.RLock()
        self.acks = self._load_json(self.acks_path, {})
        self.sha_cache = self._load_json(self.sha_path, {})
        self.started_at = time.time()

    @staticmethod
    def _load_json(path: Path, default):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return default

    @staticmethod
    def _save_json(path: Path, value):
        tmp = path.with_suffix(path.suffix + ".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(value, f, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, path)

    def save_acks(self):
        with self.lock:
            self._save_json(self.acks_path, self.acks)

    def save_sha(self):
        with self.lock:
            self._save_json(self.sha_path, self.sha_cache)

    def read_config(self) -> configparser.ConfigParser:
        cfg = configparser.ConfigParser()
        cfg.optionxform = str
        try:
            cfg.read(self.config_path, encoding="utf-8-sig")
        except Exception:
            pass
        return cfg

    def cfg_get(self, section: str, key: str, default: str = "") -> str:
        cfg = self.read_config()
        try:
            return cfg.get(section, key, fallback=default).strip()
        except Exception:
            return default

    def cloud_enabled(self) -> bool:
        return self.cfg_get("Cloud", "enabled", "0") == "1"

    def bins_enabled(self) -> bool:
        return self.cfg_get("Config", "datacompletion", "0") not in ("0", "")

    def device_id(self) -> str:
        return self.cfg_get("LocalApi", "deviceId", "") or socket.gethostname()

    def config_float(self, key: str, default: float) -> float:
        try:
            return float(self.cfg_get("LocalApi", key, str(default)))
        except Exception:
            return default

    def done_names(self) -> set:
        names = set()
        if not self.upload.is_dir():
            return names
        for done in self.upload.glob("*/done.txt"):
            try:
                with open(done, "r", encoding="utf-8", errors="replace") as f:
                    for line in f:
                        name = line.strip()
                        if name:
                            names.add(name)
            except Exception:
                continue
        return names

    def sha_for(self, path: Path, st: os.stat_result) -> str:
        key = path.name
        with self.lock:
            entry = self.sha_cache.get(key)
            if entry and entry.get("size") == st.st_size \
                    and abs(float(entry.get("mtime", 0)) - st.st_mtime) < 1.0:
                return entry.get("sha", "")
        h = hashlib.sha256()
        try:
            with open(path, "rb") as f:
                while True:
                    chunk = f.read(CHUNK)
                    if not chunk:
                        break
                    h.update(chunk)
        except Exception:
            return ""
        sha = h.hexdigest()
        with self.lock:
            self.sha_cache[key] = {"size": st.st_size, "mtime": st.st_mtime, "sha": sha}
        self.save_sha()
        return sha

    def list_picker(self):
        items = []
        try:
            entries = sorted(self.picker.glob("*.mseed"), key=lambda p: p.name)
        except Exception:
            return items
        now = time.time()
        for path in entries:
            try:
                st = path.stat()
            except Exception:
                continue
            age = max(0.0, now - st.st_mtime)
            items.append((path, st, age))
        return items

    def battery(self):
        return self._load_json(self.status / "battery.json", None)

    def stations(self):
        return self._load_json(self.status / "stations.json", None)


STATE: State = None  # type: ignore
LOG = logging.getLogger("local_api")


def meminfo_kb():
    total = available = 0
    try:
        with open("/proc/meminfo", "r", encoding="utf-8") as f:
            for line in f:
                if line.startswith("MemTotal:"):
                    total = int(line.split()[1])
                elif line.startswith("MemAvailable:"):
                    available = int(line.split()[1])
    except Exception:
        pass
    return total, available


def disk_usage(path: Path):
    try:
        usage = shutil.disk_usage(str(path))
        percent = (usage.free / usage.total * 100.0) if usage.total else 0.0
        return usage.total, usage.free, percent
    except Exception:
        return 0, 0, 0.0


def cleanup_once():
    state = STATE
    retention = state.config_float("retentionHours", DEFAULT_RETENTION_HOURS) * 3600.0
    min_free = state.config_float("minFreePercent", DEFAULT_MIN_FREE_PERCENT)
    cloud = state.cloud_enabled()
    done = state.done_names()
    now = time.time()
    deleted = []

    with state.lock:
        acks = dict(state.acks)

    items = state.list_picker()

    def eligible(path, st, age):
        if path.name not in acks:
            return False
        if cloud and path.name not in done:
            return False
        return age >= CLEANUP_MIN_AGE_SEC

    for path, st, age in items:
        if not eligible(path, st, age):
            continue
        if age < retention:
            continue
        try:
            path.unlink()
            deleted.append(path.name)
        except Exception as exc:
            LOG.warning("删除失败 %s：%s", path.name, exc)

    # 磁盘低于阈值时，优先删已 ACK + 云端已完成的旧文件
    total, free, percent = disk_usage(state.data)
    if total and percent < min_free:
        for path, st, age in sorted(state.list_picker(), key=lambda x: x[1].st_mtime):
            if not eligible(path, st, age):
                continue
            try:
                path.unlink()
                deleted.append(path.name)
            except Exception:
                continue
            total, free, percent = disk_usage(state.data)
            if percent >= min_free + 2.0:
                break

    if deleted:
        LOG.info("清理 picker %d 个文件：%s", len(deleted),
                 ", ".join(deleted[:10]) + (" ..." if len(deleted) > 10 else ""))
        with state.lock:
            for name in deleted:
                state.acks.pop(name, None)
                state.sha_cache.pop(name, None)
            state.save_acks()
            state.save_sha()


def cleanup_loop(stop_event: threading.Event):
    while not stop_event.is_set():
        try:
            cleanup_once()
        except Exception as exc:
            LOG.exception("清理线程异常：%s", exc)
        stop_event.wait(60.0)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "MiniCollectionLocalApi/" + VERSION

    # ---------- helpers ----------
    def _token_ok(self) -> bool:
        expected = STATE.cfg_get("LocalApi", "token", "")
        if not expected:
            self._json({"error": "local api token is empty"}, 503)
            return False
        actual = self.headers.get("X-Local-Token", "")
        if hmac.compare_digest(actual, expected):
            return True
        self._json({"error": "unauthorized"}, 401)
        return False

    def _json(self, obj, status=200):
        body = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _not_found(self, message="not found"):
        self._json({"error": message}, 404)

    def log_message(self, fmt, *args):
        LOG.info("%s - %s", self.client_address[0], fmt % args)

    # ---------- routes ----------
    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)

        if path == "/api/health":
            self._json({
                "status": "ok",
                "service": "minicollection-local-api",
                "version": VERSION,
                "time": time.time(),
                "device_id": STATE.device_id(),
                "cloud_enabled": STATE.cloud_enabled(),
                "uptime_s": int(time.time() - STATE.started_at),
            })
            return

        if not self._token_ok():
            return

        if path == "/api/manifest":
            self._manifest(query)
        elif path.startswith("/api/files/"):
            self._file(urllib.parse.unquote(path[len("/api/files/"):]))
        elif path == "/api/battery/latest":
            self._battery()
        elif path == "/api/status":
            self._status()
        else:
            self._not_found()

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path != "/api/ack":
            self._not_found()
            return
        if not self._token_ok():
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length > 0 else b"{}"
            payload = json.loads(raw.decode("utf-8"))
        except Exception:
            self._json({"error": "invalid json"}, 400)
            return
        names = payload.get("files") or []
        if not isinstance(names, list):
            self._json({"error": "files must be a list"}, 400)
            return
        now = time.time()
        accepted = 0
        with STATE.lock:
            for name in names:
                if not isinstance(name, str) or not NAME_RE.match(name):
                    continue
                STATE.acks[name] = now
                accepted += 1
            STATE.save_acks()
        LOG.info("ACK %d 个文件", accepted)
        self._json({"acked": accepted, "total": len(STATE.acks)})

    # ---------- handlers ----------
    def _manifest(self, query):
        try:
            limit = min(max(int(query.get("limit", [MANIFEST_DEFAULT_LIMIT])[0]), 1), 5000)
        except Exception:
            limit = MANIFEST_DEFAULT_LIMIT
        since = (query.get("since", [""])[0] or "").strip()
        include_acked = query.get("include_acked", ["1"])[0] != "0"

        with STATE.lock:
            acks = dict(STATE.acks)
        cloud = STATE.cloud_enabled()
        done = STATE.done_names() if cloud else set()

        files = []
        next_since = ""
        for path, st, age in STATE.list_picker():
            if age < MANIFEST_MIN_AGE_SEC:
                continue
            if since and path.name <= since:
                continue
            acked = path.name in acks
            if acked and not include_acked:
                continue
            files.append({
                "name": path.name,
                "size": st.st_size,
                "mtime": st.st_mtime,
                "age_s": int(age),
                "sha256": STATE.sha_for(path, st),
                "acked": acked,
                "cloud_uploaded": (not cloud) or (path.name in done),
            })
            if len(files) >= limit:
                next_since = path.name
                break

        self._json({
            "ts": time.time(),
            "device_id": STATE.device_id(),
            "total": len(files),
            "next_since": next_since,
            "files": files,
        })

    def _file(self, name):
        if not NAME_RE.match(name or ""):
            self._json({"error": "invalid file name"}, 400)
            return
        picker = STATE.picker.resolve()
        path = (picker / name).resolve()
        try:
            path.relative_to(picker)
        except Exception:
            self._json({"error": "invalid path"}, 400)
            return
        if not path.is_file():
            self._not_found("file not found")
            return
        size = path.stat().st_size
        start, end = 0, size - 1
        status = 200
        range_header = self.headers.get("Range", "")
        if range_header:
            m = re.match(r"bytes=(\d*)-(\d*)$", range_header.strip())
            if not m:
                self._json({"error": "invalid range"}, 416)
                return
            first, last = m.group(1), m.group(2)
            if first:
                start = int(first)
                end = int(last) if last else size - 1
            elif last:
                suffix = int(last)
                start = max(0, size - suffix)
                end = size - 1
            else:
                self._json({"error": "invalid range"}, 416)
                return
            if start > end or start >= size:
                self.send_response(416)
                self.send_header("Content-Range", "bytes */%d" % size)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            end = min(end, size - 1)
            status = 206

        length = end - start + 1
        self.send_response(status)
        self.send_header("Content-Type", mimetypes.guess_type(name)[0]
                         or "application/octet-stream")
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        if status == 206:
            self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
        self.end_headers()
        try:
            with open(path, "rb") as f:
                f.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = f.read(min(CHUNK, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _battery(self):
        data = STATE.battery()
        if data is None:
            self._json({"error": "battery snapshot not available"}, 204)
            return
        self._json(data)

    def _status(self):
        battery = STATE.battery()
        stations = STATE.stations()
        items = STATE.list_picker()
        now = time.time()
        picker_bytes = sum(st.st_size for _, st, _ in items)
        oldest = max((age for _, _, age in items), default=0)
        mem_total, mem_avail = meminfo_kb()
        disk_total, disk_free, disk_percent = disk_usage(STATE.data)
        with STATE.lock:
            acked = sum(1 for path, _, _ in items if path.name in STATE.acks)
        battery_age = None
        if isinstance(battery, dict) and battery.get("ts"):
            try:
                battery_age = max(0.0, now - float(battery["ts"]) / 1000.0)
            except Exception:
                battery_age = None

        self._json({
            "ts": now,
            "device_id": STATE.device_id(),
            "service": "minicollection-local-api",
            "service_version": VERSION,
            "uptime_s": int(now - STATE.started_at),
            "cloud_enabled": STATE.cloud_enabled(),
            "bins_enabled": STATE.bins_enabled(),
            "memory_kb": {"total": mem_total, "available": mem_avail},
            "disk": {
                "total": disk_total,
                "free": disk_free,
                "free_percent": round(disk_percent, 1),
            },
            "picker": {
                "count": len(items),
                "bytes": picker_bytes,
                "acked_count": acked,
                "oldest_age_s": int(oldest),
            },
            "battery_age_s": (int(battery_age) if battery_age is not None else None),
            "battery": battery,
            "stations": stations,
        })


def setup_logging(base: Path):
    log_dir = base / "Log"
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        handler = logging.handlers.RotatingFileHandler(
            log_dir / "local_api.log", maxBytes=5 * 1024 * 1024, backupCount=3,
            encoding="utf-8")
        handler.setFormatter(logging.Formatter(
            "%(asctime)s|%(levelname)s|%(message)s", "%Y-%m-%d %H:%M:%S"))
        logging.basicConfig(level=logging.INFO, handlers=[handler, logging.StreamHandler()])
    except Exception:
        logging.basicConfig(level=logging.INFO)


def main() -> int:
    global STATE
    ap = argparse.ArgumentParser(description="MiniCollection local data API")
    ap.add_argument("--base", default="/opt/MiniCollection")
    ap.add_argument("--port", type=int, default=0)
    ap.add_argument("--bind", default="0.0.0.0")
    args = ap.parse_args()

    base = Path(args.base).resolve()
    setup_logging(base)
    STATE = State(base)

    enabled = STATE.cfg_get("LocalApi", "enabled", "0") == "1"
    token = STATE.cfg_get("LocalApi", "token", "")
    port = args.port or int(STATE.cfg_get("LocalApi", "port", "9100") or 9100)
    if not enabled:
        LOG.error("LocalApi 未启用（Config.ini [LocalApi] enabled=0）")
        return 2
    if not token:
        LOG.error("LocalApi token 为空，拒绝启动（Config.ini [LocalApi] token）")
        return 2

    stop_event = threading.Event()
    threading.Thread(target=cleanup_loop, args=(stop_event,), daemon=True).start()

    server = ThreadingHTTPServer((args.bind, port), Handler)
    server.daemon_threads = True
    LOG.info("本地数据服务已启动：%s:%d，base=%s，device=%s",
             args.bind, port, base, STATE.device_id())
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop_event.set()
        server.server_close()
        LOG.info("本地数据服务已停止")
    return 0


if __name__ == "__main__":
    sys.exit(main())
