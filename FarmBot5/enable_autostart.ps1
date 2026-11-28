param([Parameter(Mandatory=$true)][string]$Exe,[Parameter(Mandatory=$true)][string]$Engine,[Parameter(Mandatory=$true)][string]$Python)
$Exe=(Resolve-Path $Exe).Path; $Engine=(Resolve-Path $Engine).Path; $Python=(Resolve-Path $Python).Path
$startup=[Environment]::GetFolderPath('Startup'); $s=(New-Object -ComObject WScript.Shell).CreateShortcut((Join-Path $startup 'FarmBot5.lnk'))
$s.TargetPath=$Exe; $s.Arguments='--hidden --root "'+$Engine+'" --python "'+$Python+'"';$s.WorkingDirectory=(Split-Path $Exe);$s.Save()
Write-Host 'FarmBot will launch after Windows login; workers will not automatically start.'
