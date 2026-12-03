const fs = require('node:fs')
const { createHash } = require('node:crypto')

async function verifiedFile(path, expected) {
  if (!path) return false
  try {
    const stat = await fs.promises.stat(path)
    if (!stat.isFile() || stat.size !== expected.size) return false
    const hash = createHash('sha512')
    for await (const chunk of fs.createReadStream(path)) hash.update(chunk)
    return hash.digest('base64') === expected.sha512
  } catch (error) {
    if (error.code === 'ENOENT') return false
    throw error
  }
}

function createUpdates(updater, { notify, requestClose, restoreBackend, unavailableMessage } = {}) {
  let state = {
    phase: updater ? 'idle' : 'unavailable',
    version: '',
    percent: null,
    canInstall: false,
    message: updater ? '可检查是否有新版本。' : unavailableMessage || '源码版请通过仓库更新。自动更新适用于安装版。',
  }
  let downloaded = null
  let expected
  let clearPending = Promise.resolve()
  let handedOff = false
  const status = () => state
  const set = (phase, message, details = {}) => {
    state = { ...state, phase, message, percent: null, ...details }
    notify(state)
    return state
  }
  const busy = () => ['checking', 'downloading', 'restarting'].includes(state.phase)
  const failed = (error, message, details) => {
    console.warn('桌面更新失败：', error.code || error.message)
    return set('error', message, details)
  }
  const failInstall = error => {
    if (!handedOff) return
    handedOff = false
    downloaded = null
    // electron-updater 会在同一进程内复用旧文件。失败时同时丢弃其 pending 缓存。
    clearPending = Promise.resolve(updater.downloadedUpdateHelper?.clear()).catch(error => error)
    failed(error, '未能启动更新安装。可以稍后重试。', { canInstall: true })
    restoreBackend()
  }

  if (updater) {
    // 发布源和校验配置由安装包内的 app-update.yml 提供。
    updater.autoDownload = false
    updater.autoInstallOnAppQuit = false
    updater.allowPrerelease = false
    updater.allowDowngrade = false
    updater.on('error', failInstall) // 检查、下载的异常由各自的 Promise 处理。
    updater.on('download-progress', progress => {
      if (state.phase !== 'downloading' || !Number.isFinite(progress.percent)) return
      const percent = Math.min(100, Math.max(0, progress.percent))
      set('downloading', percent === 100 ? '下载完成，正在校验安装包…' : '正在下载安装包。', { percent })
    })
  }

  async function check() {
    if (!updater || busy()) return state
    const previousVersion = state.version
    set('checking', '正在检查公开发布版本…', { version: '', canInstall: false })
    try {
      const result = await updater.checkForUpdates()
      const next = result?.updateInfo?.version
      if (!result) return set('error', '当前安装版未启用更新检查。', { version: '' })
      if (result?.isUpdateAvailable && next && !next.split('+')[0].includes('-')) {
        const file = result.updateInfo.files?.[0]
        if (!Number.isSafeInteger(file?.size) || file.size <= 0 || !file.sha512) throw new Error('更新清单缺少安装包大小或摘要')
        if (downloaded && previousVersion === next && expected?.sha512 === file.sha512 && expected.size === file.size) {
          return set('ready', '安装包已下载，可以更新并重启。', { version: next, canInstall: true })
        }
        downloaded = null
        expected = file
        return set('available', '发现可用的正式版。', { version: next, canInstall: true })
      }
      downloaded = null
      expected = undefined
      return set('current', '当前已是最新正式版。', { version: '' })
    } catch (error) {
      const messages = {
        ERR_AUTODL_MANIFEST: '更新清单验证失败，请等待发布者修复后重试。',
        ERR_UPDATER_LATEST_VERSION_NOT_FOUND: '暂未找到可更新的公开发布版本。',
        ERR_UPDATER_NO_PUBLISHED_VERSIONS: '暂未找到可更新的公开发布版本。',
        ERR_UPDATER_CHANNEL_FILE_NOT_FOUND: '公开发布暂时缺少更新清单。',
        ENOENT: '该安装版缺少更新配置。',
      }
      const message = messages[error.code] || '检查更新失败。请稍后重试。'
      return failed(error, message, { version: '' })
    }
  }

  async function updateAndRestart() {
    if (!updater || !state.canInstall || busy()) return state
    set('downloading', '正在校验或下载安装包…', { canInstall: false })
    try {
      const clearError = await clearPending
      if (clearError) throw clearError
      if (!(await verifiedFile(downloaded, expected))) {
        if (downloaded) await updater.downloadedUpdateHelper?.clear()
        downloaded = null
        const [path] = await updater.downloadUpdate() // 更新器继续负责发布者签名核对。
        if (!(await verifiedFile(path, expected))) {
          await updater.downloadedUpdateHelper?.clear()
          throw new Error('安装包大小或摘要与已验签的清单不符')
        }
        downloaded = path
      }
    } catch (error) {
      downloaded = null
      clearPending = Promise.resolve()
      return failed(error, '下载或校验失败。可以稍后重试。', { canInstall: true })
    }
    set('restarting', '校验已完成，正在准备安全退出并安装…', { canInstall: false })
    if (!requestClose()) cancelRestart('安装包已下载。请在当前操作完成后重试。')
    return state
  }

  function cancelRestart(message = '安装包已下载。可以继续使用，稍后再更新。') {
    if (state.phase === 'restarting' && !handedOff) set('ready', message, { canInstall: true })
  }

  function installAfterClose() {
    if (!downloaded || state.phase !== 'restarting' || handedOff) return
    handedOff = true
    try {
      // 更新后由 NSIS 的 per-user 安装段在同一用户上下文重开应用。
      updater.quitAndInstall(true, false)
    } catch (error) {
      failInstall(error)
    }
  }
  return { status, check, updateAndRestart, cancelRestart, installAfterClose }
}

module.exports = { createUpdates }
