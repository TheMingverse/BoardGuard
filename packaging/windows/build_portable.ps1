<#
.SYNOPSIS
    构建 BoardGuard Windows x64 自包含目录测试版（BoardGuard.exe）。
.DESCRIPTION
    使用本机 Python 3.13 x64 在 Git 忽略目录 阶段零技术验证\运行缓存\windows-portable 下
    创建独立虚拟环境，安装 PyInstaller==6.22.3，并按 packaging\windows\BoardGuard.spec
    生成目录版成品。构建产物和缓存均保留在运行缓存中，不污染仓库工作区。
#>
param(
    [string]$PythonExe = "python",
    [string]$PyInstallerVersion = "6.22.3",
    [switch]$CleanVenv
)

$ErrorActionPreference = "Stop"

$RepoRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot "..\..")).Path
$SpecPath = Join-Path $PSScriptRoot "BoardGuard.spec"
$CacheRoot = Join-Path $RepoRoot "阶段零技术验证\运行缓存\windows-portable"
$VenvDir = Join-Path $CacheRoot "venv-py313"
$VenvPython = Join-Path $VenvDir "Scripts\python.exe"
$WorkPath = Join-Path $CacheRoot "work"
$DistPath = Join-Path $CacheRoot "dist"
$OutputDir = Join-Path $DistPath "BoardGuard"

if (-not (Test-Path -LiteralPath $SpecPath)) {
    throw "未找到 PyInstaller 配置文件：$SpecPath"
}

Write-Host "[1/5] 检查本机 Python 3.13 x64 环境..."
$pyCheck = & $PythonExe -B -X utf8 -c "import json, platform, struct, sys; print(json.dumps({'executable': sys.executable, 'version': platform.python_version(), 'major_minor': list(sys.version_info[:2]), 'bits': struct.calcsize('P') * 8, 'platform': sys.platform}))"
if ($LASTEXITCODE -ne 0) {
    throw "无法执行 Python：$PythonExe"
}
$pyInfo = $pyCheck | ConvertFrom-Json
if ($pyInfo.platform -ne "win32" -or $pyInfo.bits -ne 64 -or $pyInfo.major_minor[0] -ne 3 -or $pyInfo.major_minor[1] -ne 13) {
    throw "构建要求 Windows x64 Python 3.13，当前为：Python $($pyInfo.version) ($($pyInfo.bits)-bit, $($pyInfo.platform))"
}
Write-Host "      Python $($pyInfo.version) ($($pyInfo.bits)-bit) - $($pyInfo.executable)"

New-Item -ItemType Directory -Path $CacheRoot -Force | Out-Null

if ($CleanVenv -and (Test-Path -LiteralPath $VenvDir)) {
    Write-Host "[2/5] 清理旧虚拟环境：$VenvDir"
    Remove-Item -LiteralPath $VenvDir -Recurse -Force
}

if (-not (Test-Path -LiteralPath $VenvPython)) {
    Write-Host "[2/5] 创建独立构建虚拟环境：$VenvDir"
    & $PythonExe -m venv $VenvDir
    if ($LASTEXITCODE -ne 0) {
        throw "创建构建虚拟环境失败（退出码 $LASTEXITCODE）"
    }
} else {
    Write-Host "[2/5] 复用已有构建虚拟环境：$VenvDir"
}

Write-Host "[3/5] 核对并安装 PyInstaller==$PyInstallerVersion ..."
$verProbe = & $VenvPython -B -X utf8 -c "import importlib.metadata as m
try:
    print(m.version('pyinstaller'))
except m.PackageNotFoundError:
    print('')"
if ($LASTEXITCODE -ne 0) {
    throw "检查 PyInstaller 版本失败（退出码 $LASTEXITCODE）"
}
$currentVer = (($verProbe | Select-Object -First 1) -as [string]).Trim()

if ($currentVer -ne $PyInstallerVersion) {
    & $VenvPython -m pip install --disable-pip-version-check "PyInstaller==$PyInstallerVersion"
    if ($LASTEXITCODE -ne 0) {
        throw "安装 PyInstaller==$PyInstallerVersion 失败（退出码 $LASTEXITCODE）"
    }
    $verProbe = & $VenvPython -B -X utf8 -c "import importlib.metadata as m; print(m.version('pyinstaller'))"
    if ($LASTEXITCODE -ne 0) {
        throw "无法读取已安装的 PyInstaller 版本"
    }
    $currentVer = ($verProbe | Select-Object -First 1).Trim()
}
if ($currentVer -ne $PyInstallerVersion) {
    throw "PyInstaller 版本不符：期望 $PyInstallerVersion，实际 $currentVer"
}
Write-Host "      PyInstaller $currentVer 就绪"

Write-Host "[4/5] 执行 PyInstaller 目录版构建..."
Push-Location -LiteralPath $RepoRoot
try {
    & $VenvPython -B -X utf8 -m PyInstaller `
        --clean `
        --noconfirm `
        --workpath $WorkPath `
        --distpath $DistPath `
        $SpecPath
    if ($LASTEXITCODE -ne 0) {
        throw "PyInstaller 构建失败（退出码 $LASTEXITCODE）"
    }
} finally {
    Pop-Location
}

Write-Host "[5/5] 校验成品目录关键运行文件..."
$requiredRelPaths = @(
    "BoardGuard.exe",
    "_internal\核心工具\修改原理图属性.js",
    "_internal\核心工具\独立验收.py",
    "_internal\核心工具\规则样例\U2说明字段验收规则.json",
    "_internal\阶段零技术验证\实验脚本\读取嘉立创工程.js",
    "_internal\阶段零技术验证\实验脚本\运行变更实验.py"
)
foreach ($rel in $requiredRelPaths) {
    $full = Join-Path $OutputDir $rel
    if (-not (Test-Path -LiteralPath $full)) {
        throw "成品目录缺少必需运行文件：$full"
    }
}

$gitCommit = ""
if (Test-Path -LiteralPath (Join-Path $RepoRoot ".git")) {
    $gitOut = & git -C $RepoRoot rev-parse --short HEAD
    if ($LASTEXITCODE -eq 0 -and $gitOut) {
        $gitCommit = (($gitOut | Select-Object -First 1) -as [string]).Trim()
    }
}

$buildInfoPath = Join-Path $CacheRoot "build-info.json"
$buildInfo = [ordered]@{
    built_at            = (Get-Date).ToString("o")
    git_commit          = $gitCommit
    python_version      = $pyInfo.version
    python_bits         = $pyInfo.bits
    pyinstaller_version = $currentVer
    spec_path           = $SpecPath
    venv_dir            = $VenvDir
    output_dir          = $OutputDir
    executable_path     = (Join-Path $OutputDir "BoardGuard.exe")
    verified_files      = $requiredRelPaths
}
$buildInfoJson = $buildInfo | ConvertTo-Json -Depth 4
[System.IO.File]::WriteAllText($buildInfoPath, $buildInfoJson + "`n", (New-Object System.Text.UTF8Encoding($false)))

Write-Host ""
Write-Host "构建成功！"
Write-Host "  成品目录：$OutputDir"
Write-Host "  启动程序：$(Join-Path $OutputDir 'BoardGuard.exe')"
Write-Host "  构建记录：$buildInfoPath"
