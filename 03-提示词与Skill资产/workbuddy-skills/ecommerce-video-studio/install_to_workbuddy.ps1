$ErrorActionPreference = "Stop"
$sourceSkill = Join-Path $PSScriptRoot "SKILL.md"
$targetDir = Join-Path $env:USERPROFILE ".workbuddy\skills\ecommerce-video-studio"
New-Item -ItemType Directory -Force -Path $targetDir | Out-Null
Copy-Item -Path $sourceSkill -Destination (Join-Path $targetDir "SKILL.md") -Force
Write-Host "[OK] 已安装 ecommerce-video-studio 技能到: $targetDir" -ForegroundColor Green
