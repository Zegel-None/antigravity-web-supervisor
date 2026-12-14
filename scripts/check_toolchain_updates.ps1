param(
  [switch]$AutoUpgrade,
  [switch]$Json,
  [string]$ExtensionDir = $env:MCP_EXT_DIR
)

$ErrorActionPreference = 'Continue'
$utf8NoBom = [System.Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding = $utf8NoBom
$OutputEncoding = $utf8NoBom

function Get-SemVer([string]$Text) {
  if ([string]::IsNullOrWhiteSpace($Text)) { return $null }
  if ($Text -match '(\d+\.\d+\.\d+)') { return $Matches[1] }
  return $null
}

function Compare-SemVer([string]$LocalVer, [string]$UpstreamVer) {
  if (-not $LocalVer -or -not $UpstreamVer) { return 'unknown' }
  try {
    $lv = [version]$LocalVer
    $uv = [version]$UpstreamVer
    if ($lv -lt $uv) { return 'update_available' }
    if ($lv -eq $uv) { return 'up_to_date' }
    return 'ahead_or_dev'
  } catch {
    if ($LocalVer -eq $UpstreamVer) { return 'up_to_date' }
    return 'unknown'
  }
}

function Get-NpmLatest([string]$Pkg) {
  try {
    $encoded = [System.Uri]::EscapeDataString($Pkg)
    $resp = Invoke-RestMethod -Uri "https://registry.npmjs.org/$encoded/latest" -TimeoutSec 6 -ErrorAction Stop
    return Get-SemVer ([string]$resp.version)
  } catch {
    return $null
  }
}

function Get-GitHubLatest([string]$Repo) {
  # Method 1: Follow github.com/<repo>/releases/latest redirect (zero API rate-limit!)
  try {
    $req = [System.Net.HttpWebRequest]::Create("https://github.com/$Repo/releases/latest")
    $req.Method = 'HEAD'
    $req.AllowAutoRedirect = $false
    $req.Timeout = 6000
    $req.UserAgent = 'antigravity-toolchain-checker/1.0'
    $resp = $req.GetResponse()
    $loc = $resp.Headers['Location']
    $resp.Close()
    if ($loc -and $loc -match '/tag/([^/?#]+)') {
      $v = Get-SemVer $Matches[1]
      if ($v) { return $v }
    }
  } catch [System.Net.WebException] {
    try {
      $r = $_.Exception.Response
      if ($r) {
        $loc = $r.Headers['Location']
        $r.Close()
        if ($loc -and $loc -match '/tag/([^/?#]+)') {
          $v = Get-SemVer $Matches[1]
          if ($v) { return $v }
        }
      }
    } catch {}
  } catch {}

  # Method 2: GitHub API fallback (tags or releases)
  $headers = @{ 'User-Agent' = 'antigravity-toolchain-checker/1.0'; 'Accept' = 'application/vnd.github+json' }
  if ($env:GITHUB_TOKEN) { $headers['Authorization'] = "Bearer $($env:GITHUB_TOKEN)" }
  try {
    $resp = Invoke-RestMethod -Uri "https://api.github.com/repos/$Repo/releases/latest" -Headers $headers -TimeoutSec 6 -ErrorAction Stop
    return Get-SemVer ([string]$resp.tag_name)
  } catch {
    try {
      $tags = Invoke-RestMethod -Uri "https://api.github.com/repos/$Repo/tags?per_page=1" -Headers $headers -TimeoutSec 6 -ErrorAction Stop
      if ($tags -and $tags.Count -gt 0) { return Get-SemVer ([string]$tags[0].name) }
    } catch {}
    return $null
  }
}

function Run-VersionCmd([string]$Cmd, [string[]]$ArgsList, [string]$Pattern = '(\d+\.\d+\.\d+)') {
  if (-not (Get-Command $Cmd -ErrorAction SilentlyContinue)) { return $null }
  try {
    $out = (& $Cmd @ArgsList 2>&1 | Out-String)
    if ($out -match $Pattern) { return $Matches[1] }
    return Get-SemVer $out
  } catch {
    return $null
  }
}

$items = @(
  @{
    Name = 'openspec'
    Role = 'SDD (Brownfield)'
    Source = 'npm:@fission-ai/openspec'
    Local = (Run-VersionCmd 'openspec' @('--version'))
    Latest = (Get-NpmLatest '@fission-ai/openspec')
    SafeAutoUpgrade = $true
    UpgradeCmd = 'npm install -g @fission-ai/openspec@latest'
  },
  @{
    Name = 'specify'
    Role = 'SDD (Greenfield Spec Kit)'
    Source = 'github:github/spec-kit'
    Local = (Run-VersionCmd 'specify' @('version') 'CLI Version\s+(\d+\.\d+\.\d+)')
    Latest = (Get-GitHubLatest 'github/spec-kit')
    SafeAutoUpgrade = $true
    UpgradeCmd = 'uv tool upgrade specify-cli'
  },
  @{
    Name = 'bd (beads)'
    Role = 'Git-Native Task Graph'
    Source = 'github:steveyegge/beads'
    Local = (Run-VersionCmd 'bd' @('--version'))
    Latest = (Get-GitHubLatest 'steveyegge/beads')
    SafeAutoUpgrade = $false
    UpgradeCmd = 'go install github.com/steveyegge/beads/cmd/bd@latest'
  },
  @{
    Name = 'gitnexus'
    Role = 'Code Knowledge Graph'
    Source = 'npm:gitnexus'
    Local = (Run-VersionCmd 'gitnexus' @('--version'))
    Latest = (Get-NpmLatest 'gitnexus')
    SafeAutoUpgrade = $true
    UpgradeCmd = 'npm install -g gitnexus@latest'
  },
  @{
    Name = 'repomix'
    Role = 'Module Context Packer (Gemini)'
    Source = 'npm:repomix'
    Local = (Run-VersionCmd 'repomix' @('--version'))
    Latest = (Get-NpmLatest 'repomix')
    SafeAutoUpgrade = $true
    UpgradeCmd = 'npm install -g repomix@latest'
  },
  @{
    Name = 'rtk'
    Role = 'CLI Output Compression'
    Source = 'github:rtk-ai/rtk'
    Local = (Run-VersionCmd 'rtk' @('--version'))
    Latest = (Get-GitHubLatest 'rtk-ai/rtk')
    SafeAutoUpgrade = $false
    UpgradeCmd = 'winget upgrade rtk-ai.rtk'
  },
  @{
    Name = 'agnix'
    Role = 'Agent Config/Skill Linter'
    Source = 'github:agent-sh/agnix'
    Local = (Run-VersionCmd 'agnix' @('--version'))
    Latest = (Get-GitHubLatest 'agent-sh/agnix')
    SafeAutoUpgrade = $false
    UpgradeCmd = 'Check https://github.com/agent-sh/agnix/releases'
  }
)

# Check MCP-SuperAssistant-G (NEVER auto-overwrite because custom patches live on top of it)
$extManifestPath = if (-not [string]::IsNullOrWhiteSpace($ExtensionDir)) { Join-Path $ExtensionDir 'manifest.json' } else { '' }
$extLocal = $null
if ($extManifestPath -and (Test-Path $extManifestPath)) {
  try {
    $m = Get-Content $extManifestPath -Raw -Encoding UTF8 | ConvertFrom-Json
    $extLocal = Get-SemVer ([string]$m.version)
  } catch {}
}
$items += @{
  Name = 'MCP-SuperAssistant-G'
  Role = 'Edge Web MCP Extension (Patched)'
  Source = 'github:andrewngcanton-gif/MCP-SuperAssistant-G'
  Local = $extLocal
  Latest = (Get-GitHubLatest 'andrewngcanton-gif/MCP-SuperAssistant-G')
  SafeAutoUpgrade = $false
  UpgradeCmd = 'Manual review required (re-verify patch_extension.mjs anchors before upgrading)'
}

$results = @()
foreach ($it in $items) {
  $status = if (-not $it.Local) { 'not_installed' } else { Compare-SemVer $it.Local $it.Latest }
  $upgraded = $false
  if ($AutoUpgrade -and $status -eq 'update_available' -and $it.SafeAutoUpgrade) {
    Write-Host "[AutoUpgrade] Updating $($it.Name): $($it.UpgradeCmd)" -ForegroundColor Cyan
    try {
      Invoke-Expression $it.UpgradeCmd | Out-Null
      if ($LASTEXITCODE -eq 0) { $upgraded = $true }
    } catch {}
  }
  $results += [PSCustomObject]@{
    Name = $it.Name
    Role = $it.Role
    Local = $(if ($it.Local) { $it.Local } else { '-' })
    Upstream = $(if ($it.Latest) { $it.Latest } else { 'unreachable' })
    Status = $status
    AutoUpgraded = $upgraded
    UpgradeHint = $(if ($status -eq 'update_available' -or $status -eq 'not_installed') { $it.UpgradeCmd } else { '' })
  }
}

if ($Json) {
  $results | ConvertTo-Json -Depth 4
  exit 0
}

Write-Host '==========================================================================' -ForegroundColor Cyan
Write-Host '  Web-Orchestrated Long-Horizon Toolchain Pre-Flight Version Check' -ForegroundColor Cyan
Write-Host '==========================================================================' -ForegroundColor Cyan
$results | Format-Table Name, Role, Local, Upstream, Status -AutoSize

$outdated = $results | Where-Object { $_.Status -eq 'update_available' -or $_.Status -eq 'not_installed' }
if ($outdated.Count -gt 0) {
  Write-Host '发现可更新或缺失的工具（如需自动升级安全 CLI 可追加 -AutoUpgrade）：' -ForegroundColor Yellow
  foreach ($o in $outdated) {
    Write-Host "  - $($o.Name) ($($o.Local) -> $($o.Upstream)): $($o.UpgradeHint)" -ForegroundColor Yellow
  }
} else {
  Write-Host '[OK] 全部外援开源工具均为最新或开发领先版本。' -ForegroundColor Green
}
