const fs = require('node:fs')
const path = require('node:path')

function hasProfileData(root) {
  const settings = ['preferences', 'servers', 'training_rules', 'ai', 'icon'].flatMap(name =>
    ['yaml', 'json'].map(extension => `.ui/${name}.${extension}`))
  if ([...settings, 'config.local.yaml', '.ui/ai_usage.sqlite3', 'runtime/state.json', 'runtime/browser_profile']
    .some(name => fs.existsSync(path.join(root, name)))) return true
  try { return fs.readdirSync(path.join(root, '.ui'), { withFileTypes: true }).some(file => file.isFile() && file.name.endsWith('.json')) }
  catch (error) { if (error.code === 'ENOENT') return false; throw error }
}

function repository(root) {
  return fs.statSync(path.join(root, 'src/autodl_watcher/__init__.py'), { throwIfNoEntry: false })?.isFile() &&
    fs.statSync(path.join(root, 'installer'), { throwIfNoEntry: false })?.isDirectory()
}

function sourceProfile(origin) {
  if (!origin || !path.isAbsolute(origin)) return undefined
  let directory = path.resolve(origin)
  while (directory !== path.dirname(directory)) {
    if (path.basename(directory).toLowerCase() === 'installer') {
      const root = path.dirname(directory)
      if (repository(root) && hasProfileData(root)) return root
    }
    directory = path.dirname(directory)
  }
  return undefined
}

function physicalLocation(value) {
  try { return fs.realpathSync.native(value) } catch (error) {
    // 新资料目录可能尚不存在，使用最近存在的物理父目录再拼回剩余部分。
    if (error.code !== 'ENOENT' || path.dirname(value) === value) throw error
    return path.join(physicalLocation(path.dirname(value)), path.basename(value))
  }
}

function within(parent, child) {
  const relative = path.relative(parent, child)
  return relative !== '..' && !relative.startsWith('..' + path.sep) && !path.isAbsolute(relative)
}

function selectedPath(text) {
  const value = text.trim()
  let result = value
  if (value.startsWith('"')) result = JSON.parse(value)
  else if (value.startsWith("'") && value.endsWith("'")) result = value.slice(1, -1).replaceAll("''", "'")
  if (typeof result !== 'string' || !path.isAbsolute(result) || /[\r\n\0]/.test(result)) {
    throw new Error('资料根必须是单行绝对路径。')
  }
  return result
}

function installedProfile(app, testBuild, programRoot, localPreview = false) {
  const base = path.join(process.env.LOCALAPPDATA || app.getPath('appData'),
    testBuild ? 'autodl-watcher-update-test' : 'autodl-watcher')
  const defaultRoot = path.join(base, 'profile')
  const selectionFile = path.join(base, 'profile-path.yaml')
  const setupFile = path.join(base, 'setup-complete.yaml')
  const index = process.argv.indexOf('--autodl-data-root')
  const program = physicalLocation(path.dirname(path.resolve(programRoot)))
  const checkout = path.dirname(program)
  const projectInstall = path.basename(program).toLowerCase() === 'installed' && repository(checkout)
  // 正式安装不根据下载位置寻找资料；首次读取后也清除旧安装器留下的来源。
  const marker = path.join(programRoot, 'installer-origin.txt')
  function readSelection() {
    try { return selectedPath(fs.readFileSync(selectionFile, 'utf8')) }
    catch (error) {
      if (error.code === 'ENOENT') return undefined
      throw new Error('无法读取已选择的资料目录：' + selectionFile, { cause: error })
    }
  }
  function persist(root) {
    fs.mkdirSync(base, { recursive: true })
    const pending = selectionFile + '.' + process.pid + '.tmp'
    fs.writeFileSync(pending, JSON.stringify(root) + '\n', 'utf8')
    try { fs.renameSync(pending, selectionFile) }
    finally { fs.rmSync(pending, { force: true }) }
  }
  let selected
  let fromOrigin = false
  let remember = index >= 0
  if (index >= 0) {
    selected = process.argv[index + 1]
    if (!selected || !path.isAbsolute(selected)) throw new Error('--autodl-data-root需要已有资料根的绝对路径。')
  } else {
    selected = readSelection()
  }

  // 旧wheel曾把资料放在base本身，和已选择/已使用的安装版资料一样优先原地复用。
  const defaultProfileUsed = hasProfileData(defaultRoot) || fs.existsSync(path.join(defaultRoot, 'config.yaml'))
  const legacyProfileUsed = hasProfileData(base) || fs.existsSync(path.join(base, 'config.yaml'))
  if (selected === undefined && !defaultProfileUsed && legacyProfileUsed) {
    selected = base
    remember = true
  }
  if (selected === undefined && !testBuild && !defaultProfileUsed) {
    if (projectInstall && hasProfileData(checkout)) selected = checkout
    else if (localPreview || projectInstall) {
      try {
        selected = sourceProfile(fs.readFileSync(marker, 'utf16le').trim())
        fromOrigin = selected !== undefined
      } catch (error) {
        if (error.code !== 'ENOENT') throw error
        selected = readSelection() // 另一启动进程可能刚完成资料来源的一次性交接。
      }
    }
    remember = selected !== undefined
  }
  const root = selected === undefined ? defaultRoot : path.resolve(selected)
  const physicalRoot = physicalLocation(root)
  if (within(program, physicalRoot) || (within(physicalRoot, program) &&
      !(projectInstall && path.relative(physicalRoot, checkout) === ''))) {
    throw new Error('个人资料目录必须位于程序安装目录之外，并与程序目录分开。')
  }
  // 先固定已核实的一次性来源，双击重入或后台启动失败也不会切换到空资料。
  if (fromOrigin) { persist(root); remember = false }
  fs.rmSync(marker, { force: true })
  if (root === defaultRoot) {
    fs.mkdirSync(root, { recursive: true })
  } else if (!['.ui', 'runtime', 'config.local.yaml', 'config.yaml'].some(name => fs.existsSync(path.join(root, name)))) {
    throw Object.assign(new Error('找不到原资料根目录：' + root), { code: 'AUTODL_PROFILE_MISSING', defaultRoot, missingRoot: root })
  }

  return {
    root,
    setupPending: () => !fs.existsSync(setupFile),
    completeSetup() {
      fs.mkdirSync(base, { recursive: true })
      fs.writeFileSync(setupFile, 'true\n', 'utf8')
    },
    saveSelection() {
      if (remember) persist(root)
    },
  }
}

async function recoverProfile(error, dialog) {
  const choice = await dialog.showMessageBox({ type: 'warning', title: '恢复个人资料位置',
    message: '找不到原资料根目录', detail: error.missingRoot + '\n请选择已移动的资料目录，或使用默认目录：\n' + error.defaultRoot,
    buttons: ['选择已移动的资料目录', '使用默认资料目录', '取消'], defaultId: 0, cancelId: 2 })
  if (choice.response === 1) return error.defaultRoot
  if (choice.response !== 0) return null
  const picked = await dialog.showOpenDialog({ title: '选择包含 .ui、runtime 或配置的资料目录', properties: ['openDirectory'] })
  return picked.canceled ? null : picked.filePaths[0]
}

module.exports = { installedProfile, recoverProfile }
