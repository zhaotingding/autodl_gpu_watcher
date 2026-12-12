from __future__ import annotations  # 配置加载模块 — 解析 config.yaml，提供所有类型安全的配置 dataclass。

from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml


# 各子配置 dataclass

@dataclass(frozen=True, slots=True)
class MonitorConfig:  # 监控循环参数。
    poll_seconds: float         # 每轮循环间隔（秒），支持小数。
    confirmation_seconds: int   # GPU 需连续达标多少秒后才触发
    min_idle_samples: int       # 最少需要多少条连续空闲采样
    max_sample_gap_seconds: int # 连续采样之间允许的最大时间间隔（超出则重置）
    stale_after_seconds: int    # 采样超过此秒数则视为过期
    reset_busy_samples: int     # 连续忙碌多少次后重置 alerted 状态


@dataclass(frozen=True, slots=True)
class PlatformConfig:  # AutoDL 平台采集器配置（Playwright 浏览器自动化）。
    page_url: str                 # AutoDL 控制台页面 URL
    api_path_contains: str        # 匹配 API 请求路径中的特征字符串
    api_base_url: str             # API 基础地址
    browser_channel: str          # 浏览器通道（msedge / chrome）
    user_data_dir: Path           # 浏览器用户数据目录（保存登录会话）
    headless: bool                # 是否无头模式
    response_timeout_seconds: int # 等待 API 响应的超时秒数
    max_attempts: int             # 主机列表 API 单轮最多尝试次数
    retry_delay_seconds: float    # 主机列表 API 瞬时失败后的重试等待秒数
    aggregation: str              # 多入口聚合策略：max / min / sum
    autodl_direct: bool = True    # AutoDL 域名是否强制绕过系统代理直连
    proxy_bypass_list: str = "private.autodl.com;*.autodl.com;<local>"


@dataclass(frozen=True, slots=True)
class TelemetryConfig:  # Telemetry API 采集器配置（HTTP GET 拉取 GPU 快照）。
    endpoint: str              # API 地址
    timeout_seconds: int       # 每次 HTTP 请求超时秒数
    max_attempts: int          # 单轮最多请求次数（含第一次）
    retry_delay_seconds: float # 两次请求之间等待秒数
    only_online: bool          # 是否只接受 host_status=online 的样本
    settings_root: Path | None = None  # 仅运行时传递个人认证资料根，独立采集器默认不读取个人配置。


def validate_telemetry_endpoint(endpoint: str) -> str:
    """仅在使用 Telemetry 功能时校验地址；允许未配置的程序正常打开和使用 SSH。"""
    address = endpoint.strip()
    message = ("Telemetry 待配置：请在当前配置文件中设置 telemetry.endpoint，"
               "使用包含主机名的 http:// 或 https:// 地址；本次未发送 Telemetry 请求。")
    try:
        parts = urlsplit(address)
        valid = (parts.scheme in {"http", "https"} and bool(parts.hostname)
                 and not any(char.isspace() or ord(char) < 32 for char in address))
        parts.port  # 读取时校验端口格式及范围，不连接服务器。
    except ValueError:
        valid = False
    if not valid:
        raise ValueError(message)  # 不回显可能含认证信息的原始地址。
    return address


@dataclass(frozen=True, slots=True)
class NotificationConfig:  # 通知配置。
    console_enabled: bool   # 是否启用控制台通知
    email_enabled: bool     # 是否启用邮件通知
    subject_prefix: str     # 邮件主题前缀


@dataclass(frozen=True, slots=True)
class AutoStartTarget:  # 一个 AutoDL 固定实例（对应一个 machine_name/入口）。
    host: str               # 所属物理主机（如 gpu-203）
    machine_name: str       # 入口名（如 autodl-203-1）
    instance_uuid: str      # 实例 UUID（power_on 时发送）
    start_mode: str         # 开机模式（如 "gpu"）
    priority: int           # 优先级（数字越小优先级越高）
    enabled: bool           # 是否启用


@dataclass(frozen=True, slots=True)
class AutoStartConfig:  # 自动开机配置。
    enabled: bool                   # 是否启用自动开机
    default_host: str               # 默认目标主机
    dry_run: bool                   # 默认是否 dry-run（只判定不开机）
    verify_before_start: bool       # 开机前是否二次确认
    recheck_delay_seconds: float    # 二次确认前等待秒数
    post_start_check_seconds: float # 开机后等待秒数，用于验证结果
    max_starts_per_event: int       # 每轮最多开机次数
    targets: tuple[AutoStartTarget, ...]  # 所有可开机的固定实例列表


@dataclass(frozen=True, slots=True)
class OccupancyConfig:  # 实时占用读取与本人状态核验，不记录历史。
    self_user: str            # 当前账号在“查看占用”页面显示的用户标识
    absent_confirmations_required: int = 2  # 连续多少次可靠空快照才确认本人已下机


@dataclass(frozen=True, slots=True)
class RuntimeConfig:  # 运行时文件路径。
    state_file: Path  # evaluator 状态持久化文件（JSON）


@dataclass(frozen=True, slots=True)
class AppConfig:  # 顶层应用配置，包含所有子配置。
    monitor: MonitorConfig  # 采样节奏、连续确认和过期判定。
    platform: PlatformConfig  # 平台浏览器会话、入口空位来源及重试策略。
    telemetry: TelemetryConfig  # 物理 GPU 实时利用率与显存来源。
    notification: NotificationConfig  # 达标事件的通知开关。
    auto_start: AutoStartConfig  # 固定实例映射与真实开机策略。
    occupancy: OccupancyConfig  # 本人识别与实时占用复核。
    runtime: RuntimeConfig  # 连续采样状态的落盘位置。


def _required(mapping: dict[str, Any], key: str) -> Any:  # 从配置字典读取必填字段；字段缺失时立即给出明确错误。
    if key not in mapping:
        raise KeyError(f"Missing config key: {key}")
    return mapping[key]


def _switch(value: Any, field: str) -> bool:
    # 非空字符串 "false" 在 Python 中为真，空值也不能用于关闭模拟模式。
    if not isinstance(value, bool):
        raise ValueError(f"{field} 必须是 YAML 布尔值，请填写不带引号的 true 或 false")
    return value


def _resolve_path(base_dir: Path, value: str | Path) -> Path:  # 将配置中的相对路径解析为相对于配置文件目录的绝对路径。
    path = Path(value).expanduser()  # 先展开用户目录符号，再判断绝对或相对路径。
    if path.is_absolute():
        return path
    return (base_dir / path).resolve()


def load_config(path: str | Path | None = None) -> AppConfig:  # 读取 YAML 配置，完成类型转换、路径解析与 dataclass 配置对象组装。
    from .paths import default_config_path
    config_path = Path(path if path is not None else default_config_path()).resolve()
    try:
        raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        # PyYAML 的异常附带原始行，配置行可能含采集站 URL 令牌。
        mark = getattr(exc, "problem_mark", None)
        where = f"（第 {mark.line + 1} 行，第 {mark.column + 1} 列）" if mark else ""
        raise ValueError(f"{config_path.name} 的 YAML 格式无效{where}") from None
    base_dir = config_path.parent  # 相对路径以 YAML 所在目录为基准，与启动时所在目录无关。

    monitor = _required(raw, "monitor")
    platform = _required(raw, "platform")
    telemetry = _required(raw, "telemetry")
    notification = _required(raw, "notification")
    auto_start = raw.get("auto_start", {})
    occupancy = raw.get("occupancy", raw.get("usage_tracking", {}))  # 沿用旧配置中的用户名和连续确认次数。
    runtime = _required(raw, "runtime")

    aggregation = str(platform.get("aggregation", "max")).lower()
    if aggregation == "any":  # v0.3.2 曾使用 any 表示“任一入口 idle>0 即通过”。该语义与 max 在 是否允许开机这一点上完全一致，因此保留 any 作为兼容别名。
        aggregation = "max"
    if aggregation not in {"max", "min", "sum"}:
        raise ValueError("platform.aggregation must be one of: max, min, sum")

    targets = tuple(  # 配置中的入口名用于匹配空位，实例 UUID 用于发送开机请求。
        AutoStartTarget(
            host=str(item["host"]),
            machine_name=str(item.get("machine_name", "")),
            instance_uuid=str(item["instance_uuid"]),
            start_mode=str(item.get("start_mode", "gpu")),
            priority=int(item.get("priority", 100)),
            enabled=_switch(item.get("enabled", True), f"auto_start.targets[{index}].enabled"),
        )
        for index, item in enumerate(auto_start.get("targets", []))
    )

    telemetry_timeout = int(telemetry.get("timeout_seconds", 20))
    telemetry_attempts = int(telemetry.get("max_attempts", 2))
    telemetry_retry_delay = float(telemetry.get("retry_delay_seconds", 2.0))
    if telemetry_timeout <= 0:
        raise ValueError("telemetry.timeout_seconds must be > 0")
    if telemetry_attempts < 1:
        raise ValueError("telemetry.max_attempts must be >= 1")
    if telemetry_retry_delay < 0:
        raise ValueError("telemetry.retry_delay_seconds must be >= 0")

    return AppConfig(
        monitor=MonitorConfig(**{item.name: _required(monitor, item.name) for item in fields(MonitorConfig)}),
        platform=PlatformConfig(
            page_url=str(platform["page_url"]),
            api_path_contains=str(platform["api_path_contains"]),
            api_base_url=str(platform.get("api_base_url", "https://private.autodl.com")),
            browser_channel=str(platform.get("browser_channel", "msedge")),
            user_data_dir=_resolve_path(base_dir, platform["user_data_dir"]),
            headless=_switch(platform.get("headless", True), "platform.headless"),
            response_timeout_seconds=int(platform.get("response_timeout_seconds", 20)),
            max_attempts=max(1, int(platform.get("max_attempts", 2))),
            retry_delay_seconds=max(0.0, float(platform.get("retry_delay_seconds", 2.0))),
            aggregation=aggregation,
            autodl_direct=_switch(platform.get("autodl_direct", True), "platform.autodl_direct"),
            proxy_bypass_list=str(
                platform.get( "proxy_bypass_list", "private.autodl.com;*.autodl.com;<local>", )
            ),
        ),
        telemetry=TelemetryConfig(
            endpoint=_telemetry_endpoint(str(telemetry["endpoint"]), base_dir),
            timeout_seconds=telemetry_timeout,
            max_attempts=telemetry_attempts,
            retry_delay_seconds=telemetry_retry_delay,
            only_online=_switch(telemetry.get("only_online", True), "telemetry.only_online"),
            settings_root=base_dir,
        ),
        notification=NotificationConfig(console_enabled=_switch(notification.get("console_enabled", True), "notification.console_enabled"),
                                        email_enabled=_switch(_required(notification, "email_enabled"), "notification.email_enabled"),
                                        subject_prefix=_required(notification, "subject_prefix")),
        auto_start=AutoStartConfig(
            enabled=_switch(auto_start.get("enabled", False), "auto_start.enabled"),
            default_host=str(auto_start.get("default_host", "gpu-1")),
            dry_run=_switch(auto_start.get("dry_run", True), "auto_start.dry_run"),
            verify_before_start=_switch(auto_start.get("verify_before_start", True), "auto_start.verify_before_start"),
            recheck_delay_seconds=float(auto_start.get("recheck_delay_seconds", 1.0)),
            post_start_check_seconds=float(auto_start.get("post_start_check_seconds", 5.0)),
            max_starts_per_event=int(auto_start.get("max_starts_per_event", 1)),
            targets=targets,
        ),
        occupancy=OccupancyConfig(
            self_user=str(occupancy.get("self_user", "")).strip(),
            absent_confirmations_required=max(
                1, int(occupancy.get("absent_confirmations_required", 2))
            ),
        ),
        runtime=RuntimeConfig(
            state_file=_resolve_path(base_dir, runtime["state_file"]),
        ),
    )


def _telemetry_endpoint(fallback, root):
    from .telemetry_auth import effective_endpoint  # 认证设置与基础 YAML 复用同一资料根。
    return effective_endpoint(fallback, root)
