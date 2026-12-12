"""每台服务器的单轮调度、后台解析和受控收尾；不依赖 Tk。"""
from __future__ import annotations

from dataclasses import dataclass, replace
from functools import partial
import threading
import time

from .training_connection import TrainingConnection
from .training_tracker import TrainingTracker


HEALTH_MIN_INTERVAL = 60


@dataclass(frozen=True)
class TrainingResult:
    snapshot: dict
    tracker: TrainingTracker
    reparse: bool = False


@dataclass(frozen=True)
class ConnectionClosed:
    error: str = ""


@dataclass(frozen=True)
class HealthChecked:
    report: dict
    standalone: bool


class TrainingService:
    def __init__(self, events, *, check_server_health=False):
        self.events = events
        self.check_server_health = check_server_health
        self.states = {}
        self._closers = []
        self.on_snapshot = None  # 结果接纳后在主线程通知，不让后台作业访问控件。

    def server(self, server_id):
        return self.states[server_id]["server"]

    def snapshot(self, server_id):
        state = self.states.get(server_id)
        return state.get("snapshot") if state else None

    def read_log(self, server_id, card):
        return self.prepare_log_read(server_id, card)()  # 保留同步入口；界面先在主线程准备，再后台执行作业。

    def prepare_log_read(self, server_id, card):
        state = self.states.get(server_id)
        current = next((item for item in (state.get("snapshot") or {}).get("cards", [])
                        if item["key"] == card["key"]), None) if state else None
        if not current or not current.get("alive") or current.get("history"):
            raise ValueError("所选任务已不是当前存活训练，请刷新后读取其原日志")
        candidates = {item["path"]: item for item in current.get("log_sources", [])}
        source = candidates.get(card.get("log_path"))
        if source is None or not source.get("identity") or source.get("identity") != card.get("log_identity"):
            raise ValueError("所选日志身份尚未核验或已变化，请等待下次采样后重试")
        return partial(state["connection"].read_log, dict(card))  # 只持连接和卡片副本，不把服务及其Tk视图带入后台。

    def network_targets(self):
        targets = {}
        for state in self.states.values():
            for connection, purpose in ((state["connection"], "训练 SSH"), (state["health_connection"], "连通性检查 SSH")):
                process = connection.process if connection is not None else None
                if process is not None and process.poll() is None:
                    server = connection.server  # 使用实际活动连接，不能用尚未生效的pending配置。
                    targets[process.pid] = {"purpose": f"{purpose} · {server.name}",
                                            "target": f"ssh://{server.ssh_alias}", "kind": "SSH"}
        return targets

    def monitored_snapshots(self):
        # 自动规则只能使用本次启动后接纳的采样。保留卡片和本地重解析都不算新采样。
        return [(key, state["snapshot"]) for key, state in self.states.items()
                if state["active"] and state.get("last_sample_at") is not None
                and state["snapshot"] and not state["snapshot"].get("error")]

    def status(self, server_id):  # 返回轻量状态副本，界面无需访问连接或调度器内部字典。
        state = self.states[server_id]
        connection = state["connection"]  # 计数由已复用的连接对象提供，不触发采集。
        return {name: state[name] for name in ("active", "pending", "busy", "interval", "generation")} | {
            "closing": self._closing(state), "samples": connection.samples, "attempts": connection.attempts,
            "last_sample_at": state.get("last_sample_at"), "failures": state["failures"],
        }

    def health(self, server_id):
        state = self.states[server_id]
        url, proxy = state["checking_route"] or state["server"].health_route
        return {"checking": state["checking_route"] is not None, "last": state["health"],
                "internet_url": url, "internet_proxy": proxy,
                "failure": state["health_failure"], "nas_path": state["server"].nas_path}

    def stopping(self, server_id):
        state = self.states.get(server_id)
        return bool(state and self._closing(state))

    def require_idle(self, server_id):
        state = self.states[server_id]
        if state["active"] or state["busy"] or state["close_thread"] is not None or state["health_connection"] is not None:
            raise ValueError("请先停止此服务器监控，等待采集、检查和连接收尾结束后再删除")

    def register(self, server):
        state = self.states.get(server.id)
        if state and state["server"].health_route != server.health_route and replace(
                state["server"], internet_url=server.internet_url, internet_proxy=server.internet_proxy, pinned=server.pinned) == server:
            # 探测路由随本次检查固定，修改它只影响下一次检查。
            state.update(server=server, pending=None)
            return
        if state and (state["active"] or state["busy"] or self._closing(state)):
            state["pending"] = server if server != state["server"] else None
            return
        if state:
            self._close_connection(server.id, state)
        self.states[server.id] = dict(server=server, tracker=TrainingTracker(server, lambda task: self.rule_entry(server, task)),
                                      active=False, busy=False, generation=(state["generation"] + 1 if state else 0),
                                      due=0, interval=60, snapshot=None, pending=None, reparse_pending=False,
                                      connection=TrainingConnection(server), failures=0, close_thread=None,
                                      health=None, health_failure=None, checking_route=None, health_due=0, health_connection=None)

    def rule_entry(self, server, task):
        assistant = getattr(self, "ai", None)
        return assistant.rule_entry(server, task) if assistant else None

    def reparse(self, server_id):
        state = self.states.get(server_id)
        if not state or not state.get("snapshot"):
            return
        if state["busy"] or self._closing(state):
            state["reparse_pending"] = True  # 在途期间多次更新规则只排一次重新解析，不增加采样。
            return
        self._parse(server_id, state["generation"], state["snapshot"], reparse=True)

    def start(self, server_id, interval):
        state = self.states[server_id]
        if (state["busy"] or self._closing(state)) and not state["active"]:
            raise ValueError("前一次采集或连接收尾尚未结束，请稍后再开始")
        if state["active"]:
            return
        if state.get("pending"):
            self.register(state["pending"])
            state = self.states[server_id]
        self._check_alias_available(server_id, state)
        if state["connection"].closed:
            state["connection"] = TrainingConnection(state["server"])
        state.update(active=True, interval=interval, last_sample_at=None,
                     due=state["due"] if state["failures"] else 0)

    def _check_alias_available(self, server_id, state):
        if any(other["server"].ssh_alias.casefold() == state["server"].ssh_alias.casefold()
               and (other["active"] or other["health_connection"] is not None or self._closing(other))
               for key, other in self.states.items() if key != server_id):
            raise ValueError("此 SSH 别名正在另一服务器页面监控或检查，请使用对应页面")

    def check_health(self, server_id):
        state = self.states[server_id]
        if state["busy"] or self._closing(state):
            raise ValueError("服务器正在采集、检查或停止，请稍后再检查")
        if not state["active"] and state["pending"]:
            self.register(state["pending"])
            state = self.states[server_id]
        self._check_alias_available(server_id, state)
        # 监控已停止时，使用仅属于此检查的连接，不改训练计数，也不开始训练采样。
        temporary = not state["active"]
        connection = TrainingConnection(state["server"]) if temporary else state["connection"]
        route = state["server"].health_route
        state.update(busy=True, checking_route=route, health_due=time.monotonic() + HEALTH_MIN_INTERVAL,
                     health_connection=connection if temporary else None)
        threading.Thread(target=self._collect_health, args=(server_id, state["generation"], connection, route),
                         kwargs={"standalone": True, "temporary": temporary}, daemon=True).start()

    @staticmethod
    def _closing(state):
        thread = state.get("close_thread")
        return bool(thread and thread.is_alive())

    def _close_connection(self, server_id, state):
        if self._closing(state):
            return
        connections = (state["connection"], state["health_connection"])
        generation = state["generation"]
        def close():
            error = ""
            for connection in connections:
                if connection is not None:
                    try:
                        connection.close()
                    except Exception as exc:
                        error = f"{type(exc).__name__}：{exc}"
            self.events.put(("training", (server_id, generation, ConnectionClosed(error), "")))
        thread = threading.Thread(target=close, daemon=True)
        state["close_thread"] = thread
        self._closers.append(thread)
        thread.start()

    def stop(self, server_id):
        state = self.states[server_id]
        if self._closing(state):
            return  # 同一次收尾只推进一次代次，否则原线程的完成事件会被当成过期结果。
        state.update(active=False, generation=state["generation"] + 1, reparse_pending=False, checking_route=None)
        self._close_connection(server_id, state)  # terminate/wait 只在收尾线程执行，按钮立即返回。

    def tick(self):
        if getattr(self, "ai", None):
            self.ai.tick()
        now = time.monotonic()
        for server_id, state in self.states.items():
            if state["active"] and not state["busy"] and now >= state["due"]:
                route = state["server"].health_route if self.check_server_health and now >= state["health_due"] else None
                state.update(busy=True, due=now + state["interval"], checking_route=route)
                if route:
                    state["health_due"] = now + HEALTH_MIN_INTERVAL
                threading.Thread(target=self._collect,
                                 args=(server_id, state["generation"], state["tracker"], state["connection"]),
                                 kwargs={"health_route": route}, daemon=True).start()

    @staticmethod
    def _parsed(tracker, result, reparse=False):
        tracker = tracker.fork()
        snapshot = tracker.update(result, reparse=reparse)
        if reparse:
            snapshot.update(received_at=result["received_at"], error=result.get("error", ""))
        return TrainingResult(snapshot, tracker, reparse)

    def _collect_health(self, server_id, generation, connection, route, *, standalone=False, temporary=False):
        checks, error = {}, ""
        try:
            checks = connection.check_health(*route)
        except Exception as exc:
            error = str(exc)[:240] or type(exc).__name__
        if temporary:
            try:
                connection.close()
            except Exception as exc:
                error = error or f"临时 SSH 连接收尾失败：{str(exc)[:200]}"
        report = {"checked_at": time.time(), "ssh_alias": connection.server.ssh_alias,
                  "internet_url": route[0], "internet_proxy": route[1], "nas_path": connection.server.nas_path,
                  "checks": checks, "error": error}
        self.events.put(("training", (server_id, generation, HealthChecked(report, standalone), "")))
        return error

    def _collect(self, server_id, generation, tracker, connection, *, health_route=None):
        if health_route:
            # 先接收连通性结果。即使后续训练日志位于掉线的 NAS，指示灯也可及时更新。
            error = self._collect_health(server_id, generation, connection, health_route)
            if error:
                self.events.put(("training", (server_id, generation, None, error)))
                return  # SSH 本轮失败，交给原有退避。不要在同一轮再拨一次。
        try:
            result, error = self._parsed(tracker, connection.collect(tracker.previous())), ""
        except Exception as exc:
            result, error = None, f"{type(exc).__name__}：{exc}"
        self.events.put(("training", (server_id, generation, result, error)))

    def _parse(self, server_id, generation, result, reparse=False):
        state = self.states[server_id]
        state["busy"] = True
        tracker = state["tracker"]
        def parse():
            try:
                parsed, error = self._parsed(tracker, result, reparse), ""
            except Exception as exc:
                parsed, error = None, f"训练信息解析失败：{exc}"
            self.events.put(("training", (server_id, generation, parsed, error)))
        threading.Thread(target=parse, daemon=True).start()

    def receive(self, value):
        server_id, generation, result, error = value
        state = self.states.get(server_id)
        if not state:
            return
        if isinstance(result, HealthChecked):
            if result.standalone:
                state.update(busy=False, health_connection=None)
            if generation == state["generation"]:
                state.update(checking_route=None, health=result.report)
                if result.report["error"] or any(check["status"] != "ok" for check in result.report["checks"].values()):
                    state["health_failure"] = result.report
            self._run_pending_reparse(server_id, state)
            return
        if isinstance(result, ConnectionClosed):
            if generation != state["generation"]:
                return
            state["close_thread"] = None
            if result.error:
                old = state["snapshot"] or {"cards": [], "gpus": []}
                state["snapshot"] = dict(old, error="训练连接收尾失败：" + result.error, received_at=time.time())
            self._run_pending_reparse(server_id, state)
            return
        state["busy"] = False
        if generation != state["generation"]:
            self._run_pending_reparse(server_id, state)
            return  # 丢弃整个临时 tracker，停止前的旧结果不能污染新任务或清除红色卡片。
        if not error and not isinstance(result, TrainingResult):
            self._parse(server_id, generation, result)  # 本地外部采样注入也必须走后台解析。
            return
        if not error:
            state["snapshot"], state["tracker"] = result.snapshot, result.tracker
            if not result.reparse:
                state.update(failures=0, last_sample_at=time.time(), due=time.monotonic() + state["interval"])
            if self.on_snapshot:
                self.on_snapshot(server_id, state["snapshot"])
        else:
            state["failures"] += 1
            delay = max(state["interval"], min(300, 60 * 2 ** min(state["failures"] - 1, 3)))
            state["due"] = time.monotonic() + delay
            old = state["snapshot"] or {"cards": [], "gpus": []}
            state["snapshot"] = dict(old, error=f"{error}；{delay:g}秒后重试", received_at=time.time())
        self._run_pending_reparse(server_id, state)

    def _run_pending_reparse(self, server_id, state):
        if state.get("reparse_pending") and not state["busy"] and not self._closing(state):
            state["reparse_pending"] = False
            self.reparse(server_id)

    def busy(self):
        self._closers = [thread for thread in self._closers if thread.is_alive()]
        return bool(self._closers) or any(state["busy"] for state in self.states.values())

    def stop_all(self):
        for key in self.states:
            self.stop(key)
