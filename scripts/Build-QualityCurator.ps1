[CmdletBinding()]
param(
  [string]$Image = 'immich-albumai-curator:0.1.0',

  [string]$SourceDir = (Join-Path (Split-Path $PSScriptRoot -Parent) 'src\quality-curator'),

  [string]$DockerConfigDir,

  [string]$DockerHost = $env:DOCKER_HOST
)

$ErrorActionPreference = 'Stop'
$sourcePath = [IO.Path]::GetFullPath($SourceDir)

if (-not (Test-Path -LiteralPath (Join-Path $sourcePath 'Dockerfile'))) {
  throw "Dockerfile is missing from $sourcePath"
}
if (-not [string]::IsNullOrWhiteSpace($DockerHost)) {
  $env:DOCKER_HOST = $DockerHost
}

$dockerArgs = [Collections.Generic.List[string]]::new()
if (-not [string]::IsNullOrWhiteSpace($DockerConfigDir)) {
  $dockerConfigPath = [IO.Path]::GetFullPath($DockerConfigDir)
  if (-not (Test-Path -LiteralPath $dockerConfigPath)) {
    throw "Docker configuration directory is missing: $dockerConfigPath"
  }
  $dockerArgs.Add('--config')
  $dockerArgs.Add($dockerConfigPath)
}
$dockerArgs.Add('build')
$dockerArgs.Add('--pull')
$dockerArgs.Add('--tag')
$dockerArgs.Add($Image)
$dockerArgs.Add($sourcePath)

& docker @dockerArgs
if ($LASTEXITCODE -ne 0) {
  throw "Docker build failed with exit code $LASTEXITCODE."
}

$inspectArgs = [Collections.Generic.List[string]]::new()
if (-not [string]::IsNullOrWhiteSpace($DockerConfigDir)) {
  $inspectArgs.Add('--config')
  $inspectArgs.Add([IO.Path]::GetFullPath($DockerConfigDir))
}
$inspectArgs.Add('image')
$inspectArgs.Add('inspect')
$inspectArgs.Add($Image)
$inspectArgs.Add('--format')
$inspectArgs.Add('{{json .RepoDigests}} {{.Id}}')
& docker @inspectArgs
