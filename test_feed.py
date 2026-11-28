"""从本机协议入口实测续读和原始发件。"""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from urllib.request import Request, urlopen

from feed import Replay, read_trace


class TraceTests(unittest.TestCase):
    def test_format(self):
        records = read_trace("fixtures/shift.ndjson")
        self.assertEqual([record["cursor"] for record in records], list(range(1, len(records) + 1)))
        self.assertTrue(all(record["event"] and isinstance(record["values"], list) for record in records))

    def test_reconnect_and_capture(self):
        records = read_trace("fixtures/shift.ndjson")
        with TemporaryDirectory() as folder:
            target = Path(folder) / "captured.ndjson"
            with Replay(0, records, target) as server:
                worker = Thread(target=server.serve_forever, args=(0.01,), daemon=True)
                worker.start()
                url = f"http://127.0.0.1:{server.server_port}"
                try:
                    with urlopen(url + "/observations?limit=3", timeout=2) as reply:
                        first = json.load(reply)
                    self.assertEqual(first["items"], records[:3])
                    with urlopen(url + f"/observations?after={first['after']}", timeout=2) as reply:
                        self.assertEqual(json.load(reply)["items"], records[3:])
                    sent = {"device": "sim-reader", "command": {"op": "status"}}
                    request = Request(url + "/outbox", data=json.dumps(sent).encode(), method="POST")
                    with urlopen(request, timeout=2) as reply:
                        self.assertEqual(reply.status, 202)
                        self.assertEqual(json.load(reply), {"captured": True})
                    self.assertEqual(json.loads(target.read_bytes()), sent)
                finally:
                    server.shutdown()
                    worker.join(timeout=2)
