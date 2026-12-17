"""Remote control: see and control downloads from a web page on any phone or computer.

How it works
  * The PC and the web page meet on two free public MQTT brokers (HiveMQ and EMQX), over secure WebSockets.
  * Everything is end-to-end encrypted with a random key that exists only on this PC and inside the link
    (after the '#', which browsers never send to any server). The brokers only see random noise.
  * The PC publishes a short status (retained, so the page shows it at once) and listens for commands.
    While someone has the page open it updates every 2 seconds, otherwise once a minute.

Crypto (also done in the page with WebCrypto): HMAC-SHA256 in counter mode as the cipher, and an
HMAC-SHA256 tag over nonce+ciphertext ("encrypt-then-MAC"). Keys: enc = HMAC(key,"enc"), mac = HMAC(key,"mac").
"""
import os
import hmac
import json
import time
import base64
import hashlib
import secrets
import threading
import queue

PAGE_URL = "https://coo-3amer.github.io/DMTOR/"
BROKERS = [("broker.hivemq.com", 8884), ("broker.emqx.io", 8084)]
FAST, SLOW, VIEWER_TTL = 2.0, 60.0, 75.0


# ---------------------------------------------------------------- crypto
def _h(key, data):
    return hmac.new(key, data, hashlib.sha256).digest()


def _keys(key):
    return _h(key, b"enc"), _h(key, b"mac")


def _stream(kenc, nonce, n):
    out = bytearray()
    c = 0
    while len(out) < n:
        out += _h(kenc, nonce + c.to_bytes(4, "big"))
        c += 1
    return bytes(out[:n])


def seal(key, obj):
    kenc, kmac = _keys(key)
    pt = json.dumps(obj, separators=(",", ":"), ensure_ascii=False).encode()
    nonce = os.urandom(16)
    ct = bytes(a ^ b for a, b in zip(pt, _stream(kenc, nonce, len(pt))))
    tag = _h(kmac, nonce + ct)[:16]
    return base64.b64encode(nonce + ct + tag)


def open_sealed(key, data):
    raw = base64.b64decode(data)
    if len(raw) < 33:
        raise ValueError("short")
    nonce, ct, tag = raw[:16], raw[16:-16], raw[-16:]
    kenc, kmac = _keys(key)
    if not hmac.compare_digest(_h(kmac, nonce + ct)[:16], tag):
        raise ValueError("bad tag")
    pt = bytes(a ^ b for a, b in zip(ct, _stream(kenc, nonce, len(ct))))
    return json.loads(pt.decode())


def b64u(b):
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def unb64u(s):
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def new_pairing():
    return {"remote_id": secrets.token_hex(12), "remote_key": b64u(secrets.token_bytes(32))}


def link(settings):
    return f"{PAGE_URL}#{settings['remote_id']}.{settings['remote_key']}"


# ---------------------------------------------------------------- the link to the brokers
class Remote:
    """Runs in background threads; the window calls publish() and reads commands from .commands."""

    def __init__(self, settings):
        self.settings = settings
        self.commands = queue.Queue()
        self.clients = []
        self.connected = set()
        self.viewer_until = 0.0
        self.last_sent = 0.0
        self._seen = {}
        self._lock = threading.Lock()
        self.error = ""

    @property
    def key(self):
        return unb64u(self.settings["remote_key"])

    @property
    def base(self):
        return "mzdm/" + self.settings["remote_id"]

    def start(self):
        self.stop()
        try:
            import paho.mqtt.client as mqtt
        except Exception as e:                 # pragma: no cover - only when the library is missing
            self.error = f"MQTT library missing: {e}"
            return
        for host, port in BROKERS:
            try:
                c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="mzdm-pc-" + secrets.token_hex(6),
                                transport="websockets")
                c.ws_set_options(path="/mqtt")
                c.tls_set()
                c.reconnect_delay_set(2, 60)
                c.on_connect = lambda cl, u, f, rc, p=None, h=host: self._on_connect(cl, h, rc)
                c.on_disconnect = lambda cl, u, f, rc, p=None, h=host: self.connected.discard(h)
                c.on_message = self._on_message
                c.connect_async(host, port, keepalive=50)
                c.loop_start()
                self.clients.append(c)
            except Exception as e:
                self.error = str(e)[:200]

    def stop(self):
        for c in self.clients:
            try:
                c.loop_stop()
                c.disconnect()
            except Exception:
                pass
        self.clients = []
        self.connected = set()

    def _on_connect(self, client, host, rc):
        try:
            ok = (rc == 0) if isinstance(rc, int) else not rc.is_failure
        except Exception:
            ok = True
        if ok:
            self.connected.add(host)
            client.subscribe(self.base + "/c", qos=0)
            self.last_sent = 0                    # publish a fresh status straight away

    def _on_message(self, client, userdata, msg):
        try:
            cmd = open_sealed(self.key, msg.payload)
        except Exception:
            return                                # not ours / tampered
        n, t = str(cmd.get("n", "")), float(cmd.get("t", 0)) / 1000.0
        now = time.time()
        if not n or abs(now - t) > 300:
            return
        with self._lock:
            if n in self._seen:                   # the same command arrives from both brokers
                return
            self._seen[n] = now
            for k in [k for k, v in self._seen.items() if now - v > 600]:
                del self._seen[k]
        self.viewer_until = now + VIEWER_TTL
        if cmd.get("a") != "ping":
            self.commands.put(cmd)
        else:
            self.last_sent = 0

    def due(self):
        if not self.clients:
            return False
        gap = FAST if time.time() < self.viewer_until else SLOW
        return time.time() - self.last_sent >= gap

    def publish(self, status):
        self.last_sent = time.time()
        data = seal(self.key, status)
        for c in self.clients:
            try:
                c.publish(self.base + "/s", data, qos=0, retain=True)
            except Exception:
                pass

    def forget(self):
        """Clear the retained status on the brokers (when remote access is turned off or the link is reset)."""
        for c in self.clients:
            try:
                c.publish(self.base + "/s", b"", qos=0, retain=True)
            except Exception:
                pass
