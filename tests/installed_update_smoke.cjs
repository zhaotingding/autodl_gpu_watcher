// 对已安装的独立测试产品执行一次真实回环更新，读回原规则和Token账本。
const assert = require('node:assert/strict')
const fs = require('node:fs')
const fsp = require('node:fs/promises')
const http = require('node:http')
const path = require('node:path')
const { Transform } = require('node:stream')
const { execFileSync } = require('node:child_process')
const support = require('./installed_test_support.cjs')
support.ensureWebSocket()

async function run() {
  const [programArgument, feedArgument] = process.argv.slice(2)
  assert.ok(programArgument && feedArgument, '用法 node tests/installed_update_smoke.cjs <测试安装EXE> <新版构建目录>')
  const executable = await fsp.realpath(path.resolve(programArgument))
  assert.equal(path.basename(executable), 'autodl-update-test.exe')
  const feed = support.checkedTestPath(feedArgument)
  const configuration = await fsp.readFile(path.join(path.dirname(executable), 'resources', 'app-update.yml'), 'utf8')
  const address = /^url:\s*['"]?(http:\/\/127\.0\.0\.1:\d+\/)['"]?\s*$/m.exec(configuration)?.[1]
  assert.ok(address && /^provider:\s*generic\s*$/m.test(configuration), '只允许本机隔离更新源')
  const latest = await fsp.readFile(path.join(feed, 'latest.yml'), 'utf8')
  const signature = await fsp.readFile(path.join(feed, 'latest.yml.sig'), 'utf8')
  const version = /^version:\s*['"]?(\d+\.\d+\.\d+)['"]?\s*$/m.exec(latest)?.[1]
  const asset = 'autodl-update-test-' + version + '-x64.exe'
  assert.ok(version && latest.includes(asset))
  await fsp.access(path.join(feed, asset))
  await fsp.mkdir(support.stage, { recursive: true })
  const profile = await fsp.mkdtemp(path.join(support.stage, 'update-profile-'))
  const fixture = await support.prepareUpgradeProfile(profile)
  const hashes = () => Promise.all(fixture.files.map(name => support.hash(path.join(profile, name))))
  const before = await hashes()
  // 使用独立测试产品的真实选择文件，避免重开时丢失只对旧进程设置的 LOCALAPPDATA。
  const selection = path.join(process.env.LOCALAPPDATA, 'autodl-watcher-update-test', 'profile-path.yaml')
  assert.ok(!fs.existsSync(selection), '已有独立测试资料选择，请先核对其归属')
  const requests = []
  let fault = 'offline'
  const server = http.createServer(async (request, response) => {
    const pathname = new URL(request.url, address).pathname
    requests.push(pathname)
    if (fault === 'offline') { response.destroy(); return }
    const name = pathname.split('/').at(-1)
    const channel = new URL('latest/download/' + name, address).pathname
    const tagged = new URL('download/v' + version + '/' + name, address).pathname
    if (!(pathname === channel && ['latest.yml', 'latest.yml.sig'].includes(name)) &&
        !(pathname === tagged && [asset, asset + '.blockmap'].includes(name))) { response.writeHead(404).end(); return }
    const file = path.join(feed, name)
    const info = await fsp.stat(file).catch(error => {
      if (error.code === 'ENOENT') return null
      throw error
    })
    if (!info) { response.writeHead(404).end(); return }
    if (name === 'latest.yml.sig' && fault === 'signature') {
      response.writeHead(200, { 'Cache-Control': 'no-store' }).end((signature[0] === 'A' ? 'B' : 'A') + signature.slice(1))
      return
    }
    response.writeHead(200, { 'Content-Length': info.size, 'Cache-Control': 'no-store', 'Content-Type': name.endsWith('.yml') ? 'text/yaml' : 'application/octet-stream' })
    if (request.method === 'HEAD') response.end()
    else if (name === asset && fault === 'asset') {
      // 清单仍是有效签名，仅改动实际安装包的第一个字节。
      let first = true
      fs.createReadStream(file).pipe(new Transform({ transform(chunk, _, done) {
        if (first) { chunk[0] ^= 1; first = false }
        done(null, chunk)
      } })).pipe(response)
    }
    else fs.createReadStream(file).on('error', error => response.destroy(error)).pipe(response)
  })
  await new Promise((resolve, reject) => {
    server.once('error', reject)
    server.listen(Number(new URL(address).port), '127.0.0.1', resolve)
  })
  let application
  let credentialWritten = false
  try {
    application = await support.openInstalled(executable, profile, ['--updated'], { updateHandoff: true })
    assert.equal(JSON.parse(await fsp.readFile(selection, 'utf8')), profile)
    const initial = await application.evaluate("window.watcher.invoke('snapshot')")
    assert.equal(initial.preferences.live, true)
    assert.equal(initial.worker.running, false)
    assert.equal(initial.ai.settings.auto_generate, true)
    assert.equal(initial.ai.has_key, false)
    const target = JSON.stringify(fixture.baseURL)
    await application.evaluate("window.watcher.invoke('ai.save_key',{base_url:" + target + ",key:'synthetic-install-test'})")
    credentialWritten = true
    assert.notEqual(initial.app.version, version)
    await support.wait(() => application.evaluate("window.watcher.invoke('desktop.update.status').then(s=>s.phase==='error')"), '断网未报告更新错误', 45000)
    assert.equal((await application.evaluate("window.watcher.invoke('snapshot')")).app.version, initial.app.version)
    fault = 'signature'
    const invalid = await application.evaluate("window.watcher.invoke('desktop.update.check')")
    assert.equal(invalid.canInstall, false)
    assert.match(invalid.message, /清单验证失败/)
    fault = 'asset'
    assert.equal((await application.evaluate("window.watcher.invoke('desktop.update.check')")).phase, 'available')
    assert.ok(!requests.some(route => route.endsWith('.exe')), '用户点击前开始下载了安装包')
    assert.equal(await application.evaluate("!document.querySelector('#app-menu-help .update-dot').hidden"), true)
    await application.evaluate("window.watcher.invoke('desktop.update.check')")
    // 打开与帮助菜单共用的更新对话框，再通过实际按钮开始下载。
    await application.evaluate("checkUpdates()")
    await support.wait(() => application.evaluate("document.querySelector('#update-dialog')?.open && !!document.querySelector('#update-install')"), '更新对话框未显示')
    await application.evaluate("document.querySelector('#update-install').click()")
    await support.wait(() => application.evaluate("window.watcher.invoke('desktop.update.status').then(s=>s.phase==='error')"), '摘要错误未拒绝安装', 180000)
    assert.equal(application.child.exitCode, null, '摘要错误关闭了旧应用')
    assert.equal((await application.evaluate("window.watcher.invoke('snapshot')")).app.version, initial.app.version)
    console.log('断网、错误清单签名和损坏安装包均保留了旧版窗口与后台。')
    fault = ''
    await application.evaluate("checkUpdates()")
    await application.evaluate("document.querySelector('#update-install').click()")
    await support.wait(() => application.child.exitCode === 0, '旧版未在更新前正常退出', 240000)
    const info = await support.wait(() => {
      const raw = execFileSync(path.join(process.env.SystemRoot, 'System32/WindowsPowerShell/v1.0/powershell.exe'),
        ['-NoProfile', '-NonInteractive', '-Command', [
          '[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false)',
          '$item=Get-Item -LiteralPath $env:AUTODL_VERIFY_EXE -ErrorAction SilentlyContinue',
          '$running=@(Get-Process -Name autodl-update-test -ErrorAction SilentlyContinue | Where-Object {$_.Path -eq $env:AUTODL_VERIFY_EXE -and $_.MainWindowHandle -ne 0} | Select-Object -ExpandProperty Id)',
          `$profiles=@(Get-CimInstance Win32_Process -Filter "Name = 'autodl-update-test.exe'" | Where-Object {$_.ParentProcessId -in $running -and $_.CommandLine -match '--type=renderer'} | ForEach-Object {if ($_.CommandLine -match '--user-data-dir=(?:"([^"]+)"|(\\S+))') {if ($Matches[1]) {$Matches[1]} else {$Matches[2]}}})`,
          '[pscustomobject]@{version=$item.VersionInfo.ProductVersion;running=$running;profiles=$profiles} | ConvertTo-Json -Compress',
        ].join('\n')], { encoding: 'utf8', windowsHide: true, env: { ...process.env, AUTODL_VERIFY_EXE: executable } })
      const result = JSON.parse(raw)
      result.version = /^(\d+\.\d+\.\d+)(?:\.0)?$/.exec(result.version)?.[1] || ''
      return result.version === version && result.running.length && result.profiles.length ? result : null
    }, '新版本未从原程序位置重新打开', 180000)
    assert.ok(info.profiles.some(value => path.normalize(value) === path.normalize(path.join(profile, '.ui', 'electron'))),
      '自动重开未沿用实际资料根，不能用后续显式参数重开代替此验收')
    assert.ok(requests.includes(new URL('download/v' + version + '/' + asset, address).pathname), '未使用签名版本的标签下载')
    application.socket.close()
    // 旧实例调试端口不会传给新版，先正常关闭更新重开的该安装实例，再以调试参数读回原资料。
    execFileSync(path.join(process.env.SystemRoot, 'System32/WindowsPowerShell/v1.0/powershell.exe'),
      ['-NoProfile', '-NonInteractive', '-Command', '$p=Get-Process -Id $env:AUTODL_VERIFY_PID; [void]$p.CloseMainWindow(); $p.WaitForExit(30000)'],
      { encoding: 'utf8', windowsHide: true, env: { ...process.env, AUTODL_VERIFY_PID: String(info.running[0]) } })
    // 再次启动也不显式指定资料根，读回真正由选择文件恢复的配置和账本。
    application = await support.openInstalled(executable, profile, ['--updated'], { updateHandoff: true, restore: true })
    const afterState = await application.evaluate("window.watcher.invoke('snapshot')")
    assert.equal(afterState.app.version, version)
    assert.equal(path.normalize(afterState.app.root), path.normalize(profile))
    assert.equal(afterState.preferences.user, 'installer-fixture')
    assert.equal(afterState.servers[0].name, '安装验收服务器')
    assert.equal(afterState.worker.running, false)
    assert.ok(afterState.servers.every(server => !server.status.active && server.status.attempts === 0))
    assert.equal(afterState.preferences.live, true)
    assert.equal(afterState.preferences.convert_no_gpu, true)
    assert.equal(afterState.ai.settings.auto_generate, true)
    assert.equal(afterState.ai.has_key, true)
    assert.equal(afterState.ai.settings.base_url, fixture.baseURL)
    const savedRules = JSON.parse(await fsp.readFile(path.join(afterState.app.root, '.ui/training_rules.yaml'), 'utf8'))
    assert.equal(savedRules[fixture.ruleId].profile.name, '上次已验证的训练轮次')
    const ledger = await application.evaluate("window.watcher.invoke('ai.usage')")
    assert.ok(ledger.summary.includes('fixture-model'))
    await application.evaluate("window.watcher.invoke('ai.delete_key',{base_url:" + target + "})")
    assert.equal((await application.evaluate("window.watcher.invoke('ai.settings')")).has_key, false)
    credentialWritten = false
    await application.close()
    const after = await hashes()
    assert.deepEqual(after, before)
    console.log('真实双版本更新通过 ' + initial.app.version + ' → ' + version + '，先提示后下载、自动安装重开、资料与账本读回。')
    console.log('更新源请求 ' + requests.join(', '))
    console.log('已读回自选资料根、旧开关、历史账本和同用户凭据，核对 ' + fixture.files.length + ' 项文件：' + profile)
  } finally {
    try {
      if (application?.child.exitCode === null && application.socket.readyState === WebSocket.OPEN) await application.close()
    } finally {
      application?.socket.close()
      server.closeAllConnections()
      await new Promise(resolve => server.close(resolve))
      if (fs.existsSync(selection) && JSON.parse(await fsp.readFile(selection, 'utf8')) === profile) {
        await fsp.unlink(selection)
      }
      if (credentialWritten) {
        // 测试窗口异常退出时也只移除本次创建的随机测试地址的凭据。
        execFileSync(path.join(process.env.SystemRoot, 'System32/cmdkey.exe'),
          ['/delete:autodl-watcher/llm/' + fixture.baseURL], {windowsHide:true, stdio:'ignore'})
      }
    }
  }
}
run().catch(error => { console.error(error); process.exitCode = 1 })
