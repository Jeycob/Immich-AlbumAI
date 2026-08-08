$ErrorActionPreference = 'Stop'

function Assert-True {
  param(
    [Parameter(Mandatory = $true)][bool]$Condition,
    [Parameter(Mandatory = $true)][string]$Message
  )

  if (-not $Condition) {
    throw "Assertion failed: $Message"
  }
}

function Assert-SnapshotFailure {
  param(
    [Parameter(Mandatory = $true)][string]$ScriptPath,
    [Parameter(Mandatory = $true)][hashtable]$Arguments,
    [Parameter(Mandatory = $true)][string]$ExpectedMessage
  )

  $failedAsExpected = $false
  try {
    & $ScriptPath @Arguments 6>&1 | Out-Null
  } catch {
    $failedAsExpected = $_.Exception.Message -like "*$ExpectedMessage*"
  }
  Assert-True $failedAsExpected "Expected '$ExpectedMessage' from $ScriptPath."
}

$repositoryRoot = Split-Path (Split-Path $PSScriptRoot -Parent) -Parent
$detectorPath = Join-Path $repositoryRoot 'scripts\Find-ImmichTrips.ps1'
$plannerPath = Join-Path $repositoryRoot 'scripts\New-ImmichAlbumPlan.ps1'
$temporaryRoot = Join-Path ([IO.Path]::GetTempPath()) ("immich-albumai-snapshot-test-" + [guid]::NewGuid().ToString('N'))

New-Item -ItemType Directory -Path $temporaryRoot -Force | Out-Null
try {
  Copy-Item -LiteralPath (Join-Path $repositoryRoot 'config\event-engine.example.json') `
    -Destination (Join-Path $temporaryRoot 'event-engine.json')
  Copy-Item -LiteralPath (Join-Path $repositoryRoot 'config\family-groups.example.json') `
    -Destination (Join-Path $temporaryRoot 'family-groups.json')

  $asset = [ordered]@{
    id = '00000000-0000-0000-0000-000000000001'
    type = 'IMAGE'
    checksum = 'offline-fixture'
    fileCreatedAt = '2025-01-15T10:00:00.000Z'
    localDateTime = '2025-01-15T10:00:00.000Z'
    createdAt = '2025-01-15T11:00:00.000Z'
    updatedAt = '2025-01-15T11:00:00.000Z'
    originalFileName = 'fixture.jpg'
    originalPath = '/offline/fixture.jpg'
    people = @()
    exifInfo = [ordered]@{
      latitude = 50.0755
      longitude = 14.4378
      country = 'Home Country'
      city = 'Fixture City'
    }
  }

  $arraySnapshotPath = Join-Path $temporaryRoot 'assets-array.json'
  ConvertTo-Json @($asset) -Depth 8 | Set-Content -LiteralPath $arraySnapshotPath -Encoding utf8

  $versionedSnapshotPath = Join-Path $temporaryRoot 'assets-v1.json'
  [ordered]@{
    schemaVersion = 'immich-albumai-asset-snapshot/v1'
    generatedAt = '2025-01-16T00:00:00.000Z'
    assets = @($asset)
  } | ConvertTo-Json -Depth 8 | Set-Content -LiteralPath $versionedSnapshotPath -Encoding utf8

  $previousApiUrl = $env:IMMICH_API_URL
  $previousApiKey = $env:IMMICH_API_KEY
  $env:IMMICH_API_URL = $null
  $env:IMMICH_API_KEY = $null
  try {
    $detectorOutput = @(
      & $detectorPath -Workspace $temporaryRoot -AssetSnapshotPath $versionedSnapshotPath 6>&1
    ) -join "`n"
    Assert-True ($detectorOutput -like '*Asset snapshot loaded:*unique assets: 1*') `
      'The detector did not report the versioned snapshot origin and count.'

    $tripReportPath = Join-Path $temporaryRoot 'trip-report.json'
    $suppressedMonthsPath = Join-Path $temporaryRoot 'suppressed-months.txt'
    Assert-True (Test-Path -LiteralPath $tripReportPath) `
      'The detector did not emit trip-report.json for an empty event set.'
    Assert-True (Test-Path -LiteralPath $suppressedMonthsPath) `
      'The detector did not emit suppressed-months.txt for an empty event set.'
    $tripReportJson = Get-Content -LiteralPath $tripReportPath -Raw
    $null = $tripReportJson | ConvertFrom-Json
    Assert-True (($tripReportJson -replace '\s', '') -eq '[]') `
      'The detector trip report is not a valid empty JSON array.'
    Assert-True ((Get-Content -LiteralPath $suppressedMonthsPath -Raw).Length -eq 0) `
      'The detector suppression artifact should be an empty file.'

    $plannerOutput = @(
      & $plannerPath -Workspace $temporaryRoot -AssetSnapshotPath $arraySnapshotPath 6>&1
    ) -join "`n"
    Assert-True ($plannerOutput -like '*Asset snapshot loaded:*unique assets: 1*') `
      'The planner did not report the array snapshot origin and count.'

    $duplicateSnapshotPath = Join-Path $temporaryRoot 'assets-duplicate.json'
    ConvertTo-Json @($asset, $asset) -Depth 8 |
      Set-Content -LiteralPath $duplicateSnapshotPath -Encoding utf8
    Assert-SnapshotFailure -ScriptPath $detectorPath -Arguments @{
      Workspace = $temporaryRoot
      AssetSnapshotPath = $duplicateSnapshotPath
    } -ExpectedMessage 'duplicate asset ID'

    $emptyIdAsset = [ordered]@{}
    foreach ($property in $asset.Keys) {
      $emptyIdAsset[$property] = $asset[$property]
    }
    $emptyIdAsset.id = '   '
    $emptyIdSnapshotPath = Join-Path $temporaryRoot 'assets-empty-id.json'
    ConvertTo-Json @($emptyIdAsset) -Depth 8 |
      Set-Content -LiteralPath $emptyIdSnapshotPath -Encoding utf8
    Assert-SnapshotFailure -ScriptPath $plannerPath -Arguments @{
      Workspace = $temporaryRoot
      AssetSnapshotPath = $emptyIdSnapshotPath
    } -ExpectedMessage 'empty ID'
  } finally {
    $env:IMMICH_API_URL = $previousApiUrl
    $env:IMMICH_API_KEY = $previousApiKey
  }

  Write-Host 'Asset snapshot input tests passed.'
} finally {
  if (Test-Path -LiteralPath $temporaryRoot) {
    Remove-Item -LiteralPath $temporaryRoot -Recurse -Force
  }
}
