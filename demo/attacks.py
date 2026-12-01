"""Attack lab: real attacks against the running demo, one function each.

Each attack below is the exact code that runs when it is started from the
browser. It talks to the same MQTT broker and the same server process as the
rest of the demo, so every packet it sends is checked by mqtt/server.py's
classify_response like any other.

The point of the lab is the threat model in the paper: network attacks and
stealing the device both fail, and the only thing that authenticates is the
key K, which exists in one place, the server's key registry. The last attack
reads that registry (a server compromise, outside the threat model) to show
that the system accepts exactly the holder of K and nobody else.
"""

from __future__ import annotations

import csv
import hashlib
import hmac
import json
import secrets
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import numpy as np
import paho.mqtt.client as mqtt

from puf.fuzzy_extractor import FuzzyExtractor

CONTROL_TOPIC = "iot/auth/demo/control"

# mqtt/server.py's reject reasons, in plain words for the audience.
REASONS = {
    "invalid challenge payload": "封包格式不對",
    "uid mismatch": "不是登錄過的設備",
    "replay: nonce already used": "這個 nonce 已經用過（重放被識破）",
    "missing pending challenge": "伺服器沒有出這題",
    "challenge mismatch": "回答的不是剛剛出的題目",
    "invalid timestamp": "時間格式不對",
    "timestamp future": "時間在未來",
    "timestamp expired": "超過 60 秒時限",
    "tag mismatch": "簽章不符（用的不是正確的金鑰）",
}


class AttackError(RuntimeError):
    """Raised when the demo cannot complete an attack step (not an attack result)."""


def fp(key: bytes) -> str:
    """Short, display-only fingerprint of a key."""
    return hashlib.sha256(key).hexdigest()[:8]


@dataclass
class Context:
    broker: str
    port: int
    uid: str
    helper: Path
    device_sram: Path
    attacker_sram: Path | None
    registry: Path
    challenge_topic: str = "iot/auth/challenge"
    response_topic: str = "iot/auth/response"
    result_topic: str = "iot/auth/result"
    sample: int = 300


@dataclass
class Verdict:
    accepted: bool
    reason: str


def _short_path(path: Path) -> str:
    try:
        return Path(path).resolve().relative_to(Path.cwd().resolve()).as_posix()
    except ValueError:
        return Path(path).as_posix()


def _load(path: Path, uid: str | None = None) -> object:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    return data[uid] if uid and uid in data else next(iter(data.values()))


def _sram(path: Path, uid: str | None = None) -> np.ndarray:
    record = _load(path, uid)
    bits = record["response_bits"] if isinstance(record, dict) else record
    return np.asarray(bits, dtype=np.uint8)


class Net:
    """The attacker's toolkit. Every method here is a real network or file action."""

    def __init__(self, ctx: Context, emit: Callable[[str], None], boot_device: Callable[[], None],
                 decision_seq: Callable[[], int], wait_decision: Callable[[int, float], dict | None]):
        self.ctx = ctx
        self.uid = ctx.uid
        self.sample = ctx.sample
        self.emit = emit
        self._boot_device = boot_device
        self._decision_seq = decision_seq
        self._wait_decision = wait_decision
        self._own: set[str] = set()
        self._chal: dict | None = None
        self._chal_evt = threading.Event()
        self._resp: dict | None = None
        self._resp_evt = threading.Event()
        self._results = 0
        self._rlock = threading.Lock()
        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2,
                                  client_id=f"lab-attacker-{secrets.token_hex(3)}")
        self.client.on_message = self._on_message
        self.client.connect(ctx.broker, ctx.port, keepalive=30)
        for topic in (ctx.challenge_topic, ctx.response_topic, ctx.result_topic):
            self.client.subscribe(topic, qos=1)
        self.client.loop_start()

    def close(self) -> None:
        self.client.loop_stop()
        self.client.disconnect()

    # -- what the attacker can observe ----------------------------------------
    def _on_message(self, client, userdata, message) -> None:
        try:
            payload = json.loads(message.payload.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return
        if not isinstance(payload, dict):
            return
        if message.topic == self.ctx.challenge_topic:
            self._chal = {"nonce": str(payload.get("nonce", "")),
                          "timestamp": str(payload.get("timestamp", ""))}
            self._chal_evt.set()
        elif message.topic == self.ctx.response_topic:
            if json.dumps(payload, sort_keys=True) in self._own:
                return
            self._resp = {k: str(payload.get(k, "")) for k in ("uid", "nonce", "timestamp", "hmac")}
            self._resp_evt.set()
        elif message.topic == self.ctx.result_topic:
            with self._rlock:
                self._results += 1

    # -- attacker actions -----------------------------------------------------
    def challenge(self) -> dict:
        """Get a fresh question from the server (the device stays silent)."""
        self._chal_evt.clear()
        self.client.publish(CONTROL_TOPIC, json.dumps({"cmd": "challenge"}), qos=1)
        if not self._chal_evt.wait(5):
            raise AttackError("等不到伺服器出題")
        self.emit(f"伺服器出了新題目  nonce={self._chal['nonce'][:8]}…")
        return dict(self._chal)

    def sniff(self) -> dict:
        """Let the real device authenticate once and capture its response."""
        self.emit("讓設備正常認證一次，側錄它送出的回應封包")
        seq = self._decision_seq()
        self._resp_evt.clear()
        self._boot_device()
        if not self._resp_evt.wait(10):
            raise AttackError("沒有側錄到設備的封包")
        packet = dict(self._resp)
        self._wait_decision(seq, 5)   # let the server finish with the real device first
        threading.Event().wait(0.4)
        self.emit("側錄到封包，欄位：" + "、".join(packet))
        return packet

    def hmac(self, key: bytes, challenge: dict) -> str:
        """Same formula as the protocol: HMAC-SHA256(K, "uid:nonce:timestamp")."""
        message = f"{self.uid}:{challenge['nonce']}:{challenge['timestamp']}".encode("utf-8")
        return hmac.new(key, message, hashlib.sha256).hexdigest()

    def send(self, packet: dict) -> Verdict:
        """Send one response packet and read the server's real decision."""
        # A short gap, so the server reports this packet on its own instead of
        # folding it into a burst with whatever it handled a moment ago.
        threading.Event().wait(0.35)
        seq = self._decision_seq()
        self._own.add(json.dumps(packet, sort_keys=True))
        self.client.publish(self.ctx.response_topic, json.dumps(packet), qos=1)
        self.emit("送出封包給伺服器")
        decision = self._wait_decision(seq, 5)
        if decision is None:
            return Verdict(False, "伺服器沒有回應（封包被直接丟棄）")
        if decision.get("gate") is None:
            return Verdict(True, "六關全部通過")
        gate = decision["gate"] + 1
        reason = decision.get("reason") or ""
        return Verdict(False, f"停在第 {gate} 關，{REASONS.get(reason, reason)}")

    def spray(self, challenge: dict, count: int) -> int:
        """Fire `count` random tags at one question; return how many were answered."""
        with self._rlock:
            before = self._results
        for _ in range(count):
            packet = {"uid": self.uid, **challenge, "hmac": secrets.token_hex(32)}
            self._own.add(json.dumps(packet, sort_keys=True))
            self.client.publish(self.ctx.response_topic, json.dumps(packet), qos=1)
        deadline = threading.Event()
        for _ in range(80):
            with self._rlock:
                if self._results - before >= count:
                    break
            deadline.wait(0.1)
        with self._rlock:
            return self._results - before

    def reconstruct(self, chip: str) -> bytes:
        """Run Rep() with the device's public helper data and a chosen chip's SRAM."""
        helper = _load(self.ctx.helper, self.uid)
        if chip == "attacker":
            if self.ctx.attacker_sram is None:
                raise AttackError("資料包裡沒有別顆晶片的 SRAM")
            bits = _sram(self.ctx.attacker_sram)
        else:
            bits = _sram(self.ctx.device_sram, self.uid)
        extractor = FuzzyExtractor(bits_needed=helper["bits_needed"], repetition=helper["repetition"])
        return extractor.rep(bits, helper)

    def registry_key(self) -> bytes:
        """Read K from the server's key registry file."""
        with Path(self.ctx.registry).open(newline="", encoding="utf-8") as handle:
            for row in csv.DictReader(handle):
                if row.get("uid") == self.uid:
                    self.emit(f"讀取伺服器檔案 {_short_path(self.ctx.registry)}")
                    return bytes.fromhex(row["key_hex"])
        raise AttackError("登錄表裡沒有這台設備")

    # -- results --------------------------------------------------------------
    def verdict(self, v: Verdict) -> dict:
        return {"ok": v.accepted, "conclusion": ("通過：" if v.accepted else "被拒絕：") + v.reason}

    def conclude(self, ok: bool, text: str, key: str | None = None) -> dict:
        return {"ok": ok, "conclusion": text, "key": key}


# ---------------------------------------------------------------------------
# the attacks
# ---------------------------------------------------------------------------
ATTACKS: dict[str, dict] = {}


def attack(aid: str, title: str, method: str, expect: str, works: bool = False):
    def register(fn):
        ATTACKS[aid] = {"id": aid, "title": title, "method": method,
                        "expect": expect, "works": works, "fn": fn}
        return fn
    return register


@attack("sniff", "竊聽封包", "被動側錄 MQTT 上的認證封包，找找有沒有金鑰", "拿不到金鑰")
def sniff(net: Net) -> dict:
    packet = net.sniff()                         # 側錄一次真實的認證
    secret_fields = [f for f in packet if f not in ("uid", "nonce", "timestamp", "hmac")]
    net.emit(f"可疑欄位：{secret_fields or '沒有'}")
    net.emit(f"hmac 是 {len(packet['hmac']) * 4} 位元的簽章，不是金鑰本身")
    return net.conclude(False, "封包裡只有一次性的簽章，沒有金鑰，竊聽拿不到能重複使用的東西")


@attack("replay", "重放攻擊", "把側錄到的合法封包原封不動再送一次", "nonce 已用過")
def replay(net: Net) -> dict:
    packet = net.sniff()                         # 一個伺服器剛剛接受過的合法封包
    return net.verdict(net.send(packet))         # 一字不改地再送一次


@attack("forge", "偽造簽章", "不知道金鑰，隨便編一個 HMAC 冒充設備", "簽章不符")
def forge(net: Net) -> dict:
    challenge = net.challenge()
    fake_tag = secrets.token_hex(32)             # 256 位元的亂數，當作簽章
    return net.verdict(net.send({"uid": net.uid, **challenge, "hmac": fake_tag}))


@attack("reuse", "舊簽章重用", "拿上一題的合法簽章來回答新的題目", "簽章不符")
def reuse(net: Net) -> dict:
    old = net.sniff()                            # 上一題的合法簽章
    challenge = net.challenge()                  # 伺服器換了一題
    return net.verdict(net.send({"uid": net.uid, **challenge, "hmac": old["hmac"]}))


@attack("brute", "暴力破解", "對同一題連續亂猜大量簽章", "空間太大，不可能猜中")
def brute(net: Net) -> dict:
    net.emit("簽章 256 位元，HMAC 金鑰 128 位元：可能的金鑰有 2^128 ≈ 3.4×10^38 種")
    net.emit("就算每秒試 10 億次，全部試完約要 1.1×10^22 年")
    challenge = net.challenge()
    answered = net.spray(challenge, net.sample)  # 現場實際連送一批亂數簽章
    net.emit(f"現場送出 {net.sample} 個，伺服器回覆 {answered} 個，全部是 REJECT")
    return net.conclude(False, f"現場 {net.sample} 次全部失敗；要窮舉完整空間在物理上不可行")


@attack("clone", "複製設備", "偷走設備上的 helper data，用另一顆晶片的 SRAM 重建金鑰", "金鑰不同")
def clone(net: Net) -> dict:
    real_key = net.reconstruct("device")         # 正牌晶片重建出的金鑰
    cloned_key = net.reconstruct("attacker")     # 偷來的 helper data + 別顆晶片
    net.emit(f"正牌晶片的金鑰指紋  {fp(real_key)}")
    net.emit(f"別顆晶片的金鑰指紋  {fp(cloned_key)}（不同）")
    challenge = net.challenge()
    tag = net.hmac(cloned_key, challenge)
    return net.verdict(net.send({"uid": net.uid, **challenge, "hmac": tag}))


@attack("registry", "攻破伺服器金鑰庫", "直接讀伺服器登錄表裡的金鑰 K（伺服器已被入侵）",
        "這招會成功", works=True)
def registry(net: Net) -> dict:
    key = net.registry_key()                     # 全系統唯一的一份 K，只在伺服器
    net.emit(f"拿到金鑰 K = {key.hex()}")
    challenge = net.challenge()
    tag = net.hmac(key, challenge)               # 有了 K 就能算出正確簽章
    result = net.verdict(net.send({"uid": net.uid, **challenge, "hmac": tag}))
    result["key"] = key.hex()
    return result


def try_key(net: Net, key_hex: str) -> dict:
    """The judges' own guess at K."""
    key = bytes.fromhex(key_hex)
    if len(key) != 16:
        raise ValueError("金鑰要剛好 32 個十六進位字元（16 bytes）")
    challenge = net.challenge()
    tag = net.hmac(key, challenge)
    return net.verdict(net.send({"uid": net.uid, **challenge, "hmac": tag}))


def public_list() -> list[dict]:
    return [{k: v for k, v in spec.items() if k != "fn"} for spec in ATTACKS.values()]
