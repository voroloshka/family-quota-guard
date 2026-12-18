param(
    [string]$BindHost = "0.0.0.0",
    [int]$Port = 8787,
    [string]$DataDir = ""
)

$ErrorActionPreference = "Stop"
$serverDir = Split-Path -Parent $MyInvocation.MyCommand.Path
if ([string]::IsNullOrWhiteSpace($DataDir)) {
    $DataDir = Join-Path $serverDir "data"
}

$env:QUOTA_HOST = $BindHost
$env:QUOTA_PORT = "$Port"
$env:QUOTA_DATA_DIR = $DataDir

$pythonExe = (Get-Command python -ErrorAction SilentlyContinue).Source
if (-not $pythonExe) {
    throw "Python 3.11+ not found in PATH."
}

Write-Host "Starting Family Quota Guard Server on http://${BindHost}:${Port} (data: $DataDir)"
& $pythonExe -u (Join-Path $serverDir "server.py")
