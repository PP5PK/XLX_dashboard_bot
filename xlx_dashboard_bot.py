#!/usr/bin/env python3
"""
xlx_dashboard_bot.py - Real-time Telegram monitor for an XLXd 2.7.2+ reflector.

Data sources
  * UDP JSON feed (xlxd.ini [JSON] section): live events (on-air / off-air)
    plus the node and station lists.
  * XML status file (XML_PATH, rewritten by xlxd about every 10 s): the
    reflector module of each last-heard station (also for stations that come
    through a peer) and the protocol of each node.

What it posts to Telegram
  * One live panel message that is edited in place (state, stations per
    module, last heard and a "Recent activity" block).
  * One message per finished transmission and per link change. These can go
    to a different chat, or to a different topic of a forum group, so the
    panel stays on screen (see TG_EVENTS_CHAT_ID and the *_THREAD_ID settings).

Operator names and locations come from an optional SQLite database built from
users_db/users_base.csv (see users_db/create_user_db.php and XLX_USERS_DB).

Configuration is read from environment variables, see Config.from_env().
Only the Python standard library is used.

Run `xlx_dashboard_bot.py --dry-run` to print everything to the console instead
of sending it to Telegram.
"""

import argparse
import fnmatch
import html
import json
import logging
import os
import queue
import re
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime
from typing import Dict, List, Optional, Tuple

log = logging.getLogger("xlx_dashboard_bot")

MONTHS = {
    m: i for i, m in enumerate(
        ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
         "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"], start=1)
}
TIME_RE = re.compile(
    r"([A-Z][a-z]{2})\s+(\d{1,2})\s+(\d{2}):(\d{2}):(\d{2})\s+(\d{4})")
FIELD_RE = re.compile(r"<([^<>/]+)>(.*?)</\1>", re.S)

TG_MAX_CHARS = 3900

# Gatekeeper block alerts (from the former monitor_XLX bot)
ALERT_TX_WINDOW = 30.0    # s: repeated "transmission attempt" of one callsign
ALERT_LINK_WINDOW = 15.0  # s: repeated "connection attempt" of one callsign
# xlxd's numeric protocol ids as printed by the Gatekeeper
PROTOCOL_NAMES = {
    "1": "DExtra", "2": "DPlus", "3": "DCS", "4": "XLX Interlink",
    "5": "DMR+", "6": "DMR MMDVM", "7": "YSF", "8": "ICom G3", "9": "IMRS",
}
BLOCK_RE = re.compile(
    r"Gatekeeper blocking (linking|transmitting) of ([A-Za-z0-9]{3,8})"
    r"(\s*/?\s*[A-Za-z0-9/ ]{0,4})?\s+@ (\d+\.\d+\.\d+\.\d+) "
    r"using protocol (-?\d+)")
JOURNAL_TS_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[+-]\d{4})\s")

QRZ_URL = "https://www.qrz.com/db/"
# Amateur callsign shape: prefix, a digit, suffix ending in a letter, and an
# optional /P style tail. It keeps names such as XLXBRA or XLX300 unlinked.
CALLSIGN_RE = re.compile(r"[A-Z0-9]{1,3}[0-9][A-Z0-9]*[A-Z](?:/[A-Z0-9]{1,4})?")


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------

def esc(value) -> str:
    return html.escape(str(value), quote=False)


def plain_len(text: str) -> int:
    """Length Telegram counts: the text without the HTML tags."""
    return len(html.unescape(re.sub(r"<[^>]+>", "", text)))


def qrz_anchor(callsign: str) -> str:
    return '<a href="{}{}">{}</a>'.format(
        QRZ_URL, urllib.parse.quote(callsign, safe=""), esc(callsign))


def alert_line(when: float, callsign: str, suffix: str, ip: str, proto: str,
               text: str) -> str:
    """Alert message, same layout as the former monitor_XLX bot:
    '20/12/2026 07:45:12 - CALL[/B], IP x.x.x.x (DPlus) - <text>'."""
    stamp = time.strftime("%d/%m/%Y %H:%M:%S", time.localtime(when))
    who = qrz_anchor(callsign) + ("/" + esc(suffix) if suffix else "")
    return "{} - {}{}, IP {} ({}) - {}".format(
        stamp, "", who, esc(ip), esc(proto),
        text)


def plural(n: int, singular: str, plural_form: str) -> str:
    return "{} {}".format(n, singular if n == 1 else plural_form)


def parse_time(text: str) -> Optional[float]:
    """Parse 'Monday Mon Dec 14 11:29:38 2026' (locale independent)."""
    m = TIME_RE.search(text or "")
    if not m or m.group(1) not in MONTHS:
        return None
    try:
        return datetime(int(m.group(6)), MONTHS[m.group(1)], int(m.group(2)),
                        int(m.group(3)), int(m.group(4)),
                        int(m.group(5))).timestamp()
    except ValueError:
        return None


def short_time(text: str) -> str:
    m = TIME_RE.search(text or "")
    return "{}:{}:{}".format(m.group(3), m.group(4), m.group(5)) if m else "?"


def split_node(raw: str):
    """'PP5PK   B' -> ('PP5PK', 'B'); 'PY2DES  ' -> ('PY2DES', '')."""
    raw = raw or ""
    return raw[:8].strip(), raw[8:9].strip()


# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

@dataclass
class Config:
    host: str
    port: int
    key: str
    xml_path: str
    token: str
    chat_id: str
    panel_thread: Optional[int]
    events_chat_id: str
    events_thread: Optional[int]
    blocks_chat_id: str
    blocks_thread: Optional[int]
    blocks_silent: bool
    ref_name: str
    block_alerts: bool
    journal_unit: str
    qrz_preview: bool
    activity_lines: int
    state_file: str
    users_db: str
    ignore: List[str]
    min_tx: float
    panel_interval: float
    resync: float
    ping: float
    xml_wait: float
    notify_tx: bool
    notify_links: bool
    silent: bool
    qrz_links: bool
    dry_run: bool

    @staticmethod
    def from_env(dry_run: bool) -> "Config":
        def get(name, default=""):
            return os.environ.get(name, default).strip()

        def flag(name, default):
            value = os.environ.get(name)
            if value is None:
                return default
            return value.strip().lower() in ("1", "true", "yes", "on")

        def opt_int(name):
            value = get(name)
            return int(value) if value else None

        cfg = Config(
            host=get("XLX_JSON_HOST", "127.0.0.1"),
            port=int(get("XLX_JSON_PORT", "10001")),
            key=get("XLX_JSON_KEY"),
            xml_path=get("XLX_XML_PATH", "/var/log/xlxd.xml"),
            token=get("TG_TOKEN"),
            chat_id=get("TG_CHAT_ID"),
            panel_thread=opt_int("TG_PANEL_THREAD_ID"),
            # Events go to the panel chat unless another one is configured
            events_chat_id=get("TG_EVENTS_CHAT_ID") or get("TG_CHAT_ID"),
            events_thread=opt_int("TG_EVENTS_THREAD_ID"),
            # Gatekeeper block alerts
            blocks_chat_id=get("TG_BLOCKS_CHAT_ID") or get("TG_CHAT_ID"),
            blocks_thread=opt_int("TG_BLOCKS_THREAD_ID"),
            blocks_silent=flag("XLX_BLOCK_SILENT", False),
            ref_name=get("XLX_BLOCK_REF_NAME"),
            block_alerts=flag("XLX_BLOCK_ALERTS", False),
            journal_unit=get("XLX_BLOCK_JOURNAL_UNIT", "xlxd.service"),
            qrz_preview=flag("XLX_BLOCK_QRZ_PREVIEW", False),
            activity_lines=int(get("XLX_ACTIVITY_LINES", "5")),
            state_file=get("XLX_BOT_STATE",
                           "/var/lib/xlx_dashboard_bot/state.json"),
            # Callsigns whose activity is not reported (automatic pingers)
            ignore=[w.upper() for w in
                    re.split(r"[\s,;]+", get("XLX_IGNORE_CALLSIGNS")) if w],
            # Empty value disables the name lookup
            users_db=get("XLX_USERS_DB", "/var/lib/xlx_dashboard_bot/users.db"),
            min_tx=float(get("XLX_MIN_TX_SECONDS", "1")),
            panel_interval=float(get("XLX_PANEL_INTERVAL", "5")),
            resync=float(get("XLX_RESYNC_SECONDS", "120")),
            ping=float(get("XLX_PING_SECONDS", "30")),
            xml_wait=float(get("XLX_XML_WAIT_SECONDS", "12")),
            notify_tx=flag("XLX_NOTIFY_TX", True),
            notify_links=flag("XLX_NOTIFY_LINKS", True),
            silent=flag("XLX_TG_SILENT", True),
            qrz_links=flag("XLX_QRZ_LINKS", True),
            dry_run=dry_run,
        )
        if not cfg.key:
            sys.exit("XLX_JSON_KEY is not set")
        if not dry_run and not (cfg.token and cfg.chat_id):
            sys.exit("TG_TOKEN and TG_CHAT_ID must be set (or use --dry-run)")
        return cfg


# --------------------------------------------------------------------------
# Operator database
# --------------------------------------------------------------------------

class UserDb:
    """Read-only lookup of callsign -> (name, "City, ST - Country").

    The SQLite file is built by users_db/create_user_db.php. It is replaced
    atomically when it is rebuilt, so the file is re-checked every minute and
    reopened when it changed. A missing database is not an error: the bot just
    runs without names. Used from the monitor thread only.
    """

    CHECK_EVERY = 60.0

    def __init__(self, path: str):
        self.path = path
        self.conn: Optional[sqlite3.Connection] = None
        self.stamp: Optional[tuple] = None
        self.has_country = False
        self.cache: Dict[str, Optional[Tuple[str, str]]] = {}
        self.last_check = 0.0
        self.warned = False
        if path:
            self._refresh(force=True)

    def _refresh(self, force: bool = False) -> None:
        now = time.monotonic()
        if not force and now - self.last_check < self.CHECK_EVERY:
            return
        self.last_check = now
        try:
            st = os.stat(self.path)
        except OSError:
            if self.conn is None and not self.warned:
                log.warning("Users database %s not found: running without "
                            "operator names", self.path)
                self.warned = True
            return
        stamp = (st.st_ino, st.st_mtime, st.st_size)
        if stamp == self.stamp:
            return
        try:
            uri = "file:{}?mode=ro".format(urllib.parse.quote(self.path))
            conn = sqlite3.connect(uri, uri=True, check_same_thread=False)
            cols = [r[1] for r in conn.execute("PRAGMA table_info(users)")]
            if "callsign" not in cols or "name" not in cols:
                raise sqlite3.DatabaseError("no users table")
        except sqlite3.Error as exc:
            log.warning("Cannot open users database %s: %s", self.path, exc)
            return
        if self.conn is not None:
            self.conn.close()
        self.conn = conn
        self.stamp = stamp
        self.has_country = "country" in cols
        self.cache.clear()
        self.warned = False
        log.info("Users database loaded: %s", self.path)

    def lookup(self, callsign: str) -> Optional[Tuple[str, str]]:
        """Returns (name, location) or None. Either part can be empty."""
        if not self.path or not callsign:
            return None
        self._refresh()
        if self.conn is None:
            return None
        key = callsign.strip().upper()
        if key in self.cache:
            return self.cache[key]
        result = self._query(key)
        if result is None and "/" in key:
            result = self._query(key.split("/")[0])  # PP5PK/P -> PP5PK
        self.cache[key] = result
        return result

    def _query(self, key: str) -> Optional[Tuple[str, str]]:
        sql = ("SELECT name, city_state{} FROM users WHERE callsign = ?"
               .format(", country" if self.has_country else ""))
        try:
            row = self.conn.execute(sql, (key,)).fetchone()
        except sqlite3.Error as exc:
            log.warning("Users database query failed: %s", exc)
            return None
        if not row:
            return None
        name = " ".join((row[0] or "").split())
        place = (row[1] or "").strip(" ,")
        country = (row[2] or "").strip() if self.has_country else ""
        location = " - ".join(p for p in (place, country) if p)
        if not name and not location:
            return None
        return name, location


# --------------------------------------------------------------------------
# Output sinks
# --------------------------------------------------------------------------

class ConsoleSink:
    """Dry-run sink: prints everything instead of sending it."""

    @staticmethod
    def _plain(text: str) -> str:
        return html.unescape(re.sub(r"<[^>]+>", "", text))

    def send_event(self, text: str) -> None:
        print("[EVENT] " + self._plain(text).replace("\n", "\n        "),
              flush=True)

    def send_alert(self, text: str, callsign: str) -> None:
        print("[ALERT] " + self._plain(text), flush=True)

    def set_panel(self, text: str) -> None:
        print("[PANEL]\n" + self._plain(text), flush=True)

    def stop(self) -> None:
        pass


class TelegramSink:
    """Sends events as new messages and keeps one panel message edited."""

    def __init__(self, cfg: Config):
        self.token = cfg.token
        # The panel and the events can live in different chats or topics
        self.chat_id = cfg.chat_id
        self.panel_thread = cfg.panel_thread
        self.events_chat = cfg.events_chat_id
        self.events_thread = cfg.events_thread
        self.blocks_chat = cfg.blocks_chat_id
        self.blocks_thread = cfg.blocks_thread
        self.blocks_silent = cfg.blocks_silent
        self.qrz_preview = cfg.qrz_preview
        self.silent = cfg.silent
        self.panel_interval = cfg.panel_interval
        self.state_file = cfg.state_file
        # (route, text, callsign for the preview card); route is "events"
        # or "alerts"
        self.events: "queue.Queue[tuple]" = queue.Queue(maxsize=200)
        self.lock = threading.Lock()
        self.panel_text: Optional[str] = None
        self.sent_panel: Optional[str] = None
        self.message_id: Optional[int] = self._load_state()
        self.stop_evt = threading.Event()
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    # -- public API (called from the monitor thread)

    def send_event(self, text: str) -> None:
        self._enqueue(("events", text, None))

    def send_alert(self, text: str, callsign: str) -> None:
        self._enqueue(("alerts", text, callsign))

    def _enqueue(self, item: tuple) -> None:
        try:
            self.events.put_nowait(item)
        except queue.Full:
            log.warning("Telegram event queue full, dropping a message")

    def set_panel(self, text: str) -> None:
        with self.lock:
            self.panel_text = text

    def stop(self) -> None:
        self.stop_evt.set()
        self.thread.join(timeout=5)

    # -- state

    def _load_state(self) -> Optional[int]:
        try:
            with open(self.state_file, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if (str(data.get("chat_id")) == str(self.chat_id) and
                    data.get("thread_id") == self.panel_thread):
                return int(data["message_id"])
        except (OSError, ValueError, KeyError, TypeError):
            pass
        return None

    def _save_state(self) -> None:
        try:
            os.makedirs(os.path.dirname(self.state_file), exist_ok=True)
            with open(self.state_file, "w", encoding="utf-8") as fh:
                json.dump({"chat_id": str(self.chat_id),
                           "thread_id": self.panel_thread,
                           "message_id": self.message_id}, fh)
        except OSError as exc:
            log.warning("Cannot save state file: %s", exc)

    # -- Telegram API

    def _call(self, method: str, payload: dict) -> Optional[dict]:
        url = "https://api.telegram.org/bot{}/{}".format(self.token, method)
        req = urllib.request.Request(
            url, data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as exc:
            try:
                body = json.load(exc)
            except Exception:  # noqa: BLE001
                body = {"ok": False, "description": "HTTP %s" % exc.code}
            body["_status"] = exc.code
            return body
        except Exception as exc:  # noqa: BLE001
            # Never log the URL: it contains the bot token.
            log.warning("Telegram %s failed: %s", method, type(exc).__name__)
            return None

    @staticmethod
    def _base(chat_id: str) -> dict:
        return {"chat_id": chat_id, "parse_mode": "HTML",
                "disable_web_page_preview": True}

    def _send_text(self, text: str, chat_id: str,
                   thread_id: Optional[int] = None, silent: bool = True,
                   preview_call: Optional[str] = None) -> Optional[dict]:
        payload = self._base(chat_id)
        payload["text"] = text
        payload["disable_notification"] = silent
        if preview_call and self.qrz_preview:
            # QRZ.com card of the callsign (the former ENABLE_PREVIEW)
            payload.pop("disable_web_page_preview", None)
            payload["link_preview_options"] = {
                "url": QRZ_URL + urllib.parse.quote(preview_call, safe=""),
                "is_disabled": False, "prefer_large_media": True}
        # Telegram rejects message_thread_id=1: the General topic of a forum
        # group is addressed by leaving the thread id out.
        if thread_id is not None and thread_id != 1:
            payload["message_thread_id"] = thread_id
        for _ in range(3):
            res = self._call("sendMessage", payload)
            if res and res.get("ok"):
                return res
            if res and res.get("_status") == 429:
                wait = res.get("parameters", {}).get("retry_after", 5)
                time.sleep(float(wait) + 1)
                continue
            log.warning("sendMessage failed (chat %s, thread %s): %s",
                        chat_id, thread_id,
                        (res or {}).get("description", "no response"))
            time.sleep(2)
        return None

    def _push_panel(self, text: str) -> None:
        if self.message_id is not None:
            payload = self._base(self.chat_id)
            payload["message_id"] = self.message_id
            payload["text"] = text
            res = self._call("editMessageText", payload)
            if res and res.get("ok"):
                self.sent_panel = text
                return
            desc = (res or {}).get("description", "")
            if "not modified" in desc:
                self.sent_panel = text
                return
            if res and res.get("_status") == 429:
                wait = res.get("parameters", {}).get("retry_after", 5)
                time.sleep(float(wait) + 1)
                return
            if "not found" in desc or "can't be edited" in desc:
                self.message_id = None
            else:
                log.warning("editMessageText failed: %s", desc or "no response")
                return
        res = self._send_text(text, self.chat_id, self.panel_thread,
                              self.silent)
        if res and res.get("ok"):
            self.message_id = res["result"]["message_id"]
            self.sent_panel = text
            self._save_state()

    def _loop(self) -> None:
        last_panel = 0.0
        while not self.stop_evt.is_set():
            try:
                item = self.events.get(timeout=1.0)
            except queue.Empty:
                item = None
            if item is not None:
                route, text, call = item
                if route == "alerts":
                    self._send_text(text, self.blocks_chat, self.blocks_thread,
                                    self.blocks_silent, call)
                else:
                    self._send_text(text, self.events_chat,
                                    self.events_thread, self.silent)
                time.sleep(1.1)
            with self.lock:
                panel = self.panel_text
            if (panel is not None and panel != self.sent_panel and
                    time.monotonic() - last_panel >= self.panel_interval):
                self._push_panel(panel)
                last_panel = time.monotonic()


# --------------------------------------------------------------------------
# Monitor
# --------------------------------------------------------------------------

@dataclass
class Tx:
    callsign: str
    node: str
    node_module: str
    ts: float
    started: float
    duration: float = 0.0
    module: Optional[str] = None
    peer: Optional[str] = None
    proto: Optional[str] = None
    confirmed: bool = False


@dataclass
class Event:
    kind: str
    data: dict
    created_wall: float
    deadline: float


class Monitor:
    def __init__(self, cfg: Config, sink):
        self.cfg = cfg
        self.sink = sink
        self.users = UserDb(cfg.users_db)
        self.ignored_seen: set = set()
        self.stop = False
        self.sock: Optional[socket.socket] = None

        self.reflector = ""
        self.modules: List[str] = []
        self.nodes: List[dict] = []
        self.node_keys: Optional[set] = None
        self.stations: List[dict] = []
        self.active: Dict[str, Tx] = {}
        self.pending_removals: List[dict] = []
        self.deferred: List[Event] = []
        # Newest first: (epoch time, one-line HTML text)
        self.activity: List[tuple] = []

        self.xml_mtime: Optional[float] = None
        self.xml_nodes: Dict[tuple, dict] = {}
        self.last_ip: Dict[tuple, str] = {}
        self.xml_peers: Dict[str, dict] = {}
        self.xml_stations: List[dict] = []
        self.xml_warned = False

        self.last_body: Optional[str] = None
        self.unknown_seen: set = set()
        self.started_at = time.monotonic()
        self.last_ping = 0.0
        self.last_hello = 0.0

    # ---- feed transport -------------------------------------------------

    def open_socket(self) -> None:
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.connect((self.cfg.host, self.cfg.port))
        self.sock.settimeout(1.0)

    def send_cmd(self, cmd: str) -> None:
        try:
            self.sock.send("{} {}".format(cmd, self.cfg.key).encode())
        except OSError as exc:
            log.warning("Cannot send %s: %s", cmd, exc)

    def run(self) -> None:
        self.open_socket()
        log.info("Connecting to %s:%d", self.cfg.host, self.cfg.port)
        # monotonic() counts from boot, so the first hello is sent explicitly
        self.send_cmd("hello")
        self.last_hello = self.last_ping = time.monotonic()
        while not self.stop:
            now = time.monotonic()
            if now - self.last_hello >= self.cfg.resync:
                self.send_cmd("hello")
                self.last_hello = self.last_ping = now
            elif now - self.last_ping >= self.cfg.ping:
                self.send_cmd("ping")
                self.last_ping = now
            data = None
            try:
                data = self.sock.recv(65535)
            except socket.timeout:
                pass
            except OSError as exc:
                log.warning("Feed socket error: %s", exc)
                time.sleep(1)
            if data:
                self.handle_datagram(data)
            self.tick()
        self.send_cmd("bye")

    # ---- ignore list ----------------------------------------------------

    def is_ignored(self, callsign: str) -> bool:
        """True for callsigns listed in XLX_IGNORE_CALLSIGNS (wildcards ok)."""
        call = callsign.strip().upper()
        if not call or not self.cfg.ignore:
            return False
        hit = any(fnmatch.fnmatchcase(call, pat) for pat in self.cfg.ignore)
        if hit and call not in self.ignored_seen:
            self.ignored_seen.add(call)
            log.info("Ignoring activity of %s (XLX_IGNORE_CALLSIGNS)", call)
        return hit

    def ref_label(self) -> str:
        return self.cfg.ref_name or self.reflector or "XLX"

    # ---- feed packets ---------------------------------------------------

    def handle_datagram(self, data: bytes) -> None:
        try:
            obj = json.loads(data.decode("utf-8", errors="replace"))
            self.on_packet(obj)
        except ValueError:
            log.warning("Invalid JSON datagram (%d bytes) ignored", len(data))
        except Exception:  # noqa: BLE001
            log.exception("Error while handling a packet")

    def on_packet(self, obj: dict) -> None:
        if "reflector" in obj:
            self.reflector = str(obj["reflector"]).strip()
            self.modules = [str(m).strip() for m in obj.get("modules", [])]
        elif "nodes" in obj:
            self.on_nodes(obj["nodes"])
        elif "stations" in obj:
            self.on_stations(obj["stations"])
        elif "onair" in obj:
            self.on_onair(str(obj["onair"]).strip())
        elif "offair" in obj:
            self.on_offair(str(obj["offair"]).strip())
        else:
            key = ",".join(sorted(obj.keys()))
            if key not in self.unknown_seen:
                self.unknown_seen.add(key)
                log.info("Unknown packet type: %s", json.dumps(obj)[:300])

    def on_stations(self, items: list) -> None:
        stations = []
        for s in items:
            stations.append({
                "callsign": str(s.get("callsign", "")).strip(),
                "node": str(s.get("node", "")).strip(),
                "module": str(s.get("module", "")).strip(),
                "time": str(s.get("time", "")),
                "ts": parse_time(str(s.get("time", ""))),
            })
        self.stations = stations

    def on_onair(self, callsign: str) -> None:
        if self.is_ignored(callsign):
            return
        st = next((s for s in self.stations if s["callsign"] == callsign),
                  None)
        now_wall = time.time()
        if st and st["ts"] is not None and abs(now_wall - st["ts"]) <= 5:
            tx = Tx(callsign, st["node"], st["module"], st["ts"],
                    time.monotonic())
        else:
            tx = Tx(callsign, "", "", now_wall, time.monotonic())
        self.active[callsign] = tx
        self.try_resolve(tx)

    def on_offair(self, callsign: str) -> None:
        tx = self.active.pop(callsign, None)
        if tx is None:
            return
        tx.duration = time.monotonic() - tx.started
        self.try_resolve(tx)
        if tx.duration >= self.cfg.min_tx:
            self.add_deferred("tx", {"tx": tx})

    # ---- nodes / link changes ------------------------------------------

    def on_nodes(self, items: list) -> None:
        nodes = []
        for n in items:
            nodes.append({
                "callsign": str(n.get("callsign", "")).strip(),
                "module": str(n.get("module", "")).strip(),
                "linkedto": str(n.get("linkedto", "")).strip(),
            })
        self.nodes = nodes
        # Ignored nodes stay in the lists but never generate link events
        new = {(n["callsign"], n["module"], n["linkedto"]) for n in nodes
               if not self.is_ignored(n["callsign"])}
        old = self.node_keys
        self.node_keys = new
        if old is None:
            return  # first snapshot is only the baseline
        removed = old - new
        added = new - old

        # DPlus: module unknown at connect time, learned on first transmission
        for r in sorted(removed):
            if r[2] != "":
                continue
            match = next((a for a in sorted(added)
                          if a[0] == r[0] and a[2] != ""), None)
            if match:
                removed.discard(r)
                added.discard(match)
                self.add_deferred("learned", {
                    "callsign": match[0], "module": match[1],
                    "linked": match[2]})

        # Same node, different module, inside one snapshot
        for r in sorted(removed):
            match = next((a for a in sorted(added)
                          if a[0] == r[0] and a[1] == r[1]), None)
            if match:
                removed.discard(r)
                added.discard(match)
                self.add_deferred("moved", {
                    "callsign": r[0], "module": r[1],
                    "from": r[2], "to": match[2]})

        # Re-appearances of nodes that disappeared a moment ago
        for a in sorted(added):
            same = next((p for p in self.pending_removals
                         if (p["callsign"], p["module"], p["linked"]) == a),
                        None)
            if same:
                self.pending_removals.remove(same)
                added.discard(a)
                continue
            pend = next((p for p in self.pending_removals
                         if p["callsign"] == a[0] and p["module"] == a[1]),
                        None)
            if pend:
                self.pending_removals.remove(pend)
                self.add_deferred("moved", {
                    "callsign": a[0], "module": a[1],
                    "from": pend["linked"], "to": a[2]})
            else:
                self.add_deferred("connect", {
                    "callsign": a[0], "module": a[1], "linked": a[2]})

        # Disappearances are held back briefly so a module change done as
        # "disconnect + connect" in two snapshots is reported as one move.
        deadline = time.monotonic() + 3.0
        for r in sorted(removed):
            self.pending_removals.append({
                "callsign": r[0], "module": r[1], "linked": r[2],
                "deadline": deadline})

    # ---- XML file -------------------------------------------------------

    def reload_xml(self) -> None:
        path = self.cfg.xml_path
        if not path:
            return
        try:
            mtime = os.stat(path).st_mtime
        except OSError:
            if (not self.xml_warned and
                    time.monotonic() - self.started_at > 60):
                log.warning("XML file %s not readable", path)
                self.xml_warned = True
            return
        if mtime == self.xml_mtime:
            return
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                text = fh.read()
        except OSError:
            return
        parsed = self.parse_xml(text)
        if parsed is None:
            return  # probably caught while being rewritten; retry next tick
        self.xml_nodes, self.xml_peers, self.xml_stations = parsed
        for key, info in self.xml_nodes.items():
            if info.get("ip"):
                self.last_ip[key] = info["ip"]  # kept for the disconnect message
        self.xml_mtime = mtime
        for tx in self.active.values():
            self.try_resolve(tx)

    @staticmethod
    def parse_xml(text: str):
        """xlxd's status file is not well-formed XML (several root elements,
        tag names with spaces), so it is parsed with regular expressions."""
        def blocks(tag):
            for m in re.finditer(r"<{0}>(.*?)</{0}>".format(tag), text, re.S):
                yield dict(FIELD_RE.findall(m.group(1)))

        if "</" not in text:
            return None
        nodes: Dict[tuple, dict] = {}
        for f in blocks("NODE"):
            call, mod = split_node(f.get("Callsign", ""))
            nodes[(call, mod)] = {
                "proto": f.get("Protocol", "").strip() or None,
                "linked": f.get("LinkedModule", "").strip(),
                "ip": f.get("IP", "").strip() or None,
            }
        peers: Dict[str, dict] = {}
        for f in blocks("PEER"):
            call = f.get("Callsign", "").strip()
            peers[call] = {
                "proto": f.get("Protocol", "").strip() or "XLX",
                "modules": f.get("LinkedModule", "").strip(),
                "ip": f.get("IP", "").strip() or None,
            }
        stations: List[dict] = []
        for f in blocks("STATION"):
            raw = f.get("Callsign", "")
            call = raw.split("/")[0].strip()
            node, nmod = split_node(f.get("Via node", ""))
            t = f.get("LastHeardTime", "")
            stations.append({
                "callsign": call,
                "node": node,
                "node_module": nmod,
                "module": f.get("On module", "").strip(),
                "peer": f.get("Via peer", "").strip(),
                "time": t,
                "ts": parse_time(t),
            })
        return nodes, peers, stations

    # ---- module resolution ---------------------------------------------

    def match_xml_station(self, tx: Tx) -> Optional[dict]:
        for s in self.xml_stations:
            if s["callsign"] != tx.callsign or s["ts"] is None:
                continue
            if tx.node and (s["node"], s["node_module"]) != (
                    tx.node, tx.node_module):
                continue
            if abs(s["ts"] - tx.ts) <= 2:
                return s
        return None

    def lookup_node_module(self, node: str, nmod: str) -> Optional[str]:
        for n in self.nodes:
            if (n["callsign"] == node and n["module"] == nmod and
                    n["linkedto"]):
                return n["linkedto"]
        return None

    def try_resolve(self, tx: Tx) -> None:
        s = self.match_xml_station(tx)
        if s:
            tx.module = s["module"] or tx.module
            tx.peer = (s["peer"] if s["peer"] and
                       s["peer"] != self.reflector else None)
            tx.confirmed = True
            return
        if not tx.module and tx.node:
            tx.module = self.lookup_node_module(tx.node, tx.node_module)

    # ---- rendering ------------------------------------------------------

    def node_label(self, callsign: str, module: str) -> str:
        if callsign in self.xml_peers:
            return "{} (link)".format(callsign)
        return "{} {}".format(callsign, module).strip()

    def find_node(self, callsign: str, module: str) -> Optional[tuple]:
        """Key of a node in the XML: an exact callsign + module match, or the
        module-less entry of a DPlus node (it has no module letter in the
        node list but transmits through one). Never a different module of
        the same callsign: PP5PK A behind a link is not PP5PK B."""
        for key in ((callsign, module), (callsign, "")):
            if key in self.xml_nodes:
                return key
        return None

    def protocol_of(self, callsign: str, module: str) -> Optional[str]:
        if callsign in self.xml_peers:
            return self.xml_peers[callsign].get("proto")
        key = self.find_node(callsign, module)
        return self.xml_nodes[key].get("proto") if key else None

    def cs(self, callsign: str) -> str:
        """Callsign as HTML, linked to its QRZ.com page when it is a person's
        or a station's callsign (not a link/peer name) and links are on."""
        text = esc(callsign)
        if (not self.cfg.qrz_links or callsign in self.xml_peers
                or not CALLSIGN_RE.fullmatch(callsign.upper())):
            return text
        base = callsign.upper().split("/")[0]  # PP5PK/P -> page of PP5PK
        return '<a href="{}{}">{}</a>'.format(
            QRZ_URL, urllib.parse.quote(base, safe=""), text)

    def node_html(self, node: str, nmod: str, link: bool = True) -> str:
        """'PP5PK B' with the callsign linked ('?' when unknown)."""
        if not node:
            return esc(nmod) or "?"
        call = self.cs(node) if link else esc(node)
        return call + (" " + esc(nmod) if nmod else "")

    def route(self, node, nmod, peer=None, speaker="") -> str:
        # When the gateway is the speaker's own station only the speaker's
        # callsign is a link
        via = self.node_html(node, nmod, link=node != speaker)
        if peer:
            return "via {} ({})".format(esc(peer), via)
        return "via " + via

    def name_of(self, callsign: str) -> str:
        if callsign in self.xml_peers:
            return ""
        found = self.users.lookup(callsign)
        return found[0] if found else ""

    def location_of(self, callsign: str) -> str:
        found = self.users.lookup(callsign)
        return found[1] if found else ""

    def name_suffix(self, callsign: str) -> str:
        """', Daniel Kondlatsch' or '' when the operator is unknown."""
        name = self.name_of(callsign)
        return ", " + name if name else ""

    def tx_route(self, tx: Tx, ip: bool = False) -> str:
        # The gateway's name is only added when it is not the speaker's own
        # station, otherwise the same person would be listed twice.
        gateway = self.node_html(tx.node, tx.node_module,
                                 link=tx.node != tx.callsign)
        if ip and tx.node and not tx.peer:
            # 'via PP5PK B, IP x.x.x.x': the IP follows the gateway's callsign
            gateway += self.ip_text(tx.node, tx.node_module)
        if tx.node and tx.node != tx.callsign:
            gateway += esc(self.name_suffix(tx.node))
        if tx.peer:
            # Through a link the gateway is the link: 'via XLXBRA, IP x (node)'
            text = "via {}{} ({})".format(
                esc(tx.peer), self.peer_ip_text(tx.peer) if ip else "",
                gateway)
        else:
            text = "via " + gateway
        text += " \u2192 module {}".format(esc(tx.module or "?"))
        # The protocol is the one of the gateway's own entry in the node list.
        # (The suffix after the callsign in the heard list is whatever the
        # operator typed into the radio, e.g. ID52 or D75.) Through a link
        # xlxd does not know which protocol the speaker used on the other
        # reflector, and the link's own (XLX) would be misleading: none shown.
        proto = None if tx.peer else self.protocol_of(tx.node, tx.node_module)
        if proto:
            text += " \u00b7 " + esc(proto)
        return text

    def render_tx(self, tx: Tx, ip: bool = False) -> str:
        return "\U0001F399 <b>{}</b>{} \u00b7 {:.0f} s\n{}".format(
            self.cs(tx.callsign), esc(self.name_suffix(tx.callsign)),
            tx.duration, self.tx_route(tx, ip))

    def ip_text(self, callsign: str, module: str, loose: bool = False) -> str:
        """', IP x.x.x.x' of a node, or '' when unknown (and for links to
        other reflectors). A node that already left uses the last IP seen.
        Only an exact callsign + module match counts, because the same
        callsign can be a different node on another reflector behind a link
        (PP5PK A) and on this one (PP5PK B). `loose` also accepts the only
        known node with that callsign (DPlus nodes get their module later)."""
        if not callsign or callsign in self.xml_peers:
            return ""
        ip = None
        for key in ((callsign, module), (callsign, "")):
            ip = (self.xml_nodes.get(key) or {}).get("ip") or self.last_ip.get(key)
            if ip:
                break
        if not ip and loose:
            found = {v for (c, _m), v in self.last_ip.items() if c == callsign}
            ip = found.pop() if len(found) == 1 else None
        return ", IP " + esc(ip) if ip else ""

    def peer_ip_text(self, peer: str) -> str:
        ip = (self.xml_peers.get(peer) or {}).get("ip")
        return ", IP " + esc(ip) if ip else ""

    def render_link(self, kind: str, d: dict, ip: bool = False) -> str:
        # '<b>M0SVU B</b>, Tiago Guizzo,' - the name sits right after the node
        if d["callsign"] in self.xml_peers:
            who = "<b>{}</b>".format(
                esc(self.node_label(d["callsign"], d["module"])))
        else:
            who = "<b>{}</b>".format(
                self.node_html(d["callsign"], d["module"]))
        ipt = (self.ip_text(d["callsign"], d["module"], loose=True)
               if ip else "")
        who += ipt  # 'PP5PK B, IP x.x.x.x' then ', Daniel,'
        name = self.name_of(d["callsign"])
        if name:
            who += ", {},".format(esc(name))
        elif ipt:
            who += ","
        if kind == "connect":
            proto = self.protocol_of(d["callsign"], d["module"])
            proto_txt = " ({})".format(esc(proto)) if proto else ""
            if d["linked"]:
                return "\U0001F517 {} connected to module <b>{}</b>{}".format(
                    who, esc(d["linked"]), proto_txt)
            return ("\U0001F517 {} connected{} \u00b7 "
                    "module not defined yet".format(who, proto_txt))
        if kind == "moved":
            return ("\U0001F500 {} moved from module {} to "
                    "<b>{}</b>".format(who, esc(d["from"] or "?"),
                                       esc(d["to"] or "?")))
        if kind == "learned":
            return ("\u2139\ufe0f {} identified on module "
                    "<b>{}</b>".format(who, esc(d["linked"])))
        # disconnect
        where = " from module {}".format(esc(d["linked"])) if d["linked"] else ""
        return "\u274C {} disconnected{}".format(who, where)

    def render_panel_body(self, compact: bool = False) -> str:
        lines: List[str] = []
        if self.active:
            for tx in self.active.values():
                # 'CALL, Name, City, ST - Country, on air · via ...'
                who = "<b>{}</b>".format(self.cs(tx.callsign))
                extra = [p for p in (self.name_of(tx.callsign),
                                     self.location_of(tx.callsign)) if p]
                if extra:
                    who += ", " + esc(", ".join(extra)) + ","
                lines.append("\U0001F534 {} on air \u00b7 {}".format(
                    who, self.tx_route(tx, ip=True)))
        else:
            lines.append("\U0001F7E2 Idle")
        peers = {n["callsign"] for n in self.nodes
                 if n["callsign"] in self.xml_peers}
        n_nodes = len([n for n in self.nodes
                       if n["callsign"] not in self.xml_peers])
        lines.append("{} \u00b7 {}".format(
            plural(n_nodes, "station", "stations"),
            plural(len(peers), "link", "links")))

        groups: Dict[str, List[dict]] = {}
        for n in self.nodes:
            groups.setdefault(n["linkedto"], []).append(n)
        order = [m for m in self.modules if m in groups]
        order += sorted(m for m in groups if m and m not in order)
        if "" in groups:
            order.append("")
        for mod in order:
            members = groups[mod]
            title = ("Module {}".format(mod) if mod
                     else "Module not defined")
            if compact:
                lines.append("<b>{}</b>: {}".format(esc(title), len(members)))
                continue
            labels = []
            for n in members:
                text = self.node_label(n["callsign"], n["module"])
                if n["callsign"] in self.xml_peers:
                    shown = esc(text)
                else:
                    shown = (self.node_html(n["callsign"], n["module"])
                             + self.ip_text(n["callsign"], n["module"]))
                proto = self.protocol_of(n["callsign"], n["module"])
                if proto and n["callsign"] not in self.xml_peers:
                    shown += " ({})".format(esc(proto))
                # Sorted by callsign; the operator's name comes first
                name = self.name_of(n["callsign"])
                labels.append((text, (esc(name) + ", " if name else "")
                               + shown))
            # One node per line: a long list wrapped in the middle of a
            # callsign in the narrow Telegram bubble
            lines.append("<b>{}</b> ({}):".format(esc(title), len(members)))
            lines.extend(shown for _, shown in sorted(labels))

        lines.append("")
        lines.append("<b>Last heard</b>")
        if self.xml_stations:
            for s in self.xml_stations[:5]:
                lines.append("{} {} {} \u2192 {}".format(
                    short_time(s["time"]), self.cs(s["callsign"]),
                    self.route(s["node"], s["node_module"],
                               s["peer"] if s["peer"] != self.reflector
                               else None, speaker=s["callsign"]),
                    esc(s["module"] or "?")))
        else:
            for s in self.stations[:5]:
                lines.append("{} {} {}".format(
                    short_time(s["time"]), self.cs(s["callsign"]),
                    self.route(s["node"], s["module"],
                               speaker=s["callsign"])))

        if self.activity:
            lines.append("")
            lines.append("<b>Recent activity</b>")
            limit = 5 if compact else len(self.activity)
            for when, text in self.activity[:limit]:
                lines.append("{} {}".format(
                    time.strftime("%H:%M:%S", time.localtime(when)), text))
        return "\n".join(lines)

    def update_panel(self) -> None:
        if self.node_keys is None:
            return
        body = self.render_panel_body()
        if plain_len(body) > TG_MAX_CHARS:
            body = self.render_panel_body(compact=True)
            # Cut at a line end so an HTML tag is never split in half
            while plain_len(body) > TG_MAX_CHARS and "\n" in body:
                body = body.rsplit("\n", 1)[0]
        if body != self.last_body:
            self.last_body = body
            header = "<b>\U0001F4E1 {}</b> \u00b7 {}".format(
                esc(self.reflector or "XLX"), time.strftime("%H:%M:%S"))
            self.sink.set_panel(header + "\n" + body)

    # ---- events ---------------------------------------------------------

    def add_deferred(self, kind: str, data: dict) -> None:
        """Events are released after the next XML rewrite (so the protocol
        and the module are known) or after xml_wait seconds."""
        self.deferred.append(Event(
            kind, data, time.time(), time.monotonic() + self.cfg.xml_wait))

    def publish(self, text: str, notify: bool, when: float,
                activity_text: Optional[str] = None) -> None:
        """Adds an event to the panel's recent activity and, when enabled,
        posts it as a message (to the events chat or topic)."""
        limit = self.cfg.activity_lines
        if limit > 0:
            # "Recent activity" shows no IP addresses
            self.activity.append(
                (when, (activity_text or text).replace("\n", " ")))
            self.activity.sort(key=lambda a: a[0], reverse=True)
            del self.activity[limit:]
        if notify:
            self.sink.send_event(text)

    def release(self, ev: Event) -> None:
        if ev.kind == "tx":
            tx = ev.data["tx"]
            self.try_resolve(tx)
            self.publish(self.render_tx(tx, ip=True), self.cfg.notify_tx,
                         tx.ts, self.render_tx(tx))
        else:
            self.publish(self.render_link(ev.kind, ev.data, ip=True),
                         self.cfg.notify_links, ev.created_wall,
                         self.render_link(ev.kind, ev.data))

    def tick(self) -> None:
        now = time.monotonic()
        self.reload_xml()

        for ev in list(self.deferred):
            xml_fresh = (self.xml_mtime is not None and
                         self.xml_mtime > ev.created_wall)
            if xml_fresh or now >= ev.deadline or not self.cfg.xml_path:
                self.deferred.remove(ev)
                self.release(ev)

        for p in list(self.pending_removals):
            if now >= p["deadline"]:
                self.pending_removals.remove(p)
                # The node left 3 s ago, that is how long it was held back
                self.publish(self.render_link("disconnect", p, ip=True),
                             self.cfg.notify_links, time.time() - 3.0,
                             self.render_link("disconnect", p))

        self.update_panel()


# --------------------------------------------------------------------------
# Gatekeeper alerts (xlxd's journal)
# --------------------------------------------------------------------------

class JournalWatcher(threading.Thread):
    """Alerts for stations blocked by xlxd's Gatekeeper.

    A blocked station never connects, so it appears neither in the JSON feed
    nor in the XML file: xlxd only prints a line about it, which is read here
    from the journal of the xlxd service (needs root or the systemd-journal
    group)."""

    def __init__(self, cfg: Config, monitor: Monitor, sink):
        super().__init__(daemon=True)
        self.cfg = cfg
        self.monitor = monitor
        self.sink = sink
        self.proc: Optional[subprocess.Popen] = None
        self.stop_evt = threading.Event()
        self.recent: Dict[tuple, float] = {}

    def stop(self) -> None:
        self.stop_evt.set()
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()

    def run(self) -> None:
        delay = 5.0
        while not self.stop_evt.is_set():
            started = time.monotonic()
            try:
                self.proc = subprocess.Popen(
                    ["journalctl", "-u", self.cfg.journal_unit, "-f", "-n", "0",
                     "-o", "short-iso", "--no-pager"],
                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                    universal_newlines=True, bufsize=1)
            except OSError as exc:
                log.error("Cannot run journalctl (%s): Gatekeeper alerts are "
                          "disabled", exc)
                return
            for line in self.proc.stdout:
                try:
                    self.handle_line(line.rstrip("\n"))
                except Exception:  # noqa: BLE001
                    log.exception("Error while handling a journal line")
            code = self.proc.wait()
            if self.stop_evt.is_set():
                return
            if time.monotonic() - started < 10:
                delay = min(delay * 2, 300.0)
                log.warning("journalctl exited with code %s right after the "
                            "start (permissions?), retrying in %d s",
                            code, delay)
            else:
                delay = 5.0
            self.stop_evt.wait(delay)

    def handle_line(self, line: str) -> None:
        log.debug("Journal: %s", line)
        m = BLOCK_RE.search(line)
        if not m:
            return
        action, callsign, suffix, ip, proto_id = m.groups()
        suffix = re.sub(r"^\s*/?\s*", "", suffix or "").strip()
        if self.monitor.is_ignored(callsign):
            return
        proto = PROTOCOL_NAMES.get(proto_id, "Unknown")
        now = time.time()
        # Anti-spam, same windows as the former bot
        if action == "transmitting":
            key, window = (callsign, "transmitting"), ALERT_TX_WINDOW
        else:
            key, window = (callsign, "linking", proto), ALERT_LINK_WINDOW
        if now - self.recent.get(key, 0.0) < window:
            return
        self.recent[key] = now
        for old in [k for k, t in self.recent.items() if now - t > 120]:
            del self.recent[old]
        when = now
        ts = JOURNAL_TS_RE.match(line)
        if ts:
            try:
                when = datetime.strptime(
                    ts.group(1), "%Y-%m-%dT%H:%M:%S%z").timestamp()
            except ValueError:
                pass
        label = ("Connection attempt on " if action == "linking"
                 else "Transmission attempt on ") + esc(
                     self.monitor.ref_label())
        self.sink.send_alert(
            alert_line(when, callsign, suffix, ip, proto, label), callsign)


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------

def main() -> None:
    ap = argparse.ArgumentParser(
        description="Real-time Telegram monitor for an XLXd reflector")
    ap.add_argument("--dry-run", action="store_true",
                    help="print to the console instead of sending to Telegram")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()

    logging.basicConfig(
        level=(logging.DEBUG if args.verbose or os.environ.get(
            "XLX_DEBUG", "").strip().lower() in ("1", "true", "yes", "on")
            else logging.INFO),
        format="%(asctime)s %(levelname)s %(message)s", stream=sys.stderr)

    cfg = Config.from_env(args.dry_run)
    sink = ConsoleSink() if cfg.dry_run else TelegramSink(cfg)
    monitor = Monitor(cfg, sink)
    watcher = None
    if cfg.block_alerts:
        watcher = JournalWatcher(cfg, monitor, sink)
        watcher.start()

    def shutdown(signum, _frame):
        log.info("Signal %s received, stopping", signum)
        monitor.stop = True

    signal.signal(signal.SIGINT, shutdown)
    signal.signal(signal.SIGTERM, shutdown)

    try:
        monitor.run()
    finally:
        if watcher:
            watcher.stop()
        sink.stop()


if __name__ == "__main__":
    main()
