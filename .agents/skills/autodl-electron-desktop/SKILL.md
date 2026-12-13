---
name: autodl-electron-desktop
description: 维护本项目默认 Electron 页面、主进程与 preload、Python 桌面桥接和关闭生命周期时使用；主题、安装交付及平台／训练／AI业务分别按对应技能处理。
---

# Electron桌面与Python后台

自 v1.3.0 起只提供 Electron 桌面。分别验证源码窗口、轻量启动器和安装版。

1. 先确定当前是源码、轻量 EXE 或安装版。定位`desktop/main.cjs`、`preload.cjs`、`renderer.js`与`desktop_backend.py`。源码将所选Conda解释器传给后台；安装版运行随包`autodl-backend.exe`，目录与更新读[Windows交付](../autodl-windows-build/SKILL.md)。
2. 渲染层负责展示交互，主进程负责窗口及受控系统操作，Python后台复用TrainingService、AIService和既有worker。普通快照刷新只读内存，平台／SSH采样仍由业务服务按间隔调度；网络页本机读表有独立入口。
   2026-11-23 起桌面按可见页面请求快照，平台在同一采样上先按入口／GPU 编号筛选再分页，训练页仅传选中服务器的可见卡片，展开时再取历史。原日志走显式详情入口。实时日志按序号增量读取并锚定阅读行。覆盖重复 GPU 编号、筛选返回和切页期间的旧响应，使用 `test_desktop_backend.py`、`electron_smoke.cjs` 和 `installed_platform_smoke.cjs`。
   训练表和网络表按局部更新。测试拖动后的高度时用 `offsetHeight` 核对外高，再比较刷新前后的 `clientHeight`，以兼容 Windows 常驻滚动条。隐藏窗口降频，设置快照只投影内存中的公开字段。删除服务器时由后台核对确认范围，并拦截采样、连接收尾、原日志读取和 AI 请求；验证取消、写入失败、删除成功后的磁盘与页面状态。
3. 标准输入输出使用JSONL业务消息，普通打印进入诊断流。进程身份、退出等待和错误反馈由实际父子关系管理；不能按Python／SSH名称全机终止。窗口退出沿用业务收尾，不能把关窗当成远端训练已停或AI已免计费。
   平台会话、主机和 GPU 的到达事件只刷新本地快照。平台页使用紧凑操作栏和分区滚动。资源表与日志独立更新，日志按序号追加、保留阅读行。验收用满表与多行日志，在 1280×720 首屏检查至少四行完整日志，再检查折叠、筛选、切页和深浅主题。
   v1.3.1 将只读请求与变更操作分开调度。关闭时先等已受理的写入、任务启停及规则请求交接，再释放本实例 SSH、结算已知用量并等待读取结束。超时可继续等或强制关闭，更新只在正常退出后安装。覆盖重复关窗、后台超时、无效 JSONL 和启动诊断脱敏的测试为 `test_backend_lifecycle.cjs` 与 `test_desktop_backend.py`。
4. 保留contextIsolation、sandbox、CSP及业务方法白名单。preload不暴露Node、任意命令或文件接口；日志作为文本展示，文件导入使用实际原生选择结果授权范围。
5. 个人资料沿用当前资料根下的`.ui/`、`runtime/`、`config.local.yaml`与Windows凭据；密钥不返回界面快照，保存设置不覆盖未知键。主题问题读[主题技能](../autodl-ui-theme/SKILL.md)；AI发送与真实电源操作保留各自确认语义。
6. 受影响入口用`test_desktop_backend.py`与`tests/electron_smoke.cjs`核对，再实际打开对应窗口验证调用、持久化、失败反馈、缩放与退出。源码、轻量EXE和安装版分别选择入口；用隔离资料，不默认连接真实SSH／平台或发收费请求。

## 兼容与历史验证

历史版本的 Tk 验证只作为历史证据。当前窗口行为使用 Electron 回归验证。

2026-11-15在Electron45.3.2观察到初始化拼写词典可能联网，当前主进程关闭会话拼写并将下载器指向本地拒绝路径；当时隔离窗口HTTP请求为0。该证据不保证未来版本或已配置业务零网络。

同日记录625项Python回归及实际Electron、源码、旧EXE隔离入口；`--source-entry`和`--launcher`区分后两者，测试复制EXE并显式解除测试junction再清理。这些是历史范围，本次文档校准未重跑。后续安装版证据与缺口见[安装参考](../autodl-windows-build/references/installer.md)，使用命令见[开发与协作](../../../docs/开发与协作.md)。
