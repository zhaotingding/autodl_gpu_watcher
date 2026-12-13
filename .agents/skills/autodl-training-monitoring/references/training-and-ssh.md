# 训练发现、进度与SSH

适用本项目SSH只读采集、任务身份、默认日志进度和固定服务器页面，不授权启动或终止模型训练。2026-11-16核对默认Electron的`desktop_backend.py`继续复用TrainingService，界面调用`training.start/stop`仅控制监控。旧 Tk 尺寸及窗口测试属于 v1.2.0 及更早版本的证据。2026-10-31等历史实际／模拟状态按原记录保留。证据前缀见 [Windows与资料维护](../../autodl-maintenance/references/windows-and-data.md#历史证据定位)。

## 任务身份、发现与显存

- SSH使用已有别名、公钥非交互`BatchMode=yes`、`ClearAllForwardings=yes`和严格主机校验；stdin运行标准库只读探针，不写远端脚本。只按本人UID及项目范围观察训练，只有Python候选才读cwd；无关进程PermissionError不能直接判整个列表缺失。
- 身份为服务器范围与boot_id/PID/start_ticks。tmux会话存在本身不是训练存活证据；非train命名入口按tmux祖先、打开日志等实际证据发现，自定义脚本范围仍须保留。
- 不同Python入口的启动器与真正子训练要区分，同入口DataLoader不重复统计；父进程自身有GPU工作时仍保留。启动器不能从历史引用重新插回当前任务。日志PID不匹配在任何收费请求前拒绝。
- 容器NVML宿主PID不能直接对应容器/proc。203曾无法从NSpid/fdinfo及平台接口取得可验证任务显存，应显示未知；裸机也须PID、启动时间与GPU UUID相符。整卡显存、系统mem_usage不代表任务用量，日志中的peak_gpu_allocated只表示框架峰值。其他用户仅读GPU进程元信息，不读日志。

证据：2026-09-30实际`v0.8.0/gui-live-verification.json`；2026-09-30至10-03实际`v0.8.1/platform-evidence.json`、`v0.8.2/container-memory-evidence.json`；2026-10-08在4090确认Python启动器另起真正的训练子进程，旧祖先筛选遮蔽训练，记录`rules-4090-development/live-before.json`、`live-after.json`。非train普遍发现及规则按钮联动为模拟验证；旧失败缓存无原始AI响应，不能推断模型返回了什么。

当前实现：`remote_probe.py`发现与采集，`training_config.py`配置，`training_connection.py`SSH连接，`training_service.py`调度，`training_tracker.py`状态；旧training.py已删除。回归：`test_v081.py`、`test_v0811.py`、`test_v083.py`、`test_v085.py`。

## 日志协议不可混用

| 实际日志族 | 需要保留的解释 | 原验证 |
| --- | --- | --- |
| DeepfakeBench旧training/train.py | range(start_epoch,nEpochs+1)，0..30共31轮；Epoch[1]为第2轮。Test Done!不代表全程完成，每个测试集保留自身epoch/step。 | 2026-09-30日志/源码实测；`test_training.py`的OOM、未知退出和重复打印模拟 |
| P03-T01 | TRAIN {...}、EVALUATED 分支 {...}，steps_per_arm累计，Epoch从0开始需偏移；EPOCH_END不等于完成。日志峰值显存与实时显存分开。 | 2026-10-03实际`v0.8.3/live-snapshot.json`，`test_v083.py` |
| Q10 | steps/steps_total为当前/总步数，Epoch从1开始；EPOCH_DONE arm epoch steps ... val {...}沿用相邻事件PID归属，不能套用P03偏移。 | 2026-10-07实际`v0.8.5/live-before.jsonl`、`live-after.json` |

Q10曾出现旧PID已退出、新PID在tmux继续写同一追加日志；不能把历史退出当作当前失败。原日志详情只展示关联训练日志，不混入joint_batch_trace.jsonl。DFDC历史49分钟无新增日志不直接判失败，默认120分钟无进展只是提醒核查；配置可改变提醒阈值。

当前默认解析与规则共用`training_events.py`。需要保持通用键值文本对损坏花括号注释的兜底，而专用JSON规则仍拒绝坏字典；v0.9.9已用离线样本和旧新差分核对，见`test_general_progress.py`、`test_training_rules.py`及`docs/重构验收记录.md`。

## 服务结果与视图边界

历史 Tk 界面在 v1.0.3 至 v1.2.0 期间各服务器共用垂直可拖动分区：SSH原始输出默认12行并随窗口伸展，下方卡片合并进程时间/tmux、轮次/规则状态以节约高度；不修改采样间隔、任务身份或日志解析。主题使用共享`theme.py`，布局或配色变化不能触发采样。2026-11-02隔离1000×800窗口实测SSH区域264像素、示例卡片242像素；不同字体/DPI按实际显示验证，勿把本机像素写成跨设备固定值。

解析与连接收尾在后台，服务及界面只接纳当前代次的整个tracker；下文 Tk 用例仅为历史证据，过时结果不能污染当前错误事实。停止只回收本服务拥有的连接；切页和原日志查看不增加采样。规则更新在收尾期间保留reparse_pending，连接释放后只做本地补解析。证据：2026-10-14/15离线test_training_service.py、test_training_window.py与[重构验收记录](../../../../docs/重构验收记录.md)，不表示本轮重新测量性能。

## 退出任务的增量日志

SSH 探针为每条已确认日志保留设备号、inode、长度及纳秒修改时间。仍在运行的任务、刚退出的任务以及同一文件的新内容继续采集；稳定历史用签名核对后只传元数据。桌面沿用原任务卡和已确认错误，规则更新使用本地保留的日志重解析。轮转替换后的文件独立核验身份，读取权限变化应显示为来源不可用。用 `test_training_service.py` 的历史任务用例覆盖身份、重解析与部分采样。

## 服务器连通性检查

默认 Electron 训练页通过同一 SSH 采样连接先取连通性结果，再读训练日志。两次自动检查至少间隔 60 秒。用户主动检查时复用活动连接，监控已停时只建立一次短时会话。切页、刷新快照和打开报告均只读缓存。关闭应用或停止采样要回收本实例的会话，过时检查结果按原代次丢弃。

保存网址和 HTTP 代理前校验 IDNA 域名，远端对旧请求返回可定位的域名错误。远端向 `internet_url` 发一次 HEAD。每台服务器可用 `internet_proxy` 指定远端 HTTP 代理，空值沿用默认网络。旧配置或旧请求缺少网址时沿用 GitHub 主页。改网址或代理时复用已有 SSH 会话，每次调度固定两项值。HTTPS 经代理先在原 socket 上取得 CONNECT 应答，再保持目标证书校验完成 HEAD。代理结果和目标结果分别回传，子进程在 5 秒总时限中途退出也保留已取得的代理证据。HTTP 目标使用绝对 URI 转发。历史报告保留原路由，界面只用与本轮相符的结果。验证见 `test_server_health.py`、`test_training_service.py` 和 `electron_smoke.cjs`。

NAS 使用当前服务器保存的 Linux 共享目录，打开目录后用文件描述符挂载 ID 校验实际 CIFS／SMB 或 NFS 文件系统。两项检查在独立子进程内并行运行。硬挂载 I/O 如尚未退出，同用户同路径的检查互斥。SSH 失败时两项都未测到。

2026-12-01 实测已登记的 4090 会话，CIFS 共享目录可读，GitHub 直连探测 5 秒超时。只启动了一次检查连接，训练采样计数为零。行为回归见 tests/test_server_health.py、tests/test_training_service.py、tests/test_v084.py，窗口和失败报告见 tests/electron_smoke.cjs 的截图验收。

## 固定标签与临时页面


1.0.1起，服务器常驻标签由`.ui/servers.yaml`的`pinned`控制，不按203-1、4090等名称或平台绑定硬编码。1.0.2起已有服务器点击固定立即保存，只提交已保存对象的pinned，不夹带表单中尚未保存的连接文字；失败恢复原勾选并提示。新服务器先保存连接；重开按保存值恢复，旧文件缺字段时仅在内存按True兼容原可见页，不自动改写个人文件。

未固定服务器仍在全局设置列表中，可“打开训练页”临时查看；这不改保存的固定值。收起页面和取消固定仅隐藏视图，不停止已运行监控、不新建SSH、不清空采样快照。仅更改pinned时跳过TrainingService.register，保留当前连接、active/busy、pending及规则身份；连接字段的修改仍走原待生效流程。

当前验证入口为 `test_training_pins.py`、`test_training_service.py`、`test_desktop_backend.py` 和 `electron_smoke.cjs`。监控中改连接时按当前采样来源展示，重启后收到新样本才允许自动生成规则。旧 `test_training_window.py` 仅对应 2026-10-31 的历史验证。

## SSH接入历史故障与回退线索

- 2026-10-03在203-1实际看到Exceeded MaxStartups、配置10:30:100、未认证连接11～12个、轮换用户名的失败登录约250～300次/分钟；训练继续、OOM=0。这支持新连接准入被拒，不能解释已认证VSCode此前25秒失联。只见127.0.0.1，不能据此封禁来源；需平台转发前证据。
- 该次授权后仅203-1配置`/etc/ssh/sshd_config.d/00-autodl-watcher-key-only.conf`：公钥认证、禁密码/交互认证、PermitRootLogin prohibit-password、LoginGraceTime 20、MaxAuthTries 3，MaxStartups不变。原记录先核验主机/公钥并设180秒限时回退，sshd -t/-T -C验证后SIGHUP，确认两个新连接和旧会话/训练仍在。
- 历史备份位置为`/root/.autodl-watcher-backups/ssh-20261003-v084/sshd_config.before`。需要回退时先获得当前相应操作授权，仅移除该专用配置并校验，再重载当前已核验监听进程；不要沿用历史PID。重建或平台覆盖后需重验，该配置未部署至4090或其他服务器。
- v0.8.4起同一个已认证OpenSSH进程按行采样；主调度失败按max(用户间隔,60/120/240/300秒退避)重试，不叠加线程重拨。60秒采样和15秒保活都不是重新登录。MaxStartups诊断需-v保留有限stderr，停止仅关本对象SSH。

证据：实际`ssh-203-20261003/诊断报告.md`、同目录login-timeline记录、`v0.8.4/ssh-hardening.json`；同日203/4090一连接三采样和20秒未认证释放实测；模拟回归`test_v084.py`。这些是历史部署/观察，当前可达性待验证，也不授予本次维护服务器配置的权限。
