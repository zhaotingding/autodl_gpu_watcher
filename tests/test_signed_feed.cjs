const assert = require('node:assert/strict')
const { createHash, generateKeyPairSync, sign } = require('node:crypto')
const fs = require('node:fs')
const os = require('node:os')
const { pathToFileURL } = require('node:url')
const { createRequire } = require('node:module')
const path = require('node:path')
const { test } = require('node:test')
const { publicKey, verifySignature, parseManifest, assetURL, releaseRoot, configureFeed } = require('../installer/signed-feed.cjs')
const { Provider, parseUpdateInfo } = createRequire(path.resolve(__dirname, '../desktop/package.json'))('electron-updater/out/providers/Provider')

test('公钥只接受 Ed25519 公钥，原始清单中的单字节变化使签名失效', () => {
  const pair = generateKeyPairSync('ed25519')
  const key = publicKey(pair.publicKey.export({ type: 'spki', format: 'pem' }))
  const raw = Buffer.from('version: 3.2.1\r\n')
  const signature = sign(null, raw, pair.privateKey).toString('base64')
  verifySignature(raw, signature, key)
  assert.throws(() => verifySignature(raw.toString().replace('\r', ''), signature, key))
  assert.throws(() => publicKey(pair.privateKey.export({ type: 'pkcs8', format: 'pem' })))
})

test('从同一份清单锁定产品、大小、摘要和三段版本的下载地址', () => {
  const file = { url: 'autodl-setup-3.2.1-x64.exe', size: 30, sha512: Buffer.alloc(64, 8).toString('base64') }
  const encode = (overrides, fileOverrides = {}) => JSON.stringify({ version: '3.2.1', files: [{ ...file, ...fileOverrides }], ...overrides })
  const info = parseManifest(encode({}), parseUpdateInfo, false)
  assert.equal(assetURL(releaseRoot, info.version, info.files[0]).href,
    'https://github.com/zhaotingding/autodl_gpu_watcher/releases/download/v3.2.1/autodl-setup-3.2.1-x64.exe')
  for (const overrides of [{ url: '../other.exe' }, { size: 0 }, { sha512: '' }]) {
    assert.throws(() => parseManifest(encode({}, overrides), parseUpdateInfo, false))
  }
  for (const overrides of [{ path: 'mismatch.exe' }, { version: '3.2.1-beta' }, { packages: {} }]) {
    assert.throws(() => parseManifest(encode(overrides), parseUpdateInfo, false))
  }
  assert.throws(() => parseManifest(encode({}), parseUpdateInfo, true))
})

test('真实 Provider 使用同一份验签字节，附件固定到该版本', async () => {
  const pair = generateKeyPairSync('ed25519')
  const pem = pair.publicKey.export({ type: 'spki', format: 'pem' })
  const file = { url: 'autodl-setup-3.2.1-x64.exe', size: 3, sha512: Buffer.alloc(64, 1).toString('base64') }
  let bytes = Buffer.from(JSON.stringify({ version: '3.2.1', files: [file] }) + '\r\n')
  const signature = Buffer.from(sign(null, bytes, pair.privateKey).toString('base64'))
  let custom
  let parsed = 0
  const updater = { setFeedURL: config => { custom = config.updateProvider } }
  configureFeed(updater, { Provider, CancellationToken: class {}, parseUpdateInfo: (...args) => { parsed++; return parseUpdateInfo(...args) } }, () => pem)
  const provider = new custom({}, updater, { platform: 'win32', executor: {
    downloadToBuffer: async url => url.href.endsWith('.sig') ? signature : bytes,
  } })
  const info = await provider.getLatestVersion()
  assert.equal(updater.disableWebInstaller, true)
  assert.equal(provider.resolveFiles(info)[0].url.href, releaseRoot + 'download/v3.2.1/' + file.url)
  bytes = Buffer.concat([bytes, Buffer.from(' ')])
  await assert.rejects(provider.getLatestVersion(), { code: 'ERR_AUTODL_MANIFEST' })
  assert.equal(parsed, 1)
})

test('公开附件核验实际要求第四个非空 blockmap，测试只提供本地响应', async t => {
  t.mock.method(console, 'log', () => {}) // 输出来自全离线 fetch 替身，不充当真实发布证据。
  const root = path.resolve(__dirname, '..')
  const version = fs.readFileSync(path.join(root, 'src/autodl_watcher/__init__.py'), 'utf8').match(/^__version__\s*=\s*"([^"]+)"/m)[1]
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'autodl-four-assets-'))
  const key = generateKeyPairSync('ed25519')
  const previousKey = process.env.AUTODL_UPDATE_PUBLIC_KEY
  const previousArgs = process.argv, previousFetch = global.fetch
  t.after(() => {
    global.fetch = previousFetch
    process.argv = previousArgs
    if (previousKey === undefined) delete process.env.AUTODL_UPDATE_PUBLIC_KEY
    else process.env.AUTODL_UPDATE_PUBLIC_KEY = previousKey
    fs.rmSync(dir, { recursive: true, force: true })
  })
  const pub = path.join(dir, 'fixture.pem')
  fs.writeFileSync(pub, key.publicKey.export({ type: 'spki', format: 'pem' }))
  process.env.AUTODL_UPDATE_PUBLIC_KEY = pub
  const entry = path.join(root, 'installer/release-manifest.mjs')
  process.argv = ['node', entry, '--verify-published', 'v' + version]
  const executable = Buffer.from('synthetic installer')
  const file = { url: 'autodl-setup-' + version + '-x64.exe', size: executable.length,
    sha512: createHash('sha512').update(executable).digest('base64') }
  const manifest = Buffer.from(JSON.stringify({ version, files: [file] }))
  const signature = sign(null, manifest, key.privateKey).toString('base64')
  const url = assetURL(releaseRoot, version, file).href
  let blockmap = ''
  global.fetch = async input => {
    switch (String(input)) {
      case releaseRoot + 'latest': return new Response(null, { status: 302, headers: { location: releaseRoot + 'tag/v' + version } })
      case releaseRoot + 'latest/download/latest.yml': return new Response(manifest)
      case releaseRoot + 'latest/download/latest.yml.sig': return new Response(signature)
      case url: return new Response(executable)
      case url + '.blockmap': return new Response(blockmap)
      default: throw new Error('未知的模拟附件地址')
    }
  }
  await assert.rejects(import(pathToFileURL(entry).href + '?empty'), /blockmap/)
  blockmap = require('node:zlib').gzipSync(JSON.stringify({ version: '2', files: [
    { name: 'file', offset: 0, sizes: [file.size], checksums: ['fixture'] },
  ] }))
  await import(pathToFileURL(entry).href + '?complete')
})
