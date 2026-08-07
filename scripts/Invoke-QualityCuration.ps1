[CmdletBinding(DefaultParameterSetName = 'SelectedPlans')]
param(
  [Parameter(Mandatory = $true, ParameterSetName = 'SelectedPlans')]
  [ValidateNotNullOrEmpty()]
  [string[]]$PlanId,

  [Parameter(Mandatory = $true, ParameterSetName = 'AllPlans')]
  [switch]$AllPlans,

  [string]$RunId,

  [switch]$MockModels,

  [ValidateSet('cuda', 'cpu')]
  [string]$Device = 'cuda',

  [string]$Image = 'immich-albumai-curator:0.2.0',

  [string]$Workspace = (Join-Path $env:USERPROFILE 'Immich-AlbumAI-data'),

  [string]$BaseUrl = $env:IMMICH_API_URL,

  [string]$ConfigPath = (Join-Path (Split-Path $PSScriptRoot -Parent) 'config\quality-curator.json'),

  [string]$FamilyGroupsPath,

  [string]$ApiKeyPath,

  [string]$DockerConfigDir,

  [string]$DockerHost = $env:DOCKER_HOST
)

$ErrorActionPreference = 'Stop'
$workDir = [IO.Path]::GetFullPath($Workspace)
$baseUrl = ([string]$BaseUrl).TrimEnd('/')
if ([string]::IsNullOrWhiteSpace($baseUrl)) {
  throw 'Set -BaseUrl or the IMMICH_API_URL environment variable (for example, http://immich.local:2283/api).'
}
if ([string]::IsNullOrWhiteSpace($FamilyGroupsPath)) {
  $FamilyGroupsPath = Join-Path $workDir 'family-groups.json'
}
if ([string]::IsNullOrWhiteSpace($ApiKeyPath)) {
  $ApiKeyPath = Join-Path $workDir 'immich-api-key.txt'
}

$planPath = Join-Path $workDir 'album-plan.json'
$configFullPath = [IO.Path]::GetFullPath($ConfigPath)
$groupsFullPath = [IO.Path]::GetFullPath($FamilyGroupsPath)
$keyPath = [IO.Path]::GetFullPath($ApiKeyPath)

foreach ($path in @($planPath, $configFullPath, $groupsFullPath)) {
  if (-not (Test-Path -LiteralPath $path)) {
    throw "Required file is missing: $path"
  }
}
if (-not [string]::IsNullOrWhiteSpace($DockerHost)) {
  $env:DOCKER_HOST = $DockerHost
}

$dockerPrefix = [Collections.Generic.List[string]]::new()
if (-not [string]::IsNullOrWhiteSpace($DockerConfigDir)) {
  $dockerConfigPath = [IO.Path]::GetFullPath($DockerConfigDir)
  if (-not (Test-Path -LiteralPath $dockerConfigPath)) {
    throw "Docker configuration directory is missing: $dockerConfigPath"
  }
  $dockerPrefix.Add('--config')
  $dockerPrefix.Add($dockerConfigPath)
}

$versionArgs = [Collections.Generic.List[string]]::new()
foreach ($item in $dockerPrefix) { $versionArgs.Add($item) }
$versionArgs.Add('version')
$versionArgs.Add('--format')
$versionArgs.Add('{{.Server.Version}}')
$dockerServerVersion = & docker @versionArgs 2>$null
if ([string]::IsNullOrWhiteSpace([string]$dockerServerVersion)) {
  throw 'The Docker engine is not running or is not reachable.'
}

$secureKey = $null
$apiKey = [string]$env:IMMICH_API_KEY
if ([string]::IsNullOrWhiteSpace($apiKey)) {
  if (-not (Test-Path -LiteralPath $keyPath)) {
    throw "Missing API key. Set IMMICH_API_KEY or create the DPAPI-protected file: $keyPath"
  }
  $secureKey = Get-Content -LiteralPath $keyPath | ConvertTo-SecureString
  $apiKey = [System.Net.NetworkCredential]::new('', $secureKey).Password
}

$dockerArgs = [Collections.Generic.List[string]]::new()
foreach ($item in $dockerPrefix) { $dockerArgs.Add($item) }
$dockerArgs.Add('run')
$dockerArgs.Add('--rm')
$dockerArgs.Add('-i')
if ($Device -eq 'cuda') {
  $dockerArgs.Add('--gpus')
  $dockerArgs.Add('all')
}
$dockerArgs.Add('--name')
$dockerArgs.Add("immich_albumai_quality_$PID")
$dockerArgs.Add('--volume')
$dockerArgs.Add("${workDir}:/workspace")
$dockerArgs.Add('--volume')
$dockerArgs.Add("${configFullPath}:/config/quality-curator.json:ro")
$dockerArgs.Add('--volume')
$dockerArgs.Add("${groupsFullPath}:/config/family-groups.json:ro")
$dockerArgs.Add('--volume')
$dockerArgs.Add('immich_albumai_model_cache:/cache')
$dockerArgs.Add($Image)
$dockerArgs.Add('--plan-file')
$dockerArgs.Add('/workspace/album-plan.json')
$dockerArgs.Add('--output-root')
$dockerArgs.Add('/workspace/quality-runs')
$dockerArgs.Add('--cache-dir')
$dockerArgs.Add('/workspace/quality-cache')
$dockerArgs.Add('--config')
$dockerArgs.Add('/config/quality-curator.json')
$dockerArgs.Add('--family-groups')
$dockerArgs.Add('/config/family-groups.json')
$dockerArgs.Add('--base-url')
$dockerArgs.Add($baseUrl)
$dockerArgs.Add('--api-key-stdin')
$dockerArgs.Add('--device')
$dockerArgs.Add($Device)

if (-not [string]::IsNullOrWhiteSpace($RunId)) {
  $dockerArgs.Add('--run-id')
  $dockerArgs.Add($RunId)
}
if ($PSCmdlet.ParameterSetName -eq 'SelectedPlans') {
  foreach ($id in $PlanId) {
    if ([string]::IsNullOrWhiteSpace($id)) {
      throw 'PlanId cannot contain an empty value.'
    }
    $dockerArgs.Add('--plan-id')
    $dockerArgs.Add($id)
  }
}
if ($MockModels) {
  $dockerArgs.Add('--mock-models')
}

try {
  $apiKey | & docker @dockerArgs
  if ($LASTEXITCODE -ne 0) {
    throw "Quality recommendation run failed with exit code $LASTEXITCODE."
  }
} finally {
  $apiKey = $null
  $secureKey = $null
}
