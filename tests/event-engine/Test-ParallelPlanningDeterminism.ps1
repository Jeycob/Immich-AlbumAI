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

function New-TestAsset {
  param(
    [Parameter(Mandatory = $true)][string]$Id,
    [Parameter(Mandatory = $true)][datetimeoffset]$Time,
    [Parameter(Mandatory = $true)][string]$Country,
    [Parameter(Mandatory = $true)][string]$City,
    [Parameter(Mandatory = $true)][double]$Latitude,
    [Parameter(Mandatory = $true)][double]$Longitude
  )

  return [ordered]@{
    id = $Id
    ownerId = 'owner-parallel-test'
    type = 'IMAGE'
    checksum = "checksum-$Id"
    fileCreatedAt = $Time.ToString('o')
    localDateTime = $Time.ToString('o')
    createdAt = $Time.AddMinutes(1).ToString('o')
    updatedAt = $Time.AddMinutes(1).ToString('o')
    originalFileName = "$Id.jpg"
    originalPath = "/offline/$Id.jpg"
    people = @()
    exifInfo = [ordered]@{
      latitude = $Latitude
      longitude = $Longitude
      country = $Country
      city = $City
      dateTimeOriginal = $Time.ToString('o')
      modifyDate = $Time.ToString('o')
      make = 'Parallel Test Camera'
      model = 'Fixture'
    }
  }
}

function Get-NormalizedJson {
  param([Parameter(Mandatory = $true)][string]$Path)

  return (
    Get-Content -LiteralPath $Path -Raw -Encoding UTF8 |
      ConvertFrom-Json |
      ConvertTo-Json -Depth 20 -Compress
  )
}

$repositoryRoot = Split-Path (Split-Path $PSScriptRoot -Parent) -Parent
$detectorPath = Join-Path $repositoryRoot 'scripts\Find-ImmichTrips.ps1'
$plannerPath = Join-Path $repositoryRoot 'scripts\New-ImmichAlbumPlan.ps1'
$temporaryRoot = Join-Path (
  [IO.Path]::GetTempPath()
) ("immich-albumai-parallel-test-" + [guid]::NewGuid().ToString('N'))

New-Item -ItemType Directory -Path $temporaryRoot -Force | Out-Null
try {
  $singleWorkspace = Join-Path $temporaryRoot 'single'
  $parallelWorkspace = Join-Path $temporaryRoot 'parallel'
  New-Item -ItemType Directory -Path $singleWorkspace, $parallelWorkspace -Force |
    Out-Null

  $config = Get-Content -LiteralPath (
    Join-Path $repositoryRoot 'config\event-engine.example.json'
  ) -Raw -Encoding UTF8 | ConvertFrom-Json
  $config.trips.gpsOutliers.enabled = $false
  $config.trips.minimumGpsAssets = 3
  $config.trips.minimumSpanHours = 2
  $config.trips.returnHomeGpsAssets = 2
  $config.trips.returnConfirmationHours = 6
  $config.trips.returnConfirmationWindowHours = 24
  $config.home.cityExceptions = @(
    [pscustomobject]@{
      country = 'Home Country'
      cities = @('Home City')
    }
  )
  $configPath = Join-Path $temporaryRoot 'event-engine.json'
  $config | ConvertTo-Json -Depth 12 |
    Set-Content -LiteralPath $configPath -Encoding utf8

  $groupsPath = Join-Path $repositoryRoot 'config\family-groups.example.json'
  $assets = [Collections.Generic.List[object]]::new()

  foreach ($offset in 0..2) {
    $time = [datetimeoffset]::Parse('2024-02-20T08:00:00Z').AddHours($offset * 8)
    $assets.Add((New-TestAsset -Id "home-anchor-$offset" -Time $time `
      -Country 'Home Country' -City 'Home City' `
      -Latitude 50.0755 -Longitude 14.4378))
  }

  $tripOneStart = [datetimeoffset]::Parse('2024-03-01T08:00:00Z')
  for ($index = 0; $index -lt 12; $index++) {
    $assets.Add((New-TestAsset -Id "spain-$index" `
      -Time $tripOneStart.AddHours($index * 4) `
      -Country 'Spain' -City 'Madrid' `
      -Latitude 40.4168 -Longitude -3.7038))
  }
  $assets.Add((New-TestAsset -Id 'home-return-one-a' `
    -Time ([datetimeoffset]::Parse('2024-03-03T12:00:00Z')) `
    -Country 'Home Country' -City 'Home City' `
    -Latitude 50.0755 -Longitude 14.4378))
  $assets.Add((New-TestAsset -Id 'home-return-one-b' `
    -Time ([datetimeoffset]::Parse('2024-03-03T19:00:00Z')) `
    -Country 'Home Country' -City 'Home City' `
    -Latitude 50.0756 -Longitude 14.4379))

  $tripTwoStart = [datetimeoffset]::Parse('2024-05-01T08:00:00Z')
  for ($index = 0; $index -lt 12; $index++) {
    $assets.Add((New-TestAsset -Id "italy-$index" `
      -Time $tripTwoStart.AddHours($index * 4) `
      -Country 'Italy' -City 'Rome' `
      -Latitude 41.9028 -Longitude 12.4964))
  }
  $assets.Add((New-TestAsset -Id 'home-return-two-a' `
    -Time ([datetimeoffset]::Parse('2024-05-03T12:00:00Z')) `
    -Country 'Home Country' -City 'Home City' `
    -Latitude 50.0755 -Longitude 14.4378))
  $assets.Add((New-TestAsset -Id 'home-return-two-b' `
    -Time ([datetimeoffset]::Parse('2024-05-03T19:00:00Z')) `
    -Country 'Home Country' -City 'Home City' `
    -Latitude 50.0756 -Longitude 14.4379))

  $snapshotPath = Join-Path $temporaryRoot 'asset-snapshot.json'
  [ordered]@{
    schemaVersion = 'immich-albumai-asset-snapshot/v1'
    generatedAt = '2024-06-01T00:00:00.000Z'
    assets = @($assets | Sort-Object fileCreatedAt)
  } | ConvertTo-Json -Depth 12 |
    Set-Content -LiteralPath $snapshotPath -Encoding utf8

  $singleArguments = @{
    Workspace = $singleWorkspace
    AssetSnapshotPath = $snapshotPath
    ConfigPath = $configPath
    FamilyGroupsPath = $groupsPath
    PlanningWorkers = 1
  }
  $parallelArguments = @{
    Workspace = $parallelWorkspace
    AssetSnapshotPath = $snapshotPath
    ConfigPath = $configPath
    FamilyGroupsPath = $groupsPath
    PlanningWorkers = 2
  }

  $singleOutput = @(& $detectorPath @singleArguments 6>&1)
  $parallelOutput = @(& $detectorPath @parallelArguments 6>&1) -join "`n"

  $singleReportPath = Join-Path $singleWorkspace 'trip-report.json'
  $parallelReportPath = Join-Path $parallelWorkspace 'trip-report.json'
  $singleReportRows = @(Import-Csv -LiteralPath (
    Join-Path $singleWorkspace 'trip-report.csv'
  ))
  Assert-True ($singleReportRows.Count -ge 2) `
    ("The fixture must produce at least two independent events for parallel analysis. Output: " +
      ($singleOutput -join ' | '))
  Assert-True (
    (Get-NormalizedJson $singleReportPath) -ceq
    (Get-NormalizedJson $parallelReportPath)
  ) 'PlanningWorkers=1 and PlanningWorkers=2 produced different trip reports.'

  $singleSuppressed = Get-Content -LiteralPath (
    Join-Path $singleWorkspace 'suppressed-months.txt'
  ) -Raw
  $parallelSuppressed = Get-Content -LiteralPath (
    Join-Path $parallelWorkspace 'suppressed-months.txt'
  ) -Raw
  Assert-True ($singleSuppressed -ceq $parallelSuppressed) `
    'Parallel event analysis changed monthly suppression output.'

  if ($PSVersionTable.PSVersion.Major -ge 7) {
    Assert-True ($parallelOutput -like '*Analyzing pure event summaries with 2 workers*') `
      'PowerShell 7 did not execute the requested parallel event-analysis path.'
  }

  $plannerArguments = @{
    AssetSnapshotPath = $snapshotPath
    ConfigPath = $configPath
    FamilyGroupsPath = $groupsPath
  }
  & $plannerPath -Workspace $singleWorkspace @plannerArguments 6>&1 | Out-Null
  & $plannerPath -Workspace $parallelWorkspace @plannerArguments 6>&1 | Out-Null
  Assert-True (
    (Get-NormalizedJson (Join-Path $singleWorkspace 'album-plan.json')) -ceq
    (Get-NormalizedJson (Join-Path $parallelWorkspace 'album-plan.json'))
  ) 'Parallel event analysis changed the final album plan.'

  Write-Host 'Parallel planning determinism tests passed.'
} finally {
  if (Test-Path -LiteralPath $temporaryRoot) {
    Remove-Item -LiteralPath $temporaryRoot -Recurse -Force
  }
}
