// 用本机合成平台和Telemetry贯通安装版发现worker、Playwright及GPU解析。
const assert = require('node:assert/strict')
const fs = require('node:fs/promises')
const http = require('node:http')
const path = require('node:path')
const support = require('./installed_test_support.cjs')
support.ensureWebSocket()

async function run() {
  assert.ok(process.argv[2], '请传入已打包或安装的主程序路径')
  const executable = path.resolve(process.argv[2])
  const requests = []
  const server = http.createServer((request, response) => {
    requests.push(request.method + ' ' + request.url)
    const pathname = new URL(request.url, 'http://127.0.0.1').pathname
    if (request.method === 'GET' && pathname.startsWith('/console/')) {
      const instance = pathname.includes('/instance')
      const endpoint = instance ? '/api/v2/instance/list' : '/api/v2/machine/list'
      const payload = instance ? { tenant_uuid: 'fixture-tenant', page_index: 1, page_size: 10 } : {}
      response.writeHead(200, { 'Content-Type': 'text/html' })
      response.end('<script>fetch(' + JSON.stringify(endpoint) + ',{method:"POST",headers:{"Content-Type":"application/json","Authorization":"fixture-token"},body:JSON.stringify(' + JSON.stringify(payload) + ')});</script>')
      return
    }
    let value
    if (pathname === '/api/v2/machine/list') value = { code: 'Success', data: { list: ['autodl-998-1', 'autodl-999-1']
      .map(machine_name => ({ machine_name, gpu: { idle: 1, total: 2 } })) } }
    else if (pathname === '/api/v2/instance/list') value = { code: 'Success', data: { list: [], result_total: 0 } }
    else if (pathname === '/telemetry') value = { items: ['gpu-998', 'gpu-999'].map((host, index) => ({
      host, host_status: 'online', gpu_index: 0, name: 'fixture-gpu', util_gpu: index ? 67 : 21,
      mem_used_mb: 8192, mem_total_mb: 32768, received_at: new Date().toISOString() })) }
    else { response.writeHead(404).end(); return }
    response.writeHead(200, { 'Content-Type': 'application/json' })
    response.end(JSON.stringify(value))
  })
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve))
  const address = 'http://127.0.0.1:' + server.address().port
  await fs.mkdir(support.stage, { recursive: true })
  const profile = await fs.mkdtemp(path.join(support.stage, 'platform-profile-'))
  await support.prepareProfile(profile)
  let config = await fs.readFile(path.join(profile, 'config.yaml'), 'utf8')
  config = config.replaceAll('https://private.autodl.com', address)
    .replace('endpoint: ""', 'endpoint: "' + address + '/telemetry"')
  await fs.writeFile(path.join(profile, 'config.yaml'), config)
  let application
  let lastSnapshot
  try {
    application = await support.openInstalled(executable, profile, ['--updated'])
    await application.evaluate("window.watcher.invoke('monitor.refresh')")
    const result = await support.wait(async () => {
      const snapshot = await application.evaluate("window.watcher.invoke('snapshot')")
      lastSnapshot = snapshot
      if (!snapshot.worker.running && snapshot.session.status !== 'valid') throw new Error(JSON.stringify(snapshot.logs))
      return !snapshot.worker.running && snapshot.platform.hosts[0]?.rows.length ? snapshot : null
    }, '随包平台发现未产生GPU数据', 90000)
    assert.equal(result.session.status, 'valid')
    const host = result.platform.hosts.find(item => item.entry === 'autodl-999-1')
    assert.equal(host.rows[0].util_pct, 67)
    assert.equal(host.rows[0].memory_pct, 25)
    const requestCount = requests.length
    const readTime = await application.evaluate("(async()=>{const t=performance.now();await window.watcher.invoke('snapshot',{view:'platform',filters:{entry:'autodl-999-1',gpu_index:0}});return performance.now()-t})()")
    const countRows = () => application.evaluate("document.querySelectorAll('.gpu-link').length")
    await support.wait(async () => await countRows() === 2, '两台服务器的 GPU 0 未显示')
    const paintTime = await application.evaluate(`(async()=>{
      const filter=document.querySelector('#filter-host'), start=performance.now()
      filter.value='autodl-999-1'; filter.dispatchEvent(new Event('change',{bubbles:true}))
      while (document.querySelectorAll('.gpu-link').length!==1 && performance.now()-start<5000) await new Promise(requestAnimationFrame)
      await new Promise(requestAnimationFrame)
      return performance.now()-start
    })()`)
    await support.wait(async () => await countRows() === 1, '主机筛选未生效')
    await application.evaluate("document.querySelector('#filter-gpu').value='0';document.querySelector('#filter-gpu').dispatchEvent(new Event('change',{bubbles:true}))")
    await support.wait(() => application.evaluate("!state.refreshing && document.querySelector('#filter-gpu').value==='0'"), 'GPU 0 筛选未保留')
    await application.evaluate("document.querySelector('.gpu-link').click()")
    assert.equal(await application.evaluate("document.querySelector('#dialog-title').textContent"), 'autodl-999-1 · GPU #0')
    assert.match(await application.evaluate("document.querySelector('#dialog-content').innerText"), /67%/)
    await application.evaluate("document.querySelector('#dialog-close').click();document.querySelector('#logs-nav').click()")
    await support.wait(() => application.evaluate("!!document.querySelector('.full-logs')"), '独立日志页面未打开')
    await application.evaluate("document.querySelector('[data-page=platform]').click()")
    await support.wait(() => application.evaluate("document.querySelector('#filter-host')?.value==='autodl-999-1' && document.querySelector('#filter-gpu')?.value==='0'"), '返回后筛选丢失')
    assert.equal(await countRows(), 1)
    assert.equal(requests.length, requestCount, '查看详情或日志触发了额外业务采集')
    console.log(`两主机同编号GPU定位与返回通过。页面快照IPC ${readTime.toFixed(1)} ms，筛选到下一绘制帧 ${paintTime.toFixed(1)} ms。`)
    assert.equal(result.servers[0].status.active, false)
    assert.ok(requests.some(value => value.startsWith('GET /telemetry')))
    await application.close()
    console.log('安装版真实发现worker、Playwright随包驱动、本机平台API及GPU数据到达通过。')
    console.log('本机请求 ' + requests.join(', '))
  } catch (error) {
    console.error(JSON.stringify({ worker: lastSnapshot?.worker, session: lastSnapshot?.session,
      logs: lastSnapshot?.logs, requests }, null, 2))
    throw error
  } finally {
    if (application?.child.exitCode === null) await application.close()
    server.closeAllConnections()
    await new Promise(resolve => server.close(resolve))
  }
}
run().catch(error => { console.error(error); process.exitCode = 1 })
