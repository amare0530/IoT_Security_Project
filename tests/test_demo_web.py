import json
import socket
import threading
import time
import urllib.request

import pytest

from demo import web_server
from demo.make_synthetic_bundle import write_bundle


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture()
def running(tmp_path):
    write_bundle(tmp_path, seed=8)
    args = web_server.parse_args(["--bundle", str(tmp_path), "--port", str(_free_port()),
                                  "--http-port", str(_free_port()), "--no-browser"])
    show = web_server.WebShow(args, web_server.find_bundle(args.bundle))
    show.broker_label = show.start_broker()
    ref: dict = {}
    httpd = web_server.bind(web_server.make_handler(show, ref), args.http_port)
    ref["shutdown"] = httpd.shutdown
    show.start_roles()
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    yield show, base
    show.stopping.set()
    httpd.shutdown()
    show.stop_roles()
    show.broker.stop()


def _post(base, path, body=None):
    request = urllib.request.Request(base + path, data=json.dumps(body or {}).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(request, timeout=5) as response:
        return response.status, json.loads(response.read())


class Events:
    def __init__(self, base):
        self.items = []
        self.response = urllib.request.urlopen(base + "/events", timeout=30)
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        for raw in self.response:
            line = raw.decode("utf-8").strip()
            if line.startswith("data: "):
                self.items.append(json.loads(line[6:]))

    def wait(self, predicate, timeout=25):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            for item in list(self.items):
                if predicate(item):
                    return item
            time.sleep(0.05)
        raise AssertionError(f"event not seen; last kinds {[i.get('kind') for i in self.items[-15:]]}")


def test_page_events_and_attacks_end_to_end(running):
    show, base = running
    with urllib.request.urlopen(base + "/", timeout=5) as response:
        assert "SRAM-PUF" in response.read().decode("utf-8")
    events = Events(base)
    hello = events.wait(lambda e: e["kind"] == "hello")
    assert hello["synthetic"] and set(hello["pids"]) == {"device", "server", "hacker"}
    events.wait(lambda e: e["kind"] == "state" and e["step"] == 0)
    events.wait(lambda e: e.get("role") == "server" and e["kind"] == "ready")

    assert _post(base, "/api/cmd", {"role": "device", "line": ""}) == (200, {"ok": True})
    votes = events.wait(lambda e: e.get("role") == "device" and e["kind"] == "votes")
    assert len(votes["dissent"]) == 256
    decision = events.wait(lambda e: e.get("role") == "server" and e["kind"] == "decision")
    assert decision["gate"] is None and decision["totals"]["accepted"] == 1
    events.wait(lambda e: e.get("role") == "device" and e["kind"] == "result" and e["status"] == "ACCEPT")
    events.wait(lambda e: e.get("role") == "hacker" and e["kind"] == "sniff" and e["topic"] == "response")

    time.sleep(0.5)  # a person clicking, not a flood
    _post(base, "/api/cmd", {"role": "hacker", "line": "1"})
    replay = events.wait(lambda e: e.get("role") == "server" and e["kind"] == "decision"
                         and e["reason"] == "replay: nonce already used")
    assert replay["gate"] == 2 and replay["source"].startswith("mqtt/server.py:")
    events.wait(lambda e: e.get("role") == "hacker" and e["kind"] == "attack" and e["label"] == "重放")

    _post(base, "/api/cmd", {"role": "hacker", "line": "g 1"})  # "1" as a password, not the menu
    guess = events.wait(lambda e: e.get("role") == "hacker" and e["kind"] == "attack"
                        and e["label"] == "猜密碼")
    assert guess["accepted"] == 0 and guess["total"] == 2

    _post(base, "/api/craft", {"field": "uid", "value": "device-999"})
    events.wait(lambda e: e.get("role") == "server" and e["kind"] == "decision"
                and e["reason"] == "uid mismatch")
    crafted = events.wait(lambda e: e.get("role") == "hacker" and e["kind"] == "attack"
                          and e["label"] == "偽造封包")
    assert crafted["rejected"] == 1 and crafted["wins"] == 0

    _post(base, "/api/cmd", {"role": "device", "line": "x"})
    events.wait(lambda e: e.get("role") == "device" and e["kind"] == "chip")
    events.wait(lambda e: e.get("role") == "device" and e["kind"] == "result" and e["status"] == "REJECT")

    with urllib.request.urlopen(base + "/api/raw?role=server", timeout=5) as response:
        assert "第 6 關" in response.read().decode("utf-8")


def test_next_step_and_bad_requests(running):
    show, base = running
    events = Events(base)
    events.wait(lambda e: e["kind"] == "hello")
    _post(base, "/api/next")
    events.wait(lambda e: e["kind"] == "state" and e["step"] == 1 and e["busy_for"] > 0)
    events.wait(lambda e: e.get("role") == "hacker" and e["kind"] == "weak_done" and e["pin"])
    with pytest.raises(urllib.error.HTTPError):
        _post(base, "/api/cmd", {"role": "server", "line": "x"})
    with pytest.raises(urllib.error.HTTPError):
        _post(base, "/api/craft", {"field": "key"})
    assert web_server.already_running(int(base.rsplit(":", 1)[1])) == base + "/"


def _lab_done(events, aid, after):
    return events.wait(lambda e: e["kind"] == "lab" and e["phase"] == "done" and e["id"] == aid
                       and e.get("seq", 0) > after, timeout=40)


def test_attack_lab_end_to_end(running):
    show, base = running
    events = Events(base)
    events.wait(lambda e: e.get("role") == "server" and e["kind"] == "ready")
    with urllib.request.urlopen(base + "/api/lab/list", timeout=5) as response:
        ids = [a["id"] for a in json.loads(response.read())]
    assert ids == ["sniff", "replay", "tamper", "forge", "reuse", "brute", "teardown", "clone"]
    with urllib.request.urlopen(base + "/api/lab/code?id=clone", timeout=5) as response:
        code = json.loads(response.read())
    assert code["segments"][0]["code"].startswith("def clone")
    assert [seg["title"] for seg in code["segments"][1:]] == ["Net.reconstruct", "Net.challenge", "Net.send", "Net.hmac"]

    def run(aid, **params):
        last = max((e.get("seq", 0) for e in events.items), default=0)
        assert _post(base, "/api/lab/run", {"id": aid, "params": params})[0] == 200
        return _lab_done(events, aid, last)

    assert run("sniff")["ok"] is False
    assert "第 3 關" in run("replay")["conclusion"]
    assert "第 2 關" in run("tamper", field="uid", value="device-999")["conclusion"]
    assert "第 3 關" in run("tamper", field="hmac", value="")["conclusion"]
    for aid in ("forge", "reuse"):
        assert "第 6 關" in run(aid)["conclusion"], aid
    assert run("brute", count="100")["ok"] is False
    assert "第 6 關" in run("clone")["conclusion"]           # another chip cannot rebuild K
    torn = run("teardown")                                  # key in flash vs no key on device
    assert torn["legacy_cloned"] is True and torn["ok"] is False and "第 6 關" in torn["conclusion"]
    last = max((e.get("seq", 0) for e in events.items), default=0)        # the phone's buttons
    assert _post(base, "/api/phone/act", {"action": "guess", "text": "老師好"})[0] == 200
    assert "第 6 關" in _lab_done(events, "forge", last)["conclusion"]
    with urllib.request.urlopen(base + "/api/phone/state") as response:
        phone = json.loads(response.read())
    assert phone["lab"]["id"] == "forge" and phone["lock"]["ok"] is False
    for bad in ({"id": "nope"}, {"id": "registry"}, {"id": "mykey"},
                {"id": "tamper", "params": {"field": "mars"}}, {"id": "forge", "params": {"tag": "zz"}}):
        with pytest.raises(urllib.error.HTTPError):
            _post(base, "/api/lab/run", bad)
    events.wait(lambda e: e["kind"] == "pkt" and e["topic"] == "iot/auth/response"
                and e["src"].startswith("attacker"))
