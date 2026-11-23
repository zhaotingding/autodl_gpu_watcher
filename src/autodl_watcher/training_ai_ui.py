from __future__ import annotations

import queue
import sqlite3
import threading
import tkinter as tk
from .theme import Label as ThemeLabel  # 状态文字随深浅主题保持可读。
from tkinter import ttk
from tkinter.scrolledtext import ScrolledText

from . import ai_credentials
from .training_ai import DEFAULT_LOG_CHARS, DEFAULT_PROMPT, DEFAULTS, analyze, excerpt, load_settings, save_settings
from .ai_service import AIService
from .training_ai_usage import UsageStore, call_text, LUNA_PRICES, pricing_settings


class AIAssistant(AIService):
    """Tk 入口只负责视图与服务器 ID 映射，付费请求和保存由 AIService 拥有。"""
    def __init__(self, root, path, service):
        self.root, self.service = root, service
        # 保留界面模块的 analyze 导入入口，已有集成和模拟调用仍可替换它。
        super().__init__(path, analyzer=lambda config, source, pid, control=None:
                         analyze(config, source, pid, control=control))

    def configure(self):
        return self.open_settings("ai")

    def explain(self, server_id, card):
        return AnalysisWindow(self.root, self, server_id, card)

    def entry(self, server_id, card):
        return self.rule_entry(self.service.server(server_id), card)

    def application_status(self, server_id, card):
        snapshot = self.service.snapshot(server_id) or {}
        current = next((item for item in snapshot.get("cards", []) if item["key"] == card["key"]), None)
        if not current:
            return "主卡片暂无此任务样本；等待下次采样验证"
        suffix = "（上次采样，当前连接异常）" if snapshot.get("error") else ""
        return "主卡片：" + current.get("rule_status", "默认监控") + suffix

    def generate(self, server_id, card, source, config=None):
        identity = super().generate(self.service.server(server_id), card, source, config)
        self.service.reparse(server_id)
        return identity

    def poll(self):
        for server_id in super().poll():
            self.service.reparse(server_id)  # 最近样本本地重解析，不发起新的 SSH 采样。

    def tick(self):
        self.poll()
        if self.closing or self.busy or not self.config.get("auto_generate") or self.store.error or not self.config.get("model"):
            return
        for server_id, snapshot in self.service.monitored_snapshots():
            for card in snapshot.get("cards", []):
                if not card.get("alive") or not card.get("details") or self.entry(server_id, card):
                    continue
                try:
                    budget = min(12000, self.config.get("max_log_chars", DEFAULT_LOG_CHARS))
                    self.generate(server_id, card, card["details"][-budget:])  # 自动请求沿用旧预算，不因手动全文功能扩大计费。
                except (ValueError, OSError) as exc:
                    self.store.error = "默认监控 · 自动生成已暂停：" + str(exc)
                return


def profile_text(entry, application="主卡片尚未核验"):
    lines = [entry.get("message", "默认监控")]
    if entry.get("profile"):
        lines.append("规则：" + entry["profile"]["name"])
        lines.append("模型：" + entry.get("model", "—"))
        lines.append("请求等级：" + entry.get("requested_tier", "—") + "；实际等级：" + entry.get("service_tier", "未返回"))
        for rule in entry["profile"]["rules"]:
            names = ", ".join(rule.get("metrics", {})) or rule.get("metrics_path", "按进度字段")
            lines.append(f"{rule['phase']} · 指标 {names} · 进度 " + ", ".join(rule.get("fields", {})))
        lines.append(application)
        lines.append("后续按各服务器采样间隔解析新日志；不会逐轮调用AI。")
    lines.append(call_text(entry.get("call")))
    if entry.get("usage_warning"):
        lines.append(entry["usage_warning"])
    return "\n".join(lines)


class AISettings(ttk.Frame):
    def __init__(self, parent, path, on_save=lambda: None):
        super().__init__(parent)
        self.path, self.on_save = path, on_save
        self.variables = {}
        error = ""
        try:
            config = load_settings(path)
        except (ValueError, OSError):
            config, error = DEFAULTS, "原配置无法读取，请重新填写并保存。"
        tabs = ttk.Notebook(self)
        tabs.pack(fill="both", expand=True, padx=8, pady=8)
        connection, prompt, pricing, usage = (ttk.Frame(tabs, padding=8) for _ in range(4))
        for page, label in ((connection, "连接"), (prompt, "监控提示词"), (pricing, "计价设置"), (usage, "用量与消费")):
            tabs.add(page, text=label)
        connection.columnconfigure(1, weight=1)
        for row, (name, label) in enumerate((("base_url", "API 基础地址"), ("protocol", "接口协议"), ("model", "模型 ID"), ("service_tier", "服务等级"))):
            ThemeLabel(connection, text=label).grid(row=row, column=0, sticky="w", padx=8, pady=5)
            variable = self.variables[name] = tk.StringVar(value=config[name])
            if name in {"protocol", "service_tier"}:
                field = ttk.Combobox(connection, textvariable=variable, values=("responses", "chat") if name == "protocol" else ("flex", "default"), state="readonly")
            else:
                field = ttk.Entry(connection, textvariable=variable)
            field.grid(row=row, column=1, padx=8, pady=5, sticky="ew")
        ThemeLabel(connection, text="API 密钥").grid(row=4, column=0, sticky="w", padx=8, pady=5)
        self.key = ttk.Entry(connection, show="●")
        self.key.grid(row=4, column=1, padx=8, pady=5, sticky="ew")
        self.auto = tk.BooleanVar(value=config.get("auto_generate", False))
        ttk.Checkbutton(connection, text="新训练自动生成监控规则（每任务一次，会发送日志并产生费用）", variable=self.auto, style="Watcher.TCheckbutton").grid(row=5, column=0, columnspan=2, padx=8, pady=6, sticky="w")
        ThemeLabel(connection, text="适用于 AutoDL、4090 和以后新增的所有服务器；任务规则分别保存。\nflex 为弹性等级，default 为 Standard；失败不自动提价重试。\n密钥独立存于 Windows 凭据管理器，留空保留此地址已存密钥。\n仅生成规则时调用AI；日常采样使用本地规则。保存不代表API验证成功。", wraplength=620).grid(row=6, column=0, columnspan=2, padx=8, pady=8, sticky="w")
        ttk.Button(connection, text="删除此地址密钥", command=self.delete_key).grid(row=7, column=1, sticky="e", padx=8)
        ThemeLabel(prompt, text="所有服务器生成规则时共用。保存后用于后续请求；已有规则需手动更新。\n固定JSON格式契约由程序补充；这里配置指标与显示需求，不填写Shell命令。", wraplength=620).pack(anchor="w", pady=6)
        limit_bar = ttk.Frame(prompt)
        limit_bar.pack(fill="x", pady=(0, 6))
        ThemeLabel(limit_bar, text="单次日志字符上限：").pack(side="left")
        self.log_limit = tk.StringVar(value=str(config.get("max_log_chars", DEFAULT_LOG_CHARS)))
        ttk.Entry(limit_bar, textvariable=self.log_limit, width=12).pack(side="left")
        ThemeLabel(limit_bar, text="超限拒绝发送；请按模型上下文和费用设置。", wraplength=380).pack(side="left", padx=8)
        self.prompt = ScrolledText(prompt, height=12, wrap="word", font=("Microsoft YaHei UI", 10))
        self.prompt.pack(fill="both", expand=True)
        self.prompt.insert("1.0", config.get("prompt", DEFAULT_PROMPT))
        ttk.Button(prompt, text="恢复默认提示词（保存后生效）", command=self.reset_prompt).pack(anchor="e", pady=8)
        prices = pricing_settings(config)
        self.pricing_currency = tk.StringVar(value=prices["currency"])
        ThemeLabel(pricing, text="每百万 Token 单价的原币").grid(row=0, column=0, sticky="w", padx=8)
        ttk.Combobox(pricing, textvariable=self.pricing_currency, state="readonly", values=("USD", "CNY")).grid(row=0, column=1)
        self.price_scope = (prices["base_url"], prices["model"])
        self.prices = {}
        for row, (name, label) in enumerate((("input", "普通输入"), ("cached", "缓存命中"), ("write", "缓存写入"), ("output", "输出"), ("flex_multiplier", "Flex 系数"), ("usd_cny", "美元兑人民币估算汇率")), 1):
            ThemeLabel(pricing, text=label).grid(row=row, column=0, sticky="w", padx=8, pady=6)
            self.prices[name] = tk.StringVar(value="" if prices[name] is None else str(prices[name]))
            ttk.Entry(pricing, textvariable=self.prices[name], width=25).grid(row=row, column=1, padx=8, pady=6)
        ttk.Button(pricing, text="填入 gpt-6-luna 官方案例价", command=self.preset_prices).grid(row=7, column=0, columnspan=2, pady=8, sticky="w")
        ThemeLabel(pricing, text="案例：2026-10-07 官方标准价，Flex 0.5倍，汇率7.0仅为估计。\n其它模型或第三方接口请填写自己的单价；留空则费用显示未知。\n缓存明细未返回时暂按0估算并标注，账单可能不同。", wraplength=620).grid(row=8, column=0, columnspan=2, sticky="w")
        self.usage = UsageStore(path.with_name("ai_usage.sqlite3"))
        self._usage_results, self._usage_timer, self._usage_pending = queue.Queue(), None, False
        self.bind("<Destroy>", self._destroyed)
        self.usage_text = ScrolledText(usage, wrap="word", state="disabled", font=("Microsoft YaHei UI", 9))
        self.usage_text.pack(fill="both", expand=True)
        ttk.Button(usage, text="刷新用量", command=self.refresh_usage).pack(anchor="e", pady=8)
        tabs.bind("<<NotebookTabChanged>>", lambda event: self.refresh_usage() if tabs.select() == str(usage) else None)
        self.status = ThemeLabel(self, text=error, wraplength=670)
        self.status.pack(fill="x", padx=16)
        ttk.Button(self, text="保存", command=self.save).pack(anchor="e", padx=16, pady=8)
        if not error:
            self.show_credential()

    def reset_prompt(self):
        self.prompt.delete("1.0", "end")
        self.prompt.insert("1.0", DEFAULT_PROMPT)

    def preset_prices(self):
        if self.variables["base_url"].get().strip().rstrip("/") != "https://api.openai.com/v1" or self.variables["model"].get().strip() != "gpt-6-luna":
            self.status.configure(text="此案例价只适用于官方 gpt-6-luna；当前模型/地址请填写自己的单价。", foreground="#b42318")
            return
        for name, value in LUNA_PRICES.items():
            self.prices[name].set(str(value))
        self.pricing_currency.set("USD")
        self.price_scope = ("https://api.openai.com/v1", "gpt-6-luna")

    def refresh_usage(self):
        if self._usage_pending:
            return
        self._usage_pending = True
        self._show_usage("正在读取用量账本…")
        threading.Thread(target=self._read_usage, args=(self.usage, self._usage_results),
                         name="ai-usage-summary", daemon=True).start()  # 只传账本与队列，后台不持有 Tk 窗口。
        self._usage_timer = self.after(25, self._poll_usage)

    @staticmethod
    def _read_usage(usage, results):  # 静态任务不延长控件生命周期；窗口关闭后仍可完成本次只读汇总。
        try:
            text = usage.summary()  # SQLite 聚合在后台执行，不阻塞 Tk 事件循环。
        except (OSError, ValueError, sqlite3.Error):
            text = "用量账本无法读取；费用未知。"
        results.put(text)  # 后台只交付文本，不接触 Tk 控件。

    def _poll_usage(self):
        self._usage_timer = None
        try:
            text = self._usage_results.get_nowait()
        except queue.Empty:
            self._usage_timer = self.after(25, self._poll_usage)
            return
        self._usage_pending = False
        self._show_usage(text)

    def _show_usage(self, text):
        self.usage_text.configure(state="normal")
        self.usage_text.delete("1.0", "end")
        self.usage_text.insert("1.0", text)
        self.usage_text.configure(state="disabled")

    def _destroyed(self, event):
        if event.widget is self and self._usage_timer is not None:
            self.after_cancel(self._usage_timer)
            self._usage_timer = None

    def show_credential(self):
        try:
            configured = bool(ai_credentials.read(self.variables["base_url"].get().strip().rstrip("/")))
            self.status.configure(text="此地址已保存密钥；保存不代表API验证成功。" if configured else "此地址未保存密钥。", foreground="#245c45")
        except ai_credentials.CredentialError as exc:
            self.status.configure(text=str(exc), foreground="#b42318")

    def save(self):
        try:
            values = {name: var.get() for name, var in self.variables.items()}
            scope = (values["base_url"].strip().rstrip("/"), values["model"].strip())
            prices = {name: var.get() for name, var in self.prices.items()}
            # 切换模型/地址时不能静默沿用上一模型单价，留空或修改后再保存。
            if scope != self.price_scope and self.price_scope != ("", "") and any(prices.values()):
                self.price_scope = scope
                for var in self.prices.values():
                    var.set("")
                raise ValueError("模型或地址已变更，旧单价已清空；请填写新单价，或留空再次保存（费用未知）。")
            values.update(auto_generate=self.auto.get(), prompt=self.prompt.get("1.0", "end-1c"), max_log_chars=self.log_limit.get(),
                            pricing={**prices, "base_url": scope[0], "model": scope[1], "currency": self.pricing_currency.get()})
            config = save_settings(self.path, values, self.key.get())
            self.key.delete(0, "end")
            self.variables["base_url"].set(config["base_url"])
            self.on_save()
            self.show_credential()
        except (ValueError, OSError, ai_credentials.CredentialError) as exc:
            self.status.configure(text=str(exc), foreground="#b42318")

    def delete_key(self):
        try:
            ai_credentials.delete(self.variables["base_url"].get().strip().rstrip("/"))
            self.key.delete(0, "end")
            self.show_credential()
        except ai_credentials.CredentialError as exc:
            self.status.configure(text=str(exc), foreground="#b42318")


class AnalysisWindow(tk.Toplevel):
    def __init__(self, parent, assistant, server_id, card):
        super().__init__(parent)
        self.assistant, self.server_id, self.card = assistant, server_id, dict(card)
        self.timer, self.identity = None, None
        self._loading, self._load_generation = False, 0
        self._log_results = queue.Queue()  # 原日志读取与AI请求分开；后台不持有窗口。
        self._file_bytes = None
        self._explicit_log_source = card.get("log_selected", False)
        self.title(f"{card['name']} · PID {card['pid']} · 生成监控规则")
        self.geometry("850x700")
        self.minsize(780, 600)
        self.config_snapshot = dict(assistant.config)
        target = self.config_snapshot["base_url"] + " · " + (self.config_snapshot["model"] or "尚未配置模型") + " · " + self.config_snapshot["service_tier"]
        ThemeLabel(self, text="规则验证通过后直接更新本任务卡片，后续采样复用规则；日志含义仍可能判断错误。", wraplength=760).pack(anchor="w", padx=8, pady=4)
        ThemeLabel(self, text="全局接口：" + target, wraplength=760).pack(anchor="w", padx=8)
        log_bar = ttk.Frame(self)
        log_bar.pack(fill="x", padx=8, pady=4)
        ThemeLabel(log_bar, text="训练日志：").pack(side="left")
        self.log_sources = {item["path"]: item for item in card.get("log_sources", [])}
        self.log_sources.setdefault(card.get("log_path", ""), {"path": card.get("log_path", ""),
            "identity": card.get("log_identity", ""), "size": card.get("log_size")})
        self.log_path = tk.StringVar(value=card.get("log_path", ""))
        self.log_choice = ttk.Combobox(log_bar, textvariable=self.log_path, values=list(self.log_sources), state="readonly")
        self.log_choice.pack(side="left", fill="x", expand=True)
        self.log_choice.bind("<<ComboboxSelected>>", lambda _: self.read_full_log())
        self.reload = ttk.Button(log_bar, text="重读完整日志", command=self.read_full_log)
        self.reload.pack(side="right", padx=(6, 0))
        self.source_info = ThemeLabel(self, text="正在读取所选训练日志；只预览，不会自动发送AI请求。", wraplength=760)
        self.source_info.pack(anchor="w", padx=8, pady=(0, 4))
        self.source = ScrolledText(self, height=12, wrap="word", font=("Consolas", 9))
        self.source.pack(fill="both", expand=True, padx=8)
        self.source.bind("<<Modified>>", self._source_modified)
        bar = ttk.Frame(self)
        bar.pack(fill="x", padx=8, pady=5)
        self.send = ttk.Button(bar, text="生成并应用规则（会产生费用）", command=self.start)
        self.send.pack(side="left")
        self.status = ThemeLabel(self, text="使用全局配置；更改设置后请重新打开本窗口。", wraplength=760)
        self.status.pack(anchor="w", padx=8)
        self.output = ScrolledText(self, height=12, wrap="word", state="disabled", font=("Microsoft YaHei UI", 9))
        self.output.pack(fill="both", expand=True, padx=8, pady=8)
        self._output(profile_text(assistant.entry(server_id, card), assistant.application_status(server_id, card)))
        self.bind("<Destroy>", self._destroyed)
        self.read_full_log()  # 打开手动窗口即预览完整所选日志；发送仍须另点收费按钮。
        if self.timer is None:
            self.timer = self.after(50, self._poll)

    def read_full_log(self):
        if self._loading or self.assistant.busy:
            self.log_path.set(self.card.get("log_path", ""))
            return
        path = self.log_path.get()
        metadata = self.log_sources.get(path, {})
        self._explicit_log_source = self._explicit_log_source or path != self.card.get("log_path")
        self.card.update(log_path=path, log_identity=metadata.get("identity", ""), log_selected=self._explicit_log_source)
        self._loading = True
        self._load_generation += 1
        self._file_bytes = None
        generation, results = self._load_generation, self._log_results
        self.source.configure(state="disabled")
        self.send.configure(state="disabled")
        self.reload.configure(state="disabled")
        self.log_choice.configure(state="disabled")
        self.source_info.configure(text="正在后台读取完整训练日志（单文件最多4 MiB）；不新建SSH，不发送AI。", foreground="#245c45")
        try:
            job = self.assistant.service.prepare_log_read(self.server_id, self.card)  # 卡片/来源校验在主线程完成。
        except Exception as exc:
            message = str(exc) if isinstance(exc, (OSError, ValueError, KeyError)) else "训练原日志读取失败"
            results.put((generation, None, message))  # 准备失败也走同一异步结果通道，不用尾片段冒充全文。
        else:
            def read():
                try:
                    results.put((generation, job(), ""))  # 作业仅持connection/card，后台不间接保留Tk解释器。
                except Exception as exc:
                    message = str(exc) if isinstance(exc, (OSError, ValueError, KeyError)) else "训练原日志读取失败"
                    results.put((generation, None, message))
            threading.Thread(target=read, name="training-log-preview", daemon=True).start()
        if self.timer is None:
            self.timer = self.after(50, self._poll)

    def _source_modified(self, event=None):
        if not self.source.edit_modified():
            return
        self.source.edit_modified(False)
        if not self._loading:
            self._source_size()

    def _source_size(self):
        count = len(self.source.get("1.0", "end-1c"))
        limit = self.config_snapshot.get("max_log_chars", DEFAULT_LOG_CHARS)
        size = f"文件{self._file_bytes:,}字节；" if self._file_bytes is not None else "手动输入；"
        self.source_info.configure(text=f"{self.log_path.get()}\n{size}预览{count:,}字符；日志粗估约{(count + 3) // 4:,} Token（非精确分词）；上限{limit:,}字符。常见密钥已遮蔽，可删改后发送。",
                                   foreground="#b42318" if count > limit else "#245c45")

    def _receive_log(self):
        try:
            generation, log, error = self._log_results.get_nowait()
        except queue.Empty:
            return False
        if generation != self._load_generation:
            return False
        self._loading = False
        self.source.configure(state="normal")
        self.send.configure(state="normal")
        self.reload.configure(state="normal")
        self.log_choice.configure(state="readonly")
        self.source.delete("1.0", "end")
        if error:
            self.source_info.configure(text=error + "；未使用短片段冒充全文。可重新读取或手动粘贴此任务原日志。", foreground="#b42318")
        else:
            self._file_bytes = log.get("size")
            self.source.insert("1.0", excerpt(log["content"]))
            self._source_size()
        self.source.edit_modified(False)
        return True

    def start(self):
        if self._loading:
            return  # 不能在完整日志尚未到达时用缓存尾片段收费生成。
        if self.assistant.busy:
            self.status.configure(text="已有 AI 请求进行中；未重复发送。", foreground="#b42318")
            return
        if self.timer is not None:
            self.after_cancel(self.timer)
            self.timer = None
        try:
            self.identity = self.assistant.generate(self.server_id, self.card, self.source.get("1.0", "end-1c"), self.config_snapshot)
        except (ValueError, OSError) as exc:
            self.status.configure(text=str(exc), foreground="#b42318")
            self.timer = self.after(1000, self._poll)
            return
        self.source.configure(state="disabled")
        self.send.configure(state="disabled")
        self.reload.configure(state="disabled")
        self.log_choice.configure(state="disabled")
        minutes = 15 if self.config_snapshot["service_tier"] == "flex" else 3
        self.status.configure(text=f"正在生成；读取超时{minutes}分钟，普通监控继续。关闭窗口不会撤回请求。", foreground="#245c45")
        self._output("")
        self.timer = self.after(100, self._poll)

    def _poll(self):
        self.timer = None
        self._receive_log()
        if self._loading:
            self.timer = self.after(50, self._poll)
            return
        self.assistant.poll()
        if self.identity and self.assistant.busy == self.identity:
            self.timer = self.after(100, self._poll)
            return
        entry = self.assistant.entry(self.server_id, self.card)
        self.send.configure(state="normal")
        self.source.configure(state="normal")
        self.reload.configure(state="normal")
        self.log_choice.configure(state="readonly")
        application = self.assistant.application_status(self.server_id, self.card)
        self.status.configure(text=application, foreground="#245c45" if "专用规则已启用" in application else "#b42318")
        self._output(profile_text(entry, application))
        self.timer = self.after(1000, self._poll)

    def _output(self, text):
        self.output.configure(state="normal")
        self.output.delete("1.0", "end")
        self.output.insert("1.0", text)
        self.output.configure(state="disabled")

    def _destroyed(self, event):
        if event.widget is self:
            self._load_generation += 1  # 到达的后台日志只留在独立队列，不能操作已销毁窗口。
            if self.timer is not None:
                self.after_cancel(self.timer)
                self.timer = None
