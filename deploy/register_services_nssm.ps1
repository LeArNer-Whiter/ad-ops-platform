<#
.SYNOPSIS
  使用 NSSM 将看板、本地代理、反向代理注册为 Windows 系统服务（开机自启 + 崩溃自愈）。
.DESCRIPTION
  注意：本脚本不会改动 Windows 计划任务 KuaishouBaodi（保底机器人）。
  使用前请先下载 nssm.exe 并放入 <项目根>\tools\nssm.exe（不提交 Git）。
.EXAMPLE
  powershell -ExecutionPolicy Bypass -File deploy\register_services_nssm.ps1 -RootDir "C:\srv\ad-ops" -PythonExe "python.exe" -EnableCaddy
#>
param(
    [string]$RootDir = "C:\srv\ad-ops",
    [string]$PythonExe = "python.exe",
    [switch]$EnableCaddy
)

$ErrorActionPreference = "Stop"
$Nssm = Join-Path $RootDir "tools\nssm.exe"
$LogDir = Join-Path $RootDir "logs"

if (-not (Test-Path $Nssm)) {
    throw "未找到 $Nssm，请先下载 nssm.exe 放置到 tools\nssm.exe"
}
New-Item -ItemType Directory -Force -Path $LogDir | Out-Null

function Register-Service {
    param([string]$Name, [string]$Exe, [string]$Args, [string]$WorkDir, [string]$LogPrefix)
    Write-Host "注册服务 $Name ..."
    & $Nssm stop $Name 2>$null | Out-Null
    & $Nssm remove $Name confirm 2>$null | Out-Null
    & $Nssm install $Name $Exe $Args
    & $Nssm set $Name AppDirectory $WorkDir
    & $Nssm set $Name Start SERVICE_AUTO_START
    & $Nssm set $Name AppRestartDelay 5000
    & $Nssm set $Name AppStdout (Join-Path $LogDir "$LogPrefix.stdout.log")
    & $Nssm set $Name AppStderr (Join-Path $LogDir "$LogPrefix.stderr.log")
    & $Nssm set $Name AppRotateFiles 1
    & $Nssm set $Name AppRotateBytes 10485760
}

$AppDir = Join-Path $RootDir "app"
Register-Service -Name "KuaishouLocalProxySvc" -Exe $PythonExe -Args "local_proxy.py" -WorkDir $AppDir -LogPrefix "svc_local_proxy"
Register-Service -Name "KuaishouDashboardSvc" -Exe $PythonExe -Args "dashboard.py --host 127.0.0.1 --port 8770" -WorkDir $AppDir -LogPrefix "svc_dashboard"

if ($EnableCaddy) {
    $CaddyExe = Join-Path $RootDir "tools\caddy.exe"
    $Caddyfile = Join-Path $RootDir "tools\Caddyfile"
    if (-not (Test-Path $CaddyExe)) { throw "未找到 $CaddyExe" }
    if (-not (Test-Path $Caddyfile)) { throw "未找到 $Caddyfile" }
    Register-Service -Name "KuaishouCaddySvc" -Exe $CaddyExe -Args "run --config `"$Caddyfile`"" -WorkDir $RootDir -LogPrefix "svc_caddy"
}

Write-Host "服务注册完成。请先停用旧的同名计划任务（仅看板与代理，绝不停 KuaishouBaodi），再执行："
Write-Host "  Start-Service KuaishouLocalProxySvc, KuaishouDashboardSvc"
if ($EnableCaddy) { Write-Host "  Start-Service KuaishouCaddySvc" }
