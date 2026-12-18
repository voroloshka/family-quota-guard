$ErrorActionPreference = "Stop"

$pluginDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$repoRoot = Split-Path -Parent $pluginDir
$distDir = Join-Path $repoRoot "dist"
New-Item -ItemType Directory -Path $distDir -Force | Out-Null

# 1. Sync shared/quota_core.py
$sharedDst = Join-Path $pluginDir "shared\quota_core.py"
New-Item -ItemType Directory -Path (Split-Path -Parent $sharedDst) -Force | Out-Null
Copy-Item -LiteralPath (Join-Path $repoRoot "shared\quota_core.py") -Destination $sharedDst -Force

# 2. Rebuild UI bundle
Push-Location (Join-Path $pluginDir "ui")
try {
    cmd /c "node build.mjs"
    if ($LASTEXITCODE -ne 0) { throw "UI build failed" }
} finally {
    Pop-Location
}

# 3. Stage clean folder and zip
$stageDir = Join-Path $distDir "_stage"
if (Test-Path -LiteralPath $stageDir) { Remove-Item -LiteralPath $stageDir -Recurse -Force }
New-Item -ItemType Directory -Path $stageDir -Force | Out-Null

foreach ($item in @("plugin.json", "mcp_config.json", "hooks.json", "README.md", "install-windows.ps1", "assets", "rules", "skills", "shared", "hooks", "mcp")) {
    Copy-Item -LiteralPath (Join-Path $pluginDir $item) -Destination $stageDir -Recurse -Force
}
$uiDst = Join-Path $stageDir "ui\dist"
New-Item -ItemType Directory -Path $uiDst -Force | Out-Null
Copy-Item -LiteralPath (Join-Path $pluginDir "ui\dist\app.html") -Destination $uiDst -Force

$zipPath = Join-Path $distDir "family-quota-guard.zip"
if (Test-Path -LiteralPath $zipPath) { Remove-Item -LiteralPath $zipPath -Force }
Compress-Archive -Path (Join-Path $stageDir "*") -DestinationPath $zipPath -Force
Copy-Item -LiteralPath (Join-Path $pluginDir "install-windows.ps1") -Destination (Join-Path $distDir "install-windows.ps1") -Force
Remove-Item -LiteralPath $stageDir -Recurse -Force

Write-Host "Packaged: $zipPath"
