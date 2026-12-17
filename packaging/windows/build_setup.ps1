param(
    [string]$ISCCPath,
    [ValidatePattern('^\d+\.\d+\.\d+$')]
    [string]$AppVersion = "0.1.2"
)

$ErrorActionPreference = "Stop"
$repo = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot "..\..")).Path
$cache = Join-Path $repo "阶段零技术验证\运行缓存"
$setupCache = Join-Path $cache "windows-installer"
$outputDir = Join-Path $setupCache "release"
$portable = Join-Path $cache "windows-portable\dist\BoardGuard"

if (-not $ISCCPath) {
    $cachedCompiler = Join-Path $setupCache "Inno Setup 7\ISCC.exe"
    if (Test-Path -LiteralPath $cachedCompiler -PathType Leaf) {
        $ISCCPath = $cachedCompiler
    } else {
        $compiler = Get-Command -Name ISCC.exe -CommandType Application -ErrorAction SilentlyContinue
        if ($compiler) { $ISCCPath = $compiler.Source }
    }
}
if (-not $ISCCPath -or -not (Test-Path -LiteralPath $ISCCPath -PathType Leaf)) {
    throw "找不到 Inno Setup 的 ISCC.exe，请通过 -ISCCPath 指定完整路径。"
}
$ISCCPath = (Resolve-Path -LiteralPath $ISCCPath).Path

& (Join-Path $PSScriptRoot "build_portable.ps1") -AppVersion $AppVersion
New-Item -ItemType Directory -Path $outputDir -Force | Out-Null

$iss = Join-Path $PSScriptRoot "BoardGuard.iss"
& $ISCCPath "--output-dir=$outputDir" "--define=PortableDir=$portable" "--define=AppVersion=$AppVersion" $iss
if ($LASTEXITCODE -ne 0) {
    throw "安装包构建失败（ISCC 退出码 $LASTEXITCODE）。"
}

$setup = Join-Path $outputDir "BoardGuard-Setup.exe"
$hash = (Get-FileHash -LiteralPath $setup -Algorithm SHA256).Hash.ToLowerInvariant()
"$hash  BoardGuard-Setup.exe" | Set-Content -LiteralPath "$setup.sha256" -Encoding ascii
Write-Host "安装包已生成 $setup"
