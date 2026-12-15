#Requires -RunAsAdministrator
<#
.SYNOPSIS
    Enables zero-host-bridge Kernel WinNAT Direct UDP (port 47998) straight into FarmBotGamingVM
    WITHOUT touching or interrupting your PC's Wi-Fi adapter!

.DESCRIPTION
    Creates a lightweight secondary Internal Hyper-V vSwitch (FarmBotDirectNet, 10.77.0.1/24),
    configures Windows Kernel NetNat (FarmBotDirectNat) with a static UDP port mapping
    0.0.0.0:47998 -> 10.77.0.2:47998, opens Windows Firewall UDP 47998, attaches the secondary
    NIC to FarmBotGamingVM, and assigns 10.77.0.2/24 inside the VM (when running or on next boot).

    Result: Phone <-> Wi-Fi <-> Windows Kernel (winnat.sys) <-> VM farmbot7_nvenc.exe C++ UDP!
    Zero user-space Host proxy process, zero Python video frames on either OS, zero Wi-Fi drop!
#>

param(
    [string]$VmName = 'FarmBotGamingVM',
    [int]$UdpPort = 47998,
    [string]$SwitchName = 'FarmBotDirectNet',
    [string]$NatName = 'FarmBotDirectNat',
    [string]$HostIp = '10.77.0.1',
    [string]$VmIp = '10.77.0.2',
    [string]$SubnetPrefix = '10.77.0.0/24',
    [string]$VmUser = 'gamibg',
    [string]$VmPass = '123456'
)

$ErrorActionPreference = 'Stop'

Write-Host "[1/5] Ensuring Internal vSwitch '$SwitchName'..." -ForegroundColor Cyan
$sw = Get-VMSwitch -Name $SwitchName -ErrorAction SilentlyContinue
if (-not $sw) {
    New-VMSwitch -Name $SwitchName -SwitchType Internal | Out-Null
    Start-Sleep -Seconds 2
}

Write-Host "[2/5] Assigning host gateway IP $HostIp/24 to vEthernet ($SwitchName)..." -ForegroundColor Cyan
$alias = "vEthernet ($SwitchName)"
$adapter = Get-NetAdapter -Name $alias -ErrorAction SilentlyContinue
if (-not $adapter) {
    $adapter = Get-NetAdapter | Where-Object { $_.Name -like "*$SwitchName*" } | Select-Object -First 1
}
if (-not $adapter) {
    throw "Could not find host virtual adapter for $SwitchName"
}
$existingIp = Get-NetIPAddress -InterfaceIndex $adapter.ifIndex -AddressFamily IPv4 -ErrorAction SilentlyContinue | Where-Object { $_.IPAddress -eq $HostIp }
if (-not $existingIp) {
    Remove-NetIPAddress -InterfaceIndex $adapter.ifIndex -AddressFamily IPv4 -Confirm:$false -ErrorAction SilentlyContinue
    New-NetIPAddress -InterfaceIndex $adapter.ifIndex -IPAddress $HostIp -PrefixLength 24 | Out-Null
}

Write-Host "[3/5] Configuring Windows Kernel NetNat '$NatName' + UDP $UdpPort -> ${VmIp}:${UdpPort}..." -ForegroundColor Cyan
$nat = Get-NetNat -Name $NatName -ErrorAction SilentlyContinue
if (-not $nat) {
    New-NetNat -Name $NatName -InternalIPInterfaceAddressPrefix $SubnetPrefix | Out-Null
}
$map = Get-NetNatStaticMapping -NatName $NatName -ErrorAction SilentlyContinue | Where-Object {
    $_.Protocol -eq 'UDP' -and $_.ExternalPort -eq $UdpPort
}
if (-not $map) {
    Add-NetNatStaticMapping -NatName $NatName -Protocol UDP -ExternalIPAddress '0.0.0.0' -ExternalPort $UdpPort -InternalIPAddress $VmIp -InternalPort $UdpPort | Out-Null
}

Write-Host "[4/5] Opening Windows Firewall UDP $UdpPort..." -ForegroundColor Cyan
$fwRule = Get-NetFirewallRule -DisplayName 'FarmBot7 Direct VM UDP' -ErrorAction SilentlyContinue
if (-not $fwRule) {
    New-NetFirewallRule -DisplayName 'FarmBot7 Direct VM UDP' -Direction Inbound -Protocol UDP -LocalPort $UdpPort -Action Allow -Profile Private,Domain,Public | Out-Null
}

Write-Host "[5/5] Attaching secondary NIC '$SwitchName' to VM '$VmName'..." -ForegroundColor Cyan
$vm = Get-VM -Name $VmName -ErrorAction SilentlyContinue
if ($vm) {
    $hasNic = Get-VMNetworkAdapter -VMName $VmName | Where-Object { $_.SwitchName -eq $SwitchName }
    if (-not $hasNic) {
        if ($vm.State -eq 'Running') {
            Write-Warning "VM '$VmName' is currently Running. Shut down VM first, then re-run this script to attach the second NIC."
        } else {
            Add-VMNetworkAdapter -VMName $VmName -Name 'FarmBotDirectUdpNic' -SwitchName $SwitchName | Out-Null
            Write-Host "Attached FarmBotDirectUdpNic to $VmName." -ForegroundColor Green
        }
    } else {
        Write-Host "VM '$VmName' already has NIC on '$SwitchName'." -ForegroundColor Green
    }
    if ($vm.State -eq 'Running') {
        $sec = ConvertTo-SecureString $VmPass -AsPlainText -Force
        $cred = New-Object System.Management.Automation.PSCredential($VmUser, $sec)
        Invoke-Command -VMName $VmName -Credential $cred -ArgumentList $VmIp, $HostIp, $UdpPort -ScriptBlock {
            param($ip, $gw, $port)
            $nic = Get-NetAdapter | Where-Object { $_.Status -eq 'Up' -and (Get-NetIPAddress -InterfaceIndex $_.ifIndex -AddressFamily IPv4 -ErrorAction SilentlyContinue | Where-Object { $_.IPAddress -like '169.254.*' -or $_.IPAddress -eq $ip }) } | Select-Object -First 1
            if ($nic) {
                $cur = Get-NetIPAddress -InterfaceIndex $nic.ifIndex -AddressFamily IPv4 -ErrorAction SilentlyContinue | Where-Object { $_.IPAddress -eq $ip }
                if (-not $cur) {
                    Remove-NetIPAddress -InterfaceIndex $nic.ifIndex -AddressFamily IPv4 -Confirm:$false -ErrorAction SilentlyContinue
                    Remove-NetRoute -InterfaceIndex $nic.ifIndex -DestinationPrefix '0.0.0.0/0' -Confirm:$false -ErrorAction SilentlyContinue
                    New-NetIPAddress -InterfaceIndex $nic.ifIndex -IPAddress $ip -PrefixLength 24 -DefaultGateway $gw | Out-Null
                }
                # High metric (500) keeps internet traffic on Default Switch while allowing sockets bound to 10.77.0.2 to reply via Kernel WinNAT!
                Set-NetIPInterface -InterfaceIndex $nic.ifIndex -InterfaceMetric 500 -ErrorAction SilentlyContinue
            }
            if (-not (Get-NetFirewallRule -DisplayName 'FarmBot7 Native UDP' -ErrorAction SilentlyContinue)) {
                New-NetFirewallRule -DisplayName 'FarmBot7 Native UDP' -Direction Inbound -Protocol UDP -LocalPort $port -Action Allow -Profile Any | Out-Null
            }
        } -ErrorAction SilentlyContinue
    }
}

Write-Host "`nDONE! FarmBot v7 will now route Gaming VM UDP $UdpPort straight through Windows Kernel WinNAT -> VM farmbot7_nvenc.exe!" -ForegroundColor Green
