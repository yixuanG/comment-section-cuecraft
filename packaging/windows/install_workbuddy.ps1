<#
.SYNOPSIS
    comment-section-cuecraft Windows / WorkBuddy 一键离线安装脚本。
.DESCRIPTION
    1. 自动检测本机 Python 3.11+（或 uv），在 %LOCALAPPDATA%\comment-section-cuecraft\venv 建立独立虚拟环境；
    2. 100% 离线安装随包 wheels/ 目录下的 comment-section-cuecraft 与 filelock；
    3. 初始化 %USERPROFILE%\.config\comment-section-cuecraft\config.toml（已有配置绝不覆盖）与 SQLite 数据库；
    4. 自动备份并合并写入 %USERPROFILE%\.workbuddy\mcp.json；
    5. 对安装后的 MCP 服务执行真实 stdio 握手与 get_status 自检。
.EXAMPLE
    powershell -NoProfile -ExecutionPolicy Bypass -File .\install_workbuddy.ps1
.EXAMPLE
    powershell -NoProfile -ExecutionPolicy Bypass -File .\install_workbuddy.ps1 -Mode read-only
.EXAMPLE
    powershell -NoProfile -ExecutionPolicy Bypass -File .\install_workbuddy.ps1 -Mode workbench -WithConnectionOrigin
#>
[CmdletBinding()]
param(
    [ValidateSet("read-only", "workbench")]
    [string]$Mode = "workbench",

    [string]$ServerName = "cuecraft",

    [string]$InstallRoot = "",

    [string]$ConfigPath = "",

    [string]$WorkBuddyMcpJson = "",

    [switch]$WithConnectionOrigin,

    [switch]$SkipWorkBuddyConfig
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

try {
    [Console]::InputEncoding = New-Object System.Text.UTF8Encoding($false)
    [Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
} catch {
    # 非交互管道环境忽略编码设置异常
}
$env:PYTHONUTF8 = "1"

if ($ServerName -notmatch '^[a-z][a-z0-9-]{0,31}$') {
    throw "参数 -ServerName 不合法（$ServerName），必须匹配 ^[a-z][a-z0-9-]{0,31}$。"
}

$BundleRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$WheelsDir = Join-Path $BundleRoot "wheels"
$HelperScript = Join-Path $BundleRoot "installer_helper.py"
$ConfigTemplate = Join-Path $BundleRoot "config.example.toml"

if (-not (Test-Path -LiteralPath $WheelsDir -PathType Container)) {
    throw "找不到离线安装包目录：$WheelsDir。请确认已完整解压 Windows 交付压缩包。"
}
if (-not (Test-Path -LiteralPath $HelperScript -PathType Leaf)) {
    throw "找不到安装辅助脚本：$HelperScript。"
}
if (-not (Test-Path -LiteralPath $ConfigTemplate -PathType Leaf)) {
    throw "找不到配置示例文件：$ConfigTemplate。"
}

if ([string]::IsNullOrWhiteSpace($InstallRoot)) {
    $LocalBase = if (-not [string]::IsNullOrWhiteSpace($env:LOCALAPPDATA)) {
        $env:LOCALAPPDATA
    } else {
        Join-Path $env:USERPROFILE "AppData\Local"
    }
    $InstallRoot = Join-Path $LocalBase "comment-section-cuecraft"
}
if ([string]::IsNullOrWhiteSpace($ConfigPath)) {
    $ConfigPath = Join-Path $env:USERPROFILE ".config\comment-section-cuecraft\config.toml"
}
if ([string]::IsNullOrWhiteSpace($WorkBuddyMcpJson)) {
    $WorkBuddyMcpJson = Join-Path $env:USERPROFILE ".workbuddy\mcp.json"
}

function Test-Python311 {
    param(
        [string]$Exe,
        [string[]]$PrefixArgs = @()
    )
    if ([string]::IsNullOrWhiteSpace($Exe)) {
        return $null
    }
    try {
        $probeArgs = @()
        if ($PrefixArgs.Count -gt 0) {
            $probeArgs += $PrefixArgs
        }
        $probeArgs += @("-c", "import sys; sys.exit(1) if sys.version_info < (3, 11) else print(sys.executable)")
        $resolved = & $Exe @probeArgs 2>$null
        if ($LASTEXITCODE -eq 0 -and -not [string]::IsNullOrWhiteSpace($resolved)) {
            $firstLine = ($resolved | Select-Object -First 1).ToString().Trim()
            if (Test-Path -LiteralPath $firstLine -PathType Leaf) {
                return $firstLine
            }
        }
    } catch {
        return $null
    }
    return $null
}

function Find-LocalPython311 {
    $pyLauncher = Get-Command "py" -ErrorAction SilentlyContinue
    if ($null -ne $pyLauncher) {
        foreach ($ver in @("-3.13", "-3.12", "-3.11", "-3")) {
            $hit = Test-Python311 -Exe $pyLauncher.Source -PrefixArgs @($ver)
            if ($null -ne $hit) { return $hit }
        }
    }

    foreach ($name in @("python", "python3")) {
        $cmd = Get-Command $name -ErrorAction SilentlyContinue
        if ($null -ne $cmd) {
            $hit = Test-Python311 -Exe $cmd.Source
            if ($null -ne $hit) { return $hit }
        }
    }

    $globs = @(
        (Join-Path $env:LOCALAPPDATA "Programs\Python\Python3*\python.exe"),
        "C:\Python3*\python.exe",
        (Join-Path $env:ProgramFiles "Python3*\python.exe")
    )
    foreach ($pattern in $globs) {
        $items = @(Get-Item -Path $pattern -ErrorAction SilentlyContinue | Sort-Object FullName -Descending)
        foreach ($candidate in $items) {
            if ($null -eq $candidate) { continue }
            $hit = Test-Python311 -Exe $candidate.FullName
            if ($null -ne $hit) { return $hit }
        }
    }
    return $null
}

$VenvDir = Join-Path $InstallRoot "venv"
$VenvPython = Join-Path $VenvDir "Scripts\python.exe"
$UvCmd = Get-Command "uv" -ErrorAction SilentlyContinue

Write-Host "[1/4] 检查 Python 3.11+ 运行环境..."
$BasePython = Find-LocalPython311

New-Item -ItemType Directory -Path $InstallRoot -Force | Out-Null

$NeedCreateVenv = $true
if (Test-Path -LiteralPath $VenvPython -PathType Leaf) {
    $existingOk = Test-Python311 -Exe $VenvPython
    if ($null -ne $existingOk) {
        $NeedCreateVenv = $false
        Write-Host "      复用已有独立虚拟环境：$VenvDir"
    } else {
        Write-Host "      检测到旧虚拟环境不可用，正在重建：$VenvDir"
        Remove-Item -LiteralPath $VenvDir -Recurse -Force
    }
}

if ($NeedCreateVenv) {
    if ($null -ne $BasePython) {
        Write-Host "      使用本机 Python：$BasePython"
        & $BasePython -m venv $VenvDir
        if ($LASTEXITCODE -ne 0) {
            throw "创建虚拟环境失败（$VenvDir）。"
        }
    } elseif ($null -ne $UvCmd) {
        Write-Host "      本机未找到 Python 3.11+，使用 uv 创建虚拟环境..."
        & $UvCmd.Source venv $VenvDir --python 3.12 --seed
        if ($LASTEXITCODE -ne 0) {
            throw "使用 uv 创建虚拟环境失败。"
        }
    } else {
        Write-Error @"
未检测到可用的 Python 3.11+ 或 uv。请先任选其一安装后再重跑本脚本：
  方案 A（推荐）：winget install -e --id Python.Python.3.12
  方案 B（uv）：  winget install -e --id astral-sh.uv
安装完成后重新打开终端（或让 WorkBuddy 重跑本脚本）即可。
"@
        exit 1
    }
}

if (-not (Test-Path -LiteralPath $VenvPython -PathType Leaf)) {
    throw "虚拟环境缺少 python.exe：$VenvPython"
}

Write-Host "[2/4] 离线安装 comment-section-cuecraft 与依赖（无需联网）..."
$hasPip = $false
try {
    & $VenvPython -m pip --version *> $null
    if ($LASTEXITCODE -eq 0) { $hasPip = $true }
} catch {
    $hasPip = $false
}

if (-not $hasPip) {
    try {
        & $VenvPython -m ensurepip --upgrade *> $null
        if ($LASTEXITCODE -eq 0) { $hasPip = $true }
    } catch {
        $hasPip = $false
    }
}

if ($hasPip) {
    & $VenvPython -m pip install --no-index --find-links $WheelsDir --upgrade --force-reinstall --no-warn-script-location comment-section-cuecraft
    if ($LASTEXITCODE -ne 0) {
        throw "离线安装 wheel 失败，请检查 $WheelsDir 内容是否完整。"
    }
} elseif ($null -ne $UvCmd) {
    & $UvCmd.Source pip install --python $VenvPython --no-index --find-links $WheelsDir --reinstall comment-section-cuecraft
    if ($LASTEXITCODE -ne 0) {
        throw "使用 uv 离线安装 wheel 失败。"
    }
} else {
    throw "虚拟环境缺少 pip 且系统未安装 uv，无法安装离线 wheel。"
}

Write-Host "[3/4] 初始化配置、数据库并写入 WorkBuddy MCP 配置..."
$helperArgs = @(
    "-I",
    $HelperScript,
    "--venv-python", $VenvPython,
    "--config", $ConfigPath,
    "--config-template", $ConfigTemplate,
    "--mcp-json", $WorkBuddyMcpJson,
    "--server-name", $ServerName,
    "--mode", $Mode
)
if ($WithConnectionOrigin) {
    $helperArgs += "--with-connection-origin"
}
if ($SkipWorkBuddyConfig) {
    $helperArgs += "--skip-workbuddy-config"
}

Write-Host "[4/4] 执行真实 MCP stdio 握手与状态自检..."
& $VenvPython @helperArgs
if ($LASTEXITCODE -ne 0) {
    throw "配置初始化或 MCP 握手自检失败（退出码 $LASTEXITCODE）。"
}
