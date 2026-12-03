#!/usr/bin/env bash
# 维护者在 Windows Git Bash 中构建本项目安装包。发布到 GitHub 由维护者单独操作。
set -euo pipefail
fail() { printf '%s\n' "$*" >&2; exit 1; }
usage() {
  printf '%s\n' '用法：bash installer/release.sh [--local-preview | --sign-only | --verify-published vX.Y.Z]' \
    '隔离验收：bash installer/release.sh --test-build X.Y.Z http://127.0.0.1:端口/' \
    '正式发行需要 Windows 代码签名、AUTODL_UPDATE_PUBLIC_KEY 和仓库外的 AUTODL_RELEASE_KEY。'
}
mode=${1:-}
case $mode in
  -h|--help) usage; exit 0 ;;
  ''|--local-preview|--sign-only) (( $# <= 1 )) || { usage >&2; exit 2; } ;;
  --verify-published) (( $# == 2 )) || { usage >&2; exit 2; } ;;
  --test-build) [[ $# == 3 && $2 =~ ^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$ && $3 =~ ^http://127\.0\.0\.1:[0-9]+/$ ]] || { usage >&2; exit 2; } ;;
  *) usage >&2; exit 2 ;;
esac
command -v cygpath >/dev/null || fail '请在 Windows 的 Git Bash 中运行。'
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
version=$(sed -n 's/^__version__ = "\([^"]*\)".*/\1/p' src/autodl_watcher/__init__.py)
[[ $version =~ ^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$ ]] || fail '源码须声明三段稳定版本号。'
minimum=$(sed -n 's/.*"node": ">=\([^"]*\)".*/\1/p' desktop/package.json)
[[ -n $minimum ]] || fail '无法读取 desktop/package.json 的 Node 版本要求。'
node_bin=$(type -P node.exe || true)
supports_node() {
  [[ -x $1 ]] || return 1
  local actual
  actual=$("$1" -p 'process.versions.node') && printf '%s\n' "$minimum" "${actual%$'\r'}" | sort -V -C
}
if ! supports_node "$node_bin"; then
  nvm_dir=$(cygpath -u "${NVM_HOME:-$LOCALAPPDATA/nvm}")
  while IFS= read -r candidate; do
    if supports_node "$candidate"; then node_bin=$candidate; break; fi
  done < <(printf '%s\n' "$nvm_dir"/v*/node.exe | sort -Vr)
fi
supports_node "$node_bin" || fail "请准备 Node.js $minimum 或以上版本。"
export PATH="$(dirname -- "$node_bin"):$PATH" PYTHONUTF8=1
if [[ $mode != --local-preview ]]; then
  [[ -f ${AUTODL_UPDATE_PUBLIC_KEY:-} ]] || fail 'AUTODL_UPDATE_PUBLIC_KEY 须指向本项目的 Ed25519 公钥。'
  export AUTODL_UPDATE_PUBLIC_KEY="$(cygpath -am "$AUTODL_UPDATE_PUBLIC_KEY")"
  if [[ $mode == --verify-published ]]; then
    exec "$node_bin" installer/release-manifest.mjs --verify-published "$2"
  fi
  [[ -f ${AUTODL_RELEASE_KEY:-} ]] || fail '请用 AUTODL_RELEASE_KEY 指定仓库外的配对私钥。'
  export AUTODL_RELEASE_KEY="$(cygpath -am "$AUTODL_RELEASE_KEY")"
  command -v openssl >/dev/null || fail '请准备支持 Ed25519 的 OpenSSL 3。'
fi
mkdir -p installer/dist
lock=installer/dist/.release-lock
mkdir "$lock" 2>/dev/null || fail "构建目录已锁定。请确认其它构建是否结束：$lock"
trap 'rmdir -- "$lock"' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
if [[ -z $mode && -e installer/dist/release/$version/latest.yml.sig ]]; then
  fail "该版本已有签名发行文件，可用 --sign-only 核对已有产物。"
fi
if [[ $mode == --test-build && -e installer/dist/test/$2/latest.yml.sig ]]; then
  fail "该测试版本已有签名产物，请选用新测试版本。"
fi
if [[ $mode != --sign-only ]]; then
  conda_source="${CONDA_EXE:-$(type -P conda.exe || true)}"
  [[ -n $conda_source ]] || fail '找不到 conda.exe，请设置 CONDA_EXE。'
  conda_bin=$(cygpath -u "$conda_source")
  [[ -x $conda_bin ]] || fail '找不到 conda.exe，请设置 CONDA_EXE。'
  run=("$conda_bin" run -n "${AUTODL_CONDA_ENV:-auto-gpu}" --no-capture-output)
  # 已安装且与锁文件匹配时直接复用运行时，避免每次清空开发依赖。
  if ! "$node_bin" - <<'JS'
const fs = require('node:fs');
const { isDeepStrictEqual } = require('node:util');
const lock = require('./desktop/package-lock.json').packages;
delete lock[''];
const local = 'desktop/node_modules/.package-lock.json';
process.exitCode = fs.existsSync(local) && isDeepStrictEqual(JSON.parse(fs.readFileSync(local)).packages, lock)
  && Object.keys(lock).every(dir => fs.existsSync('desktop/' + dir + '/package.json')) ? 0 : 1;
JS
  then
    npm ci --prefix desktop --include=dev --no-audit --no-fund
  fi
  [[ -f desktop/node_modules/electron/dist/autodl-watcher-desktop.exe ]] || npm run setup-runtime --prefix desktop
  "${run[@]}" python -s installer/build_backend.py
  args=()
  [[ $mode != --local-preview ]] || args+=(--local-preview)
  [[ $mode != --test-build ]] || args+=(--test-version "$2" --test-feed "$3")
  if [[ -n ${AUTODL_ELECTRON_ZIP:-} ]]; then args+=(--electron-zip "$(cygpath -am "$AUTODL_ELECTRON_ZIP")"); fi
  "$node_bin" installer/build-installer.mjs "${args[@]}"
fi
if [[ $mode == --local-preview ]]; then
  printf '本地预览包：%s\n' "$(cygpath -am "installer/dist/release/$version-project-local/autodl-setup-project-$version-x64-unsigned.exe")"
elif [[ $mode == --test-build ]]; then
  "$node_bin" installer/release-manifest.mjs --test-version "$2"
else
  "$node_bin" installer/release-manifest.mjs
fi
