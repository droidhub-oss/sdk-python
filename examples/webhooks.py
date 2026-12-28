"""
Receives DroidHub webhooks and checks each signature before using the event.
Standard library only, besides the SDK.

    pip install droidhub
    DROIDHUB_WEBHOOK_SECRET=whsec_... python examples/webhooks.py
"""

import os
from http.server import BaseHTTPRequestHandler, HTTPServer

from droidhub import DroidHub, DroidHubError

PORT = int(os.environ.get("PORT", "3000"))
SECRET = os.environ.get("DROIDHUB_WEBHOOK_SECRET")
if not SECRET:
    raise SystemExit("Set DROIDHUB_WEBHOOK_SECRET to the endpoint's signing secret.")


class Handler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:  # noqa: N802
        if self.path != "/webhooks/droidhub":
            self.send_response(404)
            self.end_headers()
            return
        # The signature covers the exact bytes DroidHub sent: read the body raw.
        body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        try:
            event = DroidHub.verify_webhook(body, self.headers.get("X-DroidHub-Signature"), SECRET)
        except DroidHubError as err:
            print(f"Refused: {err.message}")
            self.send_response(400)
            self.end_headers()
            return

        # `type` says what `data` holds. A retried delivery carries the same `id`.
        if event["type"] == "stream.live":
            print(f"Room {event['data']['streamId']} is live")
        elif event["type"] == "stream.ended":
            print(f"Room {event['data']['streamId']} ended")
        elif event["type"] == "participant.joined":
            print(f"{event['data']['identity']} joined room {event['data']['streamId']}")
        else:
            print(f"Received {event['type']} ({event['id']})")
        self.send_response(200)
        self.end_headers()

    def log_message(self, *_args: object) -> None:
        pass


print(f"Listening on http://localhost:{PORT}/webhooks/droidhub")
HTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
