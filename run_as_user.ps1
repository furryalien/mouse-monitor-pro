#Requires -Version 5.1
[CmdletBinding()]
param([switch]$PrepareEnvironment)

$ErrorActionPreference = 'Stop'

$python = Join-Path $PSScriptRoot '.venv\Scripts\pythonw.exe'
$consolePython = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
$app = Join-Path $PSScriptRoot 'mouse_info_app.py'
$requirements = Join-Path $PSScriptRoot 'requirements.txt'
$stamp = Join-Path $PSScriptRoot '.venv\mouse-monitor-requirements.sha256'
if (-not (Test-Path -LiteralPath $app -PathType Leaf)) {
    throw "Application not found: $app"
}
$hasher = [Security.Cryptography.SHA256]::Create()
try {
    $stream = [IO.File]::OpenRead($requirements)
    try {
        $requirementsHash = [BitConverter]::ToString($hasher.ComputeHash($stream)).Replace('-', '')
    } finally {
        $stream.Dispose()
    }
} finally {
    $hasher.Dispose()
}
function Test-EnvironmentReady {
    (Test-Path -LiteralPath $python -PathType Leaf) -and
        (Test-Path -LiteralPath $consolePython -PathType Leaf) -and
        (Test-Path -LiteralPath $stamp -PathType Leaf) -and
        ((Get-Content -LiteralPath $stamp -Raw).Trim() -eq $requirementsHash)
}
$ready = Test-EnvironmentReady

if ($PrepareEnvironment) {
    trap {
        Write-Error -ErrorRecord $_ -ErrorAction Continue
        [void](Read-Host 'Setup failed. Press Enter to close this window')
        exit 1
    }
    $principal = [Security.Principal.WindowsPrincipal]::new(
        [Security.Principal.WindowsIdentity]::GetCurrent())
    if ($principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
        throw 'Setup must run unelevated. Run this script without -PrepareEnvironment from a normal Windows desktop.'
    }
    $hasher = [Security.Cryptography.SHA256]::Create()
    try {
        $key = [BitConverter]::ToString($hasher.ComputeHash(
            [Text.Encoding]::UTF8.GetBytes($PSScriptRoot.ToLowerInvariant())))
    } finally {
        $hasher.Dispose()
    }
    $mutex = [Threading.Mutex]::new($false, "Local\MouseMonitorPro.Setup.$key")
    $locked = $false
    try {
        Write-Host 'Waiting for any other setup of this checkout to finish...'
        try {
            $locked = $mutex.WaitOne()
        } catch [Threading.AbandonedMutexException] {
            $locked = $true
            Write-Warning 'An earlier setup stopped unexpectedly. Retrying setup.'
        }
        $ready = Test-EnvironmentReady
        if (-not (Test-Path -LiteralPath $consolePython -PathType Leaf) -or
            -not (Test-Path -LiteralPath $python -PathType Leaf)) {
            if (-not (Get-Command py.exe -ErrorAction SilentlyContinue)) {
                throw 'Install Windows x64 Python 3.12 with the Python launcher, then run run_as_user.ps1 again.'
            }
            Write-Host 'Creating the project virtual environment...'
            & py.exe -3.12 -I -m venv (Join-Path $PSScriptRoot '.venv')
            if ($LASTEXITCODE -ne 0) {
                throw 'Virtual environment creation failed. Install Windows x64 Python 3.12 and retry.'
            }
        }
        if (-not $ready) {
            Write-Host 'Installing the pinned app dependencies...'
            & $consolePython -I -m ensurepip --upgrade
            if ($LASTEXITCODE -ne 0) {
                throw 'Could not initialize pip in the project virtual environment. Fix the error above and retry.'
            }
            & $consolePython -I -m pip --disable-pip-version-check install --require-hashes --only-binary=:all: -r $requirements
            if ($LASTEXITCODE -ne 0) {
                throw 'Dependency installation failed. Fix the error above and run run_as_user.ps1 again.'
            }
            Set-Content -LiteralPath $stamp -Value $requirementsHash -Encoding ASCII
        }
    } finally {
        if ($locked) {
            $mutex.ReleaseMutex()
        }
        $mutex.Dispose()
    }
    Start-Process -FilePath $python -ArgumentList "-I `"$app`"" -WorkingDirectory $PSScriptRoot
    exit 0
}

# Use the existing desktop shell, not a new elevated Shell.Application instance.
$shell = New-Object -ComObject Shell.Application
$handle = 0
$desktop = $shell.Windows().FindWindowSW(0, 0, 8, [ref]$handle, 1)
if ($null -eq $desktop) {
    throw 'The Windows desktop shell is unavailable. Sign in to a normal Windows desktop and retry.'
}
if ($ready) {
    $desktop.Document.Application.ShellExecute($python, "-I `"$app`"", $PSScriptRoot, 'open', 1)
} else {
    Write-Host 'Opening first-run setup as the desktop user. The app will launch when setup finishes.'
    $powershell = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
    $arguments = "-NoProfile -File `"$PSCommandPath`" -PrepareEnvironment"
    $desktop.Document.Application.ShellExecute($powershell, $arguments, $PSScriptRoot, 'open', 1)
}
