"""Single-window live demo: Device, Server and Hacker side by side.

Run from the project folder:

    python -m demo            guided tour, press Enter for each step
    python -m demo --auto     plays the whole tour by itself (about 5.5 min)
    python -m demo --check    quick self-test, no full-screen display

Three separate Python processes (demo.device, demo.server, demo.hacker) talk
over MQTT. The launcher only starts them, shows their output, and types the
tour's commands into them. Accept/reject decisions come from the project's
own code (mqtt/server.py, auth/hmac_auth.py, puf/fuzzy_extractor.py).
"""

from __future__ import annotations

import argparse
import codecs
import json
import os
import queue
import shutil
import socket
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from demo.mini_broker import DEFAULT_PORT, MiniBroker  # noqa: E402
from demo.ui import EVENT_MARK  # noqa: E402
from demo.screen import RESET, Pane, clip, strip_ansi, text_width, wrap  # noqa: E402

ROLES = ("device", "server", "hacker")
TITLES = {
    "device": "DEVICE  IoT 設備（重建金鑰）",
    "server": "SERVER  驗證伺服器（六關檢查）",
    "hacker": "HACKER  攻擊者（評審可操作）",
}
MIN_COLS, MIN_ROWS = 120, 30


# ---------------------------------------------------------------------------
# data bundle
# ---------------------------------------------------------------------------
@dataclass
class Bundle:
    root: Path
    key_registry: Path
    response: Path
    helper: Path
    other_chip: Path | None
    uid: str
    synthetic: bool

    @property
    def label(self) -> str:
        if self.synthetic:
            return "合成排練資料（亂數，不是 SRAM 量測）"
        return f"公開 SRAM 資料集  UID {self.uid}"


def load_bundle(root: Path) -> Bundle:
    helper = root / "device" / "helper_data.json"
    response = root / "device" / "response.json"
    registry = root / "server" / "key_registry.csv"
    for path in (helper, response, registry):
        if not path.exists():
            raise FileNotFoundError(path)
    with helper.open(encoding="utf-8") as handle:
        uids = [key for key, value in json.load(handle).items() if isinstance(value, dict)]
    if len(uids) != 1:
        raise ValueError(f"{helper} should hold exactly one device")
    other = root / "attacker" / "response.json"
    return Bundle(
        root=root,
        key_registry=registry,
        response=response,
        helper=helper,
        other_chip=other if other.exists() else None,
        uid=uids[0],
        synthetic=uids[0].startswith("SYNTHETIC"),
    )


def find_bundle(explicit: Path | None, allow_synthetic: bool = True) -> Bundle:
    """Use --bundle, else the real bundle, else build a synthetic one."""
    # demo/bundle is the one in the repo, so every laptop shows the same thing;
    # demo_bundle/ is the older local export used by the two-computer demo.
    candidates = [explicit] if explicit else [ROOT / "demo" / "bundle", ROOT / "demo_bundle"]
    for candidate in candidates:
        if candidate and (candidate / "device" / "helper_data.json").exists():
            return load_bundle(candidate)
    if explicit:
        raise FileNotFoundError(f"找不到資料包：{explicit}")
    if not allow_synthetic:
        raise FileNotFoundError("找不到 demo_bundle/ 或 demo/bundle/")
    from demo.make_synthetic_bundle import write_bundle

    target = ROOT / "demo_bundle_synthetic"
    if not (target / "device" / "helper_data.json").exists():
        write_bundle(target, seed=20261211)
    return load_bundle(target)


# ---------------------------------------------------------------------------
# tour
# ---------------------------------------------------------------------------
@dataclass
class Step:
    caption: str
    actions: list[tuple[str, list[str]]] = field(default_factory=list)
    busy: float = 0.0  # seconds the step needs before the next one makes sense
    dwell: float = 12.0  # extra seconds in --auto mode, for the presenter to talk
    needs_other_chip: bool = False
    auto_only: bool = False  # actions run only in --auto (live, the judges type)


TOUR: list[Step] = [
    Step("三個獨立程式透過 MQTT 溝通：IoT 設備、驗證伺服器、攻擊者。", dwell=16),
    Step("對照組：只用 4 位數密碼的設備，被暴力破解。", [("hacker", ["4"])], busy=9, dwell=14),
    Step("我們的設備：用 SRAM 開機值現場重建金鑰，通過認證。", [("device", [""])], busy=6, dwell=20),
    Step("兩邊的金鑰指紋相同，但金鑰從來沒有在網路上傳送。", dwell=20),
    Step("重放：把合法封包原封不動再送一次。", [("hacker", ["1"])], busy=4, dwell=16),
    Step("冒充：隨便輸入一串密碼。", [("hacker", ["g password123"])], busy=4, dwell=14),
    Step("竄改：把 UID 改成別台設備。", [("hacker", ["2", "uid", "device-999"])],
         busy=6, dwell=14),
    Step("舊簽章：拿上一題的簽章回答新題目。", [("hacker", ["2", ""])], busy=6, dwell=14),
    Step("暴力破解：連猜 1,000 次。", [("hacker", ["3"])], busy=12, dwell=14),
    Step("5% 雜訊：多數決仍然救回同一把金鑰。", [("device", ["n 5"])], busy=6, dwell=16),
    Step("30% 雜訊：超出容錯範圍，認證失敗。", [("device", ["n 30"])], busy=6, dwell=14),
    Step("換晶片：偷到 helper data 也沒用，金鑰綁在晶片上。", [("device", ["x"])], busy=6, dwell=18, needs_other_chip=True),
    Step("正常設備依然通過。", [("device", [""])], busy=6, dwell=12),
    Step("換評審動手：切到上方「攻擊實驗室」。", [("hacker", ["g admin"])], busy=4, dwell=16, auto_only=True),
    Step("所有攻擊都被擋下，正常設備每次都通過。", [("device", [""])], busy=6, dwell=10),
]


def tour_for(bundle: Bundle) -> list[Step]:
    return [step for step in TOUR if not (step.needs_other_chip and bundle.other_chip is None)]


# ---------------------------------------------------------------------------
# role processes
# ---------------------------------------------------------------------------
class Role:
    def __init__(self, name: str, argv: list[str], pane: Pane, on_output, on_event=None):
        self.name = name
        self.argv = argv
        self.pane = pane
        self.on_output = on_output
        self.on_event = on_event or (lambda role, data: None)
        self.proc: subprocess.Popen | None = None
        self._held = ""

    def start(self) -> None:
        env = dict(os.environ, DEMO_FORCE_TTY="1", DEMO_EVENTS="1",
                   PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
        flags = 0
        if os.name == "nt":
            flags = subprocess.CREATE_NEW_PROCESS_GROUP | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        self.proc = subprocess.Popen(
            [sys.executable, "-u", "-m", f"demo.{self.name}", *self.argv],
            cwd=ROOT, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, creationflags=flags,
        )
        threading.Thread(target=self._pump, daemon=True).start()

    def _pump(self) -> None:
        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        stream = self.proc.stdout
        while True:
            chunk = stream.read1(4096) if hasattr(stream, "read1") else stream.read(1)
            if not chunk:
                break
            self._split(decoder.decode(chunk))
        self._split(decoder.decode(b"", final=True))
        self.on_output(self, "\n[程式已結束]\n")
        self.on_event(self, {"kind": "exited"})

    def _split(self, text: str) -> None:
        """Separate structured event lines (\\x1e{json}) from screen text."""
        text = self._held + text
        self._held = ""
        screen = []
        while text:
            mark = text.find(EVENT_MARK)
            if mark < 0:
                screen.append(text)
                break
            screen.append(text[:mark])
            end = text.find("\n", mark)
            if end < 0:
                self._held = text[mark:]
                break
            try:
                self.on_event(self, json.loads(text[mark + 1 : end]))
            except ValueError:
                pass
            text = text[end + 1 :]
        joined = "".join(screen)
        if joined:
            self.on_output(self, joined)

    def send(self, line: str) -> None:
        if self.proc and self.proc.poll() is None:
            try:
                self.proc.stdin.write((line + "\n").encode("utf-8"))
                self.proc.stdin.flush()
            except OSError:
                pass

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.proc.kill()


def broker_up(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=0.5):
            return True
    except OSError:
        return False


# ---------------------------------------------------------------------------
# the show
# ---------------------------------------------------------------------------
class Show:
    def __init__(self, args: argparse.Namespace, bundle: Bundle):
        self.args = args
        self.bundle = bundle
        self.steps = tour_for(bundle)
        self.step = 0  # step 0 is the opening caption
        self.broker_label = ""
        self.busy_until = 0.0
        self.auto = args.auto
        self.paused = False
        self.lock = threading.RLock()
        self.dirty = threading.Event()
        self.panes = {name: Pane() for name in ROLES}
        self.input = ""
        self.notice = ""
        self.started = time.monotonic()
        self.broker: MiniBroker | None = None
        self.host, self.port = args.host, args.port
        self.roles: dict[str, Role] = {}
        self.typing = threading.Lock()
        self.role_extra: list[str] = []  # extra flags for every role (web view: --fast)

    def on_event(self, role: Role, data: dict) -> None:
        """Structured event from a role; the terminal view ignores them."""

    def state_changed(self) -> None:
        self.dirty.set()

    # -- setup ----------------------------------------------------------------
    def start_broker(self) -> str:
        if self.args.broker:
            host, _, port = self.args.broker.partition(":")
            self.host, self.port = host, int(port or 1883)
            if not broker_up(self.host, self.port):
                raise OSError(f"連不上 MQTT broker {self.host}:{self.port}")
            return f"外部 broker {self.host}:{self.port}"
        first, last_exc = self.port, None
        for port in range(first, first + 10):  # a busy port should not stop the show
            try:
                self.broker = MiniBroker(self.host, port).start()
            except OSError as exc:
                last_exc = exc
                continue
            self.port = port
            return f"內建 broker {self.host}:{self.port}"
        raise OSError(f"內建 broker 無法使用 port {first}–{first + 9}（{last_exc}）；"
                      f"改用 --port 換一個號碼") from last_exc

    def role_args(self) -> dict[str, list[str]]:
        common = ["--broker", self.host, "--port", str(self.port)]
        b = self.bundle

        def rel(path: Path) -> str:  # short paths read better on screen
            try:
                return str(path.resolve().relative_to(ROOT))
            except ValueError:
                return str(path)

        device = common + ["--response-registry", rel(b.response), "--helper-registry", rel(b.helper)]
        if b.other_chip:
            device += ["--other-chip", rel(b.other_chip)]
        return {
            "server": common + ["--key-registry", rel(b.key_registry), "--weak-pin",
                                f"{int.from_bytes(os.urandom(2), 'big') % 9000 + 1000}"],
            "device": device,
            "hacker": common,
        }

    def start_roles(self) -> None:
        argv = self.role_args()
        for name in ("server", "device", "hacker"):
            self.panes[name].clear()
            self.roles[name] = Role(name, argv[name] + self.role_extra, self.panes[name],
                                    self.on_output, self.on_event)
            self.roles[name].start()
            if name == "server":
                self.wait_for("server", "等待設備", 8)

    def stop_roles(self) -> None:
        for role in self.roles.values():
            role.stop()

    def on_output(self, role: Role, text: str) -> None:
        with self.lock:
            role.pane.feed(text)
        self.dirty.set()

    def wait_for(self, name: str, needle: str, timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self.lock:
                if needle in self.panes[name].text():
                    return True
            time.sleep(0.05)
        return False

    # -- commands ---------------------------------------------------------------
    def type_into(self, name: str, line: str, animate: bool = True) -> None:
        """Echo the command into the pane (typing effect), then send it."""
        with self.typing:
            pane = self.panes[name]
            if animate and line:
                with self.lock:
                    base = len(pane.lines[-1])
                for index in range(1, len(line) + 1):
                    with self.lock:
                        del pane.lines[-1][base:]
                        for ch in line[:index]:
                            pane.lines[-1].append((ch, "\033[1;96m"))
                    self.dirty.set()
                    time.sleep(0.07)
                with self.lock:
                    del pane.lines[-1][base:]
            with self.lock:
                pane.echo(line)
            self.dirty.set()
            self.roles[name].send(line)
            time.sleep(0.6)

    def hacker_waiting_for_field(self) -> bool:
        with self.lock:
            partial = self.panes["hacker"].partial_line().rstrip()
        return partial.endswith(">") and not partial.startswith("Hacker>")

    def run_step(self, index: int) -> None:
        step = self.steps[index]
        with self.lock:
            self.step = index
            self.busy_until = time.monotonic() + step.busy + 0.5
            self.notice = ""
        self.state_changed()
        if step.auto_only and not self.auto:
            return
        for name, lines in step.actions:
            for line in lines:
                self.type_into(name, line)
                if name == "hacker" and line == "2":
                    time.sleep(1.2)

    def next_step(self) -> None:
        if time.monotonic() < self.busy_until:
            self.set_notice("上一步還在執行，等兩三秒再按下一步")
            return
        if self.step + 1 >= len(self.steps):
            self.set_notice("導覽已結束。可以繼續輸入攻擊，或輸入 /restart 重新開始")
            return
        threading.Thread(target=self.run_step, args=(self.step + 1,), daemon=True).start()

    def set_notice(self, text: str) -> None:
        with self.lock:
            self.notice = text
        self.state_changed()

    def submit(self, line: str) -> bool:
        """Handle one line typed at the bottom prompt. Returns False to quit."""
        text = line.strip()
        if text in ("/q", "/quit", "/exit"):
            return False
        if text == "" and self.hacker_waiting_for_field():
            threading.Thread(target=self.type_into, args=("hacker", "", False), daemon=True).start()
        elif text == "":
            self.next_step()
        elif text in ("?", "/help", "/h"):
            self.set_notice("Enter=下一步  直接打字=攻擊者送出  d=設備開機  d n 5=加雜訊  "
                            "d x=換晶片  /auto=自動播放  /restart=重開  /q=結束")
        elif text == "/auto":
            self.auto = not self.auto
            self.set_notice("自動播放：開" if self.auto else "自動播放：關，改按 Enter")
        elif text == "/restart":
            self.restart()
        elif text in ("q", "exit", "quit"):
            self.set_notice("要結束展示請輸入 /q")
        elif text == "d" or text.startswith("d "):
            threading.Thread(target=self.type_into, args=("device", text[1:].strip()),
                             daemon=True).start()
        else:
            threading.Thread(target=self.type_into, args=("hacker", line.strip()),
                             daemon=True).start()
        return True

    def restart(self) -> None:
        self.set_notice("重新啟動三個程式…")
        self.stop_roles()
        with self.lock:
            self.step = 0
            self.busy_until = 0
        self.state_changed()
        self.start_roles()
        self.set_notice("已重新啟動，從頭開始")

    # -- auto play ----------------------------------------------------------------
    def autoplay(self) -> None:
        last_change = time.monotonic()
        last_step = self.step
        while True:
            time.sleep(0.2)
            if not self.auto or self.paused:
                last_change = time.monotonic()
                continue
            with self.lock:
                step, busy_until = self.step, self.busy_until
            if step != last_step:
                last_step, last_change = step, time.monotonic()
            if step + 1 >= len(self.steps):
                continue
            dwell = self.steps[step].dwell
            if time.monotonic() >= max(busy_until, last_change) + dwell:
                self.next_step()
                last_change = time.monotonic()

    # -- drawing ------------------------------------------------------------------
    def frame(self, cols: int, rows: int) -> str:
        with self.lock:
            return self._frame(cols, rows)

    def _frame(self, cols: int, rows: int) -> str:
        out = ["\033[?25l\033[H"]

        def put(row: int, text: str) -> None:
            out.append(f"\033[{row};1H{text}{RESET}")

        if cols < MIN_COLS or rows < MIN_ROWS:
            put(1, clip(f"視窗太小（目前 {cols}x{rows}，需要至少 {MIN_COLS}x{MIN_ROWS}）", cols))
            put(2, clip("請把視窗放到最大，或按 Ctrl 加減號縮小字體", cols))
            for row in range(3, rows + 1):
                put(row, " " * cols)
            return "".join(out)

        total = len(self.steps)
        step_text = f"步驟 {self.step}/{total - 1}" if self.step > 0 else "準備開始"
        mode = "自動播放" if self.auto else "按 Enter 下一步"
        elapsed = int(time.monotonic() - self.started)
        title = (f" SRAM-PUF 物聯網設備認證  現場展示   {step_text}   {mode}   "
                 f"{elapsed // 60:02d}:{elapsed % 60:02d} ")
        put(1, "\033[1;97;44m" + clip(title, cols))
        data_style = "\033[1;93m" if self.bundle.synthetic else "\033[2m"
        pids = "  ".join(f"{n} PID {r.proc.pid}" for n, r in self.roles.items() if r.proc)
        put(2, data_style + clip(f" 資料：{self.bundle.label}    {self.broker_label}    {pids}", cols))

        width = (cols - 2) // 3
        widths = [width, width, cols - 2 - 2 * width]
        header = "│".join("\033[1;30;47m" + clip(" " + TITLES[n], w) + RESET
                          for n, w in zip(ROLES, widths))
        put(3, header)
        pane_rows = rows - 3 - 5
        rendered = [self.panes[n].render(w, pane_rows) for n, w in zip(ROLES, widths)]
        for index in range(pane_rows):
            put(4 + index, "\033[2m│\033[0m".join(col[index] for col in rendered))

        base = 4 + pane_rows
        put(base, "\033[2m" + "─" * cols)
        caption = self.steps[self.step].caption
        caption_lines = wrap(caption, cols - 4)[:2]
        caption_lines += [""] * (2 - len(caption_lines))
        for offset, text in enumerate(caption_lines):
            put(base + 1 + offset, "\033[1;93m" + clip("  " + text, cols))
        put(base + 3, "\033[96m" + clip("  " + self.notice, cols) if self.notice else " " * cols)
        hint = "   Enter 下一步 · 打字=攻擊者送出 · d=設備 · ? 說明 · /q 結束"
        prompt = f" 輸入> {self.input}"
        room = cols - text_width(prompt)
        put(base + 4, "\033[1m" + prompt + RESET + "\033[2m" + clip(hint, max(room, 0)))
        out.append(f"\033[{base + 4};{min(text_width(prompt) + 1, cols)}H\033[?25h")
        return "".join(out)


# ---------------------------------------------------------------------------
# keyboard
# ---------------------------------------------------------------------------
class Keys:
    """Yields characters from the keyboard without waiting for Enter."""

    def __init__(self):
        self.queue: queue.Queue[str] = queue.Queue()
        self._restore = None
        self.line_mode = not sys.stdin.isatty()

    def __enter__(self):
        if self.line_mode:
            threading.Thread(target=self._lines, daemon=True).start()
        elif os.name == "nt":
            threading.Thread(target=self._windows, daemon=True).start()
        else:
            import termios
            import tty

            fd = sys.stdin.fileno()
            saved = termios.tcgetattr(fd)
            tty.setcbreak(fd)
            self._restore = lambda: termios.tcsetattr(fd, termios.TCSADRAIN, saved)
            threading.Thread(target=self._posix, daemon=True).start()
        return self

    def __exit__(self, *exc):
        if self._restore:
            self._restore()

    def _lines(self) -> None:
        for line in sys.stdin:
            for ch in line.rstrip("\n"):
                self.queue.put(ch)
            self.queue.put("\r")
        self.queue.put("\x04")

    def _windows(self) -> None:
        import msvcrt

        while True:
            ch = msvcrt.getwch()
            if ch in ("\x00", "\xe0"):
                msvcrt.getwch()  # arrow or function key: ignore
                continue
            self.queue.put(ch)

    def _posix(self) -> None:
        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        fd = sys.stdin.fileno()
        while True:
            data = os.read(fd, 64)
            if not data:
                self.queue.put("\x04")
                return
            for ch in decoder.decode(data):
                self.queue.put(ch)


# ---------------------------------------------------------------------------
# entry points
# ---------------------------------------------------------------------------
def run_show(args: argparse.Namespace) -> int:
    bundle = find_bundle(args.bundle)
    show = Show(args, bundle)
    show.broker_label = show.start_broker()
    out = sys.stdout
    if os.name == "nt":
        os.system("")
    try:
        out.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass
    out.write("\033[?1049h\033[2J")
    out.flush()
    try:
        show.start_roles()
        threading.Thread(target=show.autoplay, daemon=True).start()
        if args.auto:
            show.set_notice("自動播放中：按 Enter 可以提早跳下一步，輸入 /auto 關閉")
        with Keys() as keys:
            last_draw = 0.0
            show.dirty.set()
            while True:
                try:
                    ch = keys.queue.get(timeout=0.05)
                except queue.Empty:
                    ch = None
                if ch is not None:
                    if ch == "\x04" and keys.line_mode and args.auto:
                        keys.line_mode = False  # stdin closed: keep playing
                    elif ch in ("\r", "\n"):
                        line, show.input = show.input, ""
                        if not show.submit(line):
                            break
                    elif ch in ("\x08", "\x7f"):
                        show.input = show.input[:-1]
                    elif ch == "\x03":
                        break
                    elif ch == "\x04":
                        break
                    elif ch >= " ":
                        show.input += ch
                    show.dirty.set()
                now = time.monotonic()
                if (show.dirty.is_set() and now - last_draw > 0.04) or now - last_draw > 1:
                    show.dirty.clear()
                    size = shutil.get_terminal_size((160, 45))
                    out.write(show.frame(size.columns, size.lines))
                    out.flush()
                    last_draw = now
    except KeyboardInterrupt:
        pass
    finally:
        show.stop_roles()
        if show.broker:
            show.broker.stop()
        out.write("\033[0m\033[?25h\033[?1049l")
        out.flush()
    print("展示已結束。")
    return 0


def run_check(args: argparse.Namespace) -> int:
    """Start everything without the full-screen display and try each part once."""
    results: list[tuple[str, bool, str]] = []

    def record(name: str, ok: bool, detail: str = "") -> None:
        results.append((name, ok, detail))
        print(f"  [{'OK' if ok else 'X '}] {name}{('  ' + detail) if detail else ''}", flush=True)

    print("現場展示自我檢查")
    record("Python 版本", sys.version_info >= (3, 10), sys.version.split()[0])
    for module in ("numpy", "paho.mqtt.client"):
        try:
            __import__(module)
            record(f"套件 {module}", True)
        except ImportError:
            record(f"套件 {module}", False, "執行 setup_demo.bat 安裝")
    try:
        bundle = find_bundle(args.bundle)
        record("資料包", True, f"{bundle.root.name}：{bundle.label}")
        if bundle.synthetic:
            print("       注意：目前用的是合成排練資料，口試前請換成真實資料包（見 docs/LIVE_DEMO.md）")
        record("換晶片資料", bundle.other_chip is not None,
               "" if bundle.other_chip else "缺 attacker/response.json，導覽會跳過換晶片那一步")
    except (OSError, ValueError) as exc:
        record("資料包", False, str(exc))
        return 1
    size = shutil.get_terminal_size((0, 0))
    if size.columns:
        record("視窗大小", size.columns >= MIN_COLS and size.lines >= MIN_ROWS,
               f"{size.columns}x{size.lines}，展示時需要至少 {MIN_COLS}x{MIN_ROWS}")

    show = Show(args, bundle)
    try:
        show.broker_label = show.start_broker()
        record("MQTT broker", True, show.broker_label)
        show.start_roles()
        record("Server 啟動", show.wait_for("server", "等待設備", 1))
        show.type_into("device", "", animate=False)
        record("正常認證 ACCEPT", show.wait_for("device", "Server 回覆：ACCEPT", 20))
        show.type_into("hacker", "1", animate=False)
        record("重放被拒絕", show.wait_for("hacker", "重放：被拒絕", 15))
        show.type_into("hacker", "abc", animate=False)
        record("亂猜被拒絕", show.wait_for("hacker", "猜密碼：被拒絕", 15))
        if bundle.other_chip:
            before = show.panes["device"].text().count("Server 回覆：REJECT")
            show.type_into("device", "x", animate=False)
            deadline = time.monotonic() + 20
            ok = False
            while time.monotonic() < deadline and not ok:
                ok = show.panes["device"].text().count("Server 回覆：REJECT") > before
                time.sleep(0.1)
            record("換晶片被拒絕", ok)
    except OSError as exc:
        record("啟動", False, str(exc))
    finally:
        show.stop_roles()
        if show.broker:
            show.broker.stop()
    try:
        from demo.chiplab import ChipLab
        lab = ChipLab()
        chips = lab.chips
        record("晶片實驗室資料", True,
               f"合成排練資料 {len(chips.uids)} 顆（口試前請匯出真實資料）" if chips.synthetic
               else f"公開資料集 {len(chips.uids)} 顆晶片 × {chips.packed.shape[1]} 次開機")
        lab.enroll(0)
        holdout = chips.packed.shape[1] - 1
        record("晶片實驗室：沒用過的開機通過", lab.authenticate(0, holdout)["ok"])
        record("晶片實驗室：別顆晶片被拒絕", not lab.authenticate(1, holdout)["ok"])
    except (OSError, ValueError, KeyError) as exc:
        record("晶片實驗室", False, str(exc))
    failed = [name for name, ok, _ in results if not ok and name != "視窗大小"]
    print("\n結果：" + ("全部通過，可以展示" if not failed else "有問題：" + "、".join(failed)))
    if args.verbose or failed:
        for name in ROLES:
            print(f"\n----- {name} 輸出 -----")
            print(strip_ansi(show.panes[name].text())[-3000:])
    return 0 if not failed else 1


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="SRAM-PUF single-window live demo")
    parser.add_argument("--auto", action="store_true", help="play the whole tour by itself")
    parser.add_argument("--check", action="store_true", help="self-test without the display")
    parser.add_argument("--bundle", type=Path, help="data bundle folder (default: auto)")
    parser.add_argument("--broker", help="use an existing broker, e.g. localhost:1883")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--verbose", action="store_true")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        return run_check(args) if args.check else run_show(args)
    except (OSError, ValueError) as exc:
        print(f"無法啟動展示：{exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
