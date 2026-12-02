"""通风服务决策规则的实测：班次回放、容量、层位、重开核验与跨日复核。"""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import unittest

from feed import Replay, read_trace
from service import (
    COLD_MARGIN_C,
    Site,
    VentilationService,
    audit,
    run_events,
    serve,
)

TRACE = "fixtures/shift.ndjson"
CONFIG = "fixtures/site.json"


def replay():
    return run_events(Site.load(CONFIG), read_trace(TRACE))


def kinds(service):
    return [(d["cursor"], d["kind"]) for d in service.decisions]


def at(service, cursor, kind):
    return [d for d in service.decisions if d["cursor"] == cursor and d["kind"] == kind]


class ShiftStoryTests(unittest.TestCase):
    """fixtures/shift.ndjson 的完整决策链。"""

    @classmethod
    def setUpClass(cls):
        cls.service = replay()

    def test_condensation_pauses_zone(self):
        pauses = at(self.service, 4, "pause")
        self.assertEqual(len(pauses), 1)
        self.assertIn("凝露", pauses[0]["summary"])
        self.assertTrue(self.service.zones["A"].paused)

    def test_unknown_curtain_gives_conditional_approval(self):
        approvals = at(self.service, 8, "approve")
        self.assertEqual(len(approvals), 1)
        self.assertIn("有条件批准", approvals[0]["summary"])
        self.assertIn("禁止升量", approvals[0]["summary"])
        ops = [c["command"]["op"] for c in approvals[0]["commands"]]
        self.assertIn("report-position", ops)

    def test_shared_capacity_blocks_full_simultaneous_supply(self):
        reduces = at(self.service, 9, "reduce")
        self.assertEqual(len(reduces), 1)
        self.assertIn("减至 6", reduces[0]["summary"])
        self.assertEqual(self.service.allocations["C"], 6)

    def test_wider_than_expected_curtain_stops_unsafe_request(self):
        stops = at(self.service, 10, "stop")
        self.assertEqual(len(stops), 1)
        self.assertIn("共同受风", stops[0]["summary"])
        self.assertIn("C 6", stops[0]["summary"])  # 独立排风继续
        fan = [c for c in stops[0]["commands"] if c["device"] == "fan"][0]
        self.assertNotIn("A", fan["command"]["lps"])

    def test_state_at_the_moment_of_stop(self):
        service = VentilationService(Site.load(CONFIG))
        for event in read_trace(TRACE)[:10]:  # 回放到 cursor 10 为止
            service.handle(event)
        self.assertEqual(service.allocations, {"C": 6})
        self.assertEqual(service.queued, {"A": 24})

    def test_cold_violation_pauses_partner(self):
        self.assertEqual(len(at(self.service, 12, "violation")), 1)
        self.assertTrue(any("冷害越界" in note for _, note in self.service.zones["B"].history))

    def test_separated_curtain_retries_queued_request(self):
        approvals = at(self.service, 13, "approve")
        self.assertEqual(len(approvals), 1)
        self.assertEqual(self.service.allocations["A"], 24)
        self.assertEqual(sum(self.service.allocations.values()), 30)

    def test_reopen_waits_for_fresh_readings_and_trays(self):
        held = at(self.service, 15, "reopen-held")
        self.assertEqual(len(held), 1)
        self.assertIn("苗盘在位未确认", held[0]["summary"])
        approved = at(self.service, 17, "reopen-approved")
        self.assertEqual(len(approved), 1)
        self.assertIn("cold-sensitive", approved[0]["summary"])
        self.assertFalse(self.service.zones["B"].paused)

    def test_reopen_without_evidence_stays_held(self):
        held = at(self.service, 18, "reopen-held")
        self.assertEqual(len(held), 1)
        self.assertIn("缺少本层温度连续读数", held[0]["summary"])
        self.assertTrue(self.service.zones["C"].reopen_pending)

    def test_shift_summary_marks_resumable_zones(self):
        summary = self.service.summary()
        self.assertEqual(summary["zones"]["A"]["operations"], "搬苗仍暂停")
        self.assertEqual(summary["zones"]["B"]["operations"], "可恢复日常搬苗")
        self.assertEqual(summary["zones"]["C"]["operations"], "维持现状，待核验")
        self.assertEqual(summary["curtain"]["coupling"], "分隔")
        self.assertEqual(summary["fan_in_flight_lps"], 30)


class RuleTests(unittest.TestCase):
    """合成事件逐条核验判定口径。"""

    def service(self):
        return VentilationService(Site.load(CONFIG))

    def test_capacity_occupied_by_in_flight(self):
        svc = self.service()
        svc.handle({"cursor": 1, "event": "request", "values": ["fan", "A", 20]})
        decisions = svc.handle({"cursor": 2, "event": "request", "values": ["fan", "C", 20]})
        self.assertEqual(decisions[0]["kind"], "reduce")
        self.assertEqual(svc.allocations["C"], 10)
        svc.allocations.clear()
        decisions = svc.handle({"cursor": 3, "event": "request", "values": ["fan", "C", 5]})
        self.assertEqual(decisions[0]["kind"], "approve")

    def test_layer_evidence_does_not_cross_layers(self):
        svc = self.service()
        # B 在层 2，只给层 1 的读数：顶部证据不能算到下层
        svc.handle({"cursor": 1, "event": "temperature", "values": ["P9", "B", 1, 20, [0, 30]]})
        svc.handle({"cursor": 2, "event": "humidity", "values": ["P9", "B", 1, 70, [0, 30]]})
        svc.handle({"cursor": 3, "event": "occupied", "values": ["B", "hardy", [0, 30]]})
        decisions = svc.handle({"cursor": 4, "event": "reopen_request", "values": ["B"]})
        self.assertEqual(decisions[0]["kind"], "reopen-held")
        self.assertIn("不能计入层 2", decisions[0]["summary"])

    def test_reopen_needs_continuous_window_and_trays(self):
        svc = self.service()
        svc.handle({"cursor": 1, "event": "temperature", "values": ["P2", "B", 2, 19, [0, 10]]})
        svc.handle({"cursor": 2, "event": "humidity", "values": ["P2", "B", 2, 70, [0, 10]]})
        svc.handle({"cursor": 3, "event": "occupied", "values": ["B", "hardy", [0, 10]]})
        decisions = svc.handle({"cursor": 4, "event": "reopen_request", "values": ["B"]})
        self.assertIn("观察窗不足连续口径", decisions[0]["summary"])
        svc.handle({"cursor": 5, "event": "temperature", "values": ["P2", "B", 2, 19, [10, 35]]})
        svc.handle({"cursor": 6, "event": "humidity", "values": ["P2", "B", 2, 70, [10, 35]]})
        svc.handle({"cursor": 7, "event": "occupied", "values": ["B", "hardy", [0, 35]]})
        approved = [d for d in svc.decisions if d["kind"] == "reopen-approved"]
        self.assertEqual(len(approved), 1)

    def test_cold_sensitive_margin_is_stricter(self):
        svc = self.service()
        borderline = 17 + COLD_MARGIN_C - 0.5  # 高于许可但不足冷敏余量
        svc.handle({"cursor": 1, "event": "temperature", "values": ["P2", "B", 2, borderline, [0, 30]]})
        svc.handle({"cursor": 2, "event": "humidity", "values": ["P2", "B", 2, 70, [0, 30]]})
        svc.handle({"cursor": 3, "event": "occupied", "values": ["B", "cold-sensitive", [0, 30]]})
        decisions = svc.handle({"cursor": 4, "event": "reopen_request", "values": ["B"]})
        self.assertIn("冷敏品系余量不足", decisions[0]["summary"])

    def test_coupled_readback_stops_only_shared_branch(self):
        svc = self.service()
        svc.handle({"cursor": 1, "event": "request", "values": ["fan", "A", 24]})
        svc.handle({"cursor": 2, "event": "request", "values": ["fan", "C", 6]})
        decisions = svc.handle({"cursor": 3, "event": "readback", "values": ["curtain", 1, 80]})
        stops = [d for d in decisions if d["kind"] == "stop"]
        self.assertEqual(len(stops), 1)
        self.assertEqual(svc.allocations, {"C": 6})
        curtain_cmds = [c for d in decisions for c in d.get("commands", [])
                        if c["device"] == "curtain"]
        self.assertEqual(curtain_cmds[0]["command"]["op"], "set")

    def test_offline_without_readback_keeps_position_unknown(self):
        svc = self.service()
        svc.handle({"cursor": 1, "event": "ack", "values": ["curtain", "open-35"]})
        svc.handle({"cursor": 2, "event": "offline", "values": ["curtain", 1]})
        self.assertIsNone(svc.curtain.coupled())
        svc.handle({"cursor": 3, "event": "readback", "values": ["curtain", 1, 10]})
        self.assertFalse(svc.curtain.coupled())

    def test_audit_rechecks_yesterdays_closures(self):
        with TemporaryDirectory() as folder:
            relaxed = json.loads(Path(CONFIG).read_text(encoding="utf-8"))
            relaxed["zones"]["B"]["min_c"] = 14   # 15°C 不再越界
            relaxed["zones"]["A"]["max_dew"] = 95  # 91 不再凝露
            nxt = Path(folder) / "next.json"
            nxt.write_text(json.dumps(relaxed), encoding="utf-8")
            report = audit(CONFIG, str(nxt), read_trace(TRACE))
        self.assertIn("不再适用", report["A"]["结论"])
        self.assertIn("不再适用", report["B"]["结论"])
        self.assertEqual(report["C"]["昨日决定"], ["未封区"])


class ServeTests(unittest.TestCase):
    """接续本机读口：决策指令写入发件口。"""

    def test_serve_once_posts_commands(self):
        records = read_trace(TRACE)
        with TemporaryDirectory() as folder:
            target = Path(folder) / "captured.ndjson"
            with Replay(0, records, target) as server:
                worker = Thread(target=server.serve_forever, args=(0.01,), daemon=True)
                worker.start()
                base = f"http://127.0.0.1:{server.server_port}"
                try:
                    service = serve(Site.load(CONFIG), base, interval=0.01, once=True)
                finally:
                    server.shutdown()
                    worker.join(timeout=2)
            sent = [json.loads(line) for line in target.read_text(encoding="utf-8").splitlines()]
        devices = [m["device"] for m in sent]
        self.assertIn("fan", devices)
        self.assertIn("curtain", devices)
        self.assertIn("zone-B", devices)
        self.assertEqual(service.allocations, {"A": 24, "C": 6})


if __name__ == "__main__":
    unittest.main()
