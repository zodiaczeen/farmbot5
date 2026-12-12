<#
.SYNOPSIS
  Step 1: Creates the headless Hyper-V GPU-P Gaming VM ("FarmBotGamingVM") pinned to your NVIDIA RTX 3050.
  Run this script in Terminal (Admin) once your Windows 11 ISO finishes downloading.
#>
[CmdletBinding()]
param(
    [string]$VMName = "FarmBotGamingVM",
    [string]$VMRoot = "C:\HyperV\FarmBotGamingVM",
    [string]$IsoPath = "",
    [int]$CpuCount = 8,
    [int]$RamGB = 6,
    [int]$DiskGB = 60,
    [switch]$Recreate
)

$ErrorActionPreference = "Stop"

# Require Administrator
$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin) {
    Write-Error "Please run this script in Terminal (Admin)!"
    exit 1
}

# Auto-locate Windows 11 ISO if not specified
if (-not $IsoPath) {
    $candidates = @()
    foreach ($dir in @("$env:USERPROFILE\Downloads", "D:\", "D:\HyperV")) {
        if (Test-Path $dir) {
            $candidates += Get-ChildItem -Path $dir -Filter "*.iso" -ErrorAction SilentlyContinue
        }
    }
    $best = $candidates | Sort-Object Length -Descending | Select-Object -First 1
    if (-not $best) {
        Write-Error "No .iso file found in Downloads or D:\ yet. Wait for your Windows 11 ISO download to finish, then re-run!"
        exit 1
    }
    $IsoPath = $best.FullName
}
if (-not (Test-Path $IsoPath)) {
    Write-Error "ISO not found: $IsoPath"
    exit 1
}
Write-Host "Using Windows 11 ISO: $IsoPath ($([math]::Round((Get-Item $IsoPath).Length/1GB, 2)) GB)" -ForegroundColor Cyan

# Check RTX 3050 partitionable GPU
$rtxGpu = Get-VMHostPartitionableGpu | Where-Object { $_.Name -match 'VEN_10DE' } | Select-Object -First 1
if (-not $rtxGpu) {
    Write-Error "No partitionable NVIDIA GPU (VEN_10DE) found via Get-VMHostPartitionableGpu!"
    exit 1
}
Write-Host "Found RTX GPU-P Adapter: $($rtxGpu.Name)" -ForegroundColor Green

# Check if VM already exists
$existing = Get-VM -Name $VMName -ErrorAction SilentlyContinue
if ($existing) {
    if ($Recreate) {
        Write-Host "Removing existing '$VMName' to recreate cleanly on $VMRoot..." -ForegroundColor Yellow
        if ($existing.State -ne "Off") { Stop-VM -Name $VMName -TurnOff -Force -ErrorAction SilentlyContinue }
        $oldVhds = (Get-VMHardDiskDrive -VMName $VMName -ErrorAction SilentlyContinue).Path
        Remove-VM -Name $VMName -Force
        foreach ($p in $oldVhds) {
            if ($p -and (Test-Path $p)) { Remove-Item $p -Force -ErrorAction SilentlyContinue }
        }
        if (Test-Path "D:\HyperV\FarmBotGamingVM") { Remove-Item "D:\HyperV\FarmBotGamingVM" -Recurse -Force -ErrorAction SilentlyContinue }
    } else {
        Write-Warning "VM '$VMName' already exists! Re-run with -Recreate to move/recreate it cleanly on $VMRoot."
        exit 1
    }
}

New-Item -ItemType Directory -Path $VMRoot -Force | Out-Null
$vhdxPath = Join-Path $VMRoot "$VMName.vhdx"

# Ensure Default Switch exists
$switch = Get-VMSwitch -Name "Default Switch" -ErrorAction SilentlyContinue
if (-not $switch) {
    $switch = Get-VMSwitch | Select-Object -First 1
}

Write-Host "Creating Gen2 VM '$VMName' ($CpuCount vCPUs, ${RamGB}GB static RAM, ${DiskGB}GB dynamic VHDX)..." -ForegroundColor Cyan
New-VM -Name $VMName `
    -Generation 2 `
    -MemoryStartupBytes ($RamGB * 1GB) `
    -NewVHDPath $vhdxPath `
    -NewVHDSizeBytes ($DiskGB * 1GB) `
    -Path $VMRoot `
    -SwitchName $switch.Name | Out-Null

# GPU-P requires static memory, disabled checkpoints, MMIO space, and guest-controlled cache types
Set-VM -Name $VMName `
    -ProcessorCount $CpuCount `
    -DynamicMemory:$false `
    -CheckpointType Disabled `
    -AutomaticStopAction TurnOff `
    -GuestControlledCacheTypes $true `
    -LowMemoryMappedIoSpace 1GB `
    -HighMemoryMappedIoSpace 32GB

Set-VMProcessor -VMName $VMName -Count 6 -Maximum 70 -RelativeWeight 50
Set-VMMemory -VMName $VMName -DynamicMemoryEnabled $false -StartupBytes ($RamGB * 1GB)

# Enable Secure Boot + vTPM (required for Windows 11 installation)
Set-VMFirmware -VMName $VMName -EnableSecureBoot On -SecureBootTemplate "MicrosoftWindows"
Set-VMKeyProtector -VMName $VMName -NewLocalKeyProtector
Enable-VMTPM -VMName $VMName

# Mount Windows 11 ISO and put DVD first in boot order
$dvd = Add-VMDvdDrive -VMName $VMName -Path $IsoPath -Passthru
$hdd = Get-VMHardDiskDrive -VMName $VMName
Set-VMFirmware -VMName $VMName -BootOrder $dvd, $hdd

# Attach RTX 3050 GPU Partition Adapter (pinned explicitly to NVIDIA VEN_10DE, 50% cap so host stays silky smooth)
Write-Host "Attaching RTX 3050 GPU-P partition (50% cap)..." -ForegroundColor Cyan
Add-VMGpuPartitionAdapter -VMName $VMName -InstancePath $rtxGpu.Name
Set-VMGpuPartitionAdapter -VMName $VMName `
    -MinPartitionVRAM 80000000 -MaxPartitionVRAM 500000000 -OptimalPartitionVRAM 500000000 `
    -MinPartitionEncode 80000000 -MaxPartitionEncode 500000000 -OptimalPartitionEncode 500000000 `
    -MinPartitionDecode 80000000 -MaxPartitionDecode 500000000 -OptimalPartitionDecode 500000000 `
    -MinPartitionCompute 80000000 -MaxPartitionCompute 500000000 -OptimalPartitionCompute 500000000

# Enable Hyper-V Guest Services (time sync, file copy, shutdown)
Enable-VMIntegrationService -VMName $VMName -Name "Guest Service Interface" -ErrorAction SilentlyContinue

Write-Host ""
Write-Host "=== VM '$VMName' CREATED SUCCESSFULLY! ===" -ForegroundColor Green
Write-Host "Next steps:" -ForegroundColor Yellow
Write-Host "  1. Starting VM and opening vmconnect window now..."
Write-Host "  2. Press any key when 'Press any key to boot from CD or DVD...' appears."
Write-Host "  3. Install Windows 11 (click 'I don't have a product key' or use Education; choose local account if desired)."
Write-Host "  4. Once Windows 11 reaches the Desktop inside the VM, SHUT DOWN the VM completely."
Write-Host "  5. Then run Step 2 (Admin):  D:\github\cocbot-v6\FarmBot5\gpup_vm\2_Sync-GpuPDrivers.ps1"

Start-VM -Name $VMName
Start-Process vmconnect.exe -ArgumentList "localhost `"$VMName`""
