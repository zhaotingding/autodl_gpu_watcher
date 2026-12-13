// Windows 的 cmd 不展开文件通配符。按固定命名发现用例，保留 Node 的逐文件隔离。
const fs = require('node:fs')
const path = require('node:path')
const { spawnSync } = require('node:child_process')

const files = fs.readdirSync(__dirname)
  .filter(name => /^test_.*\.cjs$/.test(name))
  .sort()
  .map(name => path.join(__dirname, name))
if (!files.length) throw new Error('没有找到桌面测试文件')
const result = spawnSync(process.execPath, ['--test', ...files], { stdio: 'inherit' })
if (result.error) throw result.error
process.exitCode = result.status ?? 1
