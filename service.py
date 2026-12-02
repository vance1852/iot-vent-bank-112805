"""模拟温室通风服务：按实际膜位、风向和苗层探头安排换气。

演练口径（假设参数，与 fixtures/site.json 配套，判定一律以此为准）：

- 膜实际开度达到 COUPLING_OPEN_PCT 视为 AB 两区共同受风，低于则分隔；
  开度未明（执行器离线且无回读）时按可能耦合保守处理，只保留可解释气流范围。
- 各区温度与凝露判定使用 site.json 的 min_c / max_dew；读数只计入其安装层位，
  顶部（其他层位）的换气证据不能自动算到本层。
- 重开核验：温度与湿度读数的有效观察窗长度须 >= stable_window_s 且覆盖当前时刻，
  数值在许可内；苗盘在位须有 occupied 记录且窗口覆盖最新读数；
  冷敏品系（cold-sensitive）另加 COLD_MARGIN_C 余量，按品系许可独立核验。
- 风机 shared_lps 为全部在途执行之和的上限；独立支路（C）与 AB 不共享风路，
  制订替代组合时独立排风继续。被减量的请求不自动排队，被停/暂缓的请求挂起重试。
"""

from __future__ import annotations

import argparse
import json
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.request import Request, urlopen

# --- 演练假设参数 ---
COUPLING_OPEN_PCT = 50      # 实际开度达到该百分比视为两区共同受风
COLD_MARGIN_C = 1.0         # 冷敏品系重开与耦合校验的温度余量（摄氏度）
SAFE_SEPARATION_PCT = 10    # 需要恢复分隔时命令膜回到的开度
WIND_GAIN_LPS = 0.5         # 外气每单位风速计入可解释气流范围上限的 L/s
COLD_SENSITIVE = "cold-sensitive"


# --- 场地配置 ---

@dataclass
class ZoneLimit:
    min_c: float
    max_dew: float
    layer: int


@dataclass
class Site:
    zones: dict[str, ZoneLimit]
    links: dict[str, str]           # 支路 -> "curtain" | "independent"
    fan_shared_lps: float
    stable_window_s: float

    @classmethod
    def load(cls, path):
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        zones = {name: ZoneLimit(**spec) for name, spec in raw["zones"].items()}
        return cls(zones, raw["links"], raw["fan"]["shared_lps"], raw["stable_window_s"])

    def branch_of(self, zone):
        for branch in self.links:
            if zone in branch:
                return branch
        return zone

    def branch_zones(self, branch):
        return [name for name in self.zones if name in branch]


# --- 设备与读数状态 ---

@dataclass
class CurtainState:
    """膜执行器：收到（ack）、走位/离线（offline）、实际开度（readback）分开记录。"""

    commanded_pct: float | None = None
    actual_pct: float | None = None
    actual_gen: int = 0
    offline_gen: int = 0

    @property
    def known(self):
        """实际开度是否可信：最新代次的回读不早于最新离线代次。"""
        return self.actual_pct is not None and self.actual_gen >= self.offline_gen

    def coupled(self):
        """True 共同受风 / False 分隔 / None 未明（按可能耦合保守处理）。"""
        if not self.known:
            return None
        return self.actual_pct >= COUPLING_OPEN_PCT


@dataclass
class Reading:
    probe: str
    zone: str
    layer: int
    kind: str                   # "temperature" | "humidity"
    value: float
    window: tuple[float, float]


@dataclass
class ZoneState:
    name: str
    readings: dict = field(default_factory=dict)   # (kind, layer) -> Reading，只计入安装层位
    occupied: tuple | None = None                  # (品系, (起, 止)) 苗盘在位记录
    memos: list = field(default_factory=list)
    paused: bool = False
    pause_reasons: list = field(default_factory=list)
    reopen_pending: bool = False
    history: list = field(default_factory=list)    # (cursor, 简述)，供跨日复核

    def latest(self, kind, layer):
        return self.readings.get((kind, layer))


# --- 通风服务 ---

class VentilationService:
    def __init__(self, site):
        self.site = site
        self.curtain = CurtainState()
        self.zones = {name: ZoneState(name) for name in site.zones}
        self.outside_wind = None
        self.allocations = {}          # 区 -> 在途批准 L/s
        self.queued = {}               # 区 -> 被停/暂缓的原始请求量，等待重试
        self.last_air = {}             # 支路 -> 实际送风 L/s
        self.decisions = []
        self._curtain_safe_requested = False

    # -- 判定辅助 --

    @property
    def latest_time(self):
        ends = [r.window[1] for z in self.zones.values() for r in z.readings.values()]
        return max(ends, default=0)

    def capacity_left(self):
        return self.site.fan_shared_lps - sum(self.allocations.values())

    def explainable_range(self, base_lps):
        """膜位未明或外气变化时，支路气流只能给出仍可解释的范围。"""
        wind = self.outside_wind or 0
        return (base_lps, round(base_lps + wind * WIND_GAIN_LPS, 1))

    def _cold_margin_ok(self, zone):
        """伙伴区冷余量：True 够 / False 不够 / None 未核（无本层温度读数）。"""
        lim = self.site.zones[zone]
        reading = self.zones[zone].latest("temperature", lim.layer)
        if reading is None:
            return None
        margin = COLD_MARGIN_C if self._cultivar(zone) == COLD_SENSITIVE else 0.0
        return reading.value >= lim.min_c + margin

    def _cultivar(self, zone):
        occ = self.zones[zone].occupied
        return occ[0] if occ else None

    def _fan_command(self):
        return {"device": "fan", "command": {"op": "allocate",
                "lps": {z: self.allocations[z] for z in sorted(self.allocations)}}}

    def _decide(self, cursor, kind, summary, commands=None, **detail):
        decision = {"cursor": cursor, "kind": kind, "summary": summary}
        if detail:
            decision["detail"] = detail
        if commands:
            decision["commands"] = commands
        return decision

    def _pause(self, cursor, zone, reason):
        z = self.zones[zone]
        if reason in z.pause_reasons:
            return None
        z.paused = True
        z.pause_reasons.append(reason)
        z.history.append((cursor, f"暂停：{reason}"))
        return self._decide(cursor, "pause", f"{zone} {reason}，日常搬苗暂停")

    # -- 事件入口 --

    def handle(self, event):
        cursor = event.get("cursor")
        kind = event.get("event")
        values = event.get("values", [])
        handler = getattr(self, f"_on_{kind}", None)
        decisions = handler(cursor, values) if handler else []
        decisions += self._recheck_reopens(cursor)
        self.decisions.extend(decisions)
        return decisions

    def _on_await(self, cursor, values):
        self.zones[values[0]].memos.append(f"await:{values[1]}")
        return []

    def _on_memo(self, cursor, values):
        self.zones[values[0]].memos.append(f"memo:{values[1]}")
        return []

    def _on_ack(self, cursor, values):
        """收到指令：只代表执行器收到，不代表到位。"""
        device, command = values[0], values[1]
        if device != "curtain":
            return []
        match = re.search(r"(\d+)", str(command))
        self.curtain.commanded_pct = float(match.group(1)) if match else None
        return [self._decide(cursor, "note",
                             f"膜已收到指令 {command}（收到不代表到位，走位与实际开度待回读）")]

    def _on_offline(self, cursor, values):
        device, gen = values[0], int(values[1])
        if device != "curtain":
            return []
        self.curtain.offline_gen = max(self.curtain.offline_gen, gen)
        if self.curtain.known:
            return []
        return [self._decide(cursor, "note",
                             f"膜执行器离线（代次 {gen}），实际开度未明；"
                             "保留仍可解释的气流范围，暂停升量")]

    def _on_wind(self, cursor, values):
        self.outside_wind = values[1]
        low, high = self.explainable_range(sum(self.allocations.values()))
        return [self._decide(cursor, "note",
                             f"外气风速 {self.outside_wind}，在途气流按可解释范围 "
                             f"[{low}, {high}] L/s 保守解释")]

    def _on_readback(self, cursor, values):
        device, gen, pct = values[0], int(values[1]), float(values[2])
        if device != "curtain":
            return []
        curtain = self.curtain
        curtain.actual_pct, curtain.actual_gen = pct, gen
        decisions = []
        if curtain.commanded_pct is not None and pct > curtain.commanded_pct:
            decisions.append(self._decide(
                cursor, "note",
                f"实际膜位 {pct:.0f}% 比指令 {curtain.commanded_pct:.0f}% 更开"))
        coupling = curtain.coupled()
        if coupling is True:
            decisions += self._stop_unsafe_branch(cursor, "AB", trigger=f"实际膜位 {pct:.0f}% 两区共同受风")
        elif coupling is False:
            decisions.append(self._decide(cursor, "note", f"膜位回读 {pct:.0f}%，AB 恢复分隔"))
            decisions += self._retry_queued(cursor)
        return decisions

    def _on_request(self, cursor, values):
        if len(values) < 3 or values[0] != "fan":
            return [self._decide(cursor, "note", f"无法解释的请求 {values}")]
        return self._evaluate_request(cursor, values[1], float(values[2]))

    def _evaluate_request(self, cursor, zone, lps):
        if zone not in self.site.zones:
            return [self._decide(cursor, "note", f"未知区域 {zone}，请求忽略")]
        branch = self.site.branch_of(zone)
        link = self.site.links.get(branch, "independent")
        if link == "curtain":
            coupled = self.curtain.coupled()
            if coupled is not False:
                partners = [z for z in self.site.branch_zones(branch) if z != zone]
                violated = [p for p in partners if self._cold_margin_ok(p) is False]
                unverified = [p for p in partners if self._cold_margin_ok(p) is None]
                if violated:
                    self.queued[zone] = lps
                    return [self._decide(cursor, "hold",
                                         f"{zone} 换气 {lps:g} L/s 暂缓：共同受风下伙伴 "
                                         f"{'、'.join(violated)} 冷余量不足，不能安全执行")]
                if unverified and coupled is True:
                    self.queued[zone] = lps
                    return [self._decide(cursor, "hold",
                                         f"{zone} 换气 {lps:g} L/s 暂缓：实际膜位 "
                                         f"{self.curtain.actual_pct:.0f}% 共同受风，伙伴 "
                                         f"{'、'.join(unverified)} 温度未核")]
                if unverified:
                    return self._approve(cursor, zone, lps, conditional=unverified)
        left = self.capacity_left()
        approved = min(lps, left)
        if approved <= 0:
            self.queued[zone] = lps
            return [self._decide(cursor, "hold",
                                 f"{zone} 换气 {lps:g} L/s 暂缓：风机容量被在途执行占用")]
        self.allocations[zone] = approved
        self.queued.pop(zone, None)
        command = self._fan_command()
        if approved < lps:
            return [self._decide(cursor, "reduce",
                                 f"{zone} 独立排风继续，减至 {approved:g} L/s"
                                 f"（在途执行占用容量，余量 {left:g}）", commands=[command])]
        return [self._decide(cursor, "approve",
                             f"{zone} 换气 {approved:g} L/s 批准", commands=[command])]

    def _approve(self, cursor, zone, lps, conditional):
        """膜位未明时的有条件批准：保留可解释气流范围，禁止升量，要求回读膜位。"""
        left = self.capacity_left()
        approved = min(lps, left)
        if approved <= 0:
            self.queued[zone] = lps
            return [self._decide(cursor, "hold",
                                 f"{zone} 换气 {lps:g} L/s 暂缓：风机容量被在途执行占用")]
        self.allocations[zone] = approved
        self.queued.pop(zone, None)
        low, high = self.explainable_range(approved)
        commands = [self._fan_command(),
                    {"device": "curtain", "command": {"op": "report-position"}}]
        return [self._decide(cursor, "approve",
                             f"{zone} 换气 {approved:g} L/s 有条件批准：膜位未明，"
                             f"按共同受风保守校验，伙伴 {'、'.join(conditional)} 温度未核，"
                             f"禁止升量", commands=commands,
                             可解释气流范围_lps=[low, high])]

    def _stop_unsafe_branch(self, cursor, branch, trigger):
        """停掉还不能安全执行的在途请求；独立支路不受影响。"""
        decisions = []
        stopped = []
        for zone in self.site.branch_zones(branch):
            if zone in self.allocations:
                stopped.append((zone, self.allocations.pop(zone)))
        if not stopped:
            return decisions
        for zone, lps in stopped:
            self.queued[zone] = lps
            self.zones[zone].history.append((cursor, f"换气 {lps:g} L/s 被停（{trigger}）"))
        commands = [self._fan_command()]
        if not self._curtain_safe_requested:
            commands.append({"device": "curtain", "command":
                             {"op": "set", "pct": SAFE_SEPARATION_PCT, "verify": True}})
            self._curtain_safe_requested = True
        kept = {z: v for z, v in self.allocations.items()}
        decisions.append(self._decide(
            cursor, "stop",
            f"{trigger}，停掉还不能安全执行的 "
            f"{'、'.join(f'{z} {v:g} L/s' for z, v in stopped)}（请求挂起待重试）；"
            f"独立排风 {'、'.join(f'{z} {v:g} L/s' for z, v in kept.items()) or '无'} 继续",
            commands=commands))
        return decisions

    def _retry_queued(self, cursor):
        decisions = []
        for zone, lps in list(self.queued.items()):
            decisions += self._evaluate_request(cursor, zone, lps)
        return decisions

    def _on_air(self, cursor, values):
        _, branch, lps = values[0], values[1], float(values[2])
        self.last_air[branch] = lps
        approved = sum(v for z, v in self.allocations.items()
                       if self.site.branch_of(z) == branch)
        if lps > approved:
            return [self._decide(cursor, "note",
                                 f"实际送风 {branch} {lps:g} L/s 超出批准 {approved:g} L/s，"
                                 "按实际风路重新解释各区暴露")]
        return []

    def _store_reading(self, cursor, values, kind):
        probe, zone, layer, value, window = values
        if zone not in self.zones:
            return None
        reading = Reading(probe, zone, int(layer), kind, float(value), tuple(window))
        z = self.zones[zone]
        key = (kind, reading.layer)
        if key not in z.readings or z.readings[key].window[1] <= reading.window[1]:
            z.readings[key] = reading
        return reading

    def _on_humidity(self, cursor, values):
        reading = self._store_reading(cursor, values, "humidity")
        if reading is None:
            return []
        lim = self.site.zones[reading.zone]
        if reading.layer == lim.layer and reading.value > lim.max_dew:
            decision = self._pause(cursor, reading.zone,
                                   f"凝露：湿度 {reading.value:g} 超出口径 {lim.max_dew:g}")
            return [decision] if decision else []
        return []

    def _on_temperature(self, cursor, values):
        reading = self._store_reading(cursor, values, "temperature")
        if reading is None:
            return []
        zone, lim = reading.zone, self.site.zones[reading.zone]
        if reading.layer != lim.layer or reading.value >= lim.min_c:
            return []
        decisions = []
        violation = self._decide(cursor, "violation",
                                 f"{zone} 冷害越界：{reading.value:g}°C 低于许可 {lim.min_c:g}°C")
        decisions.append(violation)
        self.zones[zone].history.append((cursor, f"冷害越界 {reading.value:g}°C"))
        pause = self._pause(cursor, zone, f"冷害越界 {reading.value:g}°C")
        if pause:
            decisions.append(pause)
        branch = self.site.branch_of(zone)
        if self.site.links.get(branch) == "curtain" and self.curtain.coupled() is not False:
            decisions += self._stop_unsafe_branch(cursor, branch, trigger=f"{zone} 冷害越界")
        elif zone in self.allocations:
            lps = self.allocations.pop(zone)
            self.queued[zone] = lps
            decisions.append(self._decide(cursor, "stop",
                                          f"{zone} 越界，停掉本区在途 {lps:g} L/s",
                                          commands=[self._fan_command()]))
        return decisions

    def _on_occupied(self, cursor, values):
        zone, cultivar, window = values[0], values[1], tuple(values[2])
        if zone in self.zones:
            self.zones[zone].occupied = (cultivar, window)
        return []

    def _on_reopen_request(self, cursor, values):
        zone = values[0]
        if zone not in self.zones:
            return []
        self.zones[zone].reopen_pending = True
        reasons = self.verify_reopen(zone)
        if not reasons:
            return [self._approve_reopen(cursor, zone)]
        return [self._decide(cursor, "reopen-held",
                             f"{zone} 重开暂缓：{'；'.join(reasons)}")]

    def _recheck_reopens(self, cursor):
        decisions = []
        for name, z in self.zones.items():
            if z.reopen_pending and not self.verify_reopen(name):
                decisions.append(self._approve_reopen(cursor, name))
        return decisions

    def _approve_reopen(self, cursor, zone):
        z = self.zones[zone]
        z.paused = False
        z.pause_reasons.clear()
        z.reopen_pending = False
        z.history.append((cursor, "重开核验通过"))
        lim = self.site.zones[zone]
        t = z.latest("temperature", lim.layer)
        h = z.latest("humidity", lim.layer)
        cultivar = self._cultivar(zone)
        evidence = (f"{t.value:g}°C / {h.value:g}% 连续窗 "
                    f"[{t.window[0]:g},{t.window[1]:g}]，苗盘在位（{cultivar}）")
        return self._decide(cursor, "reopen-approved",
                            f"{zone} 重开核验通过：{evidence}，可恢复日常搬苗",
                            commands=[{"device": f"zone-{zone}",
                                       "command": {"op": "resume-operations"}}])

    # -- 重开核验 --

    def verify_reopen(self, zone):
        """班长重新开区前：确认实际连续读数与苗盘在位，按品系许可独立核验。"""
        lim = self.site.zones[zone]
        z = self.zones[zone]
        reasons = []
        stable = self.site.stable_window_s
        fresh_after = self.latest_time - stable
        other_layers = sorted({layer for (_, layer) in z.readings if layer != lim.layer})
        layer_note = f"（仅有层 {'、'.join(map(str, other_layers))} 读数，不能计入层 {lim.layer}）"

        t = z.latest("temperature", lim.layer)
        if t is None:
            reasons.append(f"缺少本层温度连续读数{layer_note if other_layers else ''}")
        else:
            if t.window[1] - t.window[0] < stable:
                reasons.append("温度观察窗不足连续口径")
            if t.window[1] < fresh_after:
                reasons.append("温度读数未覆盖当前窗")
            if t.value < lim.min_c:
                reasons.append(f"温度 {t.value:g}°C 低于许可 {lim.min_c:g}°C")
            elif self._cultivar(zone) == COLD_SENSITIVE and t.value < lim.min_c + COLD_MARGIN_C:
                reasons.append(f"冷敏品系余量不足：{t.value:g}°C 低于 "
                               f"{lim.min_c:g}+{COLD_MARGIN_C:g}°C")

        h = z.latest("humidity", lim.layer)
        if h is None:
            reasons.append(f"缺少本层湿度连续读数{layer_note if other_layers else ''}")
        else:
            if h.window[1] - h.window[0] < stable:
                reasons.append("湿度观察窗不足连续口径")
            if h.window[1] < fresh_after:
                reasons.append("湿度读数未覆盖当前窗")
            if h.value > lim.max_dew:
                reasons.append(f"湿度 {h.value:g} 仍超凝露口径 {lim.max_dew:g}")

        if z.occupied is None:
            reasons.append("苗盘在位未确认")
        elif self.latest_time and z.occupied[1][1] < self.latest_time:
            reasons.append("苗盘在位记录未覆盖当前窗")
        return reasons

    # -- 小结与跨日复核 --

    def summary(self):
        zones = {}
        for name, z in self.zones.items():
            if z.paused:
                status = "暂停：" + "；".join(z.pause_reasons)
                operations = "搬苗仍暂停"
            elif z.reopen_pending:
                status = "重开暂缓：" + "；".join(self.verify_reopen(name))
                operations = "维持现状，待核验"
            else:
                status = "在班"
                operations = "可恢复日常搬苗"
            zones[name] = {"status": status, "operations": operations}
        coupling = self.curtain.coupled()
        return {
            "zones": zones,
            "allocations": {z: v for z, v in sorted(self.allocations.items())},
            "queued": dict(self.queued),
            "curtain": {
                "commanded_pct": self.curtain.commanded_pct,
                "actual_pct": self.curtain.actual_pct if self.curtain.known else None,
                "coupling": {True: "共同受风", False: "分隔", None: "未明"}[coupling],
            },
            "fan_in_flight_lps": sum(self.allocations.values()),
            "fan_shared_lps": self.site.fan_shared_lps,
        }


def run_events(site, events):
    service = VentilationService(site)
    for event in events:
        service.handle(event)
    return service


def audit(site_path, next_path, events):
    """下一份棚架配置复核：昨天的封区决定是否仍适用，今班可以先恢复哪些操作。"""
    old = run_events(Site.load(site_path), events)
    new = run_events(Site.load(next_path), events)
    report = {}
    for name in sorted(set(old.zones) | set(new.zones)):
        if name not in old.zones:
            report[name] = {"结论": "新配置新增区，无昨日决定"}
            continue
        if name not in new.zones:
            report[name] = {"结论": "新配置已移除该区"}
            continue
        old_pauses = [h for h in old.zones[name].history if "暂停" in h[1] or "越界" in h[1]]
        new_pauses = [h for h in new.zones[name].history if "暂停" in h[1] or "越界" in h[1]]
        entry = {
            "昨日决定": [h[1] for h in old_pauses] or ["未封区"],
            "新口径复核": [h[1] for h in new_pauses] or ["不再触发封区"],
        }
        if not new_pauses and old_pauses:
            entry["结论"] = "封区决定不再适用，今班可先恢复日常搬苗"
        elif new_pauses:
            entry["结论"] = "封区决定仍适用"
        else:
            entry["结论"] = "两班口径均未封区"
        report[name] = entry
    return report


# --- 命令行 ---

def read_events(path):
    with Path(path).open(encoding="utf-8") as source:
        return [json.loads(line) for line in source]


def serve(site, base, interval, once):
    """接续回读本机读口，把决策指令写入发件口。"""
    service = VentilationService(site)
    cursor = 0
    while True:
        with urlopen(f"{base}/observations?after={cursor}&limit=250", timeout=5) as reply:
            doc = json.load(reply)
        for item in doc["items"]:
            for decision in service.handle(item):
                print(json.dumps(decision, ensure_ascii=False), flush=True)
                for command in decision.get("commands", []):
                    request = Request(f"{base}/outbox", data=json.dumps(command).encode(),
                                      method="POST")
                    with urlopen(request, timeout=5) as reply:
                        if reply.status != 202:
                            raise RuntimeError(f"发件被拒：{reply.status}")
        cursor = doc["after"]
        if not doc["items"]:
            if once:
                break
            time.sleep(interval)
    return service


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["run", "audit", "serve"])
    parser.add_argument("--config", default="fixtures/site.json")
    parser.add_argument("--trace", default="fixtures/shift.ndjson")
    parser.add_argument("--next", help="audit 模式：下一份棚架配置")
    parser.add_argument("--base", default="http://127.0.0.1:9065", help="serve 模式：读口地址")
    parser.add_argument("--interval", type=float, default=1.0)
    parser.add_argument("--once", action="store_true", help="serve 模式：读完现有记录即退出")
    args = parser.parse_args()

    if args.mode == "run":
        service = run_events(Site.load(args.config), read_events(args.trace))
        for decision in service.decisions:
            print(json.dumps(decision, ensure_ascii=False))
        print(json.dumps({"summary": service.summary()}, ensure_ascii=False))
    elif args.mode == "audit":
        if not args.next:
            parser.error("audit 需要 --next 指定下一份棚架配置")
        report = audit(args.config, args.next, read_events(args.trace))
        print(json.dumps({"audit": report}, ensure_ascii=False, indent=2))
    else:
        service = serve(Site.load(args.config), args.base, args.interval, args.once)
        print(json.dumps({"summary": service.summary()}, ensure_ascii=False))


if __name__ == "__main__":
    main()
