from __future__ import annotations

import csv
from fnmatch import fnmatchcase
import io
import json
import os
from pathlib import Path
if os.name == "posix":
    import pwd
import re
import stat
import subprocess
import sys
import time


def read_process(path, boot_id, boot_time, ticks):  # /proc字段按进程启动时刻识别，避免PID复用串任务。
    if path.stat().st_uid != os.getuid():
        return None
    args = (path / "cmdline").read_bytes().decode("utf-8", "replace").strip("\0").split("\0")
    fields = (path / "stat").read_text().rsplit(")", 1)[1].split()
    return {"pid": int(path.name), "ppid": int(fields[1]), "start_ticks": int(fields[19]),
            "key": f"{boot_id}:{path.name}:{fields[19]}", "started_at": boot_time + int(fields[19]) / ticks,
            "args": args, "cwd": os.readlink(path / "cwd") if args and re.fullmatch(r"python(?:\d+(?:\.\d+)*)?", Path(args[0]).name) else "", "process_state": fields[0]}


def python_entry(args):
    if not args or not re.fullmatch(r"python(?:\d+(?:\.\d+)*)?", Path(args[0]).name):
        return ""
    index = 1
    while index < len(args):
        arg = args[index]
        if arg in {"-c", "-"}:
            return ""
        if arg == "-m":
            return args[index + 1] if index + 1 < len(args) else ""
        if arg in {"-W", "-X"}:
            index += 2
        elif arg.startswith("-"):
            index += 1
        else:
            return arg
    return ""


def training_roots(processes, script_names, project):  # 默认结合运行证据；自定义脚本范围仍严格匹配。
    automatic = set(script_names) == {"train.py", "trainer.py", "train_*.py"}
    candidates = {}
    for item in processes:
        entry = python_entry(item["args"])
        if not entry:
            continue
        if not any(fnmatchcase(Path(entry).name, pattern) for pattern in script_names) and not (automatic and item.get("training_candidate")):
            continue
        if project and not (item["cwd"] == project.rstrip("/") or item["cwd"].startswith(project.rstrip("/") + "/")):
            continue
        candidates[item["pid"]] = item
    parents = {item["pid"]: item["ppid"] for item in processes}
    workers, launchers, ancestors = set(), set(), {}
    for pid, item in candidates.items():
        parent, visited = item["ppid"], {pid}
        ancestors[pid] = []
        while parent in parents and parent not in visited:
            visited.add(parent)
            if parent in candidates:
                ancestor = candidates[parent]
                if python_entry(ancestor["args"]) == python_entry(item["args"]):
                    workers.add(pid)  # 同一训练入口派生的DataLoader仍只显示一次。
                    break
                ancestors[pid].append(parent)
                if not ancestor.get("gpu_candidate"):
                    launchers.add(parent)  # 不同入口的真实训练子进程不能被启动脚本遮蔽。
            parent = parents[parent]
    result = []
    for pid, item in candidates.items():
        if pid not in workers | launchers:
            item["launcher_keys"] = [candidates[parent]["key"] for parent in ancestors[pid] if parent in launchers]
            result.append(item)
    return result


def read_log(path, signature=None, *, skip_unchanged=False):
    result = {"path": str(path)}
    try:
        # 在同一只读描述符上验证权限、类型和任务原身份，避免检查后打开另一个 inode。
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOCTTY", 0))
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
                return dict(result, error="日志不再是当前用户的普通文件")
            identity = f"{info.st_dev}:{info.st_ino}"
            if signature and signature[0] != identity:
                return dict(result, error="原日志已轮转，同路径文件身份已变化")
            if skip_unchanged and signature == [identity, info.st_size, info.st_mtime_ns]:
                return dict(result, unchanged=True)
            with os.fdopen(fd, "rb", closefd=False) as stream:
                head = stream.read(16384)
                offset = max(len(head), info.st_size - 65536)
                stream.seek(offset)
                tail = stream.read(65536)
        finally:
            os.close(fd)
        if offset > len(head):
            tail = tail.partition(b"\n")[2]
        result.update(head=head.decode("utf-8", "replace"), tail=tail.decode("utf-8", "replace"),
                      size=info.st_size, gap=offset > len(head), modified_at=info.st_mtime,
                      modified_ns=info.st_mtime_ns, identity=identity)
    except PermissionError:
        result["error"] = "当前用户没有日志读取权限"
    except (OSError, ValueError) as exc:
        result["error"] = f"日志不可读：{type(exc).__name__}"
    return result


def history_task(previous, live_keys):
    alive = previous["key"] in live_keys
    task = {k: v for k, v in previous.items() if k not in ("was_alive", "log_paths", "log_signatures")}
    task.update(alive=alive, gpu_memory_mb=None, gpu_memory_by_device=[], logs_from_reference=True)
    paths = previous.get("log_paths", [])[:4]
    signatures = previous.get("log_signatures") or []
    stable = not alive and previous.get("was_alive") is False
    logs = []
    for i, path in enumerate(paths):
        signature = signatures[i] if i < len(signatures) else None
        if not signature:
            logs.append({"path": path, "error": "历史引用的原日志身份未核验"})
        else:
            logs.append(read_log(path, signature, skip_unchanged=stable))
    if stable and all(log.get("unchanged") for log in logs):
        return dict(task, unchanged=True)
    return dict(task, logs=logs)


def read_complete_log(path, identity, limit=4 * 1024 * 1024):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK), "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            raise ValueError("不是本人普通日志文件")
        actual_identity = f"{info.st_dev}:{info.st_ino}"
        if not identity or actual_identity != identity:
            raise ValueError("日志文件已轮转或身份未核验，请刷新任务后重试")
        if info.st_size > limit:
            raise ValueError("训练日志超过单次4 MiB读取上限；请另选日志或在服务器拆分，未截断发送")
        data = stream.read(limit + 1)  # 训练可继续写入，但读取不能无限追随增长。
        if len(data) > limit:
            raise ValueError("训练日志在读取时超过4 MiB，未截断发送")
        if len(data) < info.st_size:
            raise ValueError("训练日志在读取时被缩短，请刷新任务后重试")
    return {"path": str(path), "identity": actual_identity, "size": len(data),
            "modified_at": info.st_mtime, "content": data.decode("utf-8", "replace")}


def _task_for_log(request):
    pid = request.get("pid")
    if not isinstance(pid, int) or pid <= 0:
        raise ValueError("所选训练任务PID无效")
    boot_id = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    boot_time = int(next(line.split()[1] for line in Path("/proc/stat").read_text().splitlines() if line.startswith("btime ")))
    current = read_process(Path("/proc") / str(pid), boot_id, boot_time, os.sysconf("SC_CLK_TCK"))
    if not current or current["key"] != request.get("key") or current.get("process_state") == "Z":
        raise ValueError("所选训练任务已退出或PID身份已变化，未读取日志")
    project = request.get("project", "").rstrip("/")
    if project and not (current["cwd"] == project or current["cwd"].startswith(project + "/")):
        raise ValueError("所选任务不在此连接配置的项目范围内")
    return current


def read_training_log(request):
    try:
        current = _task_for_log(request)
        if request.get("path") not in task_files(current):
            raise ValueError("所选文件已不属于当前训练任务的关联日志，请刷新任务")
        result = read_complete_log(request["path"], request.get("identity", ""))
        _task_for_log(request)  # 读取前后都核对出生身份，不能跨到复用该PID的新训练。
        return {"operation": "read_log", "log": result}
    except (OSError, ValueError, KeyError, StopIteration) as exc:
        message = str(exc) if isinstance(exc, ValueError) else "训练原日志不可读，请刷新任务或检查本人文件权限"
        return {"operation": "read_log", "error": message}


def task_files(process):
    paths = set()
    try:
        for fd in (Path("/proc") / str(process["pid"]) / "fd").iterdir():
            try:
                path = Path(os.readlink(fd))
                if (fd.name in {"1", "2"} or path.suffix.lower() in {".log", ".out", ".jsonl", ".txt"}) and not path.name.endswith("batch_trace.jsonl") and path.is_file():
                    paths.add(str(path))
            except OSError:
                continue
    except OSError:
        pass
    return sorted(paths, key=lambda name: (Path(name).name != "training.log", name))[:4]


def tmux_panes():
    try:
        result = subprocess.run(["tmux", "list-panes", "-a", "-F", "#{pane_pid}\t#{session_name}"],
                                capture_output=True, text=True, timeout=3)
        return {int(pid): name for line in result.stdout.splitlines()
                for pid, separator, name in [line.partition("\t")] if separator and pid.isdigit()}
    except (OSError, subprocess.TimeoutExpired):
        return {}  # tmux是辅助关联；缺少tmux不阻断普通训练采集。


def discover_evidence(processes, project, panes, gpu_pids):
    parents = {item["pid"]: item for item in processes}
    for item in processes:
        entry = python_entry(item["args"])
        if not entry or any(name in entry for name in ("ipykernel", "jupyter", "tensorboard", "multiprocessing")):
            continue
        if project and not (item["cwd"] == project.rstrip("/") or item["cwd"].startswith(project.rstrip("/") + "/")):
            continue
        parent = parents.get(item["ppid"])
        if parent and parent["args"] == item["args"]:
            continue  # DataLoader继承相同命令和日志，无需重复读取。
        pid, visited = item["pid"], set()
        while pid in parents and pid not in visited:
            visited.add(pid)
            if pid in panes:
                item["tmux_session"] = panes[pid]
                break
            pid = parents[pid]["ppid"]
        item["logs"] = [read_log(path) for path in task_files(item)]
        evidence = any(re.search(r"(?:\b(?:TRAIN|EVAL|TEST)\s+\{|[\"'](?:event|phase|status)[\"']\s*:\s*[\"'](?:train|test|progress|eval)|Epoch\[|\bEpoch\s*[:= ]\s*\d+|training-(?:loss|metric)|[\"'](?:epoch|global_step)[\"']\s*:\s*\d+)",
                                 log.get("head", "") + log.get("tail", ""), re.I) for log in item["logs"])
        item["gpu_candidate"] = item["pid"] in gpu_pids
        item["training_candidate"] = bool(item.get("tmux_session") or item["gpu_candidate"] or evidence)


def query_gpu():
    fields = "index,uuid,name,utilization.gpu,memory.used,memory.total,temperature.gpu"
    gpus, apps, errors = [], [], []
    for query in (f"--query-gpu={fields}", "--query-compute-apps=gpu_uuid,pid,process_name,used_memory"):
        try:
            response = subprocess.run(["nvidia-smi", query, "--format=csv,noheader,nounits"],
                                      capture_output=True, text=True, timeout=8)
            if response.returncode:
                raise ValueError("nvidia-smi查询失败")
            for row in csv.reader(io.StringIO(response.stdout), skipinitialspace=True):
                try:
                    if query.startswith("--query-gpu="):
                        gpus.append(dict(index=int(row[0]), uuid=row[1], name=row[2], util=float(row[3]),
                                         memory_used=float(row[4]), memory_total=float(row[5]), temperature=float(row[6])))
                    else:
                        memory = float(row[3]) if re.fullmatch(r"\d+(?:\.\d+)?", row[3].strip()) else None
                        apps.append(dict(uuid=row[0], pid=int(row[1]), process_name=row[2], memory_used=memory))
                except (ValueError, IndexError):
                    errors.append("部分GPU字段不可用")
        except (OSError, ValueError, subprocess.TimeoutExpired):
            errors.append("GPU查询不可用")
    return gpus, apps, "; ".join(dict.fromkeys(errors))



def public_gpu_processes(gpus, apps, container, boot_time, ticks):  # 其他用户只读系统允许的进程元信息，不读取其训练日志或环境变量。
    rows = []
    devices = {gpu["uuid"]: gpu["index"] for gpu in gpus}
    for app in apps:
        row = dict(app, gpu_index=devices.get(app["uuid"]), user="未知", process=Path(app.get("process_name", "未知")).name, config="", own=False)
        if not container:  # 容器NVML返回宿主PID，同号容器PID也不能证明归属。
            path = Path("/proc") / str(app["pid"])
            try:
                uid = path.stat().st_uid
                before = (path / "stat").read_text().rsplit(")", 1)[1].split()[19]
                row.update(user=pwd.getpwuid(uid).pw_name, own=uid == os.getuid(), start_ticks=int(before))
                args = (path / "cmdline").read_bytes()[:16384].decode("utf-8", "replace").split("\0")
                row["process"] = next((Path(arg).name for arg in args if arg.endswith(".py")), row["process"])
                if row["own"] and Path(python_entry(args)).name == "早停基线.py":  # 仅本人PRD公共入口使用实验显示名。
                    run_ids = [value for arg, value in zip(args, args[1:]) if arg == "--run-id"]
                    if len(run_ids) == 1:
                        match = re.fullmatch(r"4090-([\w＋（）-]{1,64})-源验证早停-[0-9]{8}-种子[0-9]{1,10}", run_ids[0])
                        if match:
                            row["process"] = match[1]  # 只显示受限的方案名，原GPU进程名及识别字段保留。
                for index, arg in enumerate(args):
                    if arg in {"--task_target", "--detector_path", "--config"} and index + 1 < len(args):
                        row["config"] = Path(args[index + 1]).name  # 不展示其他命令行参数，避免泄露令牌。
                        if arg == "--task_target":
                            break
                if before != (path / "stat").read_text().rsplit(")", 1)[1].split()[19]:
                    row.update(user="未知", own=False, process="进程已变化", config="")
                else:
                    row["started_at"] = boot_time + int(before) / ticks
            except (OSError, ValueError, IndexError, KeyError):
                row["config"] = ""  # 权限不足仍显示NVML已返回的GPU/PID/显存，用户名可能已可核验。
        else:
            row.update(user="宿主用户未知", process="宿主进程", config="容器内归属未确认")
        rows.append(row)
    return rows

_HEALTH_TIMEOUT = 5

# 子进程隔离 DNS 和 NAS 内核 I/O，保证探针主进程始终能在时限内回报。
_HEALTH_WORKER = r'''
import errno
import hashlib
import http.client
import json
import os
import socket
import ssl
import sys
from urllib.parse import quote, urlsplit


def phase(name):
    # DNS 或 TLS 卡住时，父进程也能从管道得知最后实际进入的阶段。
    print(json.dumps(name), flush=True)
    return name


def connect_address(addresses, timeout):
    last_error = OSError("没有可用的目标地址")
    for family, kind, protocol, _, address in addresses:
        sock = None
        try:
            sock = socket.socket(family, kind, protocol)
            sock.settimeout(timeout)
            sock.connect(address)
            return sock
        except OSError as exc:
            if sock is not None:
                sock.close()
            last_error = exc
    raise last_error


def proxy_evidence(status, evidence, detail):
    # 与网络阶段共用子进程输出，后继 TLS 卡住时父进程仍可取得代理的真实应答。
    print(json.dumps({"proxy": {"status": status, "evidence": evidence, "detail": detail}}), flush=True)


def internet(target, timeout, proxy_url=""):
    url = urlsplit(target)
    proxy = urlsplit(proxy_url) if proxy_url else None
    if url.scheme == "https":
        context = ssl.create_default_context()
        context.set_alpn_protocols(["http/1.1"])
        connection = http.client.HTTPSConnection(url.hostname, url.port, timeout=timeout, context=context)
    elif url.scheme == "http":
        connection = http.client.HTTPConnection(url.hostname, url.port, timeout=timeout)
    else:
        return "failed", "外网探测网址须使用 HTTP 或 HTTPS"
    # 旧版桌面也可能发来没有经过 IDNA 检查的地址。在建立连接前报告具体原因。
    try:
        target_host = url.hostname.encode("idna").decode("ascii")
    except UnicodeError:
        if proxy:
            proxy_evidence("unmeasured", "skipped", "目标域名无效，未连接代理")
        return "failed", "目标站点域名无效（IDNA）"
    stage = phase("代理 DNS 解析" if proxy else "DNS 解析")
    try:
        host, port = (proxy.hostname, proxy.port or 80) if proxy else (connection.host, connection.port)
        addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        stage = phase("代理 TCP 连接" if proxy else "TCP 连接")
        connection.sock = connect_address(addresses, timeout)
        if proxy:
            proxy_evidence("ok", "tcp", "已建立到代理端口的 TCP 连接")
        if ":" in target_host:
            target_host = f"[{target_host}]"
        if proxy and url.scheme == "https":
            # 把目标域名交给代理解析。只在 CONNECT 成功后，在原 socket 内验证目标证书。
            stage = phase("HTTP 代理 CONNECT")
            authority = f"{target_host}:{connection.port}"
            connection.sock.sendall(f"CONNECT {authority} HTTP/1.1\r\nHost: {authority}\r\n\r\n".encode("ascii"))
            with http.client.HTTPResponse(connection.sock, method="CONNECT") as reply:
                reply.begin()
                code = reply.status
            if not 200 <= code < 300:
                proxy_evidence("failed", "refused", f"代理返回 HTTP CONNECT {code}，隧道未建立")
                return "unmeasured", "代理隧道未建立，未向目标站点发送 HEAD"
            proxy_evidence("ok", "tunnel", f"HTTP CONNECT {code}，代理隧道已建立")
        if url.scheme == "https":
            stage = phase("TLS 握手")
            connection.sock = context.wrap_socket(connection.sock, server_hostname=connection.host)
        stage = phase("发送 HTTP HEAD")
        path = quote(url.path or "/", safe="/%:@!$&'()*+,;=")
        if url.query:
            path += "?" + quote(url.query, safe="/?%:@!$&'()*+,;=[]")
        if proxy and url.scheme == "http":
            authority = target_host if url.port is None else f"{target_host}:{url.port}"
            path = "http://" + authority + path
        connection.request("HEAD", path, headers={"User-Agent": "AutoDL-Watcher"})
        stage = phase("读取 HTTP 响应头")
        status = connection.getresponse().status
        if proxy and url.scheme == "http":
            if status == 407:
                proxy_evidence("failed", "refused", "HTTP 代理返回 407，需要代理认证")
                return "unmeasured", "代理要求认证，未核实目标站点"
            proxy_evidence("ok", "response", f"HTTP 代理已应答，本次 HEAD 返回 HTTP {status}")
        reason = http.client.responses.get(status, "")
        return ("ok" if 200 <= status < 400 else "failed"), f"{url.scheme.upper()} HEAD 返回 HTTP {status} {reason}".rstrip()
    except UnicodeError:
        return "failed", f"{stage}失败：域名编码无效（IDNA）"
    except ssl.SSLCertVerificationError as exc:
        return "failed", f"TLS 证书验证失败：{exc.verify_message}"
    except ssl.SSLEOFError:
        return "failed", f"{stage}期间连接提前关闭（TLS EOF）"
    except http.client.RemoteDisconnected:
        return "failed", f"{stage}期间连接提前关闭，未收到响应头"
    except TimeoutError:
        return "failed", f"{stage}超时"
    except http.client.HTTPException as exc:
        return "failed", f"{stage}期间未取得有效 HTTP 应答（{type(exc).__name__}）"
    except OSError as exc:
        return "failed", f"{stage}失败：{str(exc) or type(exc).__name__}"
    finally:
        connection.close()


def mount_type(mount_id, lines):
    for line in lines:
        left, _, right = line.partition(" - ")
        if left.split(maxsplit=1)[0] == mount_id:
            return right.split()[0]
    return ""


def nas(target):
    # 内核持有此抽象 socket 的名字。挂载卡在不可中断 I/O 时，即使重连也不堆积同路径读任务。
    name = hashlib.sha256(os.fsencode(os.path.normpath(target))).hexdigest()
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as guard:
        try:
            guard.bind(f"\0autodl-watcher-nas-{os.getuid()}-{name}")
        except OSError as exc:
            if exc.errno == errno.EADDRINUSE:
                return "failed", "上一次 NAS 目录读取尚未退出"
            raise
        # 打开目录触发可能存在的 autofs，使用文件描述符的挂载 ID 核对实际文件系统。
        fd = os.open(target, os.O_RDONLY | os.O_DIRECTORY)
        try:
            with os.scandir(fd) as entries:
                next(entries, None)  # 验证目录可读，目录内容不回传。
            with open(f"/proc/self/fdinfo/{fd}", encoding="utf-8") as info:
                mount_id = next((line.split()[1] for line in info if line.startswith("mnt_id:")), "")
            with open("/proc/self/mountinfo", encoding="utf-8", errors="surrogateescape") as mounts:
                filesystem = mount_type(mount_id, mounts)
        finally:
            os.close(fd)
        if filesystem not in {"cifs", "smb3", "smbfs", "nfs", "nfs4"}:
            return "failed", f"目录可读，实际文件系统为 {filesystem or '未知'}，未确认 CIFS/SMB/NFS 挂载"
        return "ok", f"{filesystem} 共享目录可读"


if __name__ == "__main__":
    kind, target, timeout, *route = sys.argv[1:]
    try:
        status, detail = internet(target, float(timeout), *route) if kind == "internet" else nas(target)
    except TimeoutError:
        status, detail = "failed", "服务器响应超时"
    except FileNotFoundError:
        status, detail = "failed", "目录不存在或共享尚未挂载"
    except PermissionError:
        status, detail = "failed", "当前 SSH 用户没有读取权限"
    except (OSError, http.client.HTTPException) as exc:
        status, detail = "failed", (getattr(exc, "strerror", None) or type(exc).__name__)
    print(json.dumps({"status": status, "detail": detail[:200]}))
'''


def _health_outcome(output, timed_out, proxy_url=""):
    stage = ""
    result = proxy = None
    for line in (output or b"").splitlines():
        try:
            message = json.loads(line)  # 正常返回是文本，TimeoutExpired 中的部分输出通常是字节。
        except ValueError:
            continue
        if isinstance(message, str):
            stage = message
        elif isinstance(message, dict) and isinstance(message.get("proxy"), dict):
            proxy = message["proxy"]
        elif isinstance(message, dict) and message.get("status") in ("ok", "failed", "unmeasured") and isinstance(message.get("detail"), str):
            result = {"status": message["status"], "detail": message["detail"]}
    if result is None and timed_out:
        detail = (f"{stage}超时（本次检查总时限 {_HEALTH_TIMEOUT} 秒）" if stage
                  else f"{_HEALTH_TIMEOUT} 秒内未取得结果，探针未回报具体阶段")
        result = {"status": "failed", "detail": detail}
    elif result is None:
        result = {"status": "failed", "detail": f"{stage}期间检查进程退出，未返回结果" if stage else "远端检查进程未返回结果"}
    if proxy_url:
        if proxy is None:
            proxy = {"status": "failed" if stage else "unmeasured", "detail": result["detail"]}
            result = {"status": "unmeasured", "detail": "未取得可用代理通道，未测到目标站点"}
        elif proxy.get("evidence") in {"tcp", "refused"} and result["status"] != "unmeasured":
            # 只连到端口或代理拒绝时，还没有能够归到目标站点的应答。
            result = {"status": "unmeasured", "detail": result["detail"]}
        result["proxy"] = dict(proxy, target=proxy_url)
    return result


def check_health(nas_path, internet_url=None, internet_proxy=""):
    # 旧版桌面的检查请求没有网址，仍沿用原目标。
    targets = {"internet": "https://github.com/" if internet_url is None else internet_url}
    if nas_path:
        targets["nas"] = nas_path
    probes, results = {}, {}
    deadline = time.monotonic() + _HEALTH_TIMEOUT
    # 两项探测共享一个时限。NAS 无响应时仍可报告外网结果。
    for kind, target in targets.items():
        route = [internet_proxy] if kind == "internet" and internet_proxy else []
        try:
            probes[kind] = subprocess.Popen(
                [sys.executable, "-I", "-S", "-c", _HEALTH_WORKER, kind, target, str(_HEALTH_TIMEOUT), *route],
                cwd="/", stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                encoding="utf-8",
            )
        except OSError:
            results[kind] = {"target": target, "status": "unmeasured" if route else "failed", "detail": "无法创建远端检查进程"}
            if route:
                results["proxy"] = dict(results[kind], target=internet_proxy)
    for kind, process in probes.items():
        proxy_url = internet_proxy if kind == "internet" else ""
        try:
            output, _ = process.communicate(timeout=max(0.01, deadline - time.monotonic()))
            result = _health_outcome(output, timed_out=False, proxy_url=proxy_url)
        except subprocess.TimeoutExpired as exc:
            # 硬挂载 I/O 可能暂时无法终止。发出结束信号后立即返回，不等待内核释放。
            process.kill()
            process.stdout.close()
            result = _health_outcome(exc.output, timed_out=True, proxy_url=proxy_url)
        if proxy_url:
            results["proxy"] = result.pop("proxy")
        results[kind] = {"target": targets[kind], **result}
    return {"operation": "check_health", "checks": results}


def collect(request):  # 只读命令分派。健康检查不会扫描进程、日志或 GPU。
    if request.get("operation") == "read_log":
        return read_training_log(request)  # 用户手动读取日志不重复扫描GPU，也不另开SSH。
    if request.get("operation") == "check_health":
        return check_health(request.get("nas_path", ""), request.get("internet_url"), request.get("internet_proxy", ""))
    boot_id = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    boot_time = int(next(line.split()[1] for line in Path("/proc/stat").read_text().splitlines() if line.startswith("btime ")))
    ticks = os.sysconf("SC_CLK_TCK")
    processes, restricted = [], 0
    for path in Path("/proc").iterdir():
        if not path.name.isdigit():
            continue
        try:
            item = read_process(path, boot_id, boot_time, ticks)
            if item and item["process_state"] != "Z":
                processes.append(item)
        except FileNotFoundError:
            continue  # 扫描期间已经退出的进程留待后续完整快照确认。
        except PermissionError:
            restricted += 1
        except (OSError, ValueError, IndexError):
            continue
    gpus, apps, gpu_error = query_gpu()
    container = Path("/.dockerenv").exists() or Path("/run/.containerenv").exists()
    try:
        container = container or bool(re.search("docker|kubepods|lxc|containerd", Path("/proc/1/cgroup").read_text()))
    except OSError:
        container = True  # 无法核验命名空间时不猜GPU进程归属。
    process_rows = public_gpu_processes(gpus, apps, container, boot_time, ticks)
    discover_evidence(processes, request.get("project", ""), tmux_panes(),
                      {row["pid"] for row in process_rows if row["own"]} if not container else set())
    roots = training_roots(processes, request.get("scripts", ["train.py", "trainer.py", "train_*.py"]), request.get("project", ""))
    tasks = []
    for item in roots[:32]:
        try:
            current = read_process(Path("/proc") / str(item["pid"]), boot_id, boot_time, ticks)
            if not current or current["key"] != item["key"]:
                continue
        except FileNotFoundError:
            continue
        except OSError:
            restricted += 1
            continue
        args = item.pop("args")
        def option(name):
            for index, arg in enumerate(args):
                if arg == name and index + 1 < len(args):
                    return args[index + 1]
                if arg.startswith(name + "="):
                    return arg.split("=", 1)[1]
            return ""
        detector = option("--detector_path")
        item.update(name=option("--task_target") or Path(detector).stem or Path(python_entry(args)).name or "训练进程",
                    config=detector, alive=True, user=pwd.getpwuid(os.getuid()).pw_name)
        if "logs" not in item:
            item["logs"] = [read_log(path) for path in task_files(item)]
        matched = [app for app in process_rows if not container and app["pid"] == item["pid"] and app["own"]
                   and app.get("start_ticks") == item["start_ticks"] and app["gpu_index"] is not None]
        item["gpu_indices"] = sorted({app["gpu_index"] for app in matched})
        item["gpu_memory_mb"] = sum(app["memory_used"] for app in matched) if matched and all(app["memory_used"] is not None for app in matched) else None
        item["gpu_memory_by_device"] = [{"gpu_index": app["gpu_index"], "memory_mb": app["memory_used"]} for app in matched]
        tasks.append(item)
    keys = {item["key"] for item in tasks}
    launcher_keys = {key for item in tasks for key in item.get("launcher_keys", [])}
    scan_ok = restricted == 0 and len(roots) <= 32
    live_keys = {item["key"] for item in processes}
    if scan_ok:
        for previous in request.get("previous", [])[:32]:
            if previous["key"] not in keys | launcher_keys:
                tasks.append(history_task(previous, live_keys))
    return {"observed_at": time.time(), "tasks": tasks, "gpus": gpus, "gpu_error": gpu_error,
            "gpu_processes": process_rows, "scan_ok": scan_ok, "utc_offset": time.strftime("%z"), "container": container, "user": pwd.getpwuid(os.getuid()).pw_name}


if __name__ == "__main__":
    print(json.dumps(collect(REQUEST), ensure_ascii=False), flush=True)
