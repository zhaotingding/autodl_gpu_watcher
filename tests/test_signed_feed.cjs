const assert = require('node:assert/strict')
const { generateKeyPairSync, sign } = require('node:crypto')
const { createRequire } = require('node:module')
const path = require('node:path')
const { test } = require('node:test')
const { publicKey, verifySignature, parseManifest, assetURL, releaseRoot } = require('../installer/signed-feed.cjs')
const { parseUpdateInfo } = createRequire(path.resolve(__dirname, '../desktop/package.json'))('electron-updater/out/providers/Provider')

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
