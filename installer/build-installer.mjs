import fs from 'node:fs'
import path from 'node:path'
import { parseArgs } from 'node:util'
import { createRequire } from 'node:module'
import feed from './signed-feed.cjs'

const installer = import.meta.dirname
const root = path.dirname(installer)
const desktop = path.join(root, 'desktop')
const require = createRequire(path.join(desktop, 'package.json'))
const { Arch, Platform, build } = require('electron-builder')
const manifest = JSON.parse(fs.readFileSync(path.join(desktop, 'package.json'), 'utf8'))
const { values: options } = parseArgs({ options: {
  'test-feed': { type: 'string' },
  'test-version': { type: 'string' },
  'electron-zip': { type: 'string' },
  'local-preview': { type: 'boolean' },
  'update-public-key': { type: 'string' },
} })
const test = Boolean(options['test-feed'])
const preview = Boolean(options['local-preview'])
process.env.AUTODL_NSIS_LOCAL_PREVIEW = preview ? '1' : '0'
if (preview && (test || options['test-version'])) throw new Error('本地安装验收与双版本更新验收请分别构建。')
const signed = !test && !preview
if (!signed) {
  process.env.CSC_IDENTITY_AUTO_DISCOVERY = 'false'
  for (const key of ['WIN_CSC_LINK', 'WIN_CSC_KEY_PASSWORD', 'CSC_LINK', 'CSC_KEY_PASSWORD']) delete process.env[key]
}
const version = fs.readFileSync(path.join(root, 'src', 'autodl_watcher', '__init__.py'), 'utf8')
  .match(/^__version__\s*=\s*"([^"]+)"/m)?.[1]
if (!feed.stableVersion.test(version)) throw new Error('源码必须声明三段稳定版本号。')
let publicPem
if (!preview) {
  const file = options['update-public-key'] || process.env.AUTODL_UPDATE_PUBLIC_KEY
  if (!file) throw new Error('请使用 AUTODL_UPDATE_PUBLIC_KEY 指定本项目的 Ed25519 公钥。')
  publicPem = feed.publicKey(fs.readFileSync(file, 'utf8')).export({ format: 'pem', type: 'spki' })
}

let publish = feed.github
if (test) {
  const feed = new URL(options['test-feed'])
  if (feed.protocol !== 'http:' || feed.hostname !== '127.0.0.1' || !feed.port ||
      feed.username || feed.password || feed.search || feed.hash ||
      !feed.pathname.endsWith('/') || !/^\d+\.\d+\.\d+$/.test(options['test-version'] || '')) {
    throw new Error('本地验收仅使用127.0.0.1 HTTP更新源及独立的三段式--test-version。')
  }
  publish = { provider: 'generic', url: feed.href }
} else if (options['test-version']) {
  throw new Error('--test-version必须与--test-feed一起使用。')
}

const appVersion = test ? options['test-version'] : version
const backend = path.join(installer, 'dist', 'backend', 'autodl-backend')
if (!fs.existsSync(path.join(backend, 'autodl-backend.exe'))) {
  throw new Error('请先在仓库根目录用项目Conda环境运行 python -s installer/build_backend.py。')
}
const output = path.join(installer, 'dist', test ? 'test' : 'release', preview ? appVersion + '-project-local' : appVersion)
const icon = path.join(root, 'src', 'autodl_watcher', 'default.ico')
let electronDist
if (options['electron-zip']) {
  electronDist = path.resolve(options['electron-zip'])
}

// 正式包要求发布者签名，本地验收使用明确标记的产物及独立测试身份。
const config = {
  appId: test ? 'autodl.desktop.update-test' : 'autodl.desktop',
  productName: test ? 'Auto算力与训练调度（更新验收）' : 'Auto算力与训练调度',
  executableName: test ? 'autodl-update-test' : 'autodl-desktop',
  extraMetadata: {
    name: test ? 'autodl-update-test' : manifest.name,
    version: appVersion,
    autodlInstalled: true,
    autodlLocalUpdateTest: test,
    autodlLocalPreview: preview,
    ...(test ? { autodlTestFeed: publish.url } : {}),
  },
  electronVersion: manifest.devDependencies.electron,
  ...(electronDist ? { electronDist } : {}),
  directories: { output, buildResources: path.dirname(icon) },
  files: ['main.cjs', 'backend-lifecycle.cjs', 'preload.cjs', 'index.html', 'renderer.js', 'styles.css',
    { from: installer, to: 'installer', filter: ['update.cjs', 'installed-profile.cjs', 'signed-feed.cjs'] }],
  extraResources: [
    { from: backend, to: 'backend' },
    { from: path.join(root, 'src', 'autodl_watcher', 'defaults.yaml'), to: 'config.yaml' },
    { from: icon, to: 'assets/app-icon.ico' },
    { from: path.join(root, 'docs'), to: 'docs', filter: ['使用说明.md', '邮件通知配置.md', 'Clash定向直连提示词.md'] },
  ],
  publish: preview ? null : publish,
  afterPack({ appOutDir }) {
    const resources = path.join(appOutDir, 'resources')
    const guide = fs.readFileSync(path.join(installer, 'installed-help.md'), 'utf8')
    fs.writeFileSync(path.join(resources, 'README.md'), guide.replaceAll('](../docs/', '](docs/'))
    if (publicPem) fs.writeFileSync(path.join(resources, 'update-public.pem'), publicPem)
  },
  npmRebuild: false,
  forceCodeSigning: signed,
  win: { icon, verifyUpdateCodeSignature: signed },
  nsis: {
    include: path.join(installer, 'installer.nsh'),
    oneClick: false,
    perMachine: false,
    allowElevation: false,
    packElevateHelper: false,
    deleteAppDataOnUninstall: false,
    artifactName: preview ? 'autodl-setup-project-${version}-${arch}-unsigned.exe'
      : test ? 'autodl-update-test-${version}-${arch}.exe' : 'autodl-setup-${version}-${arch}.exe',
  },
}

await build({ projectDir: desktop, targets: Platform.WINDOWS.createTarget(['nsis'], Arch.x64),
  publish: 'never', config })

if (!preview && !fs.existsSync(path.join(output, 'latest.yml'))) {
  throw new Error('安装包未生成更新清单latest.yml。')
}
if (signed) {
  const updaterConfig = fs.readFileSync(path.join(output, 'win-unpacked', 'resources', 'app-update.yml'), 'utf8')
  if (!/^publisherName:(?:[ \t]+\S|\r?\n[ \t]*-[ \t]+\S)/m.test(updaterConfig)) {
    throw new Error('正式安装包缺少更新发布者身份。')
  }
}
