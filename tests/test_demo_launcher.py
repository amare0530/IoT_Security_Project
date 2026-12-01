import json
import socket
import subprocess
import sys
import threading
import time
from argparse import Namespace
from pathlib import Path

import paho.mqtt.client as mqtt
import pytest

from demo import launcher
from demo.make_synthetic_bundle import write_bundle
from demo.mini_broker import MiniBroker, encode_length, topic_matches
from demo.screen import Pane, clip, text_width, wrap

ROOT = Path(__file__).resolve().parents[1]


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


# -- broker -----------------------------------------------------------------
def test_topic_matching_and_length_encoding():
    assert topic_matches("iot/auth/response", "iot/auth/response")
    assert not topic_matches("iot/auth/response", "iot/auth/result")
    assert topic_matches("iot/+/result", "iot/auth/result")
    assert topic_matches("iot/#", "iot/auth/demo/control")
    assert not topic_matches("iot/+", "iot/auth/result")
    assert encode_length(0) == b"\x00"
    assert encode_length(127) == b"\x7f"
    assert encode_length(128) == b"\x80\x01"
    assert encode_length(16_383) == b"\xff\x7f"


def test_broker_delivers_qos0_and_qos1_between_paho_clients():
    port = _free_port()
    broker = MiniBroker("127.0.0.1", port).start()
    received = []
    got_all = threading.Event()
    subscribed = threading.Event()
    try:
        sub = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="sub")
        sub.on_connect = lambda c, *a: c.subscribe("iot/#", qos=1)
        sub.on_subscribe = lambda *a: subscribed.set()

        def on_message(client, userdata, message):
            received.append((message.topic, message.payload.decode()))
            if len(received) == 3:
                got_all.set()

        sub.on_message = on_message
        sub.connect("127.0.0.1", port)
        sub.loop_start()
        assert subscribed.wait(5)

        pub = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="pub")
        pub.connect("127.0.0.1", port)
        pub.loop_start()
        info = pub.publish("iot/auth/challenge", json.dumps({"n": 1}), qos=1)
        info.wait_for_publish(5)
        assert info.is_published()  # PUBACK came back
        pub.publish("iot/auth/response", "x" * 300, qos=0)
        pub.publish("iot/auth/result", "done", qos=1)
        pub.publish("other/topic", "ignored", qos=0)
        assert got_all.wait(5)
        time.sleep(0.2)
        assert [topic for topic, _ in received] == [
            "iot/auth/challenge", "iot/auth/response", "iot/auth/result"]
        assert received[1][1] == "x" * 300
        for client in (sub, pub):
            client.loop_stop()
            client.disconnect()
    finally:
        broker.stop()


def test_broker_reports_a_busy_port():
    port = _free_port()
    first = MiniBroker("127.0.0.1", port).start()
    try:
        with pytest.raises(OSError):
            MiniBroker("127.0.0.1", port).start()
    finally:
        first.stop()


# -- panes --------------------------------------------------------------------
def test_pane_handles_colour_carriage_return_and_crlf():
    pane = Pane()
    pane.feed("\033[92mOK\033[0m line\r\n")
    pane.feed("progress 1\rprogress 2\r")
    pane.feed("\nnext\r")
    pane.feed("\n")
    lines = pane.text().split("\n")
    assert lines[:3] == ["OK line", "progress 2", "next"]
    assert pane.lines[0][0][1] == "\033[92m"
    pane.feed("Hacker> ")
    assert pane.partial_line() == "Hacker> "
    pane.echo("1")
    assert pane.text().split("\n")[-2] == "Hacker> 1"


def test_cjk_width_clip_and_wrap():
    assert text_width("設備 ok") == 7
    assert clip("設備認證", 5) == "設備 "
    assert all(text_width(line) <= 10 for line in wrap("一二三四五六七八九十一二", 10))
    pane = Pane()
    pane.feed("\033[93m中文字很長很長很長\033[0m\n")
    row = pane.render(9, 3)
    assert len(row) == 3 and "中文字很" in row[0]


# -- launcher -----------------------------------------------------------------
@pytest.fixture()
def bundle(tmp_path):
    write_bundle(tmp_path, seed=3)
    return launcher.load_bundle(tmp_path)


def test_bundle_discovery_and_tour(bundle, tmp_path):
    assert bundle.synthetic and "合成" in bundle.label
    assert bundle.other_chip is not None
    assert len(launcher.tour_for(bundle)) == len(launcher.TOUR)
    (tmp_path / "attacker" / "response.json").unlink()
    without = launcher.load_bundle(tmp_path)
    assert len(launcher.tour_for(without)) == len(launcher.TOUR) - 1
    assert launcher.find_bundle(tmp_path).root == tmp_path
    with pytest.raises(FileNotFoundError):
        launcher.find_bundle(tmp_path / "missing")


def test_tour_lasts_about_five_minutes_and_targets_known_roles():
    total = sum(step.busy + step.dwell for step in launcher.TOUR)
    assert 270 <= total <= 360
    for step in launcher.TOUR:
        for role, lines in step.actions:
            assert role in launcher.ROLES and lines


def test_prompt_routing(bundle, monkeypatch):
    args = launcher.parse_args([])
    show = launcher.Show(args, bundle)
    sent = []
    monkeypatch.setattr(show, "type_into", lambda name, line, animate=True: sent.append((name, line)))
    monkeypatch.setattr(launcher.threading, "Thread",
                        lambda target, args=(), daemon=None: Namespace(start=lambda: target(*args)))
    steps = []
    monkeypatch.setattr(show, "run_step", lambda index: steps.append(index))
    assert show.submit("") and steps == [1]
    show.submit("password")
    show.submit("d")
    show.submit("d n 5")
    show.panes["hacker"].feed("  （直接 Enter 不改）> ")
    show.submit("")
    assert sent == [("hacker", "password"), ("device", ""), ("device", "n 5"), ("hacker", "")]
    show.submit("q")
    assert "/q" in show.notice
    assert show.submit("/q") is False
    frame = show.frame(160, 40)
    assert "SRAM-PUF" in frame and "合成排練資料" in frame
    assert "視窗太小" in show.frame(80, 20)


def test_self_check_runs_the_real_processes_end_to_end(tmp_path):
    write_bundle(tmp_path, seed=5)
    result = subprocess.run(
        [sys.executable, "-m", "demo", "--check", "--bundle", str(tmp_path),
         "--port", str(_free_port())],
        cwd=ROOT, text=True, capture_output=True, timeout=120, encoding="utf-8",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    for item in ("正常認證 ACCEPT", "重放被拒絕", "亂猜被拒絕", "換晶片被拒絕", "全部通過"):
        assert item in result.stdout


def test_export_attacker_uid_auto(tmp_path):
    from tests.test_export_demo_bundle import SCRIPT, _write_dataset

    crps = tmp_path / "crps.csv"
    out = tmp_path / "bundle"
    _write_dataset(crps, uids=("demo-uid", "other-uid"))
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--uid", "demo-uid", "--crps", str(crps), "--out", str(out),
         "--train-boots", "2", "--selection", "legacy", "--attacker-uid", "auto"],
        cwd=ROOT, text=True, capture_output=True,
    )
    assert result.returncode == 0, result.stderr
    assert "key from uid=other-uid matches registered=no" in result.stdout
    assert launcher.load_bundle(out).other_chip is not None
