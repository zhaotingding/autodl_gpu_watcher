[CmdletBinding()]
param([Parameter(Mandatory)][string]$OldPackage, [Parameter(Mandatory)][string]$NewFeed,
      [string]$Node = 'node.exe')
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$repo = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..'))
$testRoot = [IO.Path]::GetFullPath((Join-Path $repo 'installer/dist/test')) + '\'
$package = (Resolve-Path -LiteralPath $OldPackage).Path
$feed = (Resolve-Path -LiteralPath $NewFeed).Path
if (-not $package.StartsWith($testRoot, [StringComparison]::OrdinalIgnoreCase) -or
    -not $feed.StartsWith($testRoot, [StringComparison]::OrdinalIgnoreCase) -or
    [IO.Path]::GetFileName($package) -notmatch '^autodl-update-test-\d+\.\d+\.\d+-x64\.exe$') {
    throw '请使用 installer/dist/test 下的独立验收包和新版目录。'
}
$key = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\0abb133a-f2ee-5c74-b299-9b011ef42d4f'
$installKey = 'HKCU:\Software\0abb133a-f2ee-5c74-b299-9b011ef42d4f'
if ((Test-Path -LiteralPath $key) -or (Test-Path -LiteralPath $installKey) -or
     (Get-Process -Name autodl-update-test -ErrorAction SilentlyContinue)) { throw '本用户已有更新验收实例，请先核对其归属。' }
$stage = Join-Path $repo ('installer/dist/verification/release-' + [guid]::NewGuid().ToString('N'))
$directory = Join-Path $stage '测试程序'
$exe = Join-Path $directory 'autodl-update-test.exe'
New-Item -ItemType Directory -Path $stage | Out-Null
Push-Location -LiteralPath $repo
try {
    # 注册、启动、读回、卸载均在运行这个脚本的同一普通 Windows 用户上下文。
    $setup = Start-Process -FilePath $package -ArgumentList "/S /currentuser /D=$directory" -WindowStyle Hidden -Wait -PassThru
    if ($setup.ExitCode -ne 0 -or (Get-ItemPropertyValue -LiteralPath $key -Name DisplayIcon) -ne ($exe + ',0')) {
        throw '隔离安装未写入预期登记或程序目录。'
    }
    & $Node tests/installed_app_smoke.cjs $exe
    if ($LASTEXITCODE -ne 0) { throw '旧版安装入口或后台验收失败。' }
    & $Node tests/installed_update_smoke.cjs $exe $feed
    if ($LASTEXITCODE -ne 0) { throw '真实回环更新验收失败。' }
    if ((Get-ItemPropertyValue -LiteralPath $key -Name DisplayVersion) -ne [IO.Path]::GetFileName($feed)) {
        throw '更新后的 Windows 登记版本不符。'
    }
    & $Node tests/installed_platform_smoke.cjs $exe
    if ($LASTEXITCODE -ne 0) { throw '升级后平台与页面验收失败。' }
} finally {
    try {
        if ((Get-ItemProperty -LiteralPath $key -ErrorAction SilentlyContinue).DisplayIcon -eq ($exe + ',0')) {
            # 即使更新重开后的检查失败，也仅正常关闭本次唯一目录中带窗口的验收实例。
            foreach ($window in Get-Process -Name autodl-update-test -ErrorAction SilentlyContinue |
                     Where-Object { $_.Path -eq $exe -and $_.MainWindowHandle -ne 0 }) {
                if (-not $window.CloseMainWindow() -or -not $window.WaitForExit(30000)) { throw "验收窗口仍在使用 $exe" }
            }
            & "$repo/installer/uninstall.ps1" -TestBuild -Confirm:$false
            if ((Test-Path -LiteralPath $key) -or (Test-Path -LiteralPath $exe)) { throw '测试实例卸载未完成。' }
        }
    } finally { Pop-Location }
}
