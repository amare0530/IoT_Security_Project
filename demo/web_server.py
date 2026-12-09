"""Browser view of the live demo.

    python -m demo              opens the demo in the default browser
    python -m demo --auto       same, and plays the tour by itself (~5.5 min)

Starts the same three processes as the terminal view (demo.device,
demo.server, demo.hacker) plus the built-in MQTT broker, then serves one
page on 127.0.0.1. Buttons on the page type commands into those processes;
everything the page shows comes from events the processes print while they
work. Nothing listens beyond this computer.
"""

from __future__ import annotations

import argparse
import inspect
import json
import re
import textwrap
import queue
import sys
import threading
import time
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from demo import attacks  # noqa: E402
from demo.chiplab import ChipLab  # noqa: E402
from demo.launcher import ROLES, Show, find_bundle, parse_args as launcher_args  # noqa: E402

PAGE = Path(__file__).resolve().parent / "web" / "index.html"
MAX_HISTORY = 3000


class WebShow(Show):
    """The tour and processes of Show, reported as events instead of drawn."""

    def __init__(self, args: argparse.Namespace, bundle):
        super().__init__(args, bundle)
        self.role_extra = ["--fast"]  # the page animates; the processes need not
        self.clients: list[queue.Queue] = []
        self.history: list[dict] = []
        self.seq = 0
        self.events_lock = threading.Lock()
        self.started_wall = time.time()
        self.stopping = threading.Event()
        self._dec_cond = threading.Condition()
        self._dec: dict | None = None
        self._dec_seq = 0
        self.lab_lock = threading.Lock()
        self._pkt_lock = threading.Lock()
        self._pkt_window: list[float] = []
        self._pkt_dropped = 0

    # -- events ---------------------------------------------------------------
    def broadcast(self, data: dict) -> None:
        with self.events_lock:
            self.seq += 1
            data = {**data, "seq": self.seq}
            if data["kind"] == "burst" and self.history and self.history[-1]["kind"] == "burst":
                self.history[-1] = data  # a flood of rejects: keep only the latest count
            elif data["kind"] != "state":
                self.history.append(data)
                if len(self.history) > MAX_HISTORY:
                    del self.history[: len(self.history) - MAX_HISTORY]
            clients = list(self.clients)
        for client in clients:
            client.put(data)

    def on_event(self, role, data: dict) -> None:
        if role.name == "server" and data.get("kind") == "decision":
            with self._dec_cond:
                self._dec = data
                self._dec_seq += 1
                self._dec_cond.notify_all()
        self.broadcast({**data, "role": role.name})

    # -- attack lab -----------------------------------------------------------
    def decision_seq(self) -> int:
        with self._dec_cond:
            return self._dec_seq

    def wait_decision(self, after: int, timeout: float) -> dict | None:
        with self._dec_cond:
            self._dec_cond.wait_for(lambda: self._dec_seq > after, timeout)
            return self._dec if self._dec_seq > after else None

    def lab_context(self) -> attacks.Context:
        b = self.bundle
        return attacks.Context(broker=self.host, port=self.port, uid=b.uid, helper=b.helper,
                               device_sram=b.response, attacker_sram=b.other_chip,
                               registry=b.key_registry)

    # -- live packet feed -------------------------------------------------------
    def start_broker(self) -> str:
        label = super().start_broker()
        if self.broker is not None:
            self.broker.on_publish = self.on_packet
        return label

    def on_packet(self, client_id: str, topic: str, payload: bytes) -> None:
        now = time.monotonic()
        with self._pkt_lock:
            self._pkt_window = [t for t in self._pkt_window if now - t < 1.0]
            if len(self._pkt_window) >= 25:   # a flood: count it instead of listing it
                self._pkt_dropped += 1
                return
            self._pkt_window.append(now)
        text = payload.decode("utf-8", "replace")
        self.broadcast({"kind": "pkt", "src": client_id, "topic": topic,
                        "size": len(payload), "payload": text[:220]})

    def flush_dropped(self) -> None:
        while not self.stopping.wait(0.7):
            with self._pkt_lock:
                dropped, self._pkt_dropped = self._pkt_dropped, 0
            if dropped:
                self.broadcast({"kind": "pkt_more", "count": dropped})

    def run_lab(self, aid: str, params: dict | None = None) -> bool:
        """Start one attack in the background. False if another is still running."""
        if not self.lab_lock.acquire(blocking=False):
            return False

        def emit(text: str) -> None:
            self.broadcast({"kind": "lab", "phase": "step", "id": aid, "text": text})

        def work() -> None:
            net = None
            try:
                self.broadcast({"kind": "lab", "phase": "start", "id": aid})
                net = attacks.Net(self.lab_context(), emit,
                                  boot_device=lambda: self.command("device", ""),
                                  decision_seq=self.decision_seq, wait_decision=self.wait_decision)
                result = attacks.ATTACKS[aid]["fn"](net, **(params or {}))
            except ValueError as exc:
                result = {"ok": False, "conclusion": str(exc), "error": True}
            except (attacks.AttackError, OSError) as exc:
                result = {"ok": False, "conclusion": f"展示環境出了問題：{exc}，請按重新開始",
                          "error": True}
            finally:
                if net is not None:
                    net.close()
                self.lab_lock.release()
            self.broadcast({"kind": "lab", "phase": "done", "id": aid, **result})

        threading.Thread(target=work, daemon=True).start()
        return True

    def state(self) -> dict:
        with self.lock:
            step = self.step
            return {
                "kind": "state",
                "step": step,
                "total": len(self.steps) - 1,
                "caption": self.steps[step].caption,
                "notice": self.notice,
                "auto": self.auto,
                "busy_for": max(0.0, self.busy_until - time.monotonic()),
            }

    def state_changed(self) -> None:
        self.broadcast(self.state())

    def info(self) -> dict:
        b = self.bundle
        return {
            "kind": "hello",
            "uid": b.uid,
            "data_label": b.label,
            "synthetic": b.synthetic,
            "other_chip": b.other_chip is not None,
            "broker": self.broker_label,
            "pids": {name: role.proc.pid for name, role in self.roles.items() if role.proc},
            "started": self.started_wall,
        }

    def subscribe(self) -> tuple[queue.Queue, list[dict]]:
        client: queue.Queue = queue.Queue()
        with self.events_lock:
            self.clients.append(client)
            replay = list(self.history)
        return client, replay

    def unsubscribe(self, client: queue.Queue) -> None:
        with self.events_lock:
            if client in self.clients:
                self.clients.remove(client)

    # -- commands -------------------------------------------------------------
    def type_into(self, name: str, line: str, animate: bool = True) -> None:
        super().type_into(name, line, animate=False)

    def restart(self) -> None:
        with self.events_lock:
            self.history.clear()
        super().restart()
        self.broadcast(self.info())
        self.state_changed()

    def craft(self, field: str, value: str) -> None:
        def run() -> None:
            self.type_into("hacker", "2")
            time.sleep(1.2)
            self.type_into("hacker", field)
            if field:
                self.type_into("hacker", value)

        threading.Thread(target=run, daemon=True).start()

    def command(self, role: str, line: str) -> None:
        threading.Thread(target=self.type_into, args=(role, line), daemon=True).start()


def make_handler(show: WebShow, server_ref: dict, chiplab: ChipLab | None = None):
    page = PAGE.read_bytes()
    chips = chiplab or ChipLab()
    chips_lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args) -> None:
            return

        def _send(self, status: int, body: bytes, ctype: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, value: object, status: int = 200) -> None:
            self._send(status, json.dumps(value, ensure_ascii=False).encode("utf-8"),
                       "application/json; charset=utf-8")

        def do_GET(self) -> None:
            url = urlparse(self.path)
            if url.path == "/":
                self._send(200, page, "text/html; charset=utf-8")
            elif url.path == "/events":
                self._events()
            elif url.path == "/api/chips":
                self._json(chips.info())
            elif url.path == "/api/lab/list":
                self._json(attacks.public_list())
            elif url.path == "/api/lab/code":
                aid = parse_qs(url.query).get("id", [""])[0]
                spec = attacks.ATTACKS.get(aid)
                if spec is None:
                    self._json({"error": "unknown attack"}, 404)
                    return
                lines, start = inspect.getsourcelines(spec["fn"])
                skip = next(i for i, line in enumerate(lines) if line.lstrip().startswith("def "))
                lines, start = lines[skip:], start + skip
                segments = [{"title": spec["fn"].__name__, "line": start, "code": "".join(lines)}]
                # then the toolkit methods this attack calls, in the order it calls them
                used = []
                for name in re.findall(r"net\.(\w+)\(", "".join(lines)):
                    if name not in used and callable(getattr(attacks.Net, name, None)):
                        used.append(name)
                for name in used:
                    m_lines, m_start = inspect.getsourcelines(getattr(attacks.Net, name))
                    segments.append({"title": f"Net.{name}", "line": m_start,
                                     "code": textwrap.dedent("".join(m_lines))})
                self._json({"file": "demo/attacks.py", "segments": segments})
            elif url.path == "/api/raw":
                role = parse_qs(url.query).get("role", [""])[0]
                if role not in ROLES:
                    self._json({"error": "unknown role"}, 400)
                    return
                with show.lock:
                    text = show.panes[role].text(blocks=True)[-30000:]
                self._send(200, text.encode("utf-8"), "text/plain; charset=utf-8")
            else:
                self._send(404, b"not found", "text/plain")

        def _events(self) -> None:
            client, replay = show.subscribe()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "keep-alive")
            self.end_headers()

            def emit(data: dict) -> None:
                payload = json.dumps(data, ensure_ascii=False)
                self.wfile.write(f"data: {payload}\n\n".encode("utf-8"))

            try:
                emit(show.info())
                for data in replay:
                    emit({**data, "replay": True})
                emit(show.state())
                self.wfile.flush()
                while not show.stopping.is_set():
                    try:
                        emit(client.get(timeout=10))
                        while not client.empty():
                            emit(client.get_nowait())
                    except queue.Empty:
                        self.wfile.write(b": keep-alive\n\n")
                    self.wfile.flush()
            except (ConnectionError, OSError):
                pass
            finally:
                show.unsubscribe(client)

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads(self.rfile.read(length) or b"{}") if length else {}
            except ValueError:
                self._json({"error": "bad json"}, 400)
                return
            path = urlparse(self.path).path
            if path == "/api/next":
                show.next_step()
            elif path == "/api/auto":
                show.auto = not show.auto
                show.state_changed()
            elif path == "/api/restart":
                threading.Thread(target=show.restart, daemon=True).start()
            elif path == "/api/cmd":
                role, line = body.get("role"), str(body.get("line", ""))
                line = line.replace("\r", " ").replace("\n", " ")[:200]
                if role not in ("device", "hacker"):
                    self._json({"error": "unknown role"}, 400)
                    return
                show.command(role, line)
            elif path == "/api/craft":
                field = str(body.get("field", ""))
                if field not in ("", "uid", "nonce", "timestamp", "hmac"):
                    self._json({"error": "unknown field"}, 400)
                    return
                value = str(body.get("value", "")).replace("\n", " ")[:200]
                show.craft(field, value)
            elif path == "/api/lab/run":
                aid = str(body.get("id", ""))
                if aid not in attacks.ATTACKS:
                    self._json({"error": "unknown attack"}, 400)
                    return
                try:
                    params = attacks.clean_params(aid, body.get("params") or {})
                except ValueError as exc:
                    self._json({"error": str(exc)}, 400)
                    return
                if not show.run_lab(aid, params):
                    self._json({"error": "busy"}, 409)
                    return
            elif path in ("/api/chips/enroll", "/api/chips/auth"):
                try:
                    with chips_lock:
                        if path.endswith("enroll"):
                            result = chips.enroll(int(body.get("chip", -1)))
                        else:
                            result = chips.authenticate(int(body.get("chip", -1)),
                                                        int(body.get("boot", -1)),
                                                        float(body.get("noise", 0)))
                except (ValueError, TypeError) as exc:
                    self._json({"error": str(exc)}, 400)
                    return
                self._json(result)
                return
            elif path == "/api/quit":
                self._json({"ok": True})
                threading.Thread(target=server_ref["shutdown"], daemon=True).start()
                return
            else:
                self._json({"error": "not found"}, 404)
                return
            self._json({"ok": True})

    return Handler


def bind(handler, port: int, tries: int = 10) -> ThreadingHTTPServer:
    last: OSError | None = None
    for candidate in range(port, port + tries):
        try:
            server = ThreadingHTTPServer(("127.0.0.1", candidate), handler)
            server.daemon_threads = True
            return server
        except OSError as exc:
            last = exc
    raise OSError(f"找不到可用的網頁 port（{port} 起試了 {tries} 個）：{last}")


def already_running(port: int) -> str | None:
    """URL of a demo page that is already being served (double-clicked twice)."""
    url = f"http://127.0.0.1:{port}/"
    try:
        with urllib.request.urlopen(url, timeout=1) as response:
            if "SRAM-PUF" in response.read(4000).decode("utf-8", "ignore"):
                return url
    except OSError:
        return None
    return None


def run_web(args: argparse.Namespace) -> int:
    existing = already_running(args.http_port)
    if existing:
        print(f"展示已經在執行中，直接打開 {existing}")
        if not args.no_browser:
            webbrowser.open(existing)
        return 0
    bundle = find_bundle(args.bundle)
    show = WebShow(args, bundle)
    print("SRAM-PUF 現場展示")
    print(f"  資料：{bundle.label}")
    show.broker_label = show.start_broker()
    print(f"  {show.broker_label}")
    server_ref: dict = {}
    httpd = bind(make_handler(show, server_ref), args.http_port)

    def shutdown() -> None:
        show.stopping.set()
        httpd.shutdown()

    server_ref["shutdown"] = shutdown
    url = f"http://127.0.0.1:{httpd.server_address[1]}/"
    show.start_roles()
    print(f"  三個程式已啟動：" + "、".join(
        f"{name} PID {role.proc.pid}" for name, role in show.roles.items()))
    threading.Thread(target=show.autoplay, daemon=True).start()
    threading.Thread(target=show.flush_dropped, daemon=True).start()
    print(f"  網頁：{url}")
    print("  關閉這個視窗或在網頁按「結束」就會停止展示。")
    if not args.no_browser:
        threading.Timer(0.8, webbrowser.open, args=(url,)).start()
    try:
        httpd.serve_forever(poll_interval=0.3)
    except KeyboardInterrupt:
        pass
    finally:
        show.stopping.set()
        show.stop_roles()
        if show.broker:
            show.broker.stop()
        httpd.server_close()
    print("展示已結束。")
    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    argv = list(sys.argv[1:] if argv is None else argv)
    extra = argparse.ArgumentParser(add_help=False)
    extra.add_argument("--http-port", type=int, default=8765)
    extra.add_argument("--no-browser", action="store_true")
    known, rest = extra.parse_known_args(argv)
    args = launcher_args(rest)
    args.http_port, args.no_browser = known.http_port, known.no_browser
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        return run_web(args)
    except (OSError, ValueError) as exc:
        print(f"無法啟動展示：{exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
