@echo off
chcp 65001 >nul
title 划词翻译 - 一键升级到最新版
setlocal
set "BAT_DIR=%~dp0"
set "BAT_SELF=%~f0"

powershell.exe -NoProfile -ExecutionPolicy Bypass -Command "$lines = [System.IO.File]::ReadAllLines($env:BAT_SELF, [System.Text.UTF8Encoding]::new($false)); $idx = [Array]::IndexOf($lines, ':: === PS_START ==='); $code = ($lines[($idx+1)..($lines.Length-1)] -join [Environment]::NewLine); & ([ScriptBlock]::Create($code))"
set "RC=%ERRORLEVEL%"

if not "%RC%"=="0" (
    echo.
    echo [提示] 自动升级未完成，也可以直接打开下方地址手动下载最新版：
    echo https://github.com/jinluoxin559-cmd/selection-translator/releases/latest
)

echo.
pause
exit /b %RC%
:: === PS_START ===
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

Write-Host '========================================================' -ForegroundColor Cyan
Write-Host '         划词 & 截图翻译 - 一键自动升级工具' -ForegroundColor Cyan
Write-Host '========================================================' -ForegroundColor Cyan
Write-Host ''

try {
    $BatDir = ($env:BAT_DIR).TrimEnd('\')
    $DownloadUrl = 'https://github.com/jinluoxin559-cmd/selection-translator/releases/latest/download/SelectionTranslator.exe'
    $ApiUrl = 'https://api.github.com/repos/jinluoxin559-cmd/selection-translator/releases/latest'

    # 1. 自动查找旧版 SelectionTranslator.exe 路径
    Write-Host '[1/4] 正在查找本机已安装的划词翻译程序...' -ForegroundColor Cyan
    $TargetExe = $null

    # 优先从正在运行的进程获取准确路径
    $running = Get-Process -Name 'SelectionTranslator' -ErrorAction SilentlyContinue | Where-Object { $_.Path } | Select-Object -First 1
    if ($running -and (Test-Path -LiteralPath $running.Path)) {
        $TargetExe = $running.Path
        Write-Host "      已从运行中进程定位：$TargetExe"
    }

    # 其次从 Windows 开机自启注册表获取
    if (-not $TargetExe) {
        try {
            $regVal = (Get-ItemProperty -Path 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run' -Name 'SelectionTranslator' -ErrorAction SilentlyContinue).SelectionTranslator
            if ($regVal) {
                $cleaned = $regVal.Trim()
                if ($cleaned -match '^"([^"]+)"') {
                    $cleaned = $Matches[1]
                } else {
                    $cleaned = $cleaned.Trim('"')
                }
                if ($cleaned -and (Test-Path -LiteralPath $cleaned) -and $cleaned.ToLower().EndsWith('.exe')) {
                    $TargetExe = $cleaned
                    Write-Host "      已从开机自启项定位：$TargetExe"
                }
            }
        } catch {}
    }

    # 再次检查常见位置（当前脚本目录、桌面、下载目录）
    if (-not $TargetExe) {
        $candidates = @(
            (Join-Path $BatDir 'SelectionTranslator.exe'),
            (Join-Path $env:USERPROFILE 'Desktop\SelectionTranslator.exe'),
            (Join-Path $env:USERPROFILE 'Downloads\SelectionTranslator.exe'),
            (Join-Path $env:LOCALAPPDATA 'SelectionTranslator\SelectionTranslator.exe')
        )
        foreach ($c in $candidates) {
            if (Test-Path -LiteralPath $c) {
                $TargetExe = $c
                Write-Host "      已在本地目录定位：$TargetExe"
                break
            }
        }
    }

    # 仍未找到则默认安装到桌面
    if (-not $TargetExe) {
        $TargetExe = Join-Path $env:USERPROFILE 'Desktop\SelectionTranslator.exe'
        Write-Host "      未检测到旧版路径，将直接下载最新绿色版到桌面：$TargetExe" -ForegroundColor Yellow
    }

    # 查询最新版本号（仅作显示，即使 API 限流也不影响直链下载）
    $LatestVer = '最新版'
    try {
        $rel = Invoke-RestMethod -Uri $ApiUrl -Headers @{ 'User-Agent' = 'SelectionTranslator-Upgrader' } -TimeoutSec 8
        if ($rel.tag_name) { $LatestVer = $rel.tag_name }
    } catch {}

    # 2. 下载最新版 EXE
    Write-Host ''
    Write-Host "[2/4] 正在从 GitHub 下载 $LatestVer 安装包（约 47 MB），请稍候..." -ForegroundColor Cyan
    $TempDir = Join-Path $env:TEMP 'SelectionTranslator_update'
    New-Item -ItemType Directory -Force -Path $TempDir | Out-Null
    $NewExe = Join-Path $TempDir 'SelectionTranslator_latest.exe'
    if (Test-Path -LiteralPath $NewExe) { Remove-Item -LiteralPath $NewExe -Force -ErrorAction SilentlyContinue }

    $curlCmd = Get-Command 'curl.exe' -ErrorAction SilentlyContinue
    if ($curlCmd) {
        & $curlCmd.Source -fL --retry 2 --connect-timeout 15 --progress-bar -o $NewExe $DownloadUrl
        if ($LASTEXITCODE -ne 0) {
            throw "curl 下载失败（退出码 $LASTEXITCODE），请检查网络或代理设置。"
        }
    } else {
        $wc = New-Object System.Net.WebClient
        $wc.Headers.Add('User-Agent', 'SelectionTranslator-Upgrader')
        $wc.DownloadFile($DownloadUrl, $NewExe)
    }

    # 校验文件大小与 PE 文件头 (MZ)
    if (-not (Test-Path -LiteralPath $NewExe)) { throw '下载文件不存在。' }
    $size = (Get-Item -LiteralPath $NewExe).Length
    if ($size -lt 10MB) { throw "下载文件异常过小（$size 字节），可能被网络拦截，已中止升级。" }
    $fs = [System.IO.File]::OpenRead($NewExe)
    try {
        $b1 = $fs.ReadByte()
        $b2 = $fs.ReadByte()
    } finally {
        $fs.Close()
    }
    if ($b1 -ne 0x4D -or $b2 -ne 0x5A) { throw '下载的文件不是有效的 Windows 可执行程序（PE 校验失败）。' }
    Write-Host ("      下载并校验完成（{0:N1} MB）" -f ($size / 1MB)) -ForegroundColor Green

    # 3. 关闭旧版并安全覆盖
    Write-Host ''
    Write-Host '[3/4] 正在关闭旧版程序并替换文件...' -ForegroundColor Cyan
    Get-Process -Name 'SelectionTranslator' -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
    Start-Sleep -Milliseconds 800

    $TargetDir = [System.IO.Path]::GetDirectoryName($TargetExe)
    if (-not (Test-Path -LiteralPath $TargetDir)) { New-Item -ItemType Directory -Force -Path $TargetDir | Out-Null }
    $BackupExe = "$TargetExe.bak"
    $replaced = $false
    $lastErr = ''
    for ($i = 0; $i -lt 25; $i++) {
        try {
            if (Test-Path -LiteralPath $BackupExe) { Remove-Item -LiteralPath $BackupExe -Force -ErrorAction SilentlyContinue }
            if (Test-Path -LiteralPath $TargetExe) { Move-Item -LiteralPath $TargetExe -Destination $BackupExe -Force }
            Copy-Item -LiteralPath $NewExe -Destination $TargetExe -Force
            $replaced = $true
            break
        } catch {
            $lastErr = $_.Exception.Message
            if (-not (Test-Path -LiteralPath $TargetExe) -and (Test-Path -LiteralPath $BackupExe)) {
                try { Move-Item -LiteralPath $BackupExe -Destination $TargetExe -Force } catch {}
            }
            Start-Sleep -Milliseconds 400
        }
    }
    if (-not $replaced) { throw "无法替换目标文件（$TargetExe）：$lastErr" }
    Remove-Item -LiteralPath $BackupExe -Force -ErrorAction SilentlyContinue
    Remove-Item -LiteralPath $NewExe -Force -ErrorAction SilentlyContinue

    # 清理旧版残留的临时更新包
    Get-ChildItem -LiteralPath $TempDir -Filter 'SelectionTranslator_v*.exe' -ErrorAction SilentlyContinue | Remove-Item -Force -ErrorAction SilentlyContinue
    Remove-Item -LiteralPath (Join-Path $env:TEMP 'SelectionTranslator_apply_update.ps1') -Force -ErrorAction SilentlyContinue

    # 4. 启动新版程序
    Write-Host '[4/4] 正在启动新版划词翻译...' -ForegroundColor Cyan
    Start-Process -FilePath $TargetExe -ArgumentList '--updated' -WorkingDirectory $TargetDir

    Write-Host ''
    Write-Host '========================================================' -ForegroundColor Green
    Write-Host "  升级成功！已更新至 $LatestVer 并自动在后台启动" -ForegroundColor Green
    Write-Host "  程序位置：$TargetExe" -ForegroundColor Green
    Write-Host '  （以后有新版本直接在软件内点「检查更新 → 立即下载并更新」即可）' -ForegroundColor Green
    Write-Host '========================================================' -ForegroundColor Green
    exit 0
} catch {
    Write-Host ''
    Write-Host "[错误] $($_.Exception.Message)" -ForegroundColor Red
    exit 1
}
