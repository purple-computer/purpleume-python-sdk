"""Token endpoint + webhook receiver with nothing but the standard library.

    PURPLEUME_API_SECRET=pum_sk_...  PURPLEUME_WEBHOOK_SECRET=whsec_...  python examples/server.py

    POST /token      JSON {"room": "...", "identity": "..."}  ->  {"token": "...", "region": "..."}
    POST /webhooks   purpleUMe event deliveries

This is a sketch, not a production server: /token MUST sit behind your own
authentication, and the identity must come from your session, not from the
request body. Anyone who can call it as written can join any room.
"""

from __future__ import annotations

import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict

from purpleume import (
    AccessToken,
    Event,
    Grants,
    ParticipantEventData,
    ValidationError,
    WebhookSignatureError,
    verify_webhook,
)

REGION = os.environ.get("PURPLEUME_REGION", "global")
MAX_BODY = 1 << 20


def handle_event(event: Event) -> None:
    # Deliveries can repeat: a real handler remembers event.id and skips repeats.
    if event.type == "participant.left" and isinstance(event.data, ParticipantEventData):
        print("left:", event.data.room.name, event.data.participant.identity, event.data.reason)
    else:
        print("event:", event.type, event.id)


def make_handler(tokens: AccessToken, webhook_secret: str) -> type:
    class Handler(BaseHTTPRequestHandler):
        def _reply(self, status: int, body: Dict[str, Any]) -> None:
            data = json.dumps(body).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def _raw_body(self) -> bytes:
            length = int(self.headers.get("Content-Length") or 0)
            if length < 0 or length > MAX_BODY:
                raise ValueError("body too large")
            return self.rfile.read(length)

        def do_POST(self) -> None:
            try:
                raw = self._raw_body()
            except ValueError:
                self._reply(413, {"error": "body too large"})
                return
            if self.path == "/token":
                self._token(raw)
            elif self.path == "/webhooks":
                self._webhook(raw)
            else:
                self._reply(404, {"error": "not found"})

        def _token(self, raw: bytes) -> None:
            try:
                req = json.loads(raw.decode("utf-8"))
                if not isinstance(req, dict):
                    raise ValueError("body must be a JSON object")
                token = tokens.mint(
                    room=req.get("room", ""),
                    identity=req.get("identity", ""),  # production: take it from your session
                    region=REGION,
                    ttl=600,
                    grants=Grants(publish=True, subscribe=True),
                )
            except ValidationError as e:
                self._reply(400, {"error": e.message})
            except ValueError:
                self._reply(400, {"error": "invalid JSON"})
            else:
                self._reply(200, {"token": token, "region": REGION})

        def _webhook(self, raw: bytes) -> None:
            # raw is the body exactly as received; that is what the signature covers.
            try:
                event = verify_webhook(raw, self.headers.get("Purpleume-Signature", ""), webhook_secret)
            except WebhookSignatureError as e:
                self._reply(400, {"error": e.reason})
                return
            self._reply(200, {"received": True})  # answer first, work afterwards
            handle_event(event)

        def log_message(self, format: str, *args: Any) -> None:
            # Request lines only. Never log headers or bodies: they carry tokens.
            print("%s %s" % (self.address_string(), format % args))

    return Handler


def main() -> None:
    tokens = AccessToken(os.environ["PURPLEUME_API_SECRET"])
    handler = make_handler(tokens, os.environ["PURPLEUME_WEBHOOK_SECRET"])
    server = ThreadingHTTPServer(("127.0.0.1", int(os.environ.get("PORT", "8787"))), handler)
    print("listening on http://%s:%d (key %s)" % (str(server.server_address[0]), server.server_address[1], tokens.key_id))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
