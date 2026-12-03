const assert = require('node:assert/strict')
const { EventEmitter } = require('node:events')
const { test } = require('node:test')
const fs = require('node:fs')
const os = require('node:os')
const path = require('node:path')
const { createHash } = require('node:crypto')
const { createUpdates } = require('../installer/update.cjs')

function fixture(t, version) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'autodl-update-cache-'))
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }))
  const payload = Buffer.from(version)
  const file = path.join(dir, 'fixture.exe')
  fs.writeFileSync(file, payload)
  return { file, payload, info: { version, files: [{ size: payload.length, sha512: createHash('sha512').update(payload).digest('base64') }] } }
}

function setup(t, version = '1.0.6') {
  const cache = fixture(t, version)
  const updater = new EventEmitter()
  updater.checkForUpdates = async () => ({ isUpdateAvailable: true, updateInfo: cache.info })
  const effects = []
  let downloaded
  updater.downloadUpdate = () => new Promise((resolve, reject) => {
    effects.push('download')
    downloaded = { resolve: () => resolve([cache.file]), reject }
  })
  updater.quitAndInstall = (...args) => effects.push(['install', ...args])
  const manager = createUpdates(updater, {
    notify: () => {},
    requestClose: () => { effects.push('close'); return true },
    restoreBackend: () => effects.push('restore'),
  })
  return { updater, effects, manager, cache, downloaded: () => downloaded }
}

test('发现正式版后等待用户下载，校验结束后才请求安全关闭', async t => {
  const { updater, effects, manager, downloaded } = setup(t)
  assert.equal(updater.autoDownload, false)
  assert.equal(updater.autoInstallOnAppQuit, false)
  assert.equal(updater.allowPrerelease, false)
  assert.equal(updater.allowDowngrade, false)
  assert.equal((await manager.check()).version, '1.0.6')
  assert.deepEqual(effects, [])
  const request = manager.updateAndRestart()
  await new Promise(resolve => setImmediate(resolve))
  updater.emit('download-progress', { percent: 100 })
  assert.deepEqual(effects, ['download'])
  assert.match(manager.status().message, /校验/)
  await manager.updateAndRestart()
  downloaded().resolve()
  await request
  assert.deepEqual(effects, ['download', 'close'])
  // 取消关窗后保留验证过的下载，下一次确认可继续安装。
  manager.cancelRestart()
  manager.installAfterClose()
  assert.equal(manager.status().phase, 'ready')
  assert.deepEqual(effects, ['download', 'close'])
  await manager.updateAndRestart()
  manager.installAfterClose()
  assert.deepEqual(effects, ['download', 'close', 'close', ['install', true, false]])
  updater.emit('error', new Error('模拟安装器启动失败'))
  assert.equal(manager.status().canInstall, true)
  assert.equal(effects.at(-1), 'restore')
  const retry = manager.updateAndRestart()
  await new Promise(resolve => setImmediate(resolve))
  assert.equal(effects.at(-1), 'download')
  downloaded().resolve()
  await retry
})

test('下载校验失败不停止应用或启动安装程序', async t => {
  const { effects, manager, downloaded } = setup(t)
  await manager.check()
  const request = manager.updateAndRestart()
  await new Promise(resolve => setImmediate(resolve))
  downloaded().reject(new Error('模拟校验失败'))
  assert.equal((await request).phase, 'error')
  manager.installAfterClose()
  assert.deepEqual(effects, ['download'])
})

test('源码版禁用更新，预发布不成为可用更新', async t => {
  const { manager, effects } = setup(t, '1.0.6-beta.1')
  assert.equal((await manager.check()).canInstall, false)
  assert.equal(manager.status().version, '')
  await manager.updateAndRestart()
  assert.deepEqual(effects, [])
  const local = createUpdates(null, {})
  assert.equal((await local.check()).phase, 'unavailable')
})

test('不能安全关闭时保留下载结果，重试确认后才启动安装', async t => {
  const cache = fixture(t, '1.2.1')
  const updater = new EventEmitter()
  updater.checkForUpdates = async () => ({ isUpdateAvailable: true, updateInfo: cache.info })
  let downloads = 0
  let installs = 0
  let canClose = false
  updater.downloadUpdate = async () => { downloads += 1; return [cache.file] }
  updater.quitAndInstall = () => { installs += 1 }
  const manager = createUpdates(updater, { notify: () => {}, requestClose: () => canClose, restoreBackend: () => {} })
  await manager.check()
  await manager.updateAndRestart()
  assert.equal(manager.status().phase, 'ready')
  manager.installAfterClose()
  assert.equal(installs, 0)
  canClose = true
  await manager.updateAndRestart()
  manager.installAfterClose()
  assert.equal(downloads, 1)
  assert.equal(installs, 1)
})

test('缓存被替换或缺失均重下，准备安装后仍能发现新热修', async t => {
  const { updater, manager, cache, effects } = setup(t)
  const newer = fixture(t, '1.3.1')
  let next = cache
  let downloads = 0
  updater.downloadedUpdateHelper = { clear: async () => { effects.push('clear') } }
  updater.downloadUpdate = async () => { downloads++; fs.writeFileSync(next.file, next.payload); return [next.file] }
  await manager.check()
  for (const change of [() => {}, () => fs.writeFileSync(cache.file, Buffer.alloc(cache.payload.length)), () => fs.unlinkSync(cache.file)]) {
    change()
    assert.equal((await manager.updateAndRestart()).phase, 'restarting')
    manager.cancelRestart()
    assert.equal((await manager.check()).phase, 'ready')
  }
  assert.equal(downloads, 3)
  next = newer
  updater.checkForUpdates = async () => ({ isUpdateAvailable: true, updateInfo: newer.info })
  assert.equal((await manager.check()).version, '1.3.1')
  await manager.updateAndRestart()
  assert.equal(downloads, 4)
})
