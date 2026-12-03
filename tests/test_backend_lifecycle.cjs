const assert = require('node:assert/strict')
const { EventEmitter } = require('node:events')
const { test } = require('node:test')
const { handleClose, waitForBackend, startupDiagnostic } = require('../desktop/backend-lifecycle.cjs')

function child() {
  const proc = new EventEmitter()
  proc.exitCode = null
  proc.stdin = { writable: true, end() { this.writable = false } }
  proc.kill = () => { proc.killed = true }
  return proc
}

test('重复关窗不能在 stdin 已结束、实际进程仍存活时销毁窗口', () => {
  const proc = child()
  let requests = 0, prevented = 0
  const event = { preventDefault() { prevented++ } }
  const request = () => { requests++ }
  handleClose(event, proc, false, false, request)
  proc.stdin.end()
  handleClose(event, proc, true, false, request)
  handleClose(event, proc, false, true, request)
  assert.deepEqual([requests, prevented], [1, 2])
})

test('看门狗继续等待同一次已确认写盘的退出，退出码单独核对', async () => {
  const proc = child()
  let requests = 0
  const clean = await waitForBackend(proc, async () => { requests++; return { closed: true } }, async reason => {
    assert.equal(reason.code, 'WATCHDOG')
    assert.equal(proc.stdin.writable, false)
    proc.exitCode = 0
    proc.emit('close', 0)
    return false
  }, 12)
  assert.equal(clean, true)
  assert.equal(requests, 1)
  assert.equal(proc.listenerCount('close'), 0)
})

test('后台回报时限后可以重试，强制选择只结束该后台并返回未正常退出', async () => {
  const proc = child()
  let requests = 0
  const clean = await waitForBackend(proc, async () => {
    if (++requests === 1) throw Object.assign(new Error('资料写入中'), { code: 'TIMEOUT' })
    return new Promise(() => {})
  }, async reason => reason.code === 'WATCHDOG', 12)
  assert.equal(clean, false)
  assert.equal(requests, 2)
  assert.equal(proc.killed, true)
  assert.equal(proc.listenerCount('close'), 0)
})

test('启动诊断只返回异常类型或模块名', () => {
  const raw = "Authorization: Bearer fixture-secret\nhttps://private.invalid/?token=fixture\n"
  assert.equal(startupDiagnostic(Buffer.from(raw)), '')
  assert.equal(startupDiagnostic(Buffer.from(raw + "ModuleNotFoundError: No module named 'PIL'")), '缺少 Python 模块 PIL')
  assert.equal(startupDiagnostic(Buffer.from(raw + 'ImportError: DLL load failed while importing _imaging: private')),
    '无法加载本地 DLL（_imaging）')
})
