"""Push notifications: macOS (local testing), ntfy, Telegram, Bark.

Every channel is optional; a channel with no URL/token configured is skipped.
"""

from __future__ import annotations

import json
import logging
import mimetypes
import subprocess
import sys
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

log = logging.getLogger(__name__)

NTFY_MAX_BYTES = 15 * 1024 * 1024
TELEGRAM_MAX_BYTES = 50 * 1024 * 1024


class Notifier:
    def __init__(self, cfg: dict):
        self.cfg = cfg["notify"]

    def channels(self) -> list[str]:
        out = []
        if self.cfg.get("macos") and sys.platform == "darwin":
            out.append("macos")
        if self.cfg["ntfy"].get("url"):
            out.append("ntfy")
        if self.cfg["telegram"].get("bot_token") and self.cfg["telegram"].get("chat_id"):
            out.append("telegram")
        if self.cfg["bark"].get("url"):
            out.append("bark")
        return out

    def send(self, title: str, message: str, image: Path | None = None,
             video: Path | None = None) -> None:
        for ch in self.channels():
            try:
                getattr(self, f"_send_{ch}")(title, message, image, video)
            except Exception as e:  # one broken channel must not stop the others
                log.warning("notify via %s failed: %s", ch, e)

    # --- channels -------------------------------------------------------------

    def _send_macos(self, title, message, image, video):
        script = f"display notification {json.dumps(message)} with title {json.dumps(title)}"
        subprocess.run(["osascript", "-e", script], check=False, capture_output=True, timeout=10)

    def _send_ntfy(self, title, message, image, video):
        url = self.cfg["ntfy"]["url"].rstrip("/")
        attach = _pick_attachment([video, image], NTFY_MAX_BYTES)
        params = {"title": title, "message": message}
        if attach is not None:
            params["filename"] = attach.name
            req = urllib.request.Request(
                f"{url}?{urllib.parse.urlencode(params)}", data=attach.read_bytes(), method="PUT")
        else:
            req = urllib.request.Request(
                f"{url}?{urllib.parse.urlencode({'title': title})}",
                data=message.encode("utf-8"), method="POST")
        urllib.request.urlopen(req, timeout=120).read()

    def _send_telegram(self, title, message, image, video):
        tg = self.cfg["telegram"]
        api = f"https://api.telegram.org/bot{tg['bot_token']}"
        text = f"{title}\n{message}"
        fields = {"chat_id": str(tg["chat_id"]), "caption": text[:1000]}
        if video is not None and video.exists() and video.stat().st_size <= TELEGRAM_MAX_BYTES:
            fields["supports_streaming"] = "true"
            _post_multipart(f"{api}/sendVideo", fields, {"video": video})
        elif image is not None and image.exists():
            _post_multipart(f"{api}/sendPhoto", fields, {"photo": image})
        else:
            data = urllib.parse.urlencode({"chat_id": tg["chat_id"], "text": text}).encode()
            urllib.request.urlopen(f"{api}/sendMessage", data=data, timeout=60).read()

    def _send_bark(self, title, message, image, video):
        url = self.cfg["bark"]["url"].rstrip("/")
        body = json.dumps({"title": title, "body": message, "group": "alertca"}).encode()
        req = urllib.request.Request(url, data=body, method="POST",
                                     headers={"Content-Type": "application/json; charset=utf-8"})
        urllib.request.urlopen(req, timeout=60).read()


def _pick_attachment(paths: list[Path | None], limit: int) -> Path | None:
    for p in paths:
        if p is not None and p.exists() and p.stat().st_size <= limit:
            return p
    return None


def _post_multipart(url: str, fields: dict[str, str], files: dict[str, Path]) -> bytes:
    boundary = uuid.uuid4().hex
    parts: list[bytes] = []
    for k, v in fields.items():
        parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())
    for k, p in files.items():
        ctype = mimetypes.guess_type(p.name)[0] or "application/octet-stream"
        parts.append(
            (f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"; filename="{p.name}"\r\n'
             f"Content-Type: {ctype}\r\n\r\n").encode())
        parts.append(p.read_bytes())
        parts.append(b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())
    req = urllib.request.Request(url, data=b"".join(parts), method="POST",
                                 headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    with urllib.request.urlopen(req, timeout=300) as resp:
        return resp.read()
