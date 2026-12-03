import json
import threading
from datetime import datetime
from dataclasses import asdict


SESSION_PREFIX = "WATCHER_SESSION "
GPU_PREFIX = "WATCHER_GPUS "
REPORT_PREFIX = "WATCHER_REPORT "
HOSTS_PREFIX = "WATCHER_HOSTS "
_output_lock = threading.Lock()


def write_worker_line(text):
    # 平台浏览器与 GPU HTTP 可同时返回，正文和换行必须成对写入同一管道。
    with _output_lock:
        print(text, flush=True)


def emit_platform_hosts(hosts, *, eligibility=None):
    rows = [(entry, f"{idle}/{total}", eligibility) for host in hosts for entry, idle, total in host.source_slots]
    write_worker_line(HOSTS_PREFIX + json.dumps(rows, ensure_ascii=False))


def emit_session(status, message, *, account=None, release_candidates=()):  # 电源确认只用身份与候选实例，不取凭据。
    payload = {"status": status, "message": message,
               "checked_at": datetime.now().isoformat(timespec="seconds")}
    if account:
        payload["account"] = account
        payload["release_candidates"] = list(release_candidates)
    write_worker_line(SESSION_PREFIX + json.dumps(payload, ensure_ascii=False))


def emit_gpu_samples(samples, hosts, stale_after_seconds, error="", *, collected_at=None,
                     poll_seconds=None, next_sample_at=None, error_kind=""):  # 图表只展示当前账号可见主机；复用本轮数据，不额外轮询。
    visible = {host.host for host in hosts} | {entry for host in hosts for entry in host.source_names}
    rows = [dict(asdict(sample), observed_at=sample.observed_at.isoformat())
            for sample in samples if sample.host in visible]
    payload = {"samples": rows, "stale_after_seconds": stale_after_seconds, "error": error, "error_kind": error_kind}
    if not error:
        payload["collected_at"] = (collected_at or datetime.now()).isoformat()  # 失败消息不能伪造新采集时间。
        if poll_seconds is not None:
            payload["poll_seconds"] = poll_seconds
        if next_sample_at is not None:
            payload["next_sample_at"] = next_sample_at.isoformat()
    write_worker_line(GPU_PREFIX + json.dumps(payload, ensure_ascii=False))
