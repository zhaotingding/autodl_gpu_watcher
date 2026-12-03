"""平台主机发现的无界面入口，桌面和随包worker共用。"""
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from .config import load_config, validate_telemetry_endpoint
from .login import LocalStartupError
from .network_activity import emit_observation, set_observer
from .paths import default_config_path
from .session import HOSTS_PREFIX as DATA_PREFIX, emit_gpu_samples, emit_platform_hosts, emit_session, write_worker_line


def discovery_rows(config, hosts, instances):  # 只有账号真实实例UUID与入口/配置同时相符，才显示可开机资格。
    targets = {item.machine_name: item for item in config.auto_start.targets if item.enabled and item.instance_uuid}
    rows = []
    for host in hosts:
        for name, idle, total in host.source_slots:
            existing = [item for item in (instances or []) if item.get("machine_name") == name]
            target = targets.get(name)
            can_start = False
            if instances is None:
                label = "未核验"
            elif not existing:
                label = "无实例"
            elif not target or not config.auto_start.enabled:
                label = "待配置"
            elif not any(item.get("instance_uuid") == target.instance_uuid for item in existing):
                label = "实例已变更"
            else:
                can_start = True
                label = "可开机"
            rows.append((name, f"{idle}/{total}", label, can_start))
    return rows


def _publish_gpu(config, hosts, revoked):
    from .collectors import TelemetryApiCollector
    from .collectors.telemetry import TelemetryUnavailable
    stale = config.monitor.stale_after_seconds
    def report(samples, error="", notice="", error_kind=""):
        if not revoked.is_set():
            emit_gpu_samples(samples, hosts, stale, error, error_kind=error_kind)
            if notice:
                write_worker_line(notice)

    telemetry = None
    try:
        validate_telemetry_endpoint(config.telemetry.endpoint)
    except ValueError as exc:
        report([], str(exc), str(exc))
        return
    try:
        telemetry = TelemetryApiCollector(config.telemetry)
        report(telemetry.collect())
    except TelemetryUnavailable as exc:
        report([], str(exc), "WATCHER_STATUS " + str(exc), exc.error_kind)
    except Exception:
        report([], "GPU 数据采集失败；可重试刷新", "GPU 数据采集失败，平台登录会话已核验有效。")
    finally:
        if telemetry is not None:
            telemetry.close()


def _publish_account(config, collector, hosts):
    from .collectors.platform import PlatformAuthenticationError
    try:
        instances = collector.get_account_instances()
        if not isinstance(instances, list):
            raise ValueError("实例列表格式错误")
    except PlatformAuthenticationError:
        raise
    except Exception:
        write_worker_line("容器实例查询失败，自动开机资格未核验；平台仍可只读监控。")
        return
    rows = discovery_rows(config, hosts, instances)
    if any(row[3] for row in rows):
        try:
            account = collector.account_reference()
        except PlatformAuthenticationError:
            raise
        except Exception:
            write_worker_line("主机列表已读取，电源操作的账号身份尚未核验。")
        else:
            candidates = [{"entry": row["machine_name"], "instance_uuid": row["instance_uuid"]}
                          for row in instances if row.get("status") == "running" and row.get("start_mode") == "non_gpu"]
            emit_session("valid", "主机接口核验成功", account=account, release_candidates=candidates)
    write_worker_line(DATA_PREFIX + json.dumps(rows, ensure_ascii=False))


def publish_resources(config, collector):
    from .collectors import PlatformAuthenticationError
    previous = set_observer(emit_observation)
    revoked = Event()
    try:
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix="discovery-gpu") as pool:
            try:
                hosts = collector.collect()
                # 登录及刷新共用这一次主机核验，首批结果明确清除上一次的电源资格。
                emit_platform_hosts(hosts, eligibility="未核验")
                emit_session("valid", "登录会话有效，已核验主机接口")
                if hosts:
                    # Playwright 留在创建它的线程，独立的 GPU HTTP 请求完成后即可更新页面。
                    gpu = pool.submit(_publish_gpu, config, hosts, revoked)
                    _publish_account(config, collector, hosts)
                    gpu.result()
            except PlatformAuthenticationError as exc:
                # 实例接口也可能确认会话失效。先通知界面，再等已发出的 HTTP 请求收尾。
                revoked.set()
                message = f"登录已失效，请点击登录 / 更新会话：{exc}"
                emit_session("invalid", message)
                write_worker_line(message)
                raise
    finally:
        set_observer(previous)


def discover(root=None, config=None):
    from .collectors import PlatformBrowserCollector, PlatformAuthenticationError
    config = config or load_config(default_config_path(root))
    collector = PlatformBrowserCollector(config.platform)
    try:
        emit_session("checking", "正在核验真实主机接口")
        publish_resources(config, collector)
    except PlatformAuthenticationError:
        raise SystemExit(1) from None
    except Exception as exc:
        if isinstance(exc, LocalStartupError):
            message = f"服务器刷新失败，本地启动错误：{exc}"
        else:
            message = f"服务器刷新失败，无法确认会话，请重试：{exc}"
        emit_session("unknown", message)
        write_worker_line(message)
        raise SystemExit(1) from None  # 预期刷新错误不显示PyInstaller未处理异常堆栈。
    finally:
        try:
            collector.close()  # 刷新成功与否都释放浏览器上下文，供后续任务使用。
        except Exception as exc:
            write_worker_line(f"刷新浏览器清理失败：{exc}")


if __name__ == "__main__":
    import argparse
    argparse.ArgumentParser(description="刷新平台主机资源").parse_args()
    discover()
