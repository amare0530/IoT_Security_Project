"""Attack lab: attacks against the running demo, one function each.

Every attack connects to the same MQTT broker as the device and server and
sends real packets; the server's own checks (mqtt/server.py) decide. The
browser shows the source of the function it runs, from the `def` line on.
"""

from __future__ import annotations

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

from auth.hmac_auth import PUFAuthenticator
from puf.fuzzy_extractor import FuzzyExtractor

CONTROL_TOPIC = "iot/auth/demo/control"
LEGACY_FLASH = Path(__file__).resolve().parent / "legacy" / "flash.json"
LEGACY_TOPICS = {"control": "iot/legacy/control", "challenge": "iot/legacy/challenge",
                 "response": "iot/legacy/response", "result": "iot/legacy/result"}
FIELDS = ("uid", "nonce", "timestamp", "hmac")

# mqtt/server.py reject reasons, for the result banner.
REASONS = {
    "invalid challenge payload": "封包格式不對",
    "uid mismatch": "不是登錄過的設備",
    "replay: nonce already used": "nonce 已經用過",
    "missing pending challenge": "伺服器沒有出這題",
    "challenge mismatch": "不是剛剛出的題目",
    "invalid timestamp": "時間格式不對",
    "timestamp future": "時間在未來",
    "timestamp expired": "超過時限",
    "tag mismatch": "簽章不符",
}


class AttackError(RuntimeError):
    """The demo could not complete a step (not an attack outcome)."""


def fp(key: bytes) -> str:
    return hashlib.sha256(key).hexdigest()[:8]


def short(value: str, keep: int = 8) -> str:
    value = str(value)
    return value if len(value) <= keep * 2 + 1 else f"{value[:keep]}…{value[-4:]}"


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


@dataclass
class Verdict:
    accepted: bool
    gate: int | None
    reason: str


def _load(path: Path, uid: str | None = None) -> object:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    return data[uid] if uid and uid in data else next(iter(data.values()))


def _sram(path: Path, uid: str | None = None) -> np.ndarray:
    record = _load(path, uid)
    bits = record["response_bits"] if isinstance(record, dict) else record
    return np.asarray(bits, dtype=np.uint8)


def _rel(path: Path) -> str:
    try:
        return Path(path).resolve().relative_to(Path.cwd().resolve()).as_posix()
    except ValueError:
        return Path(path).as_posix()


class Net:
    """Attacker toolkit: an MQTT client plus the files an attacker might obtain."""

    def __init__(self, ctx: Context, log: Callable[[str], None], boot_device: Callable[[], None],
                 decision_seq: Callable[[], int], wait_decision: Callable[[int, float], dict | None]):
        self.ctx = ctx
        self.uid = ctx.uid
        self.log = log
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
        self._legacy: dict[str, dict] = {}
        self._legacy_evt = {"challenge": threading.Event(), "result": threading.Event()}
        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2,
                                  client_id=f"attacker-{secrets.token_hex(2)}")
        self.client.on_message = self._on_message
        self.client.connect(ctx.broker, ctx.port, keepalive=30)
        self.client.subscribe("iot/auth/#", qos=1)
        self.client.subscribe("iot/legacy/#", qos=1)
        self.client.loop_start()
        self.log(f"[*] connected to mqtt://{ctx.broker}:{ctx.port}, subscribed iot/auth/#")

    def close(self) -> None:
        self.client.loop_stop()
        self.client.disconnect()

    def _on_message(self, client, userdata, message) -> None:
        try:
            payload = json.loads(message.payload.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return
        if not isinstance(payload, dict):
            return
        for kind in ("challenge", "result"):
            if message.topic == LEGACY_TOPICS[kind]:
                self._legacy[kind] = payload
                self._legacy_evt[kind].set()
                return
        if message.topic == self.ctx.challenge_topic:
            self._chal = {"nonce": str(payload.get("nonce", "")),
                          "timestamp": str(payload.get("timestamp", ""))}
            self._chal_evt.set()
        elif message.topic == self.ctx.response_topic:
            if json.dumps(payload, sort_keys=True) not in self._own:
                self._resp = {k: str(payload.get(k, "")) for k in FIELDS}
                self._resp_evt.set()
        elif message.topic == self.ctx.result_topic:
            with self._rlock:
                self._results += 1

    # -- network ----------------------------------------------------------------
    def challenge(self) -> dict:
        """Ask the server for a fresh challenge; the device is not armed, so it stays quiet."""
        self._chal_evt.clear()
        self.client.publish(CONTROL_TOPIC, json.dumps({"cmd": "challenge"}), qos=1)
        if not self._chal_evt.wait(5):
            raise AttackError("no challenge from server")
        self.log(f"[+] challenge  nonce={short(self._chal['nonce'])}  ts={self._chal['timestamp']}")
        return dict(self._chal)

    def sniff(self) -> dict:
        """Wait for the real device to authenticate and capture its response."""
        self.log("[*] waiting for device traffic on iot/auth/response ...")
        seq = self._decision_seq()
        self._resp_evt.clear()
        self._boot_device()
        if not self._resp_evt.wait(10):
            raise AttackError("no device response captured")
        packet = dict(self._resp)
        self.log("[+] captured " + json.dumps({k: short(v) for k, v in packet.items()}, ensure_ascii=False))
        self._wait_decision(seq, 5)          # let the server finish with the real device
        threading.Event().wait(0.4)
        return packet

    def send(self, packet: dict) -> Verdict:
        """Publish a response packet and read the server's decision."""
        threading.Event().wait(0.35)         # keep it separate from the previous packet
        seq = self._decision_seq()
        self._own.add(json.dumps(packet, sort_keys=True))
        self.client.publish(self.ctx.response_topic, json.dumps(packet), qos=1)
        self.log("[>] PUBLISH iot/auth/response " + json.dumps({k: short(v) for k, v in packet.items()}, ensure_ascii=False))
        decision = self._wait_decision(seq, 5)
        if decision is None:
            self.log("[-] no answer: packet dropped by server")
            return Verdict(False, None, "封包被伺服器直接丟棄")
        if decision.get("gate") is None:
            self.log("[+] server: ACCEPT (6/6 checks passed)")
            return Verdict(True, None, "六關全部通過")
        gate, reason = decision["gate"] + 1, decision.get("reason") or ""
        self.log(f"[-] server: REJECT at check {gate}/6  ({reason})")
        return Verdict(False, gate, f"第 {gate} 關，{REASONS.get(reason, reason)}")

    def spray(self, challenge: dict, count: int) -> int:
        """Publish `count` random tags for one challenge; return how many got an answer."""
        with self._rlock:
            before = self._results
        for _ in range(count):
            packet = {"uid": self.uid, **challenge, "hmac": secrets.token_hex(32)}
            self._own.add(json.dumps(packet, sort_keys=True))
            self.client.publish(self.ctx.response_topic, json.dumps(packet), qos=1)
        for _ in range(100):
            with self._rlock:
                if self._results - before >= count:
                    break
            threading.Event().wait(0.1)
        with self._rlock:
            return self._results - before

    def legacy_login(self, uid: str, key: bytes) -> bool:
        """Authenticate to the server as the traditional device with a key read from its flash."""
        for evt in self._legacy_evt.values():
            evt.clear()
        self.client.publish(LEGACY_TOPICS["control"], json.dumps({"cmd": "challenge"}), qos=1)
        if not self._legacy_evt["challenge"].wait(5):
            raise AttackError("no challenge from server (traditional device)")
        chal = {k: str(self._legacy["challenge"].get(k, "")) for k in ("nonce", "timestamp")}
        self.log(f"[+] challenge  nonce={short(chal['nonce'])}  ts={chal['timestamp']}")
        tag = PUFAuthenticator().generate_response(key, uid, chal)
        packet = {"uid": uid, **chal, "hmac": tag}
        self.client.publish(LEGACY_TOPICS["response"], json.dumps(packet), qos=1)
        self.log("[>] PUBLISH iot/legacy/response " + json.dumps({k: short(v) for k, v in packet.items()}))
        if not self._legacy_evt["result"].wait(5):
            raise AttackError("no answer from server (traditional device)")
        ok = self._legacy["result"].get("status") == "ACCEPT"
        self.log(f"[{'+' if ok else '-'}] server: {'ACCEPT' if ok else 'REJECT'}  (traditional device)")
        return ok

    # -- crypto -------------------------------------------------------------------
    def hmac(self, key: bytes, challenge: dict) -> str:
        message = f"{self.uid}:{challenge['nonce']}:{challenge['timestamp']}".encode()
        return hmac.new(key, message, hashlib.sha256).hexdigest()

    def reconstruct(self, chip: str) -> bytes:
        """Rep(): the device's public helper data plus one chip's SRAM power-up bits."""
        helper = _load(self.ctx.helper, self.uid)
        if chip == "other":
            if self.ctx.attacker_sram is None:
                raise AttackError("no second chip in the data bundle")
            bits = _sram(self.ctx.attacker_sram)
        else:
            bits = _sram(self.ctx.device_sram, self.uid)
        self.log(f"[*] Rep(helper={_rel(self.ctx.helper)}, sram=<{chip} chip, {len(bits):,} bits>)")
        key = FuzzyExtractor(helper["bits_needed"], helper["repetition"]).rep(bits, helper)
        self.log(f"[+] key fingerprint {fp(key)}")
        return key


# ---------------------------------------------------------------------------
ATTACKS: dict[str, dict] = {}


def attack(aid: str, title: str, method: str, params: list[dict] | None = None):
    def register(fn):
        ATTACKS[aid] = {"id": aid, "title": title, "method": method,
                        "params": params or [], "fn": fn}
        return fn
    return register


def result(v: Verdict, **extra) -> dict:
    return {"ok": v.accepted, "conclusion": v.reason, **extra}


@attack("sniff", "竊聽", "側錄一次真實認證的封包")
def sniff(net: Net) -> dict:
    packet = net.sniff()
    leaked = [f for f in packet if f not in FIELDS]
    net.log(f"[*] fields: {list(packet)}   secrets found: {leaked or 'none'}")
    net.log(f"[*] hmac = {len(packet['hmac']) * 4}-bit tag over uid:nonce:timestamp, valid once")
    return {"ok": False, "conclusion": "封包裡沒有金鑰"}


@attack("replay", "重放", "把側錄到的合法封包原封不動再送")
def replay(net: Net) -> dict:
    packet = net.sniff()
    return result(net.send(packet))


@attack("tamper", "竄改", "攔下合法封包，改一個欄位再送", [
    {"name": "field", "label": "改哪個欄位", "type": "select", "options": list(FIELDS), "default": "uid"},
    {"name": "value", "label": "新的值", "type": "text", "default": "", "placeholder": "留空＝隨機"},
])
def tamper(net: Net, field: str = "uid", value: str = "") -> dict:
    packet = net.sniff()
    packet[field] = value or secrets.token_hex(32 if field == "hmac" else 16)
    net.log(f"[*] set {field} = {short(packet[field])}")
    return result(net.send(packet))


@attack("forge", "偽造", "自己編一個簽章冒充設備", [
    {"name": "tag", "label": "簽章（hex）", "type": "text", "default": "",
     "placeholder": "留空＝隨機 64 個 hex"},
])
def forge(net: Net, tag: str = "") -> dict:
    challenge = net.challenge()
    tag = tag or secrets.token_hex(32)
    return result(net.send({"uid": net.uid, **challenge, "hmac": tag}))


@attack("reuse", "舊簽章", "拿上一題的合法簽章回答新題目")
def reuse(net: Net) -> dict:
    old = net.sniff()
    challenge = net.challenge()
    return result(net.send({"uid": net.uid, **challenge, "hmac": old["hmac"]}))


@attack("brute", "暴力破解", "對同一題連續亂猜簽章", [
    {"name": "count", "label": "次數", "type": "select",
     "options": ["100", "300", "1000"], "default": "300"},
])
def brute(net: Net, count: str = "300") -> dict:
    count = int(count)
    challenge = net.challenge()
    net.log(f"[*] spraying {count} random tags ...")
    answered = net.spray(challenge, count)
    net.log(f"[-] {answered}/{count} answered, 0 accepted")
    net.log("[*] keyspace 2^128 ≈ 3.4e38; at 1e9 guesses/s ≈ 1.1e22 years")
    return {"ok": False, "conclusion": f"{count} 次全部被拒"}


@attack("teardown", "拆機", "拆開設備讀出記憶體：傳統設備（金鑰存在 flash）vs 我們的設備")
def teardown(net: Net) -> dict:
    # 1. a traditional device: the key is written in its flash at the factory
    net.log("[*] === 傳統設備：拆開、dump flash ===")
    flash = json.loads(LEGACY_FLASH.read_text(encoding="utf-8"))
    for k, v in flash.items():
        if not k.startswith("_"):
            net.log(f"    {k:13s} {v}")
    key = bytes.fromhex(flash["auth_key_hex"])
    net.log(f"[+] auth_key_hex found in flash -> impersonate {flash['device']}")
    cloned = net.legacy_login(flash["device"], key)

    # 2. our device: only the UID and public helper data are stored
    net.log("[*] === 我們的設備：拆開、dump 儲存區 ===")
    helper = _load(net.ctx.helper, net.uid)
    for k, v in helper.items():
        size = f"{len(v):,} values" if isinstance(v, list) else v
        net.log(f"    {k:13s} {size}")
    net.log("[-] no key stored on the device; try rebuilding it with the attacker's own chip")
    key = net.reconstruct("other")
    challenge = net.challenge()
    v = net.send({"uid": net.uid, **challenge, "hmac": net.hmac(key, challenge)})
    legacy = "傳統設備：金鑰被讀出，冒充成功" if cloned else "傳統設備：冒充失敗"
    return {"ok": v.accepted, "gate": v.gate,
            "conclusion": f"{legacy}｜我們的設備：{v.reason}", "legacy_cloned": cloned}


@attack("clone", "複製設備", "偷走設備上的 helper data，配上攻擊者自己晶片的 SRAM 重建金鑰")
def clone(net: Net) -> dict:
    key = net.reconstruct("other")
    challenge = net.challenge()
    return result(net.send({"uid": net.uid, **challenge, "hmac": net.hmac(key, challenge)}))


def public_list() -> list[dict]:
    return [{k: v for k, v in spec.items() if k != "fn"} for spec in ATTACKS.values()]


def clean_params(aid: str, raw: dict) -> dict:
    """Validate browser-supplied parameters against the attack's declared params."""
    out = {}
    for p in ATTACKS[aid]["params"]:
        value = str(raw.get(p["name"], p["default"]))[:128].strip()
        if p["type"] == "select":
            allowed = [o[0] if isinstance(o, list) else o for o in p["options"]]
            if value not in allowed:
                raise ValueError(f"{p['label']}：不接受「{value}」")
        if p["name"] == "tag" and value and any(c not in "0123456789abcdefABCDEF" for c in value):
            raise ValueError("簽章只能用 0-9、a-f")
        out[p["name"]] = value
    return out
