<#
.SYNOPSIS
Fixes Windows 11 Hybrid Intel+NVIDIA RTX GPU-P Desktop Freezes (LKD_0x1B8 DWM Blackscreen).

.DESCRIPTION
When closing DX12 games (like Elden Ring) inside a Hyper-V GPU-P VM on a hybrid Intel UHD + NVIDIA RTX laptop,
Windows 11 Multi-Plane Overlay (MPO) + Hardware-Accelerated GPU Scheduling (HAGS) + default 2s TDR timeout can
deadlock DWM across both GPUs (LiveKernelEvent 0x1B8 NV_Blackscreen + Intel_Blackscreen).

Run once in an Administrator PowerShell window, then reboot Windows:
  powershell -ExecutionPolicy Bypass -File D:\github\cocbot-v6\FarmBot5\gpup_vm\Fix-HostGpuFreeze.ps1

To undo and restore Windows defaults:
  powershell -ExecutionPolicy Bypass -File D:\github\cocbot-v6\FarmBot5\gpup_vm\Fix-HostGpuFreeze.ps1 -Revert
#>
param(
    [switch]$Revert
)

$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
    [Security.Principal.WindowsBuiltInRole]::Administrator
)
if (-not $isAdmin) {
    Write-Error "Please run this script in an Administrator PowerShell window."
    exit 1
}

$dwmPath = "HKLM:\SOFTWARE\Microsoft\Windows\Dwm"
$gfxPath = "HKLM:\SYSTEM\CurrentControlSet\Control\GraphicsDrivers"

if ($Revert) {
    Write-Host "Reverting DWM MPO, HAGS, and TDR registry keys to Windows defaults..." -ForegroundColor Yellow
    Remove-ItemProperty -Path $dwmPath -Name "OverlayTestMode" -ErrorAction SilentlyContinue
    Remove-ItemProperty -Path $gfxPath -Name "HwSchMode" -ErrorAction SilentlyContinue
    Remove-ItemProperty -Path $gfxPath -Name "TdrDelay" -ErrorAction SilentlyContinue
    Remove-ItemProperty -Path $gfxPath -Name "TdrDdiDelay" -ErrorAction SilentlyContinue
    Write-Host "Reverted cleanly. Reboot Windows for changes to take effect." -ForegroundColor Green
    exit 0
}

Write-Host "Applying NVIDIA + Microsoft DWM/GPU-P anti-freeze fix..." -ForegroundColor Cyan

# 1. Disable Windows Multi-Plane Overlay (MPO) - official NVIDIA fix for hybrid GPU DWM 0x1B8 freezes
if (-not (Test-Path $dwmPath)) { New-Item -Path $dwmPath -Force | Out-Null }
New-ItemProperty -Path $dwmPath -Name "OverlayTestMode" -PropertyType DWord -Value 5 -Force | Out-Null
Write-Host "  [OK] Disabled Multi-Plane Overlay (Dwm\OverlayTestMode = 5)" -ForegroundColor Green

# 2. Disable Hardware-Accelerated GPU Scheduling (HAGS) so WDDM cleanly serializes GPU-P DX12 VRAM teardown
if (-not (Test-Path $gfxPath)) { New-Item -Path $gfxPath -Force | Out-Null }
New-ItemProperty -Path $gfxPath -Name "HwSchMode" -PropertyType DWord -Value 1 -Force | Out-Null
Write-Host "  [OK] Disabled HAGS for GPU-P stability (GraphicsDrivers\HwSchMode = 1)" -ForegroundColor Green

# 3. Raise GPU watchdog TDR timeout from 2s to 10s so DX12 VRAM teardown never hangs display recovery
New-ItemProperty -Path $gfxPath -Name "TdrDelay" -PropertyType DWord -Value 10 -Force | Out-Null
New-ItemProperty -Path $gfxPath -Name "TdrDdiDelay" -PropertyType DWord -Value 10 -Force | Out-Null
Write-Host "  [OK] Increased TDR delay to 10s (GraphicsDrivers\TdrDelay = 10)" -ForegroundColor Green

Write-Host ""
Write-Host "Done! Please REBOOT your PC once so Windows DWM + RTX 3050 driver load these settings." -ForegroundColor Yellow
Write-Host "(Also recommended: turn off 'NVIDIA Overlay' in the NVIDIA App -> Settings -> Features.)" -ForegroundColor Gray
