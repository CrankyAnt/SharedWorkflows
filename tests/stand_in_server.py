"""The local HTTP server behind every stand-in for an API."""

from __future__ import annotations

import http.server
import threading

# ``shutdown`` returns after the poll in progress, which by default lasts up to half a second.
POLL_SECONDS = 0.01


class StandInServer:
    """Serves ``handler`` on a free local port at ``url`` until ``close``."""

    def __init__(self, handler: type[http.server.BaseHTTPRequestHandler]) -> None:
        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"
        threading.Thread(target=self._server.serve_forever, args=(POLL_SECONDS,), daemon=True).start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
