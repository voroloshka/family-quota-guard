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

# 3. Sync Web Admin HTML -> cloudflare/src/web_admin_html.js
Push-Location (Join-Path $repoRoot "cloudflare")
try {
    cmd /c "node scripts/sync_web_admin.mjs"
    if ($LASTEXITCODE -ne 0) { throw "sync_web_admin.mjs failed" }
} finally {
    Pop-Location
}

# 4. Stage clean plugin folder and zip
$stageDir = Join-Path $distDir "_stage"
if (Test-Path -LiteralPath $stageDir) { Remove-Item -LiteralPath $stageDir -Recurse -Force }
New-Item -ItemType Directory -Path $stageDir -Force | Out-Null

foreach ($item in @("plugin.json", "mcp_config.json", "hooks.json", "README.md", "QUICKSTART_RU.md", "install-windows.ps1", "install-family-quota-guard.bat", "install-easy.bat", "assets", "rules", "skills", "shared", "hooks", "mcp", "scripts")) {
    $srcPath = Join-Path $pluginDir $item
    if (Test-Path -LiteralPath $srcPath) {
        Copy-Item -LiteralPath $srcPath -Destination $stageDir -Recurse -Force
    }
}
$uiDst = Join-Path $stageDir "ui\dist"
New-Item -ItemType Directory -Path $uiDst -Force | Out-Null
Copy-Item -LiteralPath (Join-Path $pluginDir "ui\dist\app.html") -Destination $uiDst -Force

Get-ChildItem -Path $stageDir -Recurse -Directory -Filter "__pycache__" | Remove-Item -Recurse -Force -ErrorAction SilentlyContinue

$zipPath = Join-Path $distDir "family-quota-guard.zip"
if (Test-Path -LiteralPath $zipPath) { Remove-Item -LiteralPath $zipPath -Force }
Compress-Archive -Path (Join-Path $stageDir "*") -DestinationPath $zipPath -Force
Copy-Item -LiteralPath (Join-Path $pluginDir "install-windows.ps1") -Destination (Join-Path $distDir "install-windows.ps1") -Force
Copy-Item -LiteralPath (Join-Path $pluginDir "install-family-quota-guard.bat") -Destination (Join-Path $distDir "install-family-quota-guard.bat") -Force
Copy-Item -LiteralPath (Join-Path $pluginDir "install-easy.bat") -Destination (Join-Path $distDir "install-easy.bat") -Force
Copy-Item -LiteralPath (Join-Path $pluginDir "QUICKSTART_RU.md") -Destination (Join-Path $distDir "QUICKSTART_RU.md") -Force
Remove-Item -LiteralPath $stageDir -Recurse -Force

# 5. Build clean source archive (excluding secrets, node_modules, dist, caches)
$srcStage = Join-Path $distDir "_src_stage"
if (Test-Path -LiteralPath $srcStage) { Remove-Item -LiteralPath $srcStage -Recurse -Force }
New-Item -ItemType Directory -Path $srcStage -Force | Out-Null

foreach ($item in @("cloudflare", "plugin", "server", "shared", "scripts", "tests", "README.md")) {
    $srcPath = Join-Path $repoRoot $item
    if (Test-Path -LiteralPath $srcPath) {
        Copy-Item -LiteralPath $srcPath -Destination $srcStage -Recurse -Force
    }
}
Get-ChildItem -Path $srcStage -Recurse -Directory | Where-Object {
    $_.Name -in @("node_modules", "__pycache__", ".wrangler", ".pytest_cache", "dist", "data")
} | Remove-Item -Recurse -Force -ErrorAction SilentlyContinue
Get-ChildItem -Path $srcStage -Recurse -File | Where-Object {
    $_.Extension -in @(".pyc", ".pyo", ".db", ".sqlite", ".sqlite3") -or $_.Name -in @("client-config.json", "cloudflare-credentials.json", ".tmp_secret", ".env", "admin-bootstrap.json") -or $_.Name -like "cloudflare-credentials*.json"
} | Remove-Item -Force -ErrorAction SilentlyContinue

$srcZipPath = Join-Path $distDir "family-quota-guard-src.zip"
if (Test-Path -LiteralPath $srcZipPath) { Remove-Item -LiteralPath $srcZipPath -Force }
Compress-Archive -Path (Join-Path $srcStage "*") -DestinationPath $srcZipPath -Force
Remove-Item -LiteralPath $srcStage -Recurse -Force

Write-Host "Packaged plugin: $zipPath"
Write-Host "Packaged source: $srcZipPath"
