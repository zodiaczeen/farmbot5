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
    Write-Host "Exporting guest game saves and shutting down '$VMName' cleanly..." -ForegroundColor Cyan
    $stoppedViaBridge = $false
    # Prefer live FarmBot host /api/vm/stop or VmGamingBridge.shutdown_vm() so save export runs & settles first!
    $bridgePy = Join-Path (Split-Path $PSScriptRoot -Parent) 'vm_bridge.py'
    if (Test-Path $bridgePy) {
        try {
            $pyDir = (Split-Path $bridgePy -Parent).Replace("'", "''")
            $vmEsc = $VMName.Replace("'", "''")
            $out = & python -c "import sys, json; sys.path.insert(0, r'$pyDir'); import vm_bridge; b = vm_bridge.VmGamingBridge(vm_name='$vmEsc'); print(json.dumps(b.shutdown_vm(reason='stop_gaming_mode_ps1')))" 2>&1
            if ($LASTEXITCODE -eq 0) {
                $stoppedViaBridge = $true
                Write-Host "Bridge shutdown result: $out" -ForegroundColor Gray
            }
        } catch {
            Write-Warning "Bridge shutdown fallback error: $($_.Exception.Message)"
        }
    }
    $vm = Get-VM -Name $VMName -ErrorAction SilentlyContinue
    if (-not $stoppedViaBridge -and $vm -and $vm.State -ne "Off") {
        Stop-VM -Name $VMName -ErrorAction SilentlyContinue
        $deadline = (Get-Date).AddSeconds(30)
        while ((Get-Date) -lt $deadline) {
            if ((Get-VM -Name $VMName -ErrorAction SilentlyContinue).State -eq "Off") { break }
            Start-Sleep -Seconds 1
        }
        if ((Get-VM -Name $VMName -ErrorAction SilentlyContinue).State -ne "Off") {
            Write-Warning "VM '$VMName' did not shut down gracefully within 30s; skipping hard power-off to protect saves. Run 'Stop-VM -Name $VMName -TurnOff -Force' manually if required."
        }
    }
}

$os = Get-CimInstance Win32_OperatingSystem
Write-Host ("DONE! Host Free RAM is now: {0} GB / {1} GB" -f `
    [math]::Round($os.FreePhysicalMemory/1MB, 2), [math]::Round($os.TotalVisibleMemorySize/1MB, 2)) -ForegroundColor Green
