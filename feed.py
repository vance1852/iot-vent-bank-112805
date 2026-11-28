"""通过回环 HTTP 读取现场合成消息并记录发件。"""

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from threading import Lock
from urllib.parse import parse_qs, urlsplit


def read_trace(path):
    with Path(path).open(encoding="utf-8") as source:
        return [json.loads(line) for line in source]


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        return

    def answer(self, code, document):
        raw = json.dumps(document, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        url = urlsplit(self.path)
        if url.path != "/observations":
            self.answer(404, {"error": "没有该读口"})
            return
        query = parse_qs(url.query)
        try:
            cursor = int(query.get("after", ["0"])[0])
            limit = int(query.get("limit", ["100"])[0])
            if cursor < 0 or not 1 <= limit <= 250:
                raise ValueError
        except ValueError:
            self.answer(400, {"error": "游标应非负，取数限值为 1 至 250"})
            return
        records = self.server.events[cursor:cursor + limit]
        self.answer(200, {"items": records, "after": records[-1]["cursor"] if records else cursor})

    def do_POST(self):
        if urlsplit(self.path).path != "/outbox":
            self.answer(404, {"error": "没有该发件口"})
            return
        try:
            length = int(self.headers["Content-Length"])
            if not 0 < length <= 32768:
                raise ValueError
            message = json.loads(self.rfile.read(length))
            if not isinstance(message["device"], str) or not isinstance(message["command"], dict):
                raise ValueError
        except (KeyError, TypeError, ValueError):
            self.answer(400, {"error": "发件应注明目标设备及指令对象"})
            return
        with self.server.lock, self.server.outbox.open("a", encoding="utf-8") as file:
            file.write(json.dumps(message, ensure_ascii=False) + "\n")
        self.answer(202, {"captured": True})


class Replay(ThreadingHTTPServer):
    def __init__(self, port, events, outbox):
        super().__init__(("127.0.0.1", port), Handler)
        self.events = events
        self.outbox = Path(outbox)
        self.lock = Lock()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["inspect", "serve"])
    parser.add_argument("--trace", default="fixtures/shift.ndjson")
    parser.add_argument("--outbox", default="sent.ndjson")
    parser.add_argument("--port", type=int, default=9065)
    args = parser.parse_args()
    events = read_trace(args.trace)
    if args.mode == "inspect":
        print(json.dumps({"records": len(events), "kinds": sorted({event["event"] for event in events})}))
        return
    with Replay(args.port, events, args.outbox) as server:
        print(f"本机读口 http://127.0.0.1:{server.server_port}", flush=True)
        server.serve_forever()


if __name__ == "__main__":
    main()
