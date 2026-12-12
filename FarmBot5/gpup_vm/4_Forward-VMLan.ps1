<#
.SYNOPSIS
  Step 4 (HOST ADMIN): Automatically detects FarmBotGamingVM's Default Switch IP
  and forwards LAN Host port 8766 -> VM port 8765 (<0.5 ms latency, zero Wi-Fi bridging glitches).
#>
[CmdletBinding()]
param(
    [string]$VMName = "FarmBotGamingVM",
    [int]$HostPort = 8766,
    [int]$VMPort = 8765
)

$ErrorActionPreference = "Stop"

$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin) {
    Write-Error "Please run this script in Terminal (Admin)!"
    exit 1
}

$vmIps = (Get-VMNetworkAdapter -VMName $VMName).IPAddresses | Where-Object { $_ -match '^\d+\.\d+\.\d+\.\d+$' }
$vmIp = $vmIps | Select-Object -First 1
if (-not $vmIp) {
    Write-Error "Could not detect an IPv4 address for '$VMName'. Make sure the VM is running and booted into Windows."
    exit 1
}

Write-Host "Forwarding Host LAN 0.0.0.0:$HostPort -> VM ${vmIp}:$VMPort..." -ForegroundColor Cyan
netsh interface portproxy delete v4tov4 listenport=$HostPort listenaddress=0.0.0.0 2>$null | Out-Null
netsh interface portproxy add v4tov4 listenport=$HostPort listenaddress=0.0.0.0 connectport=$VMPort connectaddress=$vmIp
New-NetFirewallRule -DisplayName "FarmBot5 GamingVM Proxy $HostPort" -Direction Inbound -Protocol TCP -LocalPort $HostPort -Action Allow -ErrorAction SilentlyContinue | Out-Null

$hostLanIp = (Get-NetIPAddress -AddressFamily IPv4 | Where-Object {
    $_.InterfaceAlias -match 'Wi-Fi|Ethernet' -and $_.InterfaceAlias -notmatch 'vEthernet' -and $_.IPAddress -notlike '169.254.*'
} | Select-Object -First 1).IPAddress

Write-Host "DONE! On your Pixel (same Wi-Fi), connect to: http://${hostLanIp}:${HostPort}" -ForegroundColor Green
