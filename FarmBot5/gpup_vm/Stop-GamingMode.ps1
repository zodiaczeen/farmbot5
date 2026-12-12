<#
.SYNOPSIS
  Cleanly stops FarmBotGamingVM and the Memory Governor, returning 100% of RAM back to your Host PC.
#>
[CmdletBinding()]
param(
    [string]$VMName = "FarmBotGamingVM"
)

$ErrorActionPreference = "Continue"

Write-Host "Stopping FarmBot Memory Governor..." -ForegroundColor Cyan
Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -match 'FarmBot_MemGovernor\.py.*--watch' } | ForEach-Object {
    Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue
}

$vm = Get-VM -Name $VMName -ErrorAction SilentlyContinue
if ($vm -and $vm.State -ne "Off") {
    Write-Host "Shutting down '$VMName' cleanly (returning 100% of VM RAM to host)..." -ForegroundColor Cyan
    Stop-VM -Name $VMName -ErrorAction SilentlyContinue
    Start-Sleep -Seconds 3
    if ((Get-VM -Name $VMName).State -ne "Off") {
        Stop-VM -Name $VMName -TurnOff -Force
    }
}

$os = Get-CimInstance Win32_OperatingSystem
Write-Host ("DONE! Host Free RAM is now: {0} GB / {1} GB" -f `
    [math]::Round($os.FreePhysicalMemory/1MB, 2), [math]::Round($os.TotalVisibleMemorySize/1MB, 2)) -ForegroundColor Green
