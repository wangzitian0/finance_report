"""Minimal single-origin reverse proxy for CI browser smoke (/api/* -> backend, /* -> frontend)."""

from __future__ import annotations

import argparse
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

_HOP_BY_HOP = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailers",
        "transfer-encoding",
        "upgrade",
        "content-length",
    }
)


class ReverseProxyHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    backend_host = "127.0.0.1"
    backend_port = 8000
    frontend_host = "127.0.0.1"
    frontend_port = 3001

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return

    def _target(self) -> tuple[str, int, str]:
        path_only, sep, query = self.path.partition("?")
        if path_only == "/api" or path_only.startswith("/api/"):
            stripped = path_only[4:] or "/"
            target_path = f"{stripped}{sep}{query}" if sep else stripped
            return self.backend_host, self.backend_port, target_path
        return self.frontend_host, self.frontend_port, self.path

    def _proxy(self) -> None:
        host, port, target_path = self._target()
        content_len = int(self.headers.get("Content-Length") or "0")
        req_body = self.rfile.read(content_len) if content_len > 0 else None

        forward_headers: dict[str, str] = {}
        for k, v in self.headers.items():
            if k.lower() in _HOP_BY_HOP or k.lower() == "host":
                continue
            forward_headers[k] = v
        forward_headers["Host"] = self.headers.get("Host") or f"{host}:{port}"
        if req_body is not None:
            forward_headers["Content-Length"] = str(len(req_body))

        conn = http.client.HTTPConnection(host, port, timeout=60)
        try:
            conn.request(self.command, target_path, body=req_body, headers=forward_headers)
            resp = conn.getresponse()
            content_type = resp.getheader("Content-Type") or ""
            is_stream = "text/event-stream" in content_type.lower()

            self.send_response(resp.status, resp.reason)
            for k, v in resp.getheaders():
                if k.lower() in _HOP_BY_HOP:
                    continue
                self.send_header(k, v)

            if is_stream:
                self.send_header("Connection", "close")
                self.end_headers()
                while True:
                    chunk = resp.fp.read1(4096) if hasattr(resp.fp, "read1") else resp.read(4096)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    self.wfile.flush()
                self.close_connection = True
                return

            body = resp.read()
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if self.command != "HEAD" and body:
                self.wfile.write(body)
        finally:
            conn.close()

    def do_GET(self) -> None:  # noqa: N802
        self._proxy()

    def do_HEAD(self) -> None:  # noqa: N802
        self._proxy()

    def do_POST(self) -> None:  # noqa: N802
        self._proxy()

    def do_PUT(self) -> None:  # noqa: N802
        self._proxy()

    def do_PATCH(self) -> None:  # noqa: N802
        self._proxy()

    def do_DELETE(self) -> None:  # noqa: N802
        self._proxy()

    def do_OPTIONS(self) -> None:  # noqa: N802
        self._proxy()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=3000)
    parser.add_argument("--backend-port", type=int, default=8000)
    parser.add_argument("--frontend-port", type=int, default=3001)
    args = parser.parse_args()
    ReverseProxyHandler.backend_port = args.backend_port
    ReverseProxyHandler.frontend_port = args.frontend_port
    server = ThreadingHTTPServer((args.host, args.port), ReverseProxyHandler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
