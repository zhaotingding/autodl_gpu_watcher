"""服务器连接范围及 YAML 持久化；不创建网络连接。"""
from __future__ import annotations

from dataclasses import asdict, dataclass
import math
from pathlib import PurePosixPath
import re
from urllib.parse import urlsplit

from .yaml_settings import read_settings, settings_source, write_settings


DEFAULT_SCRIPTS = "train.py,trainer.py,train_*.py"
DEFAULT_INTERNET_URL = "https://github.com/"


def validate_internet_url(value):
    message = "外网探测网址须为完整的 HTTP 或 HTTPS 地址，可带端口、路径和查询参数，请去掉空格、账号密码和 # 片段"
    if not isinstance(value, str) or not value or not value.isprintable() or any(c.isspace() for c in value):
        raise ValueError(message)
    try:
        url = urlsplit(value)
        port = url.port  # 读取时会校验端口格式和范围。
        if url.hostname:
            url.hostname.encode("idna")  # 拒绝空标签和超长域名标签，保留合法国际化地址。
    except ValueError as exc:
        raise ValueError(message) from exc
    if (url.scheme not in {"http", "https"} or not url.hostname or port == 0 or "\\" in url.netloc
            or url.username is not None or "#" in value):
        raise ValueError(message)
    return value


def validate_internet_proxy(value):
    if value == "":
        return value
    message = "请填写服务器上的 HTTP 代理地址（例如 http://127.0.0.1:7890），仅含主机和可选端口，留空使用服务器默认网络"
    try:
        proxy = urlsplit(validate_internet_url(value))
    except ValueError:
        raise ValueError(message) from None
    if proxy.scheme != "http" or proxy.path not in {"", "/"} or "?" in value:
        raise ValueError(message)
    return value


@dataclass(frozen=True)
class TrainingServer:  # SSH凭据仍由用户的OpenSSH管理，本地配置只保存连接别名与读取范围。
    id: str
    name: str
    ssh_alias: str
    python: str = "python3"
    project: str = ""
    entry: str = ""  # 非空时绑定AutoDL入口；标签是否常驻由pinned独立决定。
    scripts: str = DEFAULT_SCRIPTS
    stalled_minutes: float = 120
    pinned: bool = False  # 新服务器由用户选择是否固定到主窗口标签，不按名称预设。
    nas_path: str = ""  # 此 SSH 用户下的共享目录。留空时只检查外网。
    internet_url: str = DEFAULT_INTERNET_URL
    internet_proxy: str = ""

    @property
    def health_route(self):
        return self.internet_url, self.internet_proxy

    def validate(self):
        if not self.id or not self.name.strip() or not re.fullmatch(r"[\w.@:-]+", self.ssh_alias) or self.ssh_alias.startswith("-"):
            raise ValueError("请填写服务器名称和有效SSH别名")
        if not self.python.strip() or any(char in self.python for char in "\r\n\0"):
            raise ValueError("请填写远程Python程序路径")
        if self.project and not self.project.startswith("/"):
            raise ValueError("项目目录须为远程绝对路径，留空表示当前SSH用户的训练")
        if not isinstance(self.nas_path, str) or (self.nas_path and (
                not PurePosixPath(self.nas_path).is_absolute() or not self.nas_path.isprintable())):
            raise ValueError("NAS 目录须为远程 Linux 绝对路径，留空则跳过 NAS 检查")
        validate_internet_url(self.internet_url)
        validate_internet_proxy(self.internet_proxy)
        if self.entry and not re.fullmatch(r"autodl-\d+-\d+", self.entry):
            raise ValueError("AutoDL入口应为autodl-203-1这样的编号")
        if not self.scripts.strip() or not math.isfinite(float(self.stalled_minutes)) or float(self.stalled_minutes) <= 0:
            raise ValueError("训练脚本名及无进展提醒时间必须有效")
        if not isinstance(self.pinned, bool):
            raise ValueError("固定到顶部标签必须为布尔值")
        return self


def load_servers(path):
    if not settings_source(path).exists():
        return []
    data = read_settings(path)
    for item in data:
        item.setdefault("pinned", True)  # 旧配置保留已有可见页，仅内存兼容，不自动改写个人文件。
        if {name.strip() for name in item.get("scripts", "").split(",")} == {"train.py", "trainer.py", "train_net.py"}:
            item["scripts"] = DEFAULT_SCRIPTS  # 仅迁移旧默认值，不放宽用户自定义范围，也不改写文件。
    servers = [TrainingServer(**{key: value for key, value in item.items()
                                 if key in TrainingServer.__dataclass_fields__}).validate() for item in data]
    if len({item.id for item in servers}) != len(servers) or len({item.entry for item in servers if item.entry}) != sum(bool(item.entry) for item in servers):
        raise ValueError("服务器ID或AutoDL绑定入口重复")
    return servers


def save_servers(path, servers):
    for server in servers:
        server.validate()
    existing = {row["id"]: row for row in read_settings(path)} if settings_source(path).exists() else {}
    write_settings(path, [{**existing.get(item.id, {}), **asdict(item)} for item in servers])
