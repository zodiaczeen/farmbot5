<#
.SYNOPSIS
  Smart 1-Click Gaming Mode Launcher (Pool A Dual-Monitor Priority + Pool B 5-10GB Auto-Sized Gaming VM).
  1. Non-destructively trims inactive background apps (NEVER closes your tabs/VS Code or touches active screen!).
  2. Auto-calculates optimal Pool B RAM within [5..10 GB] based on free host RAM while protecting Pool A.
  3. Boots FarmBotGamingVM headless, starts the live Pool A Memory Governor, and forwards LAN port 8766 -> VM:8765.
#>
[CmdletBinding()]
param(
    [string]$VMName = "FarmBotGamingVM",
    [double]$MinGB = 5.0,
    [double]$MaxGB = 10.0,
    [double]$ReserveHostGB = 5.5,
    [switch]$ShowWindow
)

$ErrorActionPreference = "Stop"

$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin) {
    Write-Error "Please run Start-GamingMode.ps1 in Terminal (Admin)!"
    exit 1
}

$py = "C:\Users\ayush\AppData\Local\Programs\Python\Python311\python.exe"
if (-not (Test-Path $py)) { $py = "python" }
$govScript = Join-Path $PSScriptRoot "FarmBot_MemGovernor.py"

Write-Host "=== [1/4] Pool A Trim & Adaptive Pool B RAM Sizing (${MinGB}-${MaxGB} GB) ===" -ForegroundColor Cyan
$planJson = & $py $govScript --plan --min-gb $MinGB --max-gb $MaxGB --reserve-a-gb $ReserveHostGB
$plan = $planJson | ConvertFrom-Json

Write-Host ("  Host Available RAM : {0} MB -> {1} MB (+{2} MB reclaimed from {3} idle procs)" -f `
    $plan.trim.before_avail_mb, $plan.trim.after_avail_mb, $plan.trim.freed_avail_mb, $plan.trim.trimmed_procs) -ForegroundColor Green
Write-Host ("  Protected Active   : {0}" -f ($plan.trim.protected_fg_names -join ', ')) -ForegroundColor DarkGray
Write-Host ("  Auto-Allocated VM  : {0} GB ({1} MB)  [Pool B bounds: {2}-{3} GB | Pool A reserve: {4} GB]" -f `
    $plan.recommended_vm_gb, $plan.recommended_vm_mb, $MinGB, $MaxGB, $ReserveHostGB) -ForegroundColor Yellow

$vm = Get-VM -Name $VMName -ErrorAction Stop
if ($vm.State -eq "Off") {
    $bytes = [int64]($plan.recommended_vm_mb) * 1MB
    Write-Host "=== [2/4] Setting $VMName static GPU-P RAM to $($plan.recommended_vm_gb) GB & Starting ===" -ForegroundColor Cyan
    Set-VMMemory -VMName $VMName -StartupBytes $bytes -DynamicMemoryEnabled $false
    Start-VM -Name $VMName
} else {
    Write-Host "=== [2/4] $VMName is already running ($($vm.State)) ===" -ForegroundColor Green
}

Write-Host "=== [3/4] Starting Background Pool A Priority Memory Governor ===" -ForegroundColor Cyan
# Kill any previous governor watcher so only 1 runs
Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -match 'FarmBot_MemGovernor\.py.*--watch' } | ForEach-Object {
    Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue
}
$pyw = $py -replace 'python\.exe$', 'pythonw.exe'
if (-not (Test-Path $pyw)) { $pyw = $py }
Start-Process $pyw -ArgumentList "`"$govScript`" --watch --low-water-mb 1600 --interval 5" -WindowStyle Hidden

if ($ShowWindow) {
    Start-Process vmconnect.exe -ArgumentList "localhost `"$VMName`""
}

Write-Host "=== [4/4] Waiting for VM network & forwarding LAN :8766 -> VM:8765 ===" -ForegroundColor Cyan
$fwd = Join-Path $PSScriptRoot "4_Forward-VMLan.ps1"
$forwarded = $false
for ($i = 0; $i -lt 12; $i++) {
    $ip = (Get-VMNetworkAdapter -VMName $VMName).IPAddresses | Where-Object { $_ -match '^\d+\.\d+\.\d+\.\d+$' } | Select-Object -First 1
    if ($ip) {
        & $fwd -VMName $VMName
        $forwarded = $true
        break
    }
    Start-Sleep -Seconds 2
}
if (-not $forwarded) {
    Write-Host "VM is still booting (or Windows Setup is running) — run 4_Forward-VMLan.ps1 once booted to Desktop." -ForegroundColor Yellow
}
