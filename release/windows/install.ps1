# Installs netpoke for the current Windows user. No administrator rights needed.
#   powershell -ExecutionPolicy Bypass -File install.ps1            (from a folder with the .whl)
#   powershell -ExecutionPolicy Bypass -File install.ps1 -Remove
param([switch]$Remove)
$ErrorActionPreference = 'Stop'

# (no ?? operator: Windows PowerShell 5.1 does not have it)
$py = Get-Command py.exe -ErrorAction SilentlyContinue
if (-not $py) { $py = Get-Command python.exe -ErrorAction SilentlyContinue }
if (-not $py) {
    Write-Host "Python 3.10+ is needed: install it from python.org or with: winget install Python.Python.3.12"
    exit 1
}
& $py.Source -m pip --version *> $null
if ($LASTEXITCODE -ne 0) { Write-Host "pip is missing from this Python."; exit 1 }

if ($Remove) {
    & $py.Source -m pipx uninstall netpoke
    & $py.Source -m netpoke.cli off 2>$null
    Write-Host "Removed. Settings in $env:APPDATA\netpoke were kept."
    exit 0
}

& $py.Source -m pip install --user --quiet --upgrade pipx
& $py.Source -m pipx ensurepath | Out-Null
$wheel = Get-ChildItem -Path $PSScriptRoot -Filter 'netpoke-*.whl' -ErrorAction SilentlyContinue | Sort-Object Name | Select-Object -Last 1
$src = if ($wheel) { $wheel.FullName } else { 'netpoke' }
& $py.Source -m pipx install --force $src
Write-Host ""
Write-Host "Installed. Open a NEW terminal, then try:"
Write-Host "  netpoke doctor"
Write-Host "  netpoke roblox     |  netpoke steam     |  netpoke chrome"
