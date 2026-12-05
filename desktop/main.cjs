const { app, BrowserWindow, clipboard, dialog, ipcMain, Menu, nativeTheme, net, protocol, session, shell } = require('electron')
const { spawn } = require('node:child_process')
const { startupDiagnostic, handleClose, waitForBackend } = require('./backend-lifecycle.cjs')
const { createInterface } = require('node:readline')
const { pathToFileURL } = require('node:url')
const path = require('node:path')

const metadata = require('./package.json')
const installed = app.isPackaged && metadata.autodlInstalled === true
const updated = process.argv.includes('--updated')
const installerRoot = path.join(__dirname, installed ? 'installer' : '../installer')
const { createUpdates } = require(path.join(installerRoot, 'update.cjs'))
const { installedProfile, recoverProfile } = require(path.join(installerRoot, 'installed-profile.cjs'))
const projectRoot = installed ? process.resourcesPath : path.dirname(__dirname)
let profile
let profileError
if (installed) {
  try { profile = installedProfile(app, metadata.autodlLocalUpdateTest === true, projectRoot, metadata.autodlLocalPreview === true) }
  catch (error) { profileError = error }
}
const dataRoot = path.resolve(profile?.root || process.env.AUTODL_APP_ROOT || projectRoot)
let setupPending = installed && !updated && (process.argv.includes('--autodl-open-setup') || profile?.setupPending())
const entry = 'autogpu://app/index.html'
const pythonIndex = process.argv.indexOf('--python')
const python = pythonIndex >= 0 ? process.argv[pythonIndex + 1] : process.env.AUTODL_PYTHON
const methods = new Set([
  'snapshot', 'preferences.save', 'servers.save', 'servers.pin', 'servers.delete', 'monitor.plan', 'monitor.start', 'monitor.stop', 'monitor.refresh',
  'login.start', 'login.finish', 'training.start', 'training.stop', 'training.check_health', 'training.log', 'network.snapshot',
  'ai.settings', 'ai.save', 'ai.save_key', 'ai.delete_key', 'ai.generate', 'ai.usage', 'telemetry.delete_password',
  'icon.settings', 'icon.import', 'icon.reset', 'icon.shortcut', 'shutdown',
])
const resources = new Set(['index.html', 'renderer.js', 'styles.css'])

app.setName(metadata.autodlLocalUpdateTest ? 'Auto算力与训练调度（更新验收）' : 'Auto算力与训练调度')
if (!profileError) app.setPath('userData', path.join(dataRoot, '.ui', 'electron'))
protocol.registerSchemesAsPrivileged([{ scheme: 'autogpu', privileges: {
  standard: true, secure: true, supportFetchAPI: true,
} }])

let window
let child
let serial = 0
let closing = false
let shutdown = false
let quitting = false
let selectedIcon = null
let selectedShortcut = null
let backendFailure = ''
let applicationVersion = ''
let updates
let updateTimers = []
const pending = new Map()

function titleBar(theme) {
  return theme === 'light'
    ? { color: '#ececec', symbolColor: '#242424', height: 44 }
    : { color: '#242424', symbolColor: '#dedede', height: 44 }
}

function popupMenu(name, position) {
  const navigate = page => emit('navigate', { page })
  const menus = {
    file: [
      { label: '全局设置', accelerator: 'CmdOrCtrl+,', click: () => navigate('settings') },
      { label: '打开资料目录', click: () => { void shell.openPath(dataRoot) } },
      { type: 'separator' },
      { label: '退出', accelerator: 'Alt+F4', click: () => window.close() },
    ],
    edit: [
      { label: '撤销', role: 'undo' }, { label: '重做', role: 'redo' }, { type: 'separator' },
      { label: '剪切', role: 'cut' }, { label: '复制', role: 'copy' }, { label: '粘贴', role: 'paste' },
      { type: 'separator' }, { label: '全选', role: 'selectAll' },
    ],
    view: [
      { label: 'AutoDL 平台', click: () => navigate('platform') },
      { label: '监控日志', click: () => navigate('logs') },
      { label: '网络连接详情', click: () => navigate('network') },
      { label: '切换深浅主题', click: () => emit('toggle-theme', {}) },
      { type: 'separator' },
      { label: '放大', role: 'zoomIn' }, { label: '缩小', role: 'zoomOut' },
      { label: '实际大小', role: 'resetZoom' }, { label: '全屏', role: 'togglefullscreen' },
    ],
    help: [
      { label: '检查更新', click: () => emit('check-update', {}) },
      { label: updates?.status().version ? '更新并重启到 ' + updates.status().version : '更新并重启',
        enabled: updates?.status().canInstall === true, click: () => emit('request-update', {}) },
      { type: 'separator' },
      { label: '使用说明', click: () => { void shell.openPath(path.join(projectRoot, 'docs', '使用说明.md')) } },
      { label: '关于 Auto算力与训练调度', click: () => {
        void dialog.showMessageBox(window, { type: 'info', title: '关于', message: 'Auto算力与训练调度',
          detail: '版本 ' + applicationVersion + '\nElectron界面 · Python监控后台' })
      } },
    ],
  }
  if (!Object.hasOwn(menus, name)) throw new Error('未知菜单。')
  const [width, height] = window.getContentSize()
  const x = Number.isFinite(position.x) ? Math.max(0, Math.min(width, Math.round(position.x))) : 12
  const y = Number.isFinite(position.y) ? Math.max(0, Math.min(height, Math.round(position.y))) : 44
  return new Promise(resolve => {
    const menu = Menu.buildFromTemplate(menus[name])
    menu.popup({ window, x, y, callback: () => resolve(true) })
  })
}

function emit(event, data) {
  if (window && !window.isDestroyed()) window.webContents.send('watcher:event', { event, data })
}

function failPending(error) {
  for (const request of pending.values()) request.reject(error)
  pending.clear()
}

function backend(method, params = {}) {
  if (!child || child.exitCode !== null || !child.stdin.writable) {
    return Promise.reject(new Error('Python桌面后台未运行，请检查所选Conda环境和启动输出。'))
  }
  return new Promise((resolve, reject) => {
    const id = ++serial
    pending.set(id, { resolve, reject })
    child.stdin.write(JSON.stringify({ id, method, params }) + '\n', error => {
      if (!error) return
      pending.delete(id)
      reject(error)
    })
  })
}

function startBackend() {
  const executable = installed ? path.join(projectRoot, 'backend', 'autodl-backend.exe') : python
  if (!executable || !path.isAbsolute(executable)) {
    throw new Error('请从项目Conda环境启动应用，或通过 --python 指定该项目解释器的完整路径。')
  }
  const environment = { ...process.env, AUTODL_APP_ROOT: dataRoot, AUTODL_DESKTOP_PID: String(process.pid),
    PYTHONUTF8: '1', PYTHONNOUSERSITE: '1' }
  if (process.argv.includes('--debug')) environment.AUTODL_DEBUG = '1'
  delete environment.PYTHONHOME
  delete environment.PYTHONPATH
  delete environment.AUTODL_SOURCE_OWNER
  if (installed) {
    for (const key of Object.keys(environment)) {
      if (/^(?:CONDA_.*|_CE_CONDA|_CE_M|VIRTUAL_ENV|SSL_CERT_FILE|REQUESTS_CA_BUNDLE|CURL_CA_BUNDLE|NODE_OPTIONS|ELECTRON_RUN_AS_NODE|PLAYWRIGHT_BROWSERS_PATH|PYTHONSTARTUP|PYTHONINSPECT)$/i.test(key)) delete environment[key]
    }
    environment.AUTODL_PROGRAM_RESOURCES = projectRoot
    environment.AUTODL_INSTALLED_EXE = process.execPath
    delete environment.AUTODL_PYTHON
    delete environment.AUTODL_LAUNCHER_EXE
  } else environment.PYTHONPATH = path.join(projectRoot, 'src')
  const processChild = spawn(executable, installed ? ['bridge'] : ['-s', '-u', '-m', 'autodl_watcher.desktop_backend'], {
    cwd: dataRoot, env: environment, windowsHide: true, stdio: ['pipe', 'pipe', 'pipe'],
  })
  child = processChild
  backendFailure = ''
  let ready = false
  let stderrTail = Buffer.alloc(0)
  child.stderr.on('data', chunk => {
    if (!ready) stderrTail = Buffer.concat([stderrTail, chunk.subarray(-2048)]).subarray(-2048)
  })
  child.stdin.on('error', () => {})
  child.on('error', error => {
    failPending(error)
    emit('backend.error', { message: '无法启动所选Python解释器，请检查项目环境。' })
  })
  child.on('close', code => {
    if (child !== processChild) return  // 更新恢复时，旧进程退出不能覆盖新后台状态。
    const detail = ready ? '' : startupDiagnostic(stderrTail)
    const message = backendFailure || 'Python桌面后台已退出（退出码 ' + code + '）。' + detail
    failPending(new Error(message))
    emit('backend.exit', { code, message })
  })
  createInterface({ input: child.stdout }).on('line', line => {
    let response
    try {
      response = JSON.parse(line)
      if (!response || typeof response !== 'object' ||
          (typeof response.event !== 'string' && !Number.isSafeInteger(response.id))) throw new Error('invalid envelope')
    } catch {
      // stdout是约定的JSONL通道，普通后台输出应由Python变成日志事件。
      failPending(new Error('Python后台返回了无效的桌面协议消息。'))
      emit('backend.error', { message: 'Python后台消息格式无效，请检查桌面桥接服务。' })
      return
    }
    if (response.event) {
      if (response.event === 'ready') {
        ready = true
        stderrTail = Buffer.alloc(0)
      }
      if (response.event === 'backend.error' && typeof response.data?.message === 'string') {
        backendFailure = response.data.message
        failPending(new Error(backendFailure))  // Python仅传递已脱敏的启动错误，保留可操作原因。
      }
      emit(response.event, response.data)
      return
    }
    const request = pending.get(response.id)
    if (!request) return
    pending.delete(response.id)
    if (response.error) request.reject(Object.assign(new Error(String(response.error)), { code: response.code }))
    else request.resolve(response.result)
  })
}

function checkSender(event) {
  if (!window || event.sender !== window.webContents || event.senderFrame !== window.webContents.mainFrame) {
    throw new Error('只接受应用主窗口操作。')
  }
  const url = new URL(event.senderFrame.url)
  if (url.protocol !== 'autogpu:' || url.hostname !== 'app' || url.pathname !== '/index.html') {
    throw new Error('界面来源无效。')
  }
}

function objectParams(value) {
  if (!value || typeof value !== 'object' || Array.isArray(value)) throw new Error('操作参数格式无效。')
}

async function requestClose() {
  if (closing || shutdown) return false
  closing = true
  const forUpdate = updates?.status().phase === 'restarting'
  emit('closing', { message: '正在停止采集并等待后台保存结果…' })
  try {
    const proc = child
    const clean = await waitForBackend(proc, () => backend('shutdown'), async error => {
      const choice = await dialog.showMessageBox(window, { type: 'warning', title: '后台仍在收尾',
        message: error.message, detail: '强制关闭可能中断设置或 AI 用量保存。本次更新需要正常退出后才能安装。',
        buttons: ['继续等待', '强制关闭'], defaultId: 0, cancelId: 0 })
      return choice.response === 1
    })
    if (!clean) {
      if (forUpdate) updates.cancelRestart('本次更新已取消。')
      shutdown = true
      window.destroy()
      app.quit()
      return false
    }
    shutdown = true
    if (forUpdate) {
      updates.installAfterClose()
      return true
    }
    window.destroy()
    app.quit()
    return true
  } catch (error) {
    if (forUpdate) {
      shutdown = closing = false
      updates.cancelRestart('安装包已下载，请完成当前操作后重试。')
      if (!window || window.isDestroyed()) return false
      quitting = false  // 已取消受拦截的退出，用户将继续使用当前窗口。
      if (child.exitCode !== null) await restoreBackend()
      emit('close.cancelled', { message: error.message })
      await dialog.showMessageBox(window, { type: 'warning', title: '暂不能安装更新', message: error.message })
      return false
    }
    if (child.exitCode !== null || !child.stdin.writable) {
      shutdown = true
      window.destroy()
      app.quit()
      return
    }
    closing = false
    quitting = false  // 关窗被拒绝，应用仍在运行，后续更新失败时可以恢复后台。
    emit('close.cancelled', { message: error.message })
    await dialog.showMessageBox(window, { type: 'warning', title: '关闭尚未完成', message: error.message })
    return false
  }
}

async function restoreBackend() {
  if (quitting || !window || window.isDestroyed()) return
  shutdown = closing = false
  try {
    startBackend()
    await backend('snapshot', { view: 'shell' })
    emit('close.cancelled', { message: '更新安装未启动，后台已恢复，可继续使用或重试。' })
  } catch (error) {
    emit('backend.error', { message: error.message })
  }
}

function desktopSnapshot(state) {
  if (installed) {
    state.app = { ...state.app, backend_version: state.app.version, version: app.getVersion() }
    state.installed = true
    state.setupPending = Boolean(setupPending)
  }
  return state
}

async function invoke(event, method, params) {
  checkSender(event)
  objectParams(params)
  if (method === 'desktop.update.status') return updates.status()
  if (method === 'desktop.update.check') return updates.check()
  if (method === 'desktop.update.install') return updates.updateAndRestart()
  if (method === 'desktop.setup.complete') {
    if (installed) profile.completeSetup()
    setupPending = false
    return true
  }
  if (method === 'desktop.confirmUnsaved') {
    const result = await dialog.showMessageBox(window, { type: 'question', title: '更新前保存设置',
      message: '当前设置尚未保存，请选择保存后更新或放弃本次编辑。',
      buttons: ['保存并继续', '放弃编辑并继续', '取消'], defaultId: 0, cancelId: 2, noLink: true })
    return result.response
  }
  if (method === 'desktop.confirm') {
    const result = await dialog.showMessageBox(window, {
      type: 'question', title: String(params.title || '确认操作'), message: String(params.message || ''),
      buttons: ['取消', '确认'], defaultId: 0, cancelId: 0, noLink: true,
    })
    return result.response === 1
  }
  if (method === 'desktop.copy') {
    clipboard.writeText(String(params.text || ''))
    return true
  }
  if (method === 'desktop.theme') {
    if (!['dark', 'light'].includes(params.theme)) throw new Error('主题参数无效。')
    nativeTheme.themeSource = params.theme
    window.setBackgroundColor(params.theme === 'light' ? '#fafafa' : '#1b1b1b')
    if (process.platform !== 'darwin') window.setTitleBarOverlay(titleBar(params.theme))
    return true
  }
  if (method === 'desktop.menu') return popupMenu(params.menu, params)
  if (method === 'desktop.openExternal') {
    const target = new URL(params.url)
    if (target.protocol !== 'https:') throw new Error('外部链接须使用HTTPS。')
    await shell.openExternal(target.href)
    return true
  }
  if (method === 'desktop.close') {
    window.close()
    return true
  }
  if (!methods.has(method)) throw new Error('未知的桌面操作。')
  if (method === 'icon.import') {
    if (!params.path || params.path !== selectedIcon) throw new Error('请通过应用文件对话框选择图标。')
    selectedIcon = null
  }
  if (method === 'icon.shortcut') {
    if (!params.path || params.path !== selectedShortcut) throw new Error('请通过应用另存对话框选择快捷方式位置。')
    selectedShortcut = null
  }
  const result = await backend(method, params)
  if (method === 'snapshot') return desktopSnapshot(result)
  if (process.platform !== 'darwin' && (method === 'icon.import' || method === 'icon.reset') && result?.path) window.setIcon(result.path)
  return result
}

async function chooseFile(event, options) {
  checkSender(event)
  objectParams(options)
  if (options.kind === 'shortcut') {
    const result = await dialog.showSaveDialog(window, { title: '另存启动快捷方式', defaultPath: 'Auto算力与训练调度.lnk',
      filters: [{ name: 'Windows快捷方式', extensions: ['lnk'] }] })
    selectedShortcut = result.canceled ? null : result.filePath
    return selectedShortcut
  }
  if (options.kind !== 'icon') throw new Error('请选择支持的文件类型。')
  const result = await dialog.showOpenDialog(window, { title: '选择应用图标', properties: ['openFile'],
    filters: [{ name: '应用图标', extensions: ['ico', 'png'] }] })
  selectedIcon = result.canceled ? null : result.filePaths[0]
  return selectedIcon
}

function revealWindow() {
  if (window.isMinimized()) window.restore()
  window.show()
  window.focus()
}

if (!app.requestSingleInstanceLock()) {
  // Electron 会把通知旧实例和资料锁错误都报告为 false。源码启动器分别核实窗口与失败。
  app.exit(!installed && process.env.AUTODL_SOURCE_OWNER === '1' ? 73 : 0)
} else {
  let activationPending = false
  app.on('second-instance', () => {
    if (!window) activationPending = true
    else if (!window.isDestroyed()) revealWindow()
  })
  app.whenReady().then(async () => {
    if (profileError?.code === 'AUTODL_PROFILE_MISSING') {
      const selected = await recoverProfile(profileError, dialog)
      if (selected) {
        const args = process.argv.slice(1)
        const old = args.indexOf('--autodl-data-root')
        if (old >= 0) args.splice(old, 2)
        // Electron 会话路径和单实例锁须在 ready 前设置，选定后从新资料根启动。
        app.relaunch({ args: [...args, '--autodl-data-root', selected] })
      }
      app.exit(0)
      return
    }
    if (profileError) throw profileError
    session.defaultSession.setSpellCheckerEnabled(false)
    // Chromium仍会初始化词典下载器，将它限定到本地404路径，避免访问默认CDN。
    session.defaultSession.setSpellCheckerDictionaryDownloadURL('autogpu://app/dictionaries/')
    protocol.handle('autogpu', request => {
      const url = new URL(request.url)
      const file = url.pathname.slice(1)
      if (url.hostname !== 'app' || !resources.has(file)) return new Response('', { status: 404 })
      return net.fetch(pathToFileURL(path.join(__dirname, file)).href)
    })
    session.defaultSession.setPermissionRequestHandler((_contents, _permission, callback) => callback(false))
    Menu.setApplicationMenu(null)
    app.setAppUserModelId(metadata.autodlLocalUpdateTest ? 'autodl.desktop.update-test' : 'autodl.desktop')
    startBackend()
    // 先显示正在启动的桌面；业务就绪后再应用已保存的主题、图标和资料选择。
    nativeTheme.themeSource = 'dark'
    window = new BrowserWindow({ title: 'Auto算力与训练调度', width: 1440, height: 900,
      minWidth: 860, minHeight: 660, icon: path.join(projectRoot, installed ? 'assets/app-icon.ico' : 'src/autodl_watcher/default.ico'),
      backgroundColor: '#1b1b1b',
      titleBarStyle: 'hidden', titleBarOverlay: titleBar('dark'),
      show: true,
      // 禁用Chromium拼写检查，避免为模型ID、日志和代码输入自动下载英语词典。
      webPreferences: { preload: path.join(__dirname, 'preload.cjs'), contextIsolation: true, sandbox: true, nodeIntegration: false,
        spellcheck: false },
    })
    if (activationPending) revealWindow()
    if (process.env.AUTODL_SOURCE_OWNER === '1') console.info('[启动] Electron PID %d · 窗口已创建 +%dms', process.pid, Math.round(process.uptime() * 1000))
    const updater = installed && metadata.autodlLocalPreview !== true && process.platform === 'win32'
      ? require('electron-updater').autoUpdater : null
    if (updater) {
      const { configureFeed } = require(path.join(installerRoot, 'signed-feed.cjs'))
      configureFeed(updater, { ...require('electron-updater/out/providers/Provider'),
        CancellationToken: require('builder-util-runtime').CancellationToken },
        () => require('node:fs').readFileSync(path.join(projectRoot, 'update-public.pem'), 'utf8'),
        metadata.autodlLocalUpdateTest ? metadata.autodlTestFeed : undefined)
    }
    updates = createUpdates(updater, {
      notify: value => emit('update', value),
      requestClose: () => {
        if (closing || shutdown) return false
        void requestClose()
        return true
      },
      restoreBackend,
      unavailableMessage: installed ? '本地验收安装包使用手动覆盖升级，公开更新将在正式签名发布后启用。' : undefined,
    })
    if (updater) {
      updateTimers = [setTimeout(() => void updates.check(), 10000), setInterval(() => void updates.check(), 6 * 60 * 60 * 1000)]
    }
    ipcMain.handle('watcher:invoke', invoke)
    ipcMain.handle('watcher:chooseFile', chooseFile)
    window.webContents.setWindowOpenHandler(() => ({ action: 'deny' }))
    window.webContents.on('will-navigate', event => event.preventDefault())
    window.on('close', event => handleClose(event, child, closing, shutdown, requestClose))
    await Promise.all([window.loadURL(entry), backend('snapshot', { view: 'shell' }).then(raw => {
      if (shutdown || window.isDestroyed()) return
      const state = desktopSnapshot(raw)
      if (installed) profile.saveSelection()
      applicationVersion = state.app.version
      const theme = state.theme === 'light' ? 'light' : 'dark'
      nativeTheme.themeSource = theme
      window.setBackgroundColor(theme === 'light' ? '#fafafa' : '#1b1b1b')
      if (process.platform !== 'darwin') {
        window.setTitleBarOverlay(titleBar(theme))
        if (state.icon?.path) window.setIcon(state.icon.path)
      }
      if (process.env.AUTODL_SOURCE_OWNER === '1') console.info('[启动] Electron PID %d · 后台已就绪 +%dms', process.pid, Math.round(process.uptime() * 1000))
    })])
    if (!window.isDestroyed() && !window.isMinimized() && !window.isVisible()) window.show()
  }).catch(error => {
    if (shutdown || (quitting && window?.isDestroyed())) return
    child?.stdin.end()
    if (child && child.exitCode === null) child.kill()
    dialog.showErrorBox('Auto算力与训练调度启动失败', error.message)
    app.exit(1)
  })
  app.on('before-quit', () => { quitting = true })
  app.on('window-all-closed', () => app.quit())
  app.on('will-quit', () => { for (const timer of updateTimers) clearTimeout(timer) })
}
