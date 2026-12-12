<#
.SYNOPSIS
  One-time Host Admin setup: Shares Host D:\ as internal-only SMB share 'FarmBotGames'
  for FarmBotGamingVM (Z:\ inside the VM over the 10 Gbps Hyper-V Default Switch - 0 GB duplicated!).
  Scoped strictly to Hyper-V Default Switch subnet (NOT exposed to Wi-Fi/public networks).
#>
[CmdletBinding()]
param(
    [string]$SharePath = "D:\",
    [string]$ShareName = "FarmBotGames",
    [string]$ShareUser = "vmshare",
    [string]$SharePass = "FarmBotVM123!"
)

$ErrorActionPreference = "Stop"

$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin) {
    Write-Error "Please run 5_Share-GamesToVM.ps1 in Terminal (Admin)!"
    exit 1
}

Write-Host "=== [1/3] Creating dedicated local share user '$ShareUser' (no interactive sign-in needed) ===" -ForegroundColor Cyan
$secPass = ConvertTo-SecureString $SharePass -AsPlainText -Force
$existing = Get-LocalUser -Name $ShareUser -ErrorAction SilentlyContinue
if (-not $existing) {
    New-LocalUser -Name $ShareUser -Password $secPass -PasswordNeverExpires -UserMayNotChangePassword -Description "FarmBot5 Hyper-V Gaming VM read-only/game share account" | Out-Null
    Write-Host "Created local user '$ShareUser'." -ForegroundColor Green
} else {
    Set-LocalUser -Name $ShareUser -Password $secPass | Out-Null
    Write-Host "Updated password for existing user '$ShareUser'." -ForegroundColor Green
}

Write-Host "=== [2/3] Creating SMB share '$ShareName' -> $SharePath ===" -ForegroundColor Cyan
$oldShare = Get-SmbShare -Name $ShareName -ErrorAction SilentlyContinue
if ($oldShare) {
    Remove-SmbShare -Name $ShareName -Force
}
New-SmbShare -Name $ShareName -Path $SharePath -FullAccess $ShareUser, "$env:USERNAME" | Out-Null
# Grant NTFS ReadAndExecute (and Modify on game folders if needed for shader/config files)
icacls $SharePath /grant "${ShareUser}:(OI)(CI)(RX)" /T /C /Q 2>$null | Out-Null
foreach ($gdir in @("D:\Elden Ring", "D:\Black Myth Wukong", "D:\Games", "D:\SteamLibrary")) {
    if (Test-Path $gdir) {
        icacls $gdir /grant "${ShareUser}:(OI)(CI)(M)" /T /C /Q 2>$null | Out-Null
    }
}

Write-Host "=== [3/3] Opening Windows Firewall SMB (445) ONLY for Hyper-V Default Switch (172.16.0.0/12) ===" -ForegroundColor Cyan
Remove-NetFirewallRule -DisplayName "FarmBot5 Hyper-V VM SMB Share" -ErrorAction SilentlyContinue
New-NetFirewallRule -DisplayName "FarmBot5 Hyper-V VM SMB Share" `
    -Direction Inbound -Protocol TCP -LocalPort 445 `
    -RemoteAddress "172.16.0.0/12" -Action Allow | Out-Null

$gw = (Get-NetIPAddress -AddressFamily IPv4 | Where-Object { $_.InterfaceAlias -match 'Default Switch' } | Select-Object -First 1).IPAddress
Write-Host ""
Write-Host "=== DONE! ===" -ForegroundColor Green
Write-Host "Host share ready at: \\$gw\$ShareName -> $SharePath (10 Gbps internal Hyper-V only)" -ForegroundColor Cyan
Write-Host "FarmBot5 vm_bridge will now auto-mount Z:\ inside FarmBotGamingVM on every boot!" -ForegroundColor Yellow
