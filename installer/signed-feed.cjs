const { createPublicKey, verify } = require('node:crypto')

const github = { provider: 'github', owner: 'zhaotingding', repo: 'autodl_gpu_watcher' }
const releaseRoot = `https://github.com/${github.owner}/${github.repo}/releases/`
const stableVersion = /^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$/

function publicKey(pem) {
  if (!/^-----BEGIN PUBLIC KEY-----\r?\n[A-Za-z0-9+/=\r\n]+\n-----END PUBLIC KEY-----$/.test(pem.trim())) {
    throw new Error('请指定仅含 Auto 算力更新公钥的 PEM 文件。')
  }
  const key = createPublicKey(pem)
  if (key.asymmetricKeyType !== 'ed25519') throw new Error('更新清单需要 Ed25519 公钥。')
  return key
}

function manifestError() {
  return Object.assign(new Error('更新清单的签名、版本或附件信息无效。'), { code: 'ERR_AUTODL_MANIFEST' })
}

function verifySignature(raw, signature, key) {
  if (!/^[A-Za-z0-9+/]{86}==$/.test(signature?.trim()) ||
      !verify(null, Buffer.from(raw), key, Buffer.from(signature.trim(), 'base64'))) throw manifestError()
}

function parseManifest(raw, parser, test) {
  const info = parser(raw.toString(), 'latest.yml', 'Auto 算力发行清单')
  if (!stableVersion.test(info?.version) || info.packages || info.files?.length !== 1) throw manifestError()
  const [file] = info.files
  const name = (test ? 'autodl-update-test-' : 'autodl-setup-') + info.version + '-x64.exe'
  if (file?.url !== name || !Number.isSafeInteger(file.size) || file.size <= 0 ||
      !/^[A-Za-z0-9+/]{86}==$/.test(file.sha512) ||
      (info.path !== undefined && info.path !== name) || (info.sha512 !== undefined && info.sha512 !== file.sha512)) {
    throw manifestError()
  }
  return { version: info.version, files: [{ url: name, size: file.size, sha512: file.sha512 }] }
}

function assetURL(root, version, file) {
  return new URL('download/v' + version + '/' + file.url, root)
}

// NSIS 的下载、摘要校验、Windows 发布者校验及重开仍由同一个更新器负责。
function configureFeed(updater, { Provider, parseUpdateInfo, CancellationToken }, readPem, testFeed) {
  const root = testFeed ? new URL(testFeed) : new URL(releaseRoot)
  if (testFeed && (root.protocol !== 'http:' || root.hostname !== '127.0.0.1' || !root.port ||
      root.username || root.password || root.search || root.hash || !root.pathname.endsWith('/'))) throw manifestError()
  class AutoDLProvider extends Provider {
    constructor(_configuration, _updater, runtime) {
      super({ ...runtime, isUseMultipleRangeRequest: false })
    }
    async getLatestVersion() {
      const headers = { 'Cache-Control': 'no-cache' }
      const cancellationToken = new CancellationToken()
      const [raw, signature] = await Promise.all(['latest.yml', 'latest.yml.sig'].map(name =>
        this.executor.downloadToBuffer(new URL('latest/download/' + name, root), { headers, cancellationToken })))
      // 包括换行与编码在内的原始字节先验签，再解析同一份缓冲区。
      verifySignature(raw, signature.toString('utf8'), publicKey(readPem()))
      return parseManifest(raw, parseUpdateInfo, Boolean(testFeed))
    }
    resolveFiles(info) {
      return info.files.map(file => ({ url: assetURL(root, info.version, file), info: file }))
    }
  }
  updater.disableWebInstaller = true
  updater.setFeedURL({ provider: 'custom', updateProvider: AutoDLProvider })
}

module.exports = { github, releaseRoot, stableVersion, publicKey, verifySignature, parseManifest, assetURL, configureFeed }
