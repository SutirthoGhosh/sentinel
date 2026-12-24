"""In-process mock of the Telegram Bot API used by tests (no real credentials)."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class MockTelegram:
    def __init__(self, token: str = "123456:TEST_TOKEN_ABC"):
        self.token = token
        self.requests: list[dict] = []
        self.counts: dict[str, int] = {}
        self.fail_next_send_video = 0  # respond HTTP 500 for the next N sendVideo calls
        self.fail_next_connect = 0  # drop the connection for the next N sendVideo calls
        self.rate_limit_next = 0  # respond HTTP 429 for the next N calls
        self.deny: dict[str, tuple[int, str]] = {}
        self.bot_username = "surveillance_test_bot"
        self.lock = threading.RLock()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):  # silence
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                with outer.lock:
                    outer.requests.append(
                        {
                            "path": self.path,
                            "content_type": self.headers.get("Content-Type", ""),
                            "body": body,
                        }
                    )
                    status, payload = outer._respond(self.path)
                if status == 0:
                    self.close_connection = True
                    try:
                        self.connection.close()
                    except Exception:
                        pass
                    return
                data = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=lambda: self.server.serve_forever(poll_interval=0.03), daemon=True)
        self.thread.start()

    def _respond(self, path: str) -> tuple[int, dict]:
        parts = path.split("/")
        if len(parts) != 3 or parts[0] != "" or not parts[1].startswith("bot"):
            return 404, {"ok": False, "description": "Not Found"}
        token = parts[1][3:]
        method = parts[2]
        with self.lock:
            self.counts[method] = self.counts.get(method, 0) + 1
        if token != self.token:
            return 401, {"ok": False, "error_code": 401, "description": "Unauthorized"}
        if method in self.deny:
            status, description = self.deny[method]
            payload = {"ok": False, "error_code": status, "description": description}
            if status == 429:
                payload["parameters"] = {"retry_after": 1}
            return status, payload
        if method == "getMe":
            return 200, {
                "ok": True,
                "result": {
                    "id": 1,
                    "is_bot": True,
                    "first_name": "Surveillance Test",
                    "username": self.bot_username,
                },
            }
        if method == "sendMessage":
            return 200, {"ok": True, "result": {"message_id": 1}}
        if method == "sendVideo":
            with self.lock:
                if self.rate_limit_next > 0:
                    self.rate_limit_next -= 1
                    return 429, {
                        "ok": False,
                        "error_code": 429,
                        "description": "Too Many Requests: retry after 1",
                        "parameters": {"retry_after": 1},
                    }
                if self.fail_next_connect > 0:
                    self.fail_next_connect -= 1
                    return 0, {}
                if self.fail_next_send_video > 0:
                    self.fail_next_send_video -= 1
                    return 500, {"ok": False, "error_code": 500, "description": "Internal Server Error"}
            return 200, {"ok": True, "result": {"message_id": 42}}
        return 404, {"ok": False, "description": "Not Found"}

    def methods(self) -> list[str]:
        return [r["path"].rsplit("/", 1)[-1] for r in self.requests]

    def last(self) -> dict:
        return self.requests[-1]

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
