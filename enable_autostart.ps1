#Requires -Version 5.1
[CmdletBinding()]
param()

$ErrorActionPreference = 'Stop'

$launcher = Join-Path $PSScriptRoot 'run_as_user.ps1'
if (-not (Test-Path -LiteralPath $launcher -PathType Leaf)) {
    throw "Launcher not found: $launcher"
}

$shell = New-Object -ComObject WScript.Shell
$startup = $shell.SpecialFolders.Item('Startup')
if ([string]::IsNullOrWhiteSpace($startup)) {
    throw 'The current user Startup folder is unavailable.'
}
New-Item -ItemType Directory -Path $startup -Force | Out-Null
$shortcutPath = Join-Path $startup 'Mouse Monitor Pro.lnk'
$shortcut = $shell.CreateShortcut($shortcutPath)
$shortcut.TargetPath = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
$shortcut.Arguments = "-NoProfile -NonInteractive -WindowStyle Hidden -File `"$launcher`""
$shortcut.WorkingDirectory = $PSScriptRoot
$shortcut.WindowStyle = 7
$shortcut.Description = 'Start Mouse Monitor Pro as the desktop user'
$shortcut.Save()
Write-Output "Autostart enabled for the current user: $shortcutPath"
