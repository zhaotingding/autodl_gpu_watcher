// 在隔离资料根启动实际Electron和Python桥接，所有业务操作均为本地配置及只读快照。
const assert = require('node:assert/strict')
const fs = require('node:fs/promises')
const os = require('node:os')
const path = require('node:path')
const { spawn, spawnSync } = require('node:child_process')

const root = path.resolve(__dirname, '..')
const desktop = path.join(root, 'desktop')
const runtime = path.join(desktop, 'node_modules', 'electron', 'dist',
  process.platform === 'win32' ? 'autodl-watcher-desktop.exe' : 'electron')

// 旧系统Node缺少WebSocket时，仅测试驱动使用本项目Electron内置Node。
if (typeof WebSocket === 'undefined') {
  const result = spawnSync(runtime, [__filename, ...process.argv.slice(2)], {
    env: { ...process.env, ELECTRON_RUN_AS_NODE: '1' }, stdio: 'inherit', windowsHide: true,
  })
  if (result.error) throw result.error
  process.exit(result.status ?? 1)
}

const pause = ms => new Promise(resolve => setTimeout(resolve, ms))
async function beforeTimeout(promise, milliseconds, message) {
  let timer
  try {
    await Promise.race([promise, new Promise((_, reject) => {
      timer = setTimeout(() => reject(new Error(message)), milliseconds)
    })])
  } finally { clearTimeout(timer) }
}
async function wait(check, message, attempts = 160) {
  for (let i = 0; i < attempts; i++) {
    const result = await check()
    if (result) return result
    await pause(150)
  }
  throw new Error(typeof message === 'function' ? message() : message)
}

async function run() {
  const python = process.env.AUTODL_PYTHON || (process.env.CONDA_PREFIX && path.join(process.env.CONDA_PREFIX,
    process.platform === 'win32' ? 'python.exe' : 'bin/python'))
  assert.ok(python && path.isAbsolute(python), '请通过项目Conda环境运行本测试，或明确设置AUTODL_PYTHON。')
  // Python 入口会展开 Windows 临时目录的短文件名，测试也按物理目录核对资料归属。
  const isolated = await fs.realpath(await fs.mkdtemp(path.join(os.tmpdir(), 'autogpu-electron-')))
  const stagedLauncher = process.argv.includes('--staged-launcher')
  const launcherMode = stagedLauncher || process.argv.includes('--launcher')
  const sourceMode = process.argv.includes('--source-entry')
  assert.ok(!(launcherMode && sourceMode), '请选择一种启动入口验收。')
  const junctions = []
  let executable = runtime
  const networkLog = path.join(isolated, 'chromium-network.json')
  const debugArguments = ['--remote-debugging-address=127.0.0.1', '--remote-debugging-port=0', '--log-net-log=' + networkLog]
  let argumentsList = [desktop, ...debugArguments]
  if (sourceMode) {
    executable = python
    argumentsList = ['-s', '-m', 'autodl_watcher', ...debugArguments]
  }
  if (launcherMode) {
    assert.equal(process.platform, 'win32', '轻量EXE入口验收仅适用Windows。')
    executable = path.join(isolated, 'AutoDLWatcher.exe')
    const launcherRoot = stagedLauncher ? path.join(root, '.tools', 'build', 'launcher') : root
    await fs.copyFile(path.join(launcherRoot, 'AutoDLWatcher.exe'), executable)
    for (const name of ['src', 'tools', 'desktop']) {
      const junction = path.join(isolated, name)
      await fs.symlink(path.join(root, name), junction, 'junction')
      junctions.push({ path: junction, target: path.join(root, name) })
    }
    const environment = process.env.CONDA_DEFAULT_ENV || 'auto-gpu'
    argumentsList = environment === 'auto-gpu' ? debugArguments : ['--env', environment, ...debugArguments]
  }
  await fs.mkdir(path.join(isolated, '.ui'))
  await fs.writeFile(path.join(isolated, '.ui/ai.yaml'), 'base_url: https://fixture.invalid/v1\nmodel: fixture-model\nauto_generate: false\n')
  await fs.writeFile(path.join(isolated, '.ui', 'preferences.yaml'),
    'ui:\n  theme: dark\nuser: "测试用户"\npoll: "120"\nlive: false\ncustom_preserved: kept\n')
  const env = { ...process.env, AUTODL_APP_ROOT: isolated, AUTODL_PYTHON: python,
    PYTHONUTF8: '1', PYTHONNOUSERSITE: '1', PYTHONPATH: path.join(root, 'src') }
  delete env.ELECTRON_RUN_AS_NODE
  delete env.PYTHONHOME
  if (launcherMode) {
    // 轻量启动器交接后立即退出；Windows -Wait 让测试等到这次启动的整棵进程树释放工作目录。
    env.AUTODL_TEST_LAUNCHER = executable
    env.AUTODL_TEST_ARGS = argumentsList.map(arg => '"' + arg + '"').join(' ')
    executable = path.join(process.env.SystemRoot, 'System32', 'WindowsPowerShell', 'v1.0', 'powershell.exe')
    argumentsList = ['-NoProfile', '-NonInteractive', '-Command',
      "$ErrorActionPreference='Stop'; $p=Start-Process -FilePath $env:AUTODL_TEST_LAUNCHER -ArgumentList $env:AUTODL_TEST_ARGS -WorkingDirectory $env:AUTODL_APP_ROOT -Wait -PassThru; exit $p.ExitCode"]
  }
  // 两次 EXE 启动在第一个窗口可见前发起；哪一份先取得同资料目录的启动权都应成立。
  const launches = Array.from({ length:launcherMode ? 2 : 1 }, () => spawn(executable, argumentsList, {
    cwd: root, env, windowsHide: launcherMode, stdio: ['ignore', 'ignore', 'pipe'],
  }))
  let diagnostic = ''
  for (const proc of launches) proc.stderr.setEncoding('utf8').on('data', value => { diagnostic = (diagnostic + value).slice(-3000) })
  const exited = Promise.all(launches.map(proc => new Promise(resolve => proc.once('exit', resolve))))
  let socket
  let evaluate
  let send
  let windowClosed
  let succeeded = false
  try {
    const port = await wait(async () => {
      if (launches.every(proc => proc.exitCode !== null)) {
        throw new Error('桌面入口启动失败：' + diagnostic)
      }
      const value = await fs.readFile(path.join(isolated, '.ui', 'electron', 'DevToolsActivePort'), 'utf8').catch(() => '')
      return value.split('\n')[0].trim()
    }, () => '未取得本机Electron调试端口。' + diagnostic, launcherMode ? 800 : 160) // 冷启动还包括轻量EXE和Conda环境检查。
    const page = await wait(async () => {
      const pages = await (await fetch('http://127.0.0.1:' + port + '/json/list')).json()
      return pages.find(item => item.url === 'autogpu://app/index.html')
    }, 'Electron界面未加载：' + diagnostic)
    socket = new WebSocket(page.webSocketDebuggerUrl)
    windowClosed = new Promise(resolve => socket.addEventListener('close', resolve, { once: true }))
    await new Promise((resolve, reject) => {
      socket.addEventListener('open', resolve, { once: true })
      socket.addEventListener('error', reject, { once: true })
    })
    let serial = 0
    const pending = new Map()
    socket.addEventListener('message', event => {
      const response = JSON.parse(event.data)
      const request = pending.get(response.id)
      if (request) {
        pending.delete(response.id)
        clearTimeout(request.timer)
        request.resolve(response)
      }
    })
    socket.addEventListener('close', () => {
      for (const request of pending.values()) {
        clearTimeout(request.timer)
        request.reject(new Error('Electron调试连接已关闭。'))
      }
      pending.clear()
    })
    send = (method, params = {}) => new Promise((resolve, reject) => {
      const id = ++serial
      const timer = setTimeout(() => {
        pending.delete(id)
        reject(new Error('Electron验收调用超时 ' + method))
      }, 15000)
      pending.set(id, { resolve, reject, timer })
      socket.send(JSON.stringify({ id, method, params }))
    })
    evaluate = async expression => {
      const response = await send('Runtime.evaluate', { expression, awaitPromise: true, returnByValue: true })
      assert.ok(!response.error, JSON.stringify(response.error))
      if (response.result.exceptionDetails) {
        throw new Error(response.result.result.description || response.result.exceptionDetails.text)
      }
      return response.result.result.value
    }
    await wait(() => evaluate("typeof window.watcher?.invoke === 'function' && !!document.body?.innerText.includes('Auto')"), '桌面界面与preload未就绪。')
    assert.equal(await evaluate('typeof require'), 'undefined')
    assert.equal(await evaluate('typeof process'), 'undefined')
    let state = await evaluate("window.watcher.invoke('snapshot')")
    assert.equal(state.theme, 'dark')
    assert.equal(state.worker.running, false)
    assert.deepEqual(state.servers, [])
    assert.ok(state.app.version)
    assert.equal(path.normalize(state.app.python), path.normalize(python))
    assert.equal(path.normalize(state.app.root), path.normalize(isolated))

    // 核对客户区中的标题栏、菜单和原生控制区几何，避免仅靠保存主题判断显示正确。
    const chromeLayout = async theme => {
      const layout = await evaluate(`(() => {
        const header = document.querySelector('.app-titlebar')
        const menus = [...document.querySelectorAll('.titlebar-menu')]
        const bounds = header.getBoundingClientRect()
        const controls = navigator.windowControlsOverlay
        const area = controls?.getTitlebarAreaRect()
        return {height:bounds.height, top:bounds.top, background:getComputedStyle(document.body).backgroundColor,
          header:getComputedStyle(header).backgroundColor, drag:getComputedStyle(header).webkitAppRegion,
          menus:menus.map(item=>({text:item.textContent.trim(),right:item.getBoundingClientRect().right,
            drag:getComputedStyle(item).webkitAppRegion})), overlay:!!controls?.visible,
          availableRight:area ? area.x+area.width : null, sidebarTop:document.querySelector('.sidebar').getBoundingClientRect().top}
      })()`)
      assert.equal(layout.height, 44, JSON.stringify(layout))
      assert.equal(layout.top, 0)
      assert.equal(layout.sidebarTop, 44)
      assert.equal(layout.drag, 'drag')
      assert.deepEqual(layout.menus.map(item => item.text), ['文件', '编辑', '视图', '帮助'])
      assert.ok(layout.menus.every(item => item.drag === 'no-drag'))
      assert.equal(layout.background, theme === 'dark' ? 'rgb(27, 27, 27)' : 'rgb(250, 250, 250)')
      assert.equal(layout.header, theme === 'dark' ? 'rgb(36, 36, 36)' : 'rgb(236, 236, 236)')
      if (process.platform === 'win32') {
        assert.equal(layout.overlay, true, '原生窗口控制未叠加到主题标题栏。')
        assert.ok(layout.menus.every(item => item.right < layout.availableRight), JSON.stringify(layout))
      }
    }
    await chromeLayout('dark')
    let chromePid
    const captureChrome = (filename, cancelMenu = false) => {
      const result = spawnSync(python, ['-s', path.join(__dirname, 'electron_window_capture.py'), String(chromePid),
        path.join(isolated, filename), ...(cancelMenu ? ['--cancel-menu'] : [])], {env, encoding:'utf8', windowsHide:true})
      assert.equal(result.status, 0, result.stderr || result.stdout)
      return JSON.parse(result.stdout.trim())
    }
    if (process.platform === 'win32') {
      const connections = await evaluate("window.watcher.invoke('network.snapshot')")
      chromePid = connections.entries.find(item => item.state === 'LISTEN' && item.local_port === Number(port))?.pid
      assert.ok(chromePid, '未能从本实例系统连接表确认测试窗口PID。')
      const colors = captureChrome('window-dark.png')
      assert.deepEqual(colors.header_pixel.slice(0, 3), [36, 36, 36], JSON.stringify(colors))
      assert.deepEqual(colors.controls_pixel.slice(0, 3), [36, 36, 36], JSON.stringify(colors))
      if (launcherMode) {
        const again = spawnSync(python, ['-s', path.join(__dirname, 'electron_window_capture.py'), String(chromePid),
          path.join(isolated, 'window-dark.png'), '--verify-relaunch'], { env, encoding: 'utf8', windowsHide: true })
        assert.equal(again.status, 0, again.stderr || again.stdout)
        assert.deepEqual(JSON.parse(again.stdout), { restored: true, pid: chromePid })
        assert.equal(await evaluate("window.watcher.invoke('snapshot',{view:'shell'}).then(s=>s.app.root)"), isolated)
      }
      await evaluate("document.querySelector('#app-menu-file').click()")
      await wait(() => evaluate("document.querySelector('#app-menu-file').getAttribute('aria-expanded')==='true'"), '文件菜单未响应点击。')
      await pause(150)
      captureChrome('window-file-menu.png', true)
      await wait(() => evaluate("document.querySelector('#app-menu-file').getAttribute('aria-expanded')==='false'"), '文件菜单取消后未恢复按钮状态。')
    }

    // 从实际设置控件走保存链路，再读取Python状态及磁盘YAML。
    await evaluate("document.querySelector('#settings-nav').click()")
    await wait(() => evaluate("!!document.querySelector('#monitor-form')"), '监控设置未打开。')
    if (process.platform === 'win32') {
      await evaluate("(() => { const input=document.querySelector('#monitor-user'); input.focus(); input.setSelectionRange(0,input.value.length); const button=document.querySelector('#app-menu-edit'); button.dispatchEvent(new MouseEvent('mousedown',{bubbles:true,cancelable:true})); button.click(); })()")
      await wait(() => evaluate("document.querySelector('#app-menu-edit').getAttribute('aria-expanded')==='true'"), '编辑菜单未响应点击。')
      await pause(150)
      captureChrome('window-edit-menu.png', true)
      await wait(() => evaluate("document.querySelector('#app-menu-edit').getAttribute('aria-expanded')==='false'"), '编辑菜单取消后未恢复按钮状态。')
      assert.equal(await evaluate("document.activeElement.id"), 'monitor-user', '打开编辑菜单丢失了原输入框焦点。')
    }
    await evaluate("(() => { const theme=document.querySelector('#theme-choice'); theme.value='light'; theme.dispatchEvent(new Event('change',{bubbles:true})); })()")
    await wait(() => evaluate("window.watcher.invoke('snapshot').then(s=>s.theme==='light' && document.documentElement.dataset.theme==='light')"), '主题控件未保存并应用浅色。')
    await chromeLayout('light')
    if (process.platform === 'win32') {
      const colors = captureChrome('window-light.png')
      assert.deepEqual(colors.header_pixel.slice(0, 3), [236, 236, 236], JSON.stringify(colors))
      assert.deepEqual(colors.controls_pixel.slice(0, 3), [236, 236, 236], JSON.stringify(colors))
    }
    await evaluate("(() => { document.querySelector('#monitor-user').value='界面验收用户'; document.querySelector('#monitor-form').requestSubmit(); })()")
    await wait(() => evaluate("window.watcher.invoke('snapshot').then(s=>s.preferences.user==='界面验收用户')"), '监控设置表单未保存。')
    state = await evaluate("window.watcher.invoke('snapshot')")
    assert.equal(state.theme, 'light')
    assert.match(await fs.readFile(path.join(isolated, '.ui', 'preferences.yaml'), 'utf8'), /custom_preserved: kept/)
    assert.match(await fs.readFile(path.join(isolated, '.ui', 'preferences.yaml'), 'utf8'), /theme: light/)
    await evaluate("const u=document.querySelector('#monitor-user');u.value='跨页草稿';u.dispatchEvent(new Event('input',{bubbles:true}))")
    await evaluate("const search=document.querySelector('#settings-search');search.focus();search.value='SSH';search.dispatchEvent(new Event('input',{bubbles:true}))")
    await wait(() => evaluate("!!document.querySelector('#server-form') && document.querySelector('[data-settings=servers]').getAttribute('aria-selected')==='true'"), '检索没有切换到首个匹配设置页')
    assert.equal(await evaluate("document.activeElement===search"),true)
    await evaluate("search.value='没有这个关键词';search.dispatchEvent(new Event('input',{bubbles:true}))")
    assert.match(await evaluate("document.querySelector('#settings-content').textContent"),/没有匹配的设置/)
    await evaluate("search.value='';search.dispatchEvent(new Event('input',{bubbles:true}))")
    await evaluate("document.querySelector('[data-settings=servers]').click()")
    await wait(() => evaluate("!!document.querySelector('#server-form')"), '服务器设置未打开。')
    assert.equal(await evaluate("document.querySelector('#server-internet-url').value"), 'https://github.com/')
    assert.equal(await evaluate("document.querySelector('#server-internet-proxy').value"), '')
    await evaluate("(() => { document.querySelector('#server-name').value='隔离服务器'; document.querySelector('#server-alias').value='example-fixture'; document.querySelector('#server-internet-url').value='https://pypi.org/'; document.querySelector('#server-internet-proxy').value='http://127.0.0.1:47890'; document.querySelector('#server-nas-path').value='/mnt/fixture'; document.querySelector('#server-pinned').checked=true; document.querySelector('#server-form').requestSubmit(); })()")
    await wait(() => evaluate("window.watcher.invoke('snapshot').then(s=>s.servers.length===1 && s.servers[0].pinned)"), '服务器表单未保存。')
    const server = (await evaluate("window.watcher.invoke('snapshot')")).servers[0]
    assert.ok(server.id)
    assert.equal(server.nas_path, '/mnt/fixture')
    assert.equal(server.internet_url, 'https://pypi.org/')
    assert.equal(server.internet_proxy, 'http://127.0.0.1:47890')
    assert.match(await fs.readFile(path.join(isolated, '.ui/servers.yaml'), 'utf8'), /internet_url: https:\/\/pypi\.org\//)
    state = await evaluate("window.watcher.invoke('snapshot')")
    assert.equal(state.servers.length, 1)
    assert.equal(state.servers[0].pinned, true)
    assert.equal(state.servers[0].status.active, false)
    await wait(() => evaluate(`!!document.querySelector('[data-page="server:${server.id}"]')`), '固定的服务器未出现在导航。')
    await evaluate(`document.querySelector('[data-page="server:${server.id}"]').click()`)
    await wait(() => evaluate("!!document.querySelector('[data-action=training-start]')"), '独立训练页面未打开。')
    // 退役旧窗口后，直接核对当前渲染器的时间、显存来源与原始 epoch 标注。
    const cardViews = await evaluate(`(() => {
      const sample = {alive:true, started_at:100, last_alive_at:176561,
        progress:{epoch:1,raw_epoch:0,peak_memory_bytes:16532455424}}
      return [taskCard(sample,{id:'fixture'}),taskCard({...sample,gpu_memory_mb:4096},{id:'fixture'}),
        taskCard({...sample,alive:false,gpu_memory_mb:4096},{id:'fixture'}),
        elapsed(100,undefined),metrics({metrics:{learning_rate:2e-6}})]
    })()`)
    assert.match(cardViews[0], /日志显存峰值 15.4 GiB/)
    assert.match(cardViews[0], /2天 01:01:01/)
    assert.match(cardViews[0], /Epoch 1（日志 0）/)
    assert.match(cardViews[1], /显存 4 GiB/)
    assert.match(cardViews[2], /显存 —（已退出）/)
    assert.equal(cardViews[3], '—')
    assert.match(cardViews[4], /0.000002/)
    assert.match(await evaluate("document.querySelector('[data-health=nas]').textContent"), /待检查/)
    assert.equal(await evaluate("document.querySelector('[data-health=internet] .health-target').textContent"), 'https://pypi.org/')
    assert.equal(await evaluate("document.querySelector('[data-health=proxy] .health-target').textContent"), server.internet_proxy)
    assert.equal(await evaluate("document.querySelector('[data-action=training-health-report]').disabled"), true)
    const trainingView = await evaluate(`(() => {
      const server=structuredClone(selectedServer())
      server.snapshot={gpus:Array.from({length:40},(_,index)=>({index,memory_total:32768,util:index})),
        cards:['one','two'].map(key=>({key,alive:true,pid:1,progress:{phase:'unknown'},preview:'sample'}))}
      server.status.active=true
      server.status.last_sample_at=null
      renderTraining(server)
      const waiting=document.querySelector('#training-summary').textContent.includes('上一次监控')
      server.status.last_sample_at=Date.now()/1000
      renderTraining(server)
      const updated=!document.querySelector('#training-summary').textContent.includes('上一次监控')
      const pane=document.querySelector('.training-output'), interval=document.querySelector('#training-interval')
      pane.style.height='300px';pane.style.overflowX='scroll'
      pane.scrollTop=90;interval.focus();interval.value='137'
      // Windows 常驻滚动条占用内容高度，分别核对设定的外高和刷新前后的可视区。
      const beforeHeight=pane.clientHeight
      server.snapshot.gpus[0].util=93;renderTraining(server)
      const stable=[pane===document.querySelector('.training-output'),pane.scrollTop,
        {outer:pane.offsetHeight,before:beforeHeight,after:pane.clientHeight},interval===document.activeElement,interval.value]
      const second=document.querySelector('[data-task-key=two]')
      server.snapshot.cards[0].status='新进度';renderTraining(server)
      const sameCard=second===document.querySelector('[data-task-key=two]')
      second.querySelector('[data-action=training-log]').focus()
      server.snapshot.cards[1].status='已采样';renderTraining(server)
      return [...stable,sameCard && document.activeElement.dataset.task==='two',waiting,updated]
    })()`)
    const height = trainingView[2]
    assert.equal(height.outer, 300, '用户设置的面板高度被重置')
    assert.ok(height.before > 0 && height.after === height.before, '训练面板刷新改变了可视区 '+JSON.stringify(height))
    assert.ok(trainingView[0] && trainingView[1]===90 && trainingView[3] && trainingView[4]==='137' && trainingView[5], '训练快照刷新丢失阅读状态 '+JSON.stringify(trainingView))
    assert.deepEqual(trainingView.slice(6), [true,true], 'SSH 重启后的缓存标记没有随新样本更新')
    // 只替换日志读取与收费请求。实际点击预览窗口的选择、重读和确认控件。
    const ruleDialog = await evaluate(`(async () => {
      const originalCall=call, originalConfirm=confirmAction
      const card={key:'boot:4:5',pid:4,name:'日志选择测试',alive:true,log_path:'/a.log',
        log_sources:[{path:'/a.log'},{path:'/b.log'}]}
      const reads=[], requests=[], prompts=[]
      let fail=true, approve=false
      const flush=()=>new Promise(resolve=>setTimeout(resolve,0))
      try {
        call=async (method, params)=>{
          if (method==='training.log') {
            reads.push(params.log_path)
            if (params.log_path==='/b.log' && fail) throw new Error('模拟读取失败')
            return {full:true,path:params.log_path,text:'content '+params.log_path,size:14,
              card:{log_identity:'file-'+params.log_path}}
          }
          if (method==='ai.settings') return {settings:{base_url:'https://fixture.invalid',model:'fixture'}}
          if (method==='ai.generate') { requests.push(params);return {message:'模拟生成完成'} }
          throw new Error('非预期操作 '+method)
        }
        confirmAction=async (title,message)=>{prompts.push(message);return approve}
        await showTrainingLog(selectedServer(),card,true)
        const pick=document.querySelector('#log-path')
        const reload=()=>document.querySelector('[data-action=reload-log]').click()
        const send=()=>document.querySelector('[data-action=generate-rule]')
        pick.value='/b.log';pick.dispatchEvent(new Event('change',{bubbles:true}))
        const blockedBeforeRead=send().disabled
        reload();await flush()
        const blockedAfterFailure=send().disabled && document.querySelector('#dialog-content').textContent.includes('模拟读取失败')
        fail=false;reload();await flush()
        const preview=document.querySelector('#rule-source').value
        send().click();await flush()
        const cancelled=requests.length===0 && document.querySelector('#detail-dialog').open
        approve=true;send().click();send()?.click();await flush()
        return {reads,blockedBeforeRead,blockedAfterFailure,preview,cancelled,prompts,requests}
      } finally {
        call=originalCall;confirmAction=originalConfirm
        if(document.querySelector('#detail-dialog').open) document.querySelector('#detail-dialog').close()
      }
    })()`)
    assert.deepEqual(ruleDialog.reads, ['/a.log','/b.log','/b.log'])
    assert.ok(ruleDialog.blockedBeforeRead && ruleDialog.blockedAfterFailure && ruleDialog.cancelled)
    assert.equal(ruleDialog.preview,'content /b.log')
    assert.equal(ruleDialog.prompts.length,2)
    assert.equal(ruleDialog.requests.length,1)
    assert.equal(ruleDialog.requests[0].log_path,'/b.log')
    assert.equal(ruleDialog.requests[0].log_identity,'file-/b.log')
    assert.equal(ruleDialog.requests[0].source,ruleDialog.preview)
    await evaluate("document.querySelector('[data-action=server-settings]').click()")
    await wait(() => evaluate("!!document.querySelector('#server-pinned')"), '连接设置入口未打开。')
    await evaluate("document.querySelector('#server-pinned').click()")
    await wait(() => evaluate("window.watcher.invoke('snapshot').then(s=>s.servers[0].pinned===false)"), '取消固定未即时保存。')
    const restored = await evaluate("window.watcher.invoke('snapshot')")
    assert.equal(restored.servers[0].pinned, false)
    assert.match(await fs.readFile(path.join(isolated, '.ui', 'servers.yaml'), 'utf8'), /pinned: false/)
    await evaluate("document.querySelector('[data-settings=monitor]').click()")
    await wait(() => evaluate("document.querySelector('#monitor-user')?.value==='跨页草稿'"), '保存服务器后监控草稿未恢复')
    assert.equal((await evaluate("window.watcher.invoke('snapshot')")).preferences.user, '界面验收用户')
    await evaluate("document.querySelector('#monitor-form').requestSubmit()")
    await wait(() => evaluate("window.watcher.invoke('snapshot').then(s=>s.preferences.user==='跨页草稿')"), '恢复草稿后保存未生效')

    await evaluate("window.watcher.invoke('servers.save',{id:'logs',name:'日志服务器',ssh_alias:'fixture-logs',pinned:true}).then(()=>refresh())")
    await evaluate("document.querySelector('[data-page=\"server:logs\"]').click()")
    await wait(() => evaluate("!!document.querySelector('[data-action=training-start]')"), '旧服务器ID与日志页重名时无法定位')
    await evaluate("document.querySelector('#logs-nav').click()")
    await wait(() => evaluate("!!document.querySelector('.full-logs') && !state.refreshing"), '独立日志入口未打开')
    const scrolled = await evaluate(`(() => {
      const rows = Array.from({length:140}, (_, i) => ({seq:i+1,level:'normal',text:'采样 '+(i+1)}))
      state.logLines=rows; state.logCursor=140; render()
      const y=()=>document.querySelector('[data-seq="65"]').getBoundingClientRect().top
      const pane=document.querySelector('#realtime-output')
      pane.scrollTop=y()-pane.getBoundingClientRect().top+pane.scrollTop+3
      const before=y()
      state.logLines=rows.slice(10).concat({seq:141,level:'success',text:'最新采样'}); state.logCursor=141; render()
      return Math.abs(y()-before)
    })()`)
    assert.ok(scrolled <= 1, '前部记录淘汰后当前阅读行发生跳动：'+scrolled)

    const network = await evaluate("window.watcher.invoke('network.snapshot')")
    assert.ok(Array.isArray(network.entries))
    await evaluate("document.querySelector('#network-nav').click()")
    await wait(() => evaluate("!!document.querySelector('#network-view')"), '网络详情页面未打开。')
    const netView = await evaluate(`(() => {
      state.networkAutomatic=false
      const record=(pid,i)=>({id:'internal-identifier-'+i,pid,process_name:'ssh.exe',protocol:'TCP4',purpose:'训练 SSH',
        application_protocol:'SSH',local_address:'127.0.0.1',local_port:1020+i,remote_address:'192.0.2.1',remote_port:22,
        state:i?'ESTABLISHED':'UNKNOWN',classification:'remote',first_seen:100,last_seen:110,closed_at:null})
      const entries=Array.from({length:42},(_,i)=>record(100-i,i))
      state.network={entries,captured_at:120,targets:[],observations:[],errors:['部分系统表不可读']}
      render()
      const details=document.querySelector('.network-note'), table=document.querySelector('.network-table')
      const input=document.querySelector('#network-filter')
      details.open=true; input.focus();input.value='SSH';input.dispatchEvent(new Event('input',{bubbles:true}));input.setSelectionRange(1,2)
      const existing=table.querySelector('tbody tr')
      table.scrollTop=110;state.network={...state.network,captured_at:125};render()
      const stable=existing===table.querySelector('tbody tr') && details.open && details===document.querySelector('.network-note') && table.scrollTop===110 &&
        document.activeElement===input && input.selectionStart===1 && input.selectionEnd===2
      document.querySelector('[data-network-sort="4"]').click()
      const ascending=table.querySelector('tbody tr td:nth-child(5)').textContent
      document.querySelector('[data-network-sort="4"]').click()
      const descending=table.querySelector('tbody tr td:nth-child(5)').textContent
      const stale=table.querySelector('.stale td:nth-child(4)').textContent
      input.value='internal-identifier';input.dispatchEvent(new Event('input',{bubbles:true}))
      const hiddenDoesNotMatch=!table.querySelector('.network-row')
      state.networkFilter='';state.networkSort=null;state.network={entries:[],errors:['本机读表失败'],captured_at:126};render()
      const unknown=document.querySelector('#network-summary').textContent
      state.networkAutomatic=true
      return [stable,ascending,descending,stale,hiddenDoesNotMatch,unknown]
    })()`)
    assert.equal(netView[0],true,'网络快照刷新丢失滚动、折叠或输入选择')
    assert.match(netView[1],/\(59\)/);assert.match(netView[2],/\(100\)/)
    assert.match(netView[3],/未核实/);assert.equal(netView[4],true);assert.match(netView[5],/当前连接数未核实/)
    await evaluate("document.querySelector('#settings-nav').click()")
    await wait(() => evaluate("!!document.querySelector('[data-settings=ai]')"), '全局设置导航未恢复。')
    await evaluate("window.watcher.invoke('servers.save',{id:'delete-fixture',name:'待删除的隔离连接',ssh_alias:'delete-example'})")
    await evaluate("document.querySelector('[data-settings=servers]').click()")
    await wait(() => evaluate("!!document.querySelector('[data-edit-server=delete-fixture]')"), '待删除连接未载入')
    await evaluate("document.querySelector('[data-edit-server=delete-fixture]').click()")
    await wait(() => evaluate("!!document.querySelector('[data-action=delete-server]:enabled')"), '删除入口未就绪')
    // 模拟本次原生确认框的两个选择，业务方法、磁盘持久化与导航均走实际入口。
    await evaluate("window.savedConfirm=confirmAction;window.deletionPrompts=[];confirmAction=async(title,message)=>{deletionPrompts.push([title,message]);return false};document.querySelector('[data-action=delete-server]').click()")
    assert.equal(await evaluate("window.watcher.invoke('snapshot',{view:'settings',section:'servers'}).then(s=>s.servers.some(v=>v.id==='delete-fixture'))"),true)
    assert.match(await evaluate("deletionPrompts[0][1]"),/待删除的隔离连接.*[\s\S]*delete-example/)
    await evaluate("confirmAction=async()=>true;document.querySelector('[data-action=delete-server]').click()")
    await wait(() => evaluate("!document.querySelector('[data-edit-server=delete-fixture]') && !document.querySelector('[data-action=delete-server]')"), '删除确认后列表或编辑对象未更新')
    assert.doesNotMatch(await fs.readFile(path.join(isolated,'.ui/servers.yaml'),'utf8'),/delete-fixture/)
    await evaluate("confirmAction=window.savedConfirm;delete window.savedConfirm;delete window.deletionPrompts")
    await evaluate("document.querySelector('[data-settings=ai]').click()")
    await wait(() => evaluate("!!document.querySelector('#ai-form')"), 'AI设置表单未打开。')
    assert.deepEqual(await evaluate("[...document.querySelector('#ai-tier').options].map(o=>o.value)"), ['flex', 'default'])
    const checkbox = await evaluate(`(() => {
      const input = document.querySelector('#ai-auto')
      const label = input.closest('.check-label')
      const text = label.querySelector('span')
      const box = input.getBoundingClientRect(), parent = label.getBoundingClientRect(), words = text.getBoundingClientRect()
      return { inputWidth:box.width, labelWidth:parent.width, labelHeight:parent.height,
        textWidth:words.width, gap:words.left-box.right, overflow:words.right-parent.right }
    })()`)
    assert.ok(checkbox.inputWidth >= 12 && checkbox.inputWidth < 30, JSON.stringify(checkbox))
    assert.ok(checkbox.labelWidth >= 350 && checkbox.labelHeight < 80, JSON.stringify(checkbox))
    assert.ok(checkbox.textWidth >= 150 && checkbox.gap >= 0 && checkbox.gap <= 16 && checkbox.overflow <= 1, JSON.stringify(checkbox))
    const ai = await evaluate("window.watcher.invoke('ai.settings')")
    const polling = await evaluate(`(() => {
      const delays=[], original=window.setInterval, hidden=Object.getOwnPropertyDescriptor(document,'hidden')
      try {
        window.setInterval=(callback,delay,...args)=>{delays.push(delay);return original(callback,delay,...args)}
        Object.defineProperty(document,'hidden',{value:true,configurable:true})
        document.dispatchEvent(new Event('visibilitychange'))
        const background=delays.splice(0)
        Object.defineProperty(document,'hidden',{value:false,configurable:true})
        document.dispatchEvent(new Event('visibilitychange'))
        return [background,delays.slice()]
      } finally {
        window.setInterval=original
        if(hidden)Object.defineProperty(document,'hidden',hidden);else delete document.hidden
        document.dispatchEvent(new Event('visibilitychange'))
      }
    })()`)
    assert.deepEqual(polling, [[15000],[1500,3000]], '窗口可见性变更未正确调整快照与本机读表频率')
    assert.ok(!Object.hasOwn(ai, 'key') && !Object.hasOwn(ai, 'api_key'))
    assert.equal(await evaluate("window.watcher.invoke('arbitrary.execute', {}).then(()=>false,e=>e.message.includes('未知'))"), true)
    assert.equal(await evaluate("window.watcher.invoke('icon.import', {path:'C:/invalid-secret.ico'}).then(()=>false,e=>e.message.includes('文件对话框'))"), true)
    assert.equal(await evaluate("fetch('autogpu://app/config.yaml').then(()=>false,()=>true)"), true)

    await send('Emulation.setDeviceMetricsOverride', { width: 900, height: 660, deviceScaleFactor: 1, mobile: false })
    assert.equal(await evaluate('document.documentElement.scrollWidth <= innerWidth'), true)
    await chromeLayout('light')
    await send('Emulation.clearDeviceMetricsOverride')
    if (process.argv.includes('--screenshots')) {
      const capture = async filename => {
        await pause(100)
        const shot = await send('Page.captureScreenshot', { format: 'png' })
        await fs.writeFile(path.join(isolated, filename), Buffer.from(shot.result.data, 'base64'))
      }
      await capture('settings-ai-light.png')
      // 合成快照只在CDP里展示，Python后台仍是上面已验证的隔离真实实例。
      await evaluate(`(() => {
        state.refreshing = true
        state.networkAutomatic = false
        document.querySelector('#toast').hidden=true
        state.snapshot = structuredClone(state.snapshot)
        const stamp=new Date().toISOString()
        const hosts=[4,4,3,3,2,2].map((n,i)=>({entry:'autodl-demo-'+(i+1),slots:'1/'+n,state:'正常',
          rows:Array.from({length:n},(_,g)=>({gpu_index:g,memory_pct:[72,18,56,0][g],util_pct:[98,12,49,0][g],
            used_mb:[23593,5898,18350,0][g],total_mb:32768,observed_at:stamp,state:'正常'}))}))
        state.snapshot.platform={hosts,entries:hosts.map(h=>h.entry),indices:[0,1,2,3],gpu_count:18,available:6,
          page:1,pages:1,matched:18,telemetry:{collected_at:stamp}}
        state.snapshot.session={status:'valid',message:'登录会话有效，已核验主机接口',checked_at:stamp}
        state.snapshot.preferences ||= {}
        state.snapshot.preferences.poll='600'
        state.snapshot.worker={running:true,job:'monitor',monitor:{entry:hosts[1].entry,poll:120}}
        const server = state.snapshot.servers[0], now = Date.now()/1000
        server.name='隔离服务器 · 合成展示'
        server.pinned=true
        server.status={active:true,busy:false,closing:false,interval:120,samples:18,attempts:1,last_sample_at:now}
        const health = {checked_at:now,ssh_alias:'example-fixture',internet_url:server.internet_url,internet_proxy:server.internet_proxy,nas_path:'/mnt/fixture',error:'',checks:{
          proxy:{status:'ok',evidence:'tunnel',target:server.internet_proxy,detail:'HTTP CONNECT 200，代理隧道已建立'},
          internet:{status:'ok',target:server.internet_url,detail:'HTTPS HEAD 返回 HTTP 200'},
          nas:{status:'failed',target:'/mnt/fixture',detail:'5 秒内未取得结果'},
        }}
        server.health={internet_url:server.internet_url,internet_proxy:server.internet_proxy,nas_path:health.nas_path,last:health,failure:health,checking:false}
        server.snapshot={received_at:now,user:'fixture',gpus:[{index:0,memory_used:23593,memory_total:32768,util:98,temperature:66}],
          gpu_processes:[{gpu_index:0,pid:5120,user:'fixture',memory_used:22000,process:'experiment.py',config:'示例实验',started_at:now-7200}],
          cards:[{key:'fixture-task',name:'重构展示实验',pid:5120,user:'fixture',alive:true,level:'success',status:'正在训练',
            advanced_at:now-20,started_at:now-7200,last_alive_at:now,gpu_indices:[0],gpu_memory_mb:22000,tmux_session:'demo-session',
            rule_status:'专用规则已启用 · 合成展示',progress:{epoch:8,total_epochs:30,step:7200,total_steps:21600,
              train:{epoch:8,step:7200,metrics:{loss:.0834,auc:.9721}},tests:{validation:{epoch:7,step:6300,metrics:{auc:.9845,ce:.1548}}}}}]}
        const stages=['平台会话核验成功','已读取主机列表 · 6 台服务器','GPU 采样完成 · 18 张显卡','实例资格核验完成']
        state.logLines=Array.from({length:24},(_,i)=>({seq:i+1,level:i%4===0?'success':'normal',
          text:'[16:'+String(30+Math.floor(i/4)).padStart(2,'0')+':0'+(i%4)+'] '+stages[i%4]}))
        state.logCursor=24
        state.snapshot.theme='dark'
        applyTheme('dark')
        window.showFixturePage = page => { state.page=state.loadedView=page; state.settingsLoaded=state.settingsTab; state.renderingKey=''; render() }
        showFixturePage('platform')
      })()`)
      assert.deepEqual(await evaluate(`(() => {
        const entry=document.querySelector('#monitor-entry')
        return [entry.disabled,entry.value,document.querySelector('.sampling-state').textContent.endsWith('每 120 秒')]
      })()`), [true,'autodl-demo-2',true])
      await capture('platform-dark.png')
      for (const [width,height] of [[1280,720],[860,660]]) {
        await send('Emulation.setDeviceMetricsOverride',{width,height,deviceScaleFactor:1,mobile:false})
        const layout=await evaluate(`(() => {
          const table=document.querySelector('.resource-table'), log=document.querySelector('#realtime-output')
          const tableNode=table.querySelector('table'), rect=log.getBoundingClientRect()
          const visible=[...log.children].filter(line=>{const r=line.getBoundingClientRect();return r.top>=rect.top && r.bottom<=rect.bottom}).length
          table.scrollTop=120
          const top=table.scrollTop
          state.logLines.push({seq:++state.logCursor,level:'normal',text:'下一条采样'});render()
          return {visible, onScreen:rect.bottom<=document.querySelector('#page').getBoundingClientRect().bottom+1,
            stable:tableNode===document.querySelector('.resource-table table') && top>0 && table.scrollTop===top}
        })()`)
        assert.ok(layout.visible>=4 && layout.onScreen && layout.stable, '满表时的首屏及滚动位置 '+JSON.stringify(layout))
        if (width===1280) {
          await evaluate("document.querySelector('.resource-table').scrollTop=0")
          await capture('platform-1280-dark.png')
        }
      }
      await evaluate("document.querySelector('[data-action=toggle-recent]').click()")
      assert.equal(await evaluate("document.querySelector('#realtime-output').hidden"),true)
      await evaluate("document.querySelector('[data-action=toggle-recent]').click()")
      assert.equal(await evaluate("document.querySelector('#realtime-output').hidden"),false)
      await send('Emulation.clearDeviceMetricsOverride')
      await evaluate("state.snapshot.theme='light'; applyTheme('light'); state.renderingKey=''; render()")
      await capture('platform-light.png')
      await evaluate("state.snapshot.theme='dark'; applyTheme('dark')")
      await evaluate('showFixturePage("server:" + state.snapshot.servers[0].id)')
      assert.equal(await evaluate("document.querySelector('[data-health=internet]').classList.contains('success')"), true)
      assert.match(await evaluate("document.querySelector('[data-health=proxy].success').textContent"), /隧道已建立/)
      assert.equal(await evaluate("document.querySelector('[data-health=nas]').classList.contains('error')"), true)
      await capture('training-dark.png')
      await evaluate("state.snapshot.servers[0].health.last.checks.internet={target:'https://pypi.org/',status:'failed',detail:'TLS 握手超时'};render()")
      assert.equal(await evaluate("!!document.querySelector('[data-health=proxy].success') && !!document.querySelector('[data-health=internet].error')"), true)
      await evaluate("document.querySelector('[data-action=training-health-report]').click()")
      assert.equal(await evaluate("document.querySelector('#detail-dialog').open"), true)
      const report = await evaluate("document.querySelector('#dialog-content').textContent")
      assert.match(report, /example-fixture/)
      assert.match(report, /https:\/\/pypi\.org\//)
      assert.match(report, /127\.0\.0\.1:47890/)
      assert.match(report, /HTTP CONNECT 200/)
      assert.match(report, /TLS 握手超时/)
      assert.match(report, /\/mnt\/fixture/)
      assert.match(report, /5 秒内未取得结果/)
      await capture('health-report.png')
      await evaluate("document.querySelector('#dialog-close').click()")
      await evaluate("state.snapshot.servers[0].health.internet_proxy='http://127.0.0.1:47900';render()")
      assert.match(await evaluate("document.querySelector('[data-health=proxy]').textContent"), /待检查.*47900/s)
      assert.match(await evaluate("document.querySelector('[data-health=internet]').textContent"), /待检查/)
      await evaluate("document.querySelector('[data-action=training-health-report]').click()")
      assert.match(await evaluate("document.querySelector('#dialog-content').textContent"), /47890/)
      await evaluate("document.querySelector('#dialog-close').click();state.snapshot.servers[0].health.internet_proxy=state.snapshot.servers[0].internet_proxy")
      const changedTarget = await evaluate(`(() => {
        const server = state.snapshot.servers[0]
        server.health.internet_url = 'https://new.example/health'
        render()
        const lamp = document.querySelector('[data-health=internet]')
        return [lamp.textContent, lamp.classList.contains('success')]
      })()`)
      assert.match(changedTarget[0], /待检查/)
      assert.match(changedTarget[0], /https:\/\/new\.example\/health/)
      assert.equal(changedTarget[1], false)
      await evaluate("document.querySelector('[data-action=training-health-report]').click()")
      assert.match(await evaluate("document.querySelector('#dialog-content').textContent"), /https:\/\/pypi\.org\//)
      await evaluate("document.querySelector('#dialog-close').click();state.snapshot.servers[0].health.internet_url=state.snapshot.servers[0].internet_url")
      await evaluate("state.snapshot.theme='light'; applyTheme('light'); state.renderingKey=''; render()")
      await capture('training-light.png')
      await evaluate("state.snapshot.theme='dark'; applyTheme('dark'); state.settingsTab='monitor'; showFixturePage('settings')")
      await capture('settings-dark.png')
      await evaluate("state.snapshot.theme='light'; applyTheme('light'); state.renderingKey=''; render()")
      await capture('settings-light.png')
      await evaluate("state.snapshot.theme='dark'; applyTheme('dark'); showFixturePage('network'); refreshNetwork()")
      await wait(() => evaluate('!state.networkBusy'), '网络截图的只读快照未完成。')
      await capture('network-dark.png')
      await evaluate("state.snapshot.theme='light'; applyTheme('light'); state.renderingKey=''; render()")
      await capture('network-light.png')
    }
    // 窗口可能先于最后一次 CDP 应答销毁；实际退出和退出码在下方分别断言。
    await Promise.race([windowClosed, evaluate("window.watcher.invoke('desktop.close')")])
    await beforeTimeout(windowClosed, 10000, '窗口关闭后桌面调试连接仍在运行。')
    await beforeTimeout(exited, launcherMode ? 60000 : 20000, '关闭后启动进程仍未退出。')
    for (const proc of launches) assert.equal(proc.exitCode, 0)
    if (launcherMode && process.platform === 'win32') {
      const log = await fs.readFile(path.join(isolated,'.ui','startup.log'),'utf8')
      assert.equal([...log.matchAll(/^\[启动\] Electron PID \d+ · \d{4}-/gm)].length, 1, '连点 EXE 应只创建一个 Electron 主进程')
      assert.doesNotMatch(log, /Electron界面退出，状态码/)
    }
    const trace = await wait(async () => {
      try { return JSON.parse(await fs.readFile(networkLog, 'utf8')) } catch { return null }
    }, 'Electron退出后网络日志未完整保存。')
    const remoteRequests = trace.events.filter(event => /^https?:\/\//.test(event.params?.url || ''))
    assert.equal(remoteRequests.length, 0, '隔离无账号界面出现额外HTTP访问，请核对Chromium词典初始化。')
    succeeded = true
    console.log((launcherMode ? '轻量EXE' : sourceMode ? '默认源码' : 'Electron') + '入口、真实窗口、preload隔离、Python IPC、YAML保存、服务器固定、网络快照及正常退出通过。')
  } finally {
    if (launches.some(proc => proc.exitCode === null) || socket?.readyState === WebSocket.OPEN) {
      if (evaluate) await evaluate("window.watcher.invoke('desktop.close')").catch(() => {})
      await Promise.race([exited, pause(5000)])
      for (const proc of launches) if (proc.exitCode === null) proc.kill()  // 仅回收本测试创建的进程。
    }
    socket?.close()
    for (const junction of junctions) {
      const information = await fs.lstat(junction.path)
      assert.equal(information.isSymbolicLink(), true, '临时源码入口已被替换，停止清理。')
      assert.equal(path.normalize(await fs.realpath(junction.path)), path.normalize(junction.target))
      await fs.unlink(junction.path)  // 先解除已核对的目录联接，再递归删除临时资料目录。
    }
    // EXE启动的Conda/Python父进程可能比窗口晚片刻释放工作目录，等待Windows句柄正常回收。
    if (succeeded && !process.argv.includes('--screenshots')) await fs.rm(isolated, { recursive: true, maxRetries: 10, retryDelay: 100 })
    else console.log('隔离验收资料目录 ' + isolated)
  }
}

run().catch(error => { console.error(error); process.exitCode = 1 })
