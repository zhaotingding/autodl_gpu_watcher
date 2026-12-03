import fs from 'node:fs'
import path from 'node:path'
import { createHash } from 'node:crypto'
import { gunzipSync } from 'node:zlib'
import { spawnSync } from 'node:child_process'
import { createRequire } from 'node:module'
import { parseArgs } from 'node:util'
import feed from './signed-feed.cjs'

const appRequire = createRequire(new URL('../desktop/package.json', import.meta.url))
const { parseUpdateInfo } = appRequire('electron-updater/out/providers/Provider')
const { values } = parseArgs({ options: {
  'test-version': { type: 'string' }, 'verify-published': { type: 'string' },
} })
const repo = path.dirname(import.meta.dirname)
const test = values['test-version'] !== undefined
const source = fs.readFileSync(path.join(repo, 'src/autodl_watcher/__init__.py'), 'utf8')
const version = test ? values['test-version'] : source.match(/^__version__\s*=\s*"([^"]+)"/m)?.[1]
if (!feed.stableVersion.test(version)) throw new Error('需要三段稳定版本号。')
const tag = 'v' + version
const output = path.join(repo, 'installer/dist', test ? 'test' : 'release', version)
const key = feed.publicKey(fs.readFileSync(process.env.AUTODL_UPDATE_PUBLIC_KEY, 'utf8'))

async function checkBytes(stream, file) {
  const hash = createHash('sha512')
  let bytes = 0
  for await (const block of stream) { hash.update(block); bytes += block.length }
  if (bytes !== file.size || hash.digest('base64') !== file.sha512) {
    throw new Error('安装包大小或 SHA-512 与更新清单不符。')
  }
}

async function download(url) {
  const response = await fetch(url, { headers: { 'Cache-Control': 'no-cache' } })
  if (!response.ok) throw new Error('读取发布附件失败 ' + response.status + ' ' + url)
  return response
}

if (values['verify-published'] !== undefined) {
  if (test || values['verify-published'] !== tag) throw new Error('Release 标签必须与源码一致：' + tag)
  const redirect = await fetch(new URL('latest', feed.releaseRoot), { method: 'HEAD', redirect: 'manual' })
  if (redirect.status < 300 || redirect.status >= 400 ||
      new URL(redirect.headers.get('location') || '.', feed.releaseRoot).href !== new URL('tag/' + tag, feed.releaseRoot).href) {
    throw new Error('GitHub 最新稳定 Release 的实际标签与源码不一致：' + tag)
  }
  const latest = new URL('latest/download/', feed.releaseRoot)
  const manifest = Buffer.from(await (await download(new URL('latest.yml', latest))).arrayBuffer())
  const signature = await (await download(new URL('latest.yml.sig', latest))).text()
  feed.verifySignature(manifest, signature, key)
  const info = feed.parseManifest(manifest, parseUpdateInfo, false)
  if (info.version !== version) throw new Error('公开清单与本次 Release 标签不一致。')
  const url = feed.assetURL(feed.releaseRoot, version, info.files[0])
  await checkBytes((await download(url)).body, info.files[0])
  // blockmap 是第四个发行附件，也按已验签版本定位并实际下载。
  const blockmap = await download(new URL(url.href + '.blockmap'))
  let blocks
  try { blocks = JSON.parse(gunzipSync(Buffer.from(await blockmap.arrayBuffer()))) }
  catch (error) { throw new Error('公开安装包 blockmap 无法解压解析。', { cause: error }) }
  const [map] = blocks.files || []
  if (String(blocks.version) !== '2' || blocks.files?.length !== 1 || map?.offset !== 0 ||
      !Array.isArray(map.sizes) || !Array.isArray(map.checksums) || map.sizes.length !== map.checksums.length ||
      !map.sizes.every(size => Number.isSafeInteger(size) && size > 0) ||
      map.sizes.reduce((total, size) => total + size, 0) !== info.files[0].size) {
    throw new Error('公开安装包 blockmap 与已签清单中的安装包大小不符。')
  }
  console.log('公开清单、签名、安装包和 blockmap 核对通过：' + url)
} else {
  const manifestPath = path.join(output, 'latest.yml')
  const raw = fs.readFileSync(manifestPath)
  const info = feed.parseManifest(raw, parseUpdateInfo, test)
  if (info.version !== version) throw new Error('构建清单版本与待发布版本不一致。')
  const file = info.files[0]
  const asset = path.join(output, file.url)
  const embedded = feed.publicKey(fs.readFileSync(path.join(output, 'win-unpacked/resources/update-public.pem'), 'utf8'))
  if (!key.equals(embedded)) throw new Error('待签清单的公钥与安装版内置公钥不一致。')
  const blockmap = fs.statSync(asset + '.blockmap')
  if (!blockmap.isFile() || !blockmap.size) throw new Error('缺少有效的安装包 blockmap。')
  await checkBytes(fs.createReadStream(asset), file)
  if (!test) {
    const config = appRequire('js-yaml').load(fs.readFileSync(path.join(output, 'win-unpacked/resources/app-update.yml'), 'utf8'))
    const publishers = [].concat(config.publisherName || [])
    if (!publishers.length || Object.entries(feed.github).some(([name, value]) => config[name] !== value)) {
      throw new Error('正式包须绑定本项目 Release 和 Windows 发布者。')
    }
    const { verifySignature } = appRequire('electron-updater/out/windowsExecutableCodeSignatureVerifier')
    const error = await verifySignature(publishers, asset, console)
    if (error) throw new Error(error)
  }
  // 已签成品可以再次核对。签名失败时保留已有可用文件，只在成功后替换。
  const sigPath = manifestPath + '.sig'
  if (fs.existsSync(sigPath)) {
    feed.verifySignature(raw, fs.readFileSync(sigPath, 'utf8'), embedded)
  } else {
    const privateFile = fs.realpathSync(process.env.AUTODL_RELEASE_KEY)
    const relative = path.relative(fs.realpathSync(repo), privateFile)
    if (!relative.startsWith('..' + path.sep) && !path.isAbsolute(relative)) throw new Error('发布私钥须保存在仓库之外。')
    const signed = spawnSync('openssl', ['pkeyutl', '-sign', '-rawin', '-inkey', privateFile, '-in', manifestPath],
      { stdio: ['inherit', 'pipe', 'inherit'] })
    if (signed.error) throw signed.error
    if (signed.status !== 0) throw new Error('OpenSSL 未完成清单签名。')
    const signature = signed.stdout.toString('base64')
    feed.verifySignature(raw, signature, embedded)
    if (!raw.equals(fs.readFileSync(manifestPath))) throw new Error('签名期间清单已改变。')
    const temporary = sigPath + '.' + process.pid + '.tmp'
    try {
      fs.writeFileSync(temporary, signature + '\n', { flag: 'wx' })
      fs.renameSync(temporary, sigPath)
    } finally { fs.rmSync(temporary, { force: true }) }
  }
  console.log('发布标签 ' + tag + '\n附件目录 ' + output)
  for (const assetName of [file.url, file.url + '.blockmap', 'latest.yml', 'latest.yml.sig']) console.log(assetName)
}
