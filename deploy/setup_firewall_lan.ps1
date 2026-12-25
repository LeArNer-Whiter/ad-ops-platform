<#
.SYNOPSIS
  快手运营小型服务器 · Windows 防火墙白名单收口脚本（需管理员权限运行）。
.DESCRIPTION
  1. 仅放行指定局域网段访问 443（Caddy HTTPS 入口）；
  2. 显式阻止外部直接访问看板后端端口 8770 与本地转发代理端口 8899（程序本身已锁定 127.0.0.1，此处作双保险）。
.EXAMPLE
  powershell -ExecutionPolicy Bypass -File deploy\setup_firewall_lan.ps1 -LanSubnet "192.0.2.0/24"
#>
param(
    [string]$LanSubnet = "192.0.2.0/24",
    [int]$HttpsPort = 443
)

$ErrorActionPreference = "Stop"

Write-Host "[1/3] 清理旧规则（若存在）..."
Remove-NetFirewallRule -DisplayName "KuaishouOps-HTTPS-LAN" -ErrorAction SilentlyContinue
Remove-NetFirewallRule -DisplayName "KuaishouOps-Block-8770" -ErrorAction SilentlyContinue
Remove-NetFirewallRule -DisplayName "KuaishouOps-Block-8899" -ErrorAction SilentlyContinue

Write-Host "[2/3] 放行局域网段 $LanSubnet 访问 TCP $HttpsPort..."
New-NetFirewallRule `
    -DisplayName "KuaishouOps-HTTPS-LAN" `
    -Direction Inbound `
    -Protocol TCP `
    -LocalPort $HttpsPort `
    -RemoteAddress $LanSubnet `
    -Action Allow | Out-Null

Write-Host "[3/3] 显式禁止外部访问 8770（看板后端）与 8899（本地转发代理）..."
New-NetFirewallRule `
    -DisplayName "KuaishouOps-Block-8770" `
    -Direction Inbound `
    -Protocol TCP `
    -LocalPort 8770 `
    -Action Block | Out-Null

New-NetFirewallRule `
    -DisplayName "KuaishouOps-Block-8899" `
    -Direction Inbound `
    -Protocol TCP `
    -LocalPort 8899 `
    -Action Block | Out-Null

Write-Host "完成：当前入站规则状态："
Get-NetFirewallRule -DisplayName "KuaishouOps-*" | Select-Object DisplayName, Enabled, Action
