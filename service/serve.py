"""HTTP service exposing the reconciliation as a queryable interface (stdlib only).

  GET /healthz                       -> ok
  GET /reconcile                     -> rebuild store + write out/, return per-study summary
  GET /validate                      -> dashboard tie-out + bank-feed audit (the invariants)
  GET /studies                       -> list studies + dashboards
  GET /studies/<slug>/chains         -> the six match-chains
  GET /studies/<slug>/dashboard      -> dashboard
  GET /studies/<slug>/unbilled       -> unbilled activities
  GET /studies/<slug>/unpaid         -> unpaid invoices/autopays
  GET /studies/<slug>/chains/<name>  -> a single chain (e.g. invoice_to_payment)
"""
import json
import os
from http.server import BaseHTTPRequestHandler, HTTPServer

from . import pipeline, emit, validate
from .config import BY_SLUG, STUDIES

_CONN = None


def conn():
    global _CONN
    if _CONN is None:
        _CONN = pipeline.build()
    return _CONN


class Handler(BaseHTTPRequestHandler):
    def _send(self, code, body):
        payload = body if isinstance(body, (bytes, bytearray)) else json.dumps(body, indent=2).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        global _CONN
        path = self.path.rstrip("/")
        parts = [p for p in path.split("/") if p]

        if path == "/healthz" or path == "":
            return self._send(200, {"status": "ok"})

        if path == "/reconcile":
            c, slugs = pipeline.run(out_dir=os.environ.get("OUT_DIR"))
            _CONN = c
            return self._send(200, {"status": "done", "studies": slugs,
                                    "dashboards": [emit.dashboard(c, s["study_id"]) for s in STUDIES]})

        if path == "/validate":
            return self._send(200, validate.validate_all(conn()))

        if path == "/studies":
            return self._send(200, [emit.dashboard(conn(), s["study_id"]) for s in STUDIES])

        if len(parts) >= 3 and parts[0] == "studies" and parts[1] in BY_SLUG:
            sid = BY_SLUG[parts[1]]["study_id"]
            kind = parts[2]
            if kind == "chains":
                ch = emit.chains(conn(), sid)
                if len(parts) == 4:  # single chain
                    return self._send(200 if parts[3] in ch else 404, ch.get(parts[3], {"error": "unknown chain"}))
                return self._send(200, ch)
            if kind == "dashboard":
                return self._send(200, emit.dashboard(conn(), sid))
            if kind == "unbilled":
                return self._send(200, emit.unbilled(conn(), sid))
            if kind == "unpaid":
                return self._send(200, emit.unpaid(conn(), sid))

        self._send(404, {"error": "not found", "path": self.path})

    def log_message(self, *a):
        pass


def main():
    port = int(os.environ.get("PORT", "8080"))
    print(f"reconciliation service on :{port}")
    HTTPServer(("0.0.0.0", port), Handler).serve_forever()


if __name__ == "__main__":
    main()
