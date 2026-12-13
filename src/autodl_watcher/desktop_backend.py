"""Electron拥有的Python业务进程，通过JSON行协议提供既有监控服务。"""
from __future__ import annotations

import argparse
from collections import deque
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import contextmanager
from dataclasses import asdict, is_dataclass, replace
from datetime import datetime
from itertools import islice
import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import threading
import time
import uuid


from . import __version__, ai_credentials, telemetry_auth
from .ai_service import AIService
from .cli import normalize_host, positive_seconds
from .config import load_config, validate_telemetry_endpoint
from .icon_assets import load_icon, save_shortcut
from .exe_icon import launcher_target
from .gpu_resources import platform_overview, resource_rows, server_state
from .launcher import check_environment, child_environment, installed_runtime, project_python, worker_command
from .network_activity import NETWORK_PREFIX, set_observer
from .network_monitor import NetworkMonitor
from .paths import application_root, default_config_path, prepare_application
from .session import GPU_PREFIX, HOSTS_PREFIX, REPORT_PREFIX, SESSION_PREFIX
from .training_ai import (DEFAULT_LOG_CHARS, DEFAULT_OUTPUT_TOKENS, DEFAULT_PROMPT, excerpt,
                          load_settings as load_ai_settings, save_settings as save_ai_settings)
from .training_config import DEFAULT_INTERNET_URL, TrainingServer, load_servers, save_servers
from .training_service import TrainingService
from .yaml_settings import read_settings, settings_source, write_settings


CLOSE_BUDGET = 12.0
MONITOR_GRACE = 6.0
TERMINATE_GRACE = 2.0
RPC_DRAIN_BUDGET = 3.0


def _json_value(value):
    if is_dataclass(value):
        return asdict(value)
    if isinstance(value, (Path, datetime)):
        return str(value) if isinstance(value, Path) else value.isoformat()
    if isinstance(value, set):
        return list(value)
    raise TypeError(f"无法序列化：{type(value).__name__}")


def _display_card(card, *, full=False):
    # 任务卡的预览、错误行和内部进度标记也可能包含原日志中的凭据。
    public = dict(card)
    if not full:
        public.pop("details", None)
        public.pop("marker", None)
    for field in ("preview", "details", "marker"):
        if public.get(field):
            public[field] = excerpt(public[field])
    progress = public.get("progress")
    if progress and progress.get("error"):
        public["progress"] = dict(progress, error=excerpt(progress["error"]))
    return public


def _full_training_snapshot(sample):
    # 无参数快照保留旧接口的任务与日志结构，脱敏副本不回写本地解析缓存。
    tasks = []
    for task in sample.get("tasks", ()):
        logs = [{key: excerpt(value) if key in {"head", "tail"} else value for key, value in log.items()}
                for log in task.get("logs", ())]
        tasks.append(dict(task, logs=logs))
    return dict(sample, tasks=tasks, cards=[_display_card(card, full=True) for card in sample.get("cards", ())])


class DesktopAI(AIService):
    def __init__(self, path, training):
        self.training = training
        super().__init__(path)

    def generating_for(self, server_id):
        with self._lock:
            return bool(self.busy and self._request and self._request.server_id == server_id)

    def tick(self):
        for server_id in self.poll():
            self.training.reparse(server_id)
        if self.closing or self.busy or not self.config.get("auto_generate") or self.store.error or not self.config.get("model"):
            return
        for server_id, snapshot in self.training.monitored_snapshots():
            server = self.training.server(server_id)
            for card in snapshot.get("cards", []):
                if not card.get("alive") or not card.get("details") or self.rule_entry(server, card):
                    continue
                try:
                    budget = min(12000, self.config.get("max_log_chars", DEFAULT_LOG_CHARS))
                    self.generate(server, card, card["details"][-budget:])
                    self.training.reparse(server_id)
                except (ValueError, OSError) as exc:
                    self.store.error = "默认监控 · 自动生成已暂停：" + str(exc)
                return


class DesktopBackend:
    def __init__(self, root=None, *, popen=subprocess.Popen, start_scheduler=True, platform_changed=lambda: None):
        self.root = prepare_application(root or application_root())
        self.local = self.root / ".ui"
        self.local.mkdir(exist_ok=True)
        self.python = project_python()
        self._icon = self._read_icon_settings()
        self.config = load_config(default_config_path(self.root))
        self.debug = os.environ.get("AUTODL_DEBUG") == "1"
        self.preference_path = self.local / "preferences.yaml"
        self.preferences = self._read_preferences()
        self.server_path = self.local / "servers.yaml"
        self.servers = load_servers(self.server_path)
        self._full_log_reads = set()
        self.events = queue.Queue()
        self.training = TrainingService(self.events, check_server_health=True)
        self.ai = DesktopAI(self.local / "ai.yaml", self.training)
        self.training.ai = self.ai
        for server in self.servers:
            self.training.register(server)
        desktop_pid = os.environ.get("AUTODL_DESKTOP_PID", "")
        self.network = NetworkMonitor(root_pid=int(desktop_pid) if desktop_pid else os.getpid())
        self._previous_observer = set_observer(self.network.add_observation)
        self.platform_changed = platform_changed
        self.logs = deque(maxlen=2000)
        self.log_sequence = 0
        self.session = dict(status="unknown", message="会话尚未核验", checked_at="")
        self.power_account = None
        self.release_candidates = []
        self.hosts = []
        self.gpu_snapshot = dict(samples=[], error="尚未采样")
        self.process = None
        self.job = ""
        self.running_monitor = None
        self.login_finishing = False
        self.status = "等待配置或开始监控"
        self.closing = False
        self.closed = False
        self.icon_changed = False
        self._credential_status = None
        self._popen = popen
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self.stop_file = self.local / f"stop-desktop-{os.getpid()}"
        self.scheduler = None
        if start_scheduler:
            self.scheduler = threading.Thread(target=self._schedule, name="desktop-monitor-scheduler", daemon=True)
            self.scheduler.start()

    def _read_preferences(self):
        saved = read_settings(self.preference_path) if settings_source(self.preference_path).exists() else {}
        if not isinstance(saved, dict):
            raise ValueError("个人偏好须为YAML对象，请检查preferences.yaml")
        return {"user": self.config.occupancy.self_user, "poll": str(self.config.monitor.poll_seconds),
                "entry": "", "live": False, "convert_no_gpu": False, **saved}

    def _schedule(self):
        while not self._stop.wait(.1):
            try:
                with self._lock:
                    for _ in range(200):
                        try:
                            kind, value = self.events.get_nowait()
                        except queue.Empty:
                            break
                        if kind == "training":
                            self.training.receive(value)
                    if not self.closing:
                        self.training.tick()
            except Exception as exc:
                self._append("后台调度失败：" + str(exc), "error")

    def _append(self, text, level="normal"):
        with self._lock:
            for line in str(text).strip().splitlines():
                self.log_sequence += 1
                self.logs.append({"seq": self.log_sequence, "text": line, "level": level})

    @staticmethod
    def _worker_command(task, *args):
        return worker_command(task, *args)

    def _launch(self, task, command, *, monitor=None):
        if self.process is not None:
            raise ValueError("已有平台任务运行，请先停止或完成登录")
        if task == "monitor":
            # 只有上一任务已经退出，才可清理它留下的停止信号。
            self.stop_file.unlink(missing_ok=True)
        process = self._popen(command, cwd=self.root, env=child_environment(self.root), stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace",
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
        self.process, self.job = process, task
        self.running_monitor = monitor
        self.login_finishing = False
        if task == "login":
            self._clear_account_resources()
        if task in {"login", "discover"}:
            self.power_account = None
            self.release_candidates = []
        self.session = dict(status="checking", message="等待人工登录后核验" if task == "login" else "正在核验平台接口", checked_at="")
        self.status = {"login": "请在专用Edge完成登录，再完成登录同步", "monitor": "监控已启动，等待首次采集", "discover": "正在刷新服务器"}[task]
        self._append(self.status, "pending")
        threading.Thread(target=self._read_worker, args=(process, task), name="desktop-worker-output", daemon=True).start()

    def _read_worker(self, process, task):
        try:
            for line in process.stdout:
                self.accept_line(line)
        except (OSError, ValueError) as exc:
            self._append("后台输出读取失败：" + str(exc), "error")
            if task == "monitor":
                self.stop_file.touch()
        finally:
            result = process.wait()
            for stream in (process.stdout, process.stdin):
                if stream:
                    stream.close()
            with self._lock:
                if self.process is process:
                    self.process, self.job = None, ""
                    self.running_monitor = None
                    self.login_finishing = False
                    if self.session["status"] == "checking":
                        self.session.update(status="unknown", message="后台结束，接口核验未完成")
                    self.status = "任务已结束" if result == 0 else "任务失败，请查看实时输出"
            self.platform_changed()

    def _clear_account_resources(self):
        # 换账号或会话明确失效时，旧入口和显卡读数不能随新会话一起展示。
        self.hosts = []
        self.gpu_snapshot = dict(samples=[], error="尚未采样")

    def accept_line(self, line):
        with self._lock:
            if line.startswith(NETWORK_PREFIX):
                self.network.add_observation(json.loads(line[len(NETWORK_PREFIX):]))
            elif line.startswith(SESSION_PREFIX):
                self.session = json.loads(line[len(SESSION_PREFIX):])
                if self.session["status"] == "invalid":
                    self._clear_account_resources()
                if self.job in {"login", "discover"}:
                    self.status = self.session["message"]
                if self.session.get("account") or self.session.get("status") in {"invalid", "unknown"}:
                    self.power_account = self.session.get("account")
                    self.release_candidates = self.session.get("release_candidates", [])
            elif line.startswith(HOSTS_PREFIX):
                previous = {item["entry"]: item for item in self.hosts}
                hosts = []
                for entry, slots, label, *capability in json.loads(line[len(HOSTS_PREFIX):]):
                    old = previous.get(entry, {})
                    # 周期主机采样仅更新空位。新发现的行须有明确的布尔资格才能规划电源。
                    hosts.append({"entry": entry, "slots": slots, "eligibility": label or old.get("eligibility", "未核验"),
                                  "can_start": old.get("can_start", False) if label is None else len(capability) == 1 and capability[0] is True})
                self.hosts = hosts
                if not hosts:
                    self._clear_account_resources()
            elif line.startswith(GPU_PREFIX):
                if self.session["status"] == "invalid":
                    return  # 并行的采集站请求可能在实例接口确认登录失效后才返回。
                incoming = json.loads(line[len(GPU_PREFIX):])
                self.gpu_snapshot = (dict(self.gpu_snapshot, error=incoming["error"], error_kind=incoming.get("error_kind", ""))
                    if incoming.get("error") and not incoming.get("samples") and self.gpu_snapshot.get("samples") else incoming)
            elif line.startswith(REPORT_PREFIX):
                report = json.loads(line[len(REPORT_PREFIX):])
                self._append("\n".join(report["lines"]), report["level"])
                self.status = report["lines"][0]
            else:
                text = line.removeprefix("WATCHER_STATUS ").strip()
                self._append(text, "error" if any(word in text.lower() for word in ("失败", "error", "断开", "失效")) else "normal")
                if line.startswith("WATCHER_STATUS "):
                    self.status = text
        if line.startswith((SESSION_PREFIX, HOSTS_PREFIX, GPU_PREFIX)):
            self.platform_changed()  # 只提示桌面读取最新内存快照，释放锁后再发送。

    def _public_preferences(self):
        values = {key: self.preferences.get(key) for key in ("user", "poll", "entry", "live", "convert_no_gpu")}
        values["ui"] = {"theme": "light" if (self.preferences.get("ui") or {}).get("theme") == "light" else "dark"}
        if self.debug:
            values.update(live=False, convert_no_gpu=False)
        values["telemetry"] = telemetry_auth.settings(self.config.telemetry.endpoint, self.root, preferences=self.preferences)
        return values

    def _ai_settings(self, refresh=False):
        values = dict(self.ai.config)
        values.setdefault("prompt", DEFAULT_PROMPT)
        values.setdefault("max_log_chars", DEFAULT_LOG_CHARS)
        values.setdefault("max_output_tokens", DEFAULT_OUTPUT_TOKENS)
        if refresh or self._credential_status is None or self._credential_status[0] != values["base_url"]:
            try:
                has_key, error = bool(ai_credentials.read(values["base_url"])), ""
            except ai_credentials.CredentialError as exc:
                has_key, error = False, str(exc)
            self._credential_status = (values["base_url"], has_key, error)  # 状态刷新不反复读取秘密，仅缓存是否已保存。
        _, has_key, error = self._credential_status
        return {"settings": values, "config": values, "has_key": has_key, "key_saved": has_key, "busy": self.ai.busy, "error": error}

    def _icon_settings(self):
        return dict(self._icon)

    def _read_icon_settings(self):
        path, message = Path(__file__).with_name("default.ico"), "使用项目默认图标"
        saved = self.local / "icon.yaml"
        if settings_source(saved).exists():
            try:
                name = (read_settings(saved) or {}).get("file")
                if name:
                    candidate = (self.local / name).resolve()
                    if candidate.is_relative_to(self.local.resolve()) and candidate.is_file():
                        path, message = candidate, "使用自定义图标"
                    else:
                        message = "自定义图标不可用，使用项目默认图标"
            except (OSError, ValueError, TypeError, AttributeError):
                message = "自定义图标配置无法读取，使用项目默认图标"
        status = self.local / "icon-executable-status.yaml"
        if settings_source(status).exists():
            try:
                message += "\n" + read_settings(status)["message"]
            except (OSError, ValueError, KeyError, TypeError):
                message += "\nEXE图标同步记录无法读取，请检查目录图标"
        return {"path": str(path), "message": message}

    def _log_batch(self, after, limit):
        if type(after) is not int or after < 0:
            raise ValueError("日志游标无效")
        count = min(len(self.logs), limit)
        reset = after == 0 or not self.log_sequence - count <= after <= self.log_sequence
        take = count if reset else self.log_sequence - after
        lines = list(islice(reversed(self.logs), take))
        return {"cursor": self.log_sequence, "reset": reset, "lines": lines[::-1], "limit": limit}

    def snapshot(self, view=None, server_id=None, section=None, filters=None, log_after=0, show_log=True, show_history=False):
        """桌面按当前页选取已有采样；不带参数的调用保留旧版完整快照契约。"""
        if view not in {None, "shell", "platform", "server", "settings", "logs", "network"}:
            raise ValueError("未知的桌面视图")
        with self._lock:
            choice = (self.preferences.get("ui") or {}).get("theme", "dark")
            state = {"app": {"name": "Auto算力与训练调度", "version": __version__, "python": self.python, "root": str(self.root)},
                "theme": choice if choice in {"dark", "light"} else "dark", "session": dict(self.session),
                "worker": {"job": self.job, "running": self.process is not None, "status": self.status,
                           "login_finishing": self.login_finishing, "monitor": self.running_monitor},
                "servers": [], "closing": self.closing}
            for server in self.servers:
                status = self.training.status(server.id)
                selected = view == "server" and server.id == server_id
                if status["pending"] and view != "settings":
                    # 设置页展示已保存的下一份连接，导航和训练页标明采样的实际来源。
                    server = replace(self.training.server(server.id), pinned=server.pinned)
                item = (asdict(server) if view in {None, "settings"} or selected else
                        {"id": server.id, "name": server.name, "pinned": server.pinned})
                if selected or view is None:
                    item["status"] = status
                elif view == "settings" and section == "servers":
                    item["status"] = {name: status[name] for name in ("active", "busy", "closing")}
                    item["status"]["busy"] = status["busy"] or server.id in self._full_log_reads or self.ai.generating_for(server.id)
                else:
                    item["status"] = {"active": status["active"]}
                if selected or view is None:
                    item["health"] = self.training.health(server.id)
                    sample = self.training.snapshot(server.id)
                    if selected and sample:
                        # 原日志仅在打开详情时从同一张任务卡取回，轮询不复制探针原文。
                        cards = sample.get("cards", ())
                        sample = {k: v for k, v in sample.items() if k not in {"tasks", "cards"}} | {
                            "history_count": sum(bool(card.get("history")) for card in cards),
                            "cards": [_display_card(card) for card in cards if show_history or not card.get("history")]}
                    elif sample:
                        sample = _full_training_snapshot(sample)
                    item["snapshot"] = sample
                state["servers"].append(item)
            if view is None:
                hosts = []
                for item in self.hosts:
                    rows = resource_rows(item["entry"], self.gpu_snapshot, self.config.monitor.stale_after_seconds)
                    hosts.append(dict(item, rows=rows, state=server_state(item["entry"], self.gpu_snapshot,
                        self.config.monitor.stale_after_seconds, rows=rows)))
                state.update(platform={"hosts": hosts, "gpu_snapshot": self.gpu_snapshot},
                             logs=list(self.logs), ai=self._ai_settings())
            if view == "platform":
                state["platform"] = platform_overview(self.hosts, self.gpu_snapshot, self.config.monitor.stale_after_seconds,
                                                      **(filters or {}))
                state["preferences"] = {key: self.preferences[key] for key in ("entry", "poll", "user", "live", "convert_no_gpu")}
                if self.debug:
                    state["preferences"].update(live=False, convert_no_gpu=False)
            if view == "logs" or view == "platform" and show_log:
                state["log_batch"] = self._log_batch(log_after, self.logs.maxlen if view == "logs" else 30)
            if view == "settings" and section == "servers":
                state["default_internet_url"] = DEFAULT_INTERNET_URL
            if view is None or view == "settings" and section == "monitor":
                state["preferences"] = self._public_preferences()
            if view in {None, "shell"} or view == "settings" and section == "icon":
                state["icon"] = self._icon_settings()
            return state

    def save_preferences(self, values):
        with self._lock:
            saved = self._read_preferences()
            for key in ("user", "entry", "poll", "live", "convert_no_gpu"):
                if key in values:
                    saved[key] = values[key]
            saved["poll"] = str(positive_seconds(str(saved["poll"])))
            if not isinstance(saved["user"], str) or not isinstance(saved["entry"], str):
                raise ValueError("用户和入口须为文本")
            for key in ("live", "convert_no_gpu"):
                if not isinstance(saved[key], bool):
                    raise ValueError("电源选项须为布尔值")
            saved["convert_no_gpu"] = saved["live"] and saved["convert_no_gpu"]
            if "ui" in values:
                choice = values["ui"].get("theme")
                if choice not in {"dark", "light"}:
                    raise ValueError("主题须为dark或light")
                saved["ui"] = dict(saved.get("ui") or {}, theme=choice)
            try:
                if "telemetry" in values:
                    site = values["telemetry"]
                    telemetry_auth.save_settings(site.get("endpoint", ""), site.get("username", ""),
                        site.get("password_auth", False) is True, site.get("password", ""), self.root, auth_mode=site.get("auth_mode", "form"))
                    latest = read_settings(self.preference_path)
                    saved["telemetry"] = latest["telemetry"]  # 认证先验证再保存；后续偏好写入不能覆盖其最新值。
                write_settings(self.preference_path, saved)
            finally:
                self.preferences = self._read_preferences()  # 任何磁盘部分成功都反映到内存，错误继续向界面报告。
                self.config = load_config(default_config_path(self.root))
            return self._public_preferences()

    def save_server(self, value):
        with self._lock:
            names = TrainingServer.__dataclass_fields__
            fields = {key: item for key, item in value.items() if key in names}
            fields.setdefault("id", uuid.uuid4().hex)
            latest = load_servers(self.server_path)
            previous = next((server for server in latest if server.id == fields["id"]), None)
            server = replace(previous, **fields).validate() if previous else TrainingServer(**fields).validate()
            servers = [server if old.id == server.id else old for old in latest]
            if previous is None:
                servers.append(server)
            if len({item.entry for item in servers if item.entry}) != sum(bool(item.entry) for item in servers):
                raise ValueError("AutoDL绑定入口重复")
            save_servers(self.server_path, servers)
            known = {item.id: item for item in self.servers}
            self.servers = servers
            for item in servers:
                old = known.get(item.id)
                if old is None or replace(item, pinned=old.pinned) != old:
                    self.training.register(item)
            return asdict(server)

    def delete_server(self, server_id, confirmed):
        with self._lock:
            current = next((item for item in self.servers if item.id == server_id), None)
            if current is None:
                raise ValueError("此服务器连接已不存在")
            scope = {"id": current.id, "name": current.name, "ssh_alias": current.ssh_alias}
            rows = read_settings(self.server_path)
            selected = [row for row in rows if row["id"] == server_id]
            if confirmed != scope or len(selected) != 1 or any(selected[0].get(key) != value for key, value in scope.items()):
                raise ValueError("请重新确认要删除的服务器名称和 SSH 别名")
            if self.closing or self.ai.generating_for(server_id):
                raise ValueError("应用正在退出或此服务器仍有规则请求，请稍后删除")
            if server_id in self._full_log_reads:
                raise ValueError("此服务器的原日志读取尚未结束，请稍后删除")
            # 后台锁覆盖检查、原子保存和解绑，持久化失败时保留当前采集状态。
            self.training.require_idle(server_id)
            write_settings(self.server_path, [row for row in rows if row["id"] != server_id])
            self.training.states.pop(server_id)
            self.servers = [item for item in self.servers if item.id != server_id]
            return {"deleted": server_id}

    def _monitor_plan(self, params):
        validate_telemetry_endpoint(self.config.telemetry.endpoint)
        values = {**self.preferences, **params}
        entry, user = str(values.get("entry", "")), str(values.get("user", "")).strip()
        if not entry or not user:
            raise ValueError("请选择服务器入口并填写占用列表中的本人用户名")
        poll = positive_seconds(str(values.get("poll", 60)))
        verified = any(item["entry"] == entry and item.get("can_start") is True for item in self.hosts)
        live = not self.debug and values.get("live") is True and verified
        target = next((item for item in self.config.auto_start.targets if item.machine_name == entry and item.enabled and item.instance_uuid), None)
        if live and (target is None or not self.config.auto_start.enabled):
            raise ValueError("此入口尚未配置启用的开机实例")
        if live and not self.power_account:
            raise ValueError("请先刷新服务器核验电源操作所用账号，或在设置中选择仅监控")
        plan = {"entry": entry, "user": user, "poll": poll, "live": live,
                "convert_no_gpu": live and values.get("convert_no_gpu") is True}
        if live:
            plan.update(account=self.power_account, platform=self.config.platform.api_base_url,
                        instance_uuid=target.instance_uuid, mode=target.start_mode,
                        release_candidates=list(self.release_candidates) if plan["convert_no_gpu"] else [])
        return plan

    def _monitor_command(self, plan, confirmed_power):
        if (plan["live"] or confirmed_power) and confirmed_power != plan:
            raise ValueError("请重新核对本次账号、入口、实例和电源操作")
        command = self._worker_command("monitor", "--config", str(default_config_path(self.root)), "--host", normalize_host(plan["entry"]),
            "--entry", plan["entry"], "--user", plan["user"], "--poll-seconds", str(plan["poll"]), "--ui", "--live" if plan["live"] else "--monitor-only",
            "--no-login", "--stop-file", str(self.stop_file))
        if plan["live"]:
            command += ["--confirmed-power", json.dumps(plan, ensure_ascii=False)]
        if plan["convert_no_gpu"]:
            command.append("--convert-no-gpu")
        return command

    def _card(self, params):
        server_id = str(params["server_id"])
        snapshot = self.training.snapshot(server_id) or {}
        key = params.get("task_key", params.get("key"))
        card = next((item for item in snapshot.get("cards", []) if item["key"] == key), None)
        if card is None:
            raise ValueError("所选训练任务已变化，请刷新后重试")
        card = dict(card)
        if params.get("log_path"):
            source = next((source for source in card.get("log_sources", []) if source["path"] == params["log_path"]), None)
            if source is None:
                raise ValueError("日志不属于此训练任务")
            card.update(log_path=source["path"], log_identity=source["identity"], log_selected=True)
        return server_id, card

    def _network_snapshot(self):
        with self._lock:
            targets = [dict(value, pid=pid) for pid, value in self.training.network_targets().items()]
            if self.process is not None:
                targets.append(dict(pid=self.process.pid, kind="process", purpose="AutoDL " + self.job, target=""))
            for name, endpoint in (("AutoDL平台", self.config.platform.api_base_url), ("GPU采集站", self.config.telemetry.endpoint),
                                   ("AI接口", self.ai.config.get("base_url", ""))):
                if endpoint:
                    targets.append(dict(pid=0, kind="HTTPS" if endpoint.startswith("https:") else "HTTP", purpose=name, target=endpoint))
            self.network.set_targets(targets)
        return asdict(self.network.poll())

    def _import_icon(self, path):
        data, _, message = load_icon(path)
        destination = self.local / "icons" / (uuid.uuid4().hex + ".ico")
        destination.parent.mkdir(exist_ok=True)
        destination.write_bytes(data)
        write_settings(self.local / "icon.yaml", {"file": destination.relative_to(self.local).as_posix()})
        self._icon = self._read_icon_settings()
        self.icon_changed = True
        return {"path": str(destination), "message": message}

    def _save_shortcut(self, path):
        executable = launcher_target(os.environ.get("AUTODL_INSTALLED_EXE") if installed_runtime()
                                     else os.environ.get("AUTODL_LAUNCHER_EXE"))
        if executable is None:
            raise ValueError("请从轻量启动器打开应用后再导出快捷方式")
        environment = os.environ.get("AUTODL_CONDA_ENV") or os.environ.get("CONDA_DEFAULT_ENV", "")
        manager = os.environ.get("AUTODL_CONDA_EXE") or os.environ.get("CONDA_EXE", "")
        conda = Path(manager) if manager else None
        if not installed_runtime() and (environment.lower() in {"", "base", "root"} or conda is None or not conda.is_absolute() or not conda.is_file()):
            raise ValueError("未识别专用Conda环境或管理器，请从Conda轻量启动器打开应用后重试")
        target = Path(path)
        if target.suffix.lower() != ".lnk":
            raise ValueError("快捷方式须保存为.lnk")
        arguments = ["--autodl-data-root", str(self.root)] if installed_runtime() else ["--env", environment, "--conda", str(conda)]
        save_shortcut(target, executable, self._icon_settings()["path"], arguments=arguments)
        return {"path": str(target), "message": "快捷方式已写入"}

    def dispatch(self, method, params=None):
        params = params or {}
        if not isinstance(params, dict):
            raise ValueError("操作参数须为对象")
        if method == "snapshot":
            return self.snapshot(**params)
        if method == "monitor.plan":
            with self._lock:
                return self._monitor_plan(params)
        if method == "preferences.save":
            return self.save_preferences(params.get("preferences", params))
        if method in {"servers.save", "servers.upsert"}:
            return self.save_server(params.get("server", params))
        if method == "servers.pin":
            return self.save_server({"id": params["server_id"], "pinned": params["pinned"]})
        if method == "servers.delete":
            return self.delete_server(params["server_id"], params.get("confirmed"))
        if method in {"monitor.start", "monitor.refresh", "login.start"}:
            with self._lock:
                if self.closing:
                    raise ValueError("应用正在退出")
                task = {"monitor.start": "monitor", "monitor.refresh": "discover", "login.start": "login"}[method]
                if task == "monitor":
                    plan = self._monitor_plan(params)
                    command = self._monitor_command(plan, params.get("confirmed_power"))
                    self._launch(task, command, monitor={"entry": plan["entry"], "poll": plan["poll"]})
                else:
                    self._launch(task, self._worker_command(task))
            return {"started": True}
        if method == "monitor.stop":
            with self._lock:
                if self.process is not None and self.job == "monitor":
                    self.stop_file.touch()
                    self.status = "正在安全停止，等待当前采集完成"
            return {"stopping": True}
        if method == "login.finish":
            with self._lock:
                if self.process is None or self.job != "login" or self.process.poll() is not None:
                    raise ValueError("没有等待完成的登录任务")
                if not self.login_finishing:
                    self.process.stdin.write("\n")
                    self.process.stdin.flush()
                    self.login_finishing = True
                    self.status = "正在关闭登录 Edge"
                    self.session = dict(status="checking", message=self.status, checked_at="")
            return {"checking": True}
        if method in {"training.start", "training.stop", "training.check_health"}:
            with self._lock:
                server_id = params["server_id"]
                if self.closing:
                    raise ValueError("应用正在退出")
                if method == "training.start":
                    self.training.start(server_id, positive_seconds(str(params.get("interval", 60))))
                elif method == "training.check_health":
                    self.training.check_health(server_id)
                else:
                    self.training.stop(server_id)
            return {"accepted": True}
        if method == "training.log":
            with self._lock:
                if params.get("full", True) is False:
                    server_id, card = self._card({key: value for key, value in params.items() if key != "log_path"})
                    if params.get("log_path") and params["log_path"] != card.get("log_path"):
                        raise ValueError("所选日志没有缓存片段，请使用全文读取")
                    source = excerpt(card.get("details") or card.get("preview") or card.get("details_note") or "没有可读取的日志")
                    return {"text": source, "source": source, "path": card.get("log_path", ""), "size": None,
                            "characters": len(source), "estimated_tokens": (len(source) + 3) // 4, "card": _display_card(card),
                            "full": False, "note": card.get("details_note") or "最近采样的原文片段，停止或断连后保留上次采样内容"}
                server_id, card = self._card(params)
                if server_id in self._full_log_reads:
                    raise ValueError("此服务器已有原日志读取，请稍后重试")
                job = self.training.prepare_log_read(server_id, card)
                self._full_log_reads.add(server_id)
            try:
                log = job()  # 同一个已认证SSH的受控全文读取，不持应用状态锁。
                source = excerpt(log["content"])
                return {"text": source, "source": source, "path": log["path"], "size": log.get("size"),
                        "characters": len(source), "estimated_tokens": (len(source) + 3) // 4,
                        "card": _display_card(card), "full": True}
            finally:
                with self._lock:
                    self._full_log_reads.remove(server_id)
        if method == "network.snapshot":
            return self._network_snapshot()
        if method == "ai.settings":
            with self._lock:
                return self._ai_settings(refresh=True)
        if method == "ai.save":
            with self._lock:
                values = params.get("settings", params.get("config", {}))
                if "pricing" in values and "model" not in values:
                    current = load_ai_settings(self.ai.path)
                    for field in ("base_url", "model"):
                        if values["pricing"].get(field) != current.get(field):
                            raise ValueError("计价对应的接口或模型已更改，请重新打开计价设置")
                save_ai_settings(self.ai.path, values, params.get("key", ""))
                self.ai.reload()
                return self._ai_settings(refresh=True)
        if method == "ai.save_key":
            with self._lock:
                if params["base_url"] != load_ai_settings(self.ai.path)["base_url"]:
                    raise ValueError("已保存的接口地址有变化，请重新核对密钥归属")
                ai_credentials.save(params["base_url"], params["key"])
                return self._ai_settings(refresh=True)
        if method == "ai.delete_key":
            with self._lock:
                ai_credentials.delete(params.get("base_url", self.ai.config["base_url"]))
                return self._ai_settings(refresh=True)
        if method == "ai.generate":
            if params.get("confirmed") is not True:
                raise ValueError("请先确认发送所选训练日志及可能产生的费用")
            with self._lock:
                server_id, card = self._card(params)
                if not card.get("alive") or card.get("history"):
                    raise ValueError("该任务已不在存活训练列表中，请重新选择日志")
                config = {"max_output_tokens": DEFAULT_OUTPUT_TOKENS, **self.ai.config}
                if (not card.get("log_identity") or params.get("log_identity") != card["log_identity"] or
                        params.get("confirmed_settings") != {k: config[k] for k in ("base_url", "model", "protocol", "service_tier", "max_output_tokens")}):
                    raise ValueError("日志来源或模型设置已改变，请重新预览并确认")
                identity = self.ai.generate(self.training.server(server_id), card, str(params.get("source", "")))
                self.training.reparse(server_id)
            return {"identity": identity, "message": "已处理规则请求，相同输入复用已有规则。"}
        if method == "ai.usage":
            return {"summary": self.ai.usage.summary()}
        if method == "telemetry.delete_password":
            telemetry_auth.delete_password(params["endpoint"])
            return {"deleted": True}
        if method == "icon.settings":
            return self._icon_settings()
        if method == "icon.import":
            with self._lock:
                return self._import_icon(params["path"])
        if method == "icon.reset":
            with self._lock:
                write_settings(self.local / "icon.yaml", {"file": None})
                self._icon = self._read_icon_settings()
                self.icon_changed = True
                return self._icon_settings()
        if method == "icon.shortcut":
            return self._save_shortcut(params["path"])
        if method == "shutdown":
            return self.close()
        raise ValueError("未知桌面操作：" + str(method))

    @contextmanager
    def _close_guard(self, deadline):
        if not self._lock.acquire(timeout=max(0, deadline - time.monotonic())):
            raise TimeoutError("后台仍在保存设置或处理请求，关闭等待已到时限")
        try:
            yield
        finally:
            self._lock.release()

    def close(self):
        started = time.monotonic()
        deadline = started + CLOSE_BUDGET
        with self._close_guard(deadline):
            if self.closed:
                return {"closed": True}
            if self.process is not None and self.job == "login":
                raise ValueError("请先完成登录并关闭专用窗口，再退出应用")
            if not self.closing:
                self.closing = True
                if self.job == "monitor":
                    self.stop_file.touch()
                self.ai.begin_shutdown()
                self.training.stop_all()
        terminate_at = started if self.job == "discover" else started + MONITOR_GRACE
        terminated = killed = False
        while True:
            with self._close_guard(deadline):
                for _ in range(200):
                    try:
                        kind, value = self.events.get_nowait()
                    except queue.Empty:
                        break
                    if kind == "training":
                        self.training.receive(value)
                now = time.monotonic()
                process = self.process
                if process is not None and process.poll() is None:
                    if not terminated and now >= terminate_at:
                        process.terminate()  # 仅回收本实例创建的平台 worker。
                        terminated = True
                    elif terminated and not killed and now >= terminate_at + TERMINATE_GRACE:
                        process.kill()
                        killed = True
                ai_ready = self.ai.shutdown_complete()
                finished = self.process is None and not self.training.busy() and ai_ready
                if finished:
                    self.closed = True
                    break
                if now >= deadline:
                    pending = [name for name, active in (("平台任务", self.process is not None),
                               ("SSH 采集", self.training.busy()), ("AI 用量保存", not ai_ready)) if active]
                    self.status = "关闭等待已到时限，仍在收尾：" + "、".join(pending)
                    raise TimeoutError(self.status)
            time.sleep(.05)
        self._stop.set()
        if self.scheduler and self.scheduler is not threading.current_thread():
            self.scheduler.join(timeout=1)
        set_observer(self._previous_observer)
        if self.icon_changed and os.name == "nt" and not installed_runtime():
            try:
                executable = launcher_target(os.environ.get("AUTODL_LAUNCHER_EXE"))
                if executable is not None:
                    owner = os.environ.get("AUTODL_DESKTOP_PID") or str(os.getpid())
                    self._popen(worker_command("exe-icon", owner, str(executable)),
                        env=child_environment(self.root), close_fds=True, creationflags=subprocess.CREATE_NO_WINDOW)
                    self.icon_changed = False  # 辅助进程等待真正Electron窗口退出，沿用原EXE资源同步。
            except OSError as exc:
                write_settings(self.local / "icon-executable-status.yaml", {"message": "EXE图标同步未启动：" + str(exc)})
        self.stop_file.unlink(missing_ok=True)
        return {"closed": True}


def main():
    parser = argparse.ArgumentParser(description="Electron Python监控后台")
    parser.add_argument("--root", type=Path)
    args = parser.parse_args()
    output, output_lock = sys.stdout, threading.Lock()
    sys.stdout = sys.stderr  # 业务库的普通输出只能进入诊断流，JSON协议持有原始stdout。

    def send(value):
        line = json.dumps(value, ensure_ascii=False, default=_json_value)
        with output_lock:
            output.write(line + "\n")
            output.flush()

    try:
        check_environment()  # Electron显式解释器入口同样检查专用Conda及依赖实际来源。
        if installed_runtime() and args.root is not None and args.root.resolve() != application_root().resolve():
            raise ValueError("安装版资料目录由主程序指定，--root与已选择的资料目录不一致")
        backend = DesktopBackend(args.root, platform_changed=lambda: send({"event": "platform.changed"}))
    except Exception as exc:
        send({"event": "backend.error", "data": {"message": excerpt(str(exc))}})
        raise SystemExit(2) from None  # 配置读取失败有具体消息，不让桌面只看到退出码。

    # 慢读取不能占满控制操作的执行线程。设置、启停和计费操作按接收顺序处理。
    readers = ThreadPoolExecutor(max_workers=5, thread_name_prefix="desktop-rpc-read")
    commands = ThreadPoolExecutor(max_workers=1, thread_name_prefix="desktop-rpc-command")
    reads, changes = set(), set()

    def reply(request):
        try:
            result = backend.dispatch(request["method"], request.get("params"))
            if request["method"] == "shutdown" and wait(reads, timeout=RPC_DRAIN_BUDGET).not_done:
                raise TimeoutError("采集已停止，仍在等待只读请求收尾")
            send({"id": request["id"], "result": result})
            return True
        except TimeoutError as exc:
            send({"id": request.get("id"), "error": excerpt(str(exc)), "code": "TIMEOUT"})
        except Exception as exc:
            send({"id": request.get("id"), "error": excerpt(str(exc))})

    send({"event": "ready", "data": {"version": __version__, "python": project_python()}})
    try:
        for line in sys.stdin:
            try:
                request = json.loads(line)
                if not isinstance(request, dict) or "id" not in request or not isinstance(request.get("method"), str):
                    raise ValueError("桌面请求格式无效")
            except (ValueError, TypeError) as exc:
                send({"id": None, "error": str(exc)})
                continue
            if request["method"] == "shutdown":
                # 先完成已受理的变更，再由 close 释放 SSH，最后等读取线程交还结果。
                if wait(changes, timeout=RPC_DRAIN_BUDGET).not_done:
                    send({"id": request["id"], "code": "TIMEOUT", "error": "仍有已受理的后台操作尚未完成"})
                    continue
                if reply(request) and backend.closed:
                    break
            elif backend.closing:
                send({"id": request["id"], "error": "应用正在退出，请等待后台收尾"})
            elif request["method"] in {"snapshot", "network.snapshot", "training.log", "ai.usage"}:
                reads = {future for future in reads if not future.done()}
                reads.add(readers.submit(reply, request))
            else:
                changes = {future for future in changes if not future.done()}
                changes.add(commands.submit(reply, request))
    finally:
        try:
            if not backend.closed:
                wait(changes, timeout=RPC_DRAIN_BUDGET)
                if backend.job != "login":
                    backend.close()
        finally:
            commands.shutdown(wait=True)
            readers.shutdown(wait=True, cancel_futures=True)


if __name__ == "__main__":
    main()
