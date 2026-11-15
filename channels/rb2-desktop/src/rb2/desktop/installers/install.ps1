$ErrorActionPreference = 'Stop'
$destination = Join-Path $env:LOCALAPPDATA 'RagbitsDesktop'
New-Item -ItemType Directory -Force -Path $destination | Out-Null
Copy-Item (Join-Path $PSScriptRoot 'ragbits-desktop.exe') $destination -Force
Copy-Item (Join-Path $PSScriptRoot 'ragbits-desktop.toml') $destination -Force
$startMenu = Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs'
$shortcut = (New-Object -ComObject WScript.Shell).CreateShortcut((Join-Path $startMenu 'Ragbits Desktop.lnk'))
$shortcut.TargetPath = Join-Path $destination 'ragbits-desktop.exe'
$shortcut.WorkingDirectory = $destination
$shortcut.Save()
Write-Host "Installed in $destination. Open Ragbits Desktop from the Start menu to sign in."
