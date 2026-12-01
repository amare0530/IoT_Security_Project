"""A minimal MQTT 3.1.1 broker for the single-laptop demo.

Why it exists: the demo has to run on a teammate's laptop that may not have
Mosquitto installed. This broker covers only what the demo uses:
CONNECT, PUBLISH (QoS 0/1), SUBSCRIBE, UNSUBSCRIBE, PINGREQ, DISCONNECT,
with + and # wildcards. Messages are delivered to subscribers at QoS 0.
No retained messages, no sessions, no authentication, localhost by default.

It is a real MQTT broker in the protocol sense (paho-mqtt talks to it the
same way it talks to Mosquitto), but it is not meant for anything besides
this demo. To use Mosquitto instead, start the demo with --broker.

Run on its own:  python -m demo.mini_broker --port 18830
"""

from __future__ import annotations

import argparse
import asyncio
import threading

DEFAULT_PORT = 18830

CONNECT, CONNACK, PUBLISH, PUBACK = 1, 2, 3, 4
SUBSCRIBE, SUBACK, UNSUBSCRIBE, UNSUBACK = 8, 9, 10, 11
PINGREQ, PINGRESP, DISCONNECT = 12, 13, 14


def encode_length(length: int) -> bytes:
    out = bytearray()
    while True:
        digit, length = length % 128, length // 128
        out.append(digit | (0x80 if length else 0))
        if not length:
            return bytes(out)


def topic_matches(pattern: str, topic: str) -> bool:
    """MQTT topic filter matching with + and #."""
    p_parts, t_parts = pattern.split("/"), topic.split("/")
    for index, part in enumerate(p_parts):
        if part == "#":
            return True
        if index >= len(t_parts):
            return False
        if part != "+" and part != t_parts[index]:
            return False
    return len(p_parts) == len(t_parts)


def _read_str(data: bytes, pos: int) -> tuple[str, int]:
    size = int.from_bytes(data[pos : pos + 2], "big")
    return data[pos + 2 : pos + 2 + size].decode("utf-8", errors="replace"), pos + 2 + size


def _publish_packet(topic: str, payload: bytes) -> bytes:
    raw_topic = topic.encode("utf-8")
    body = len(raw_topic).to_bytes(2, "big") + raw_topic + payload
    return bytes([PUBLISH << 4]) + encode_length(len(body)) + body


class _Client:
    def __init__(self, writer: asyncio.StreamWriter):
        self.writer = writer
        self.filters: set[str] = set()
        self.client_id = "?"


class MiniBroker:
    def __init__(self, host: str = "127.0.0.1", port: int = DEFAULT_PORT):
        self.host = host
        self.port = port
        self.clients: set[_Client] = set()
        self.messages = 0
        self.on_publish = None  # optional callback(client_id, topic, payload_bytes)
        self._loop: asyncio.AbstractEventLoop | None = None
        self._server: asyncio.base_events.Server | None = None
        self._ready = threading.Event()
        self._error: BaseException | None = None
        self._thread: threading.Thread | None = None

    # -- lifecycle ------------------------------------------------------------
    def start(self, timeout: float = 5.0) -> "MiniBroker":
        """Start in a background thread. Raises OSError if the port is taken."""
        self._thread = threading.Thread(target=self._run, name="mini-broker", daemon=True)
        self._thread.start()
        if not self._ready.wait(timeout):
            raise OSError("MQTT broker did not start in time")
        if self._error is not None:
            raise self._error
        return self

    def stop(self) -> None:
        if self._loop is not None and self._loop.is_running():
            self._loop.call_soon_threadsafe(self._loop.stop)
        if self._thread is not None:
            self._thread.join(timeout=3)

    def _run(self) -> None:
        loop = asyncio.new_event_loop()
        self._loop = loop
        asyncio.set_event_loop(loop)
        try:
            self._server = loop.run_until_complete(
                asyncio.start_server(self._handle, self.host, self.port)
            )
        except BaseException as exc:  # reported to the caller of start()
            self._error = exc
            self._ready.set()
            loop.close()
            return
        self._ready.set()
        try:
            loop.run_forever()
        finally:
            self._server.close()
            for client in list(self.clients):
                client.writer.close()
            loop.run_until_complete(asyncio.sleep(0))
            loop.close()

    # -- protocol -------------------------------------------------------------
    async def _read_packet(self, reader: asyncio.StreamReader) -> tuple[int, int, bytes]:
        first = (await reader.readexactly(1))[0]
        length, multiplier = 0, 1
        for _ in range(4):
            byte = (await reader.readexactly(1))[0]
            length += (byte & 0x7F) * multiplier
            if not byte & 0x80:
                break
            multiplier *= 128
        body = await reader.readexactly(length) if length else b""
        return first >> 4, first & 0x0F, body

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        client = _Client(writer)
        try:
            kind, _, body = await self._read_packet(reader)
            if kind != CONNECT:
                return
            try:  # variable header: protocol name, level, flags, keep-alive, then client id
                _, pos = _read_str(body, 0)
                client.client_id, _ = _read_str(body, pos + 4)
            except (IndexError, ValueError):
                pass
            self.clients.add(client)
            writer.write(bytes([CONNACK << 4, 2, 0, 0]))
            await writer.drain()
            while True:
                kind, flags, body = await self._read_packet(reader)
                if kind == PUBLISH:
                    await self._on_publish(client, flags, body)
                elif kind == SUBSCRIBE:
                    packet_id, pos, granted = body[:2], 2, bytearray()
                    while pos < len(body):
                        topic, pos = _read_str(body, pos)
                        pos += 1  # requested QoS; everything is delivered at QoS 0
                        client.filters.add(topic)
                        granted.append(0)
                    payload = packet_id + bytes(granted)
                    writer.write(bytes([SUBACK << 4]) + encode_length(len(payload)) + payload)
                elif kind == UNSUBSCRIBE:
                    packet_id, pos = body[:2], 2
                    while pos < len(body):
                        topic, pos = _read_str(body, pos)
                        client.filters.discard(topic)
                    writer.write(bytes([UNSUBACK << 4, 2]) + packet_id)
                elif kind == PINGREQ:
                    writer.write(bytes([PINGRESP << 4, 0]))
                elif kind == DISCONNECT:
                    return
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError, OSError):
            pass
        finally:
            self.clients.discard(client)
            writer.close()

    async def _on_publish(self, sender: _Client, flags: int, body: bytes) -> None:
        qos = (flags >> 1) & 0x03
        topic, pos = _read_str(body, 0)
        if qos:
            packet_id, pos = body[pos : pos + 2], pos + 2
            sender.writer.write(bytes([PUBACK << 4, 2]) + packet_id)
        packet = _publish_packet(topic, body[pos:])
        self.messages += 1
        if self.on_publish is not None:
            try:
                self.on_publish(sender.client_id, topic, body[pos:])
            except Exception:  # a monitoring hook must never break delivery
                pass
        for client in list(self.clients):
            if any(topic_matches(pattern, topic) for pattern in client.filters):
                try:
                    client.writer.write(packet)
                except (ConnectionError, OSError):
                    self.clients.discard(client)


def main() -> None:
    parser = argparse.ArgumentParser(description="Minimal MQTT broker for the demo")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    args = parser.parse_args()
    broker = MiniBroker(args.host, args.port).start()
    print(f"MQTT broker listening on {args.host}:{args.port} (Ctrl+C to stop)")
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        broker.stop()


if __name__ == "__main__":
    main()
