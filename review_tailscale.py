"""Optional Tailscale CLI integration. Only the dedicated review listener is proxied."""
import base64
import ipaddress
import json
import os
import re
import secrets
import shutil
import subprocess
import threading
import time
from datetime import datetime
from http.server import ThreadingHTTPServer
from pathlib import Path


def executable():
    for value in (os.environ.get("TAILSCALE_BIN"), shutil.which("tailscale"),
                  "/Applications/Tailscale.app/Contents/MacOS/Tailscale",
                  r"C:\Program Files\Tailscale\tailscale.exe"):
        if value and Path(value).is_file():
            return value
    raise ValueError("Tailscale CLIが見つかりません。このPCでTailscaleを起動してください。")


def cli(*args, data=None, timeout=6):
    try:
        result = subprocess.run([executable(), *args], input=data, capture_output=True, timeout=timeout)
    except (subprocess.TimeoutExpired, OSError) as exc:
        raise ValueError("Tailscaleから応答がありません。接続を確認してください。") from exc
    if result.returncode:
        raise ValueError("Tailscaleの操作に失敗しました。ログイン状態と端末の設定を確認してください。")
    return result.stdout.decode("utf-8", errors="replace")


def identity():
    state = json.loads(cli("status", "--json"))
    node = state.get("Self") or {}
    if state.get("BackendState") != "Running":
        raise ValueError("このPCでTailscaleに接続してください。")
    account = (state.get("User") or {}).get(str(node.get("UserID")), {})
    return node.get("DNSName", "").rstrip("."), account.get("LoginName", "")


def targets():
    devices = []
    for line in cli("file", "cp", "--targets").splitlines():
        parts = line.split()
        if len(parts) < 2:
            continue
        try:
            address = ipaddress.ip_address(parts[0])
        except ValueError:
            continue
        if address.version == 4:
            devices.append({"ip": str(address), "name": parts[1].rstrip(".")})
    return devices


def send_pdf(device, doc_key, data):
    # Recheck the destination at send time. Neither a CLI argument nor a path
    # from the browser is used as the transfer source.
    if device not in targets():
        raise ValueError("送信先が変わりました。端末を選び直してください。")
    stem = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", Path(doc_key).stem)[:60]
    filename = f"{stem}-review-{datetime.now():%Y%m%d-%H%M%S}.pdf"
    cli("file", "cp", "--name", filename, "-", device["ip"] + ":", data=data, timeout=120)
    return filename


def qr_image(url):
    try:
        import qrcode
        from qrcode.image.svg import SvgPathImage
    except ImportError:
        return None
    image = qrcode.make(url, image_factory=SvgPathImage, border=4)
    return "data:image/svg+xml;base64," + base64.b64encode(image.to_string()).decode("ascii")


def configurations(config):
    yield config
    yield from (config.get("Foreground") or {}).values()


def occupied(config, port):
    for entry in configurations(config):
        if str(port) in (entry.get("TCP") or {}):
            return True
        for section in ("Web", "AllowFunnel"):
            if any(key.endswith(f":{port}") for key in (entry.get(section) or {})):
                return True
    return False


class LiveReview:
    """A single foreground Serve process with its own loopback listener and deadline."""
    def __init__(self, handler, doc, guest, minutes):
        dns, owner = identity()
        if not dns or not owner:
            raise ValueError("Tailscaleの端末名とログイン名を確認してください。")
        if not isinstance(guest, str) or (guest and not re.fullmatch(r"[^\s@,]+@[^\s@,]+", guest)):
            raise ValueError("友達のTailscaleログイン名をメールアドレスの形式で指定してください。")
        if minutes not in (30, 60, 180):
            raise ValueError("共有時間を選択してください。")
        config = json.loads(cli("serve", "status", "--json")) or {}
        port = next((p for p in range(8470, 8570) if not occupied(config, p)), None)
        if port is None:
            raise ValueError("共有用の空きポートがありません。")
        self.doc = doc
        self.owner = owner.casefold()
        self.guest = guest.casefold()
        self.host = f"{dns}:{port}"
        self.prefix = "/r/" + secrets.token_urlsafe(24)
        self.expires = time.time() + minutes * 60
        self.url = f"https://{self.host}{self.prefix}/"
        self.qr = qr_image(self.url)
        self.listener = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.listener.review = self
        self.process = None
        self.closed = threading.Event()
        target = f"http://127.0.0.1:{self.listener.server_port}"
        threading.Thread(target=self.listener.serve_forever, daemon=True).start()
        try:
            self.process = subprocess.Popen(
                [executable(), "serve", f"--https={port}", target],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            for _ in range(20):
                if self.process.poll() is not None:
                    break
                state = json.loads(cli("serve", "status", "--json")) or {}
                if any((item.get("AllowFunnel") or {}).get(self.host) for item in configurations(state)):
                    break
                for item in (state.get("Foreground") or {}).values():
                    site = (item.get("Web") or {}).get(self.host, {})
                    proxy = site.get("Handlers", {}).get("/", {}).get("Proxy", "")
                    if proxy.rstrip("/") == target:
                        threading.Thread(target=self._watch, daemon=True).start()
                        return
                time.sleep(.2)
            raise ValueError("Tailscale Serveを開始できませんでした。HTTPSとServeの利用設定を確認してください。")
        except BaseException:
            self.close()
            raise

    def active(self):
        return (not self.closed.is_set() and time.time() < self.expires
                and self.process is not None and self.process.poll() is None)

    def details(self):
        return {"doc": self.doc, "guest": self.guest, "url": self.url, "qr": self.qr,
                "expires": int(self.expires * 1000)}

    def set_duration(self, minutes):
        if minutes not in (30, 60, 180) or not self.active():
            raise ValueError("共有時間を選択してください。")
        self.expires = time.time() + minutes * 60
        return self.details()

    def _watch(self):
        while self.active():
            if self.closed.wait(min(1, max(0, self.expires - time.time()))):
                return
        self.close()

    def close(self):
        if self.closed.is_set():
            return
        self.closed.set()
        self.listener.shutdown()
        self.listener.server_close()
        if self.process and self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=4)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()


class Controller:
    def __init__(self):
        self.lock = threading.Lock()
        self.live = None

    def details(self):
        with self.lock:
            return self.live.details() if self.live and self.live.active() else None

    def start(self, handler, doc, guest, minutes):
        with self.lock:
            if self.live and self.live.active():
                raise ValueError("共有中の原稿があります。先に共有を終了してください。")
            self.live = LiveReview(handler, doc, guest, minutes)
            return self.live.details()

    def set_duration(self, minutes, expected=None):
        with self.lock:
            if not self.live or (expected and self.live is not expected):
                raise ValueError("共有を終了しました")
            return self.live.set_duration(minutes)

    def stop(self, expected=None):
        with self.lock:
            if expected:
                # Revoke access now. Let the watcher close Serve after the response.
                if self.live is expected:
                    expected.expires = 0
                return
            if self.live:
                self.live.close()
                self.live = None
