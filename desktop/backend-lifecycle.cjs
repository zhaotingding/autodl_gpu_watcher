// 管理本应用持有的后台进程及关闭请求。窗口与更新器决定下一步界面动作。
function startupDiagnostic(tail) {
  const text = tail.toString('utf8')
  const missing = text.match(/ModuleNotFoundError: No module named ['"]([\w.]{1,100})['"]/)
  if (missing) return '缺少 Python 模块 ' + missing[1]
  const dll = text.match(/DLL load failed(?: while importing ([\w.]{1,100}))?/i)
  if (dll) return '无法加载本地 DLL' + (dll[1] ? '（' + dll[1] + '）' : '')
  return text.match(/^(ImportError|OSError|PermissionError|FileNotFoundError|RuntimeError|SyntaxError):/m)?.[1] || ''
}

function handleClose(event, proc, closing, shutdown, requestClose) {
  if (shutdown) return
  // stdin 可以先于退出码关闭。在途收尾期间，重复点击关窗仍由第一次请求处理。
  if (closing) { event.preventDefault(); return }
  if (!proc || proc.exitCode !== null || !proc.stdin.writable) return
  event.preventDefault()
  void requestClose()
}

async function waitForBackend(proc, requestShutdown, confirmForce, watchdogMs = 18000) {
  let onExit
  const exited = new Promise(resolve => {
    onExit = resolve
    if (proc.exitCode !== null) resolve(proc.exitCode)
    else proc.once('close', onExit)
  })
  let attempt
  try {
    for (;;) {
      // 保留在途的 RPC；只有后台明确回复本次超时，才重新询问收尾状态。
      attempt ??= requestShutdown().then(async result => {
        if (!result?.closed) throw new Error('后台尚未确认资料已保存。')
        proc.stdin.end()
        if (await exited !== 0) throw new Error('Python 后台未正常退出。')
      })
      let timer
      try {
        await Promise.race([attempt, new Promise((_, reject) => {
          timer = setTimeout(() => reject(Object.assign(new Error('后台长时间未完成关闭'), { code: 'WATCHDOG' })), watchdogMs)
        })])
        return true
      } catch (error) {
        if (error.code !== 'TIMEOUT' && error.code !== 'WATCHDOG') throw error
        if (error.code === 'TIMEOUT') attempt = null
        if (await confirmForce(error)) {
          proc.stdin.end()
          if (proc.exitCode === null) proc.kill()
          return false
        }
      } finally { clearTimeout(timer) }
    }
  } finally { proc.removeListener('close', onExit) }
}

module.exports = { startupDiagnostic, handleClose, waitForBackend }
