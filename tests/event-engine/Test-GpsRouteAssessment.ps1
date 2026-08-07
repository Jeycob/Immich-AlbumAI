param(
  [string]$SourcePath = (Join-Path (Split-Path (Split-Path $PSScriptRoot -Parent) -Parent) 'scripts\Find-ImmichTrips.ps1'),
  [string]$ConfigPath = (Join-Path (Split-Path (Split-Path $PSScriptRoot -Parent) -Parent) 'config\event-engine.example.json'),
  [switch]$RunPerformance
)

$ErrorActionPreference = 'Stop'

if (-not (Test-Path -LiteralPath $SourcePath)) {
  throw "Missing production detector with GPS filtering: $SourcePath"
}

# Load function definitions only.  The production script performs API calls after
# this marker, so the test must never dot-source or execute the whole file.
$source = Get-Content -LiteralPath $SourcePath -Raw -Encoding UTF8
$start = $source.IndexOf('function Convert-ToTime')
$end = $source.IndexOf("Write-Host 'Loading Immich metadata (read-only)...'")
if ($start -lt 0 -or $end -le $start) {
  throw 'Could not safely extract functions from the production detector.'
}
Invoke-Expression $source.Substring($start, $end - $start)

if ($null -eq (Get-Command Get-GpsRouteAssessment -ErrorAction SilentlyContinue)) {
  throw 'The production detector does not expose Get-GpsRouteAssessment.'
}

if (-not (Test-Path -LiteralPath $ConfigPath)) {
  throw "Missing GPS filter configuration: $ConfigPath"
}
$routeConfigContract = Get-Content -LiteralPath $ConfigPath -Raw -Encoding UTF8 | ConvertFrom-Json
$routeGpsConfig = $routeConfigContract.trips.gpsOutliers
if ($null -eq $routeGpsConfig.PSObject.Properties['minimumDominantMoments']) {
  throw 'Configuration must define gpsOutliers.minimumDominantMoments.'
}
if ([int]$routeGpsConfig.minimumDominantMoments -ne 3) {
  throw "gpsOutliers.minimumDominantMoments must be 3; actual: $($routeGpsConfig.minimumDominantMoments)."
}
if ($null -eq $routeGpsConfig.PSObject.Properties['maximumCoherentContextDistanceKm']) {
  throw 'Configuration must define gpsOutliers.maximumCoherentContextDistanceKm.'
}
if ([double]$routeGpsConfig.maximumCoherentContextDistanceKm -ne 500.0) {
  throw "gpsOutliers.maximumCoherentContextDistanceKm must be 500; actual: $($routeGpsConfig.maximumCoherentContextDistanceKm)."
}

$config = [pscustomobject]@{
  home = [pscustomobject]@{
    countries = @('Exampleland')
    cityExceptions = @(
      [pscustomobject]@{
        country = 'Neighborland'
        cities = @('Example Town', 'Example Village')
      }
    )
    radiusKm = 12
  }
  trips = [pscustomobject]@{
    homeSessionGapMinutes = 90
    minimumBoundaryGapHours = 12
    minimumTravelBufferHours = 1
    confirmedHomeSpanHours = 4
    hardSplitGapHours = 168
  }
}
$script:homeGeoCenter = $null
$script:homeGeoRadiusKm = 12.0

function New-GpsAsset {
  param(
    [Parameter(Mandatory = $true)][string]$Id,
    [Parameter(Mandatory = $true)][string]$Time,
    [Parameter(Mandatory = $true)][double]$Latitude,
    [Parameter(Mandatory = $true)][double]$Longitude,
    [Parameter(Mandatory = $true)][string]$Country,
    [Parameter(Mandatory = $true)][string]$City,
    [string]$FileName,
    [string]$Make = 'Apple',
    [string]$Model = 'iPhone 15 Pro',
    [string]$OwnerId = 'owner-primary',
    [string]$DuplicateId = '',
    [string]$LivePhotoVideoId = ''
  )

  $captureTime = [datetimeoffset]::Parse(
    $Time,
    [Globalization.CultureInfo]::InvariantCulture,
    [Globalization.DateTimeStyles]::RoundtripKind
  )
  if ([string]::IsNullOrWhiteSpace($FileName)) {
    $FileName = "camera-$Id.jpg"
  }

  return [pscustomobject]@{
    id = $Id
    ownerId = $OwnerId
    duplicateId = $DuplicateId
    livePhotoVideoId = $LivePhotoVideoId
    checksum = "checksum-$Id"
    originalFileName = $FileName
    originalPath = "/upload/$FileName"
    fileCreatedAt = $captureTime.ToString('o')
    _time = $captureTime
    people = @()
    exifInfo = [pscustomobject]@{
      make = $Make
      model = $Model
      lensModel = ''
      modifyDate = $captureTime.ToString('o')
      dateTimeOriginal = $captureTime.ToString('o')
      latitude = $Latitude
      longitude = $Longitude
      country = $Country
      city = $City
    }
  }
}

function Assert-True {
  param([bool]$Condition, [string]$Message)
  if (-not $Condition) {
    throw $Message
  }
}

function Assert-Equal {
  param([object]$Actual, [object]$Expected, [string]$Message)
  if ($Actual -ne $Expected) {
    throw "$Message Expected='$Expected'; Actual='$Actual'."
  }
}

function Invoke-AssessmentContract {
  param(
    [Parameter(Mandatory = $true)][object[]]$Assets,
    [Parameter(Mandatory = $true)][string]$Scenario
  )

  Write-Host "TEST: $Scenario"
  $before = @{}
  foreach ($asset in $Assets) {
    $before[[string]$asset.id] = '{0}|{1}|{2}|{3}|{4}' -f `
      $asset._time.ToString('o'),
      [string]$asset.exifInfo.country,
      [string]$asset.exifInfo.city,
      [double]$asset.exifInfo.latitude,
      [double]$asset.exifInfo.longitude
  }

  $rows = @(Get-GpsRouteAssessment -GpsAssets $Assets)
  Assert-Equal $rows.Count $Assets.Count "${Scenario}: assessment must return exactly one row per asset."

  $ids = @($rows | ForEach-Object { [string]$_.assetId })
  Assert-Equal (@($ids | Sort-Object -Unique).Count) $Assets.Count "${Scenario}: audit rows must have unique assetId values."
  foreach ($asset in $Assets) {
    Assert-True ($ids -contains [string]$asset.id) "${Scenario}: missing audit row for '$($asset.id)'."
    $after = '{0}|{1}|{2}|{3}|{4}' -f `
      $asset._time.ToString('o'),
      [string]$asset.exifInfo.country,
      [string]$asset.exifInfo.city,
      [double]$asset.exifInfo.latitude,
      [double]$asset.exifInfo.longitude
    Assert-Equal $after $before[[string]$asset.id] "${Scenario}: the filter mutated source asset '$($asset.id)'."
  }

  foreach ($row in $rows) {
    foreach ($requiredProperty in @('assetId','decision','reason','captureGroup','sourceKey','trustedCamera','dominantSupportMoments')) {
      Assert-True ($null -ne $row.PSObject.Properties[$requiredProperty]) "${Scenario}: audit row for '$($row.assetId)' is missing '$requiredProperty'."
    }
    Assert-True ([string]$row.decision -in @('keep', 'outlier', 'ambiguous')) "${Scenario}: invalid decision '$($row.decision)' for '$($row.assetId)'."
    Assert-True (-not [string]::IsNullOrWhiteSpace([string]$row.reason)) "${Scenario}: decision for '$($row.assetId)' has no audit reason."
  }

  # Decisions must not depend on input ordering.
  $reverseRows = @(Get-GpsRouteAssessment -GpsAssets @($Assets[($Assets.Count - 1)..0]))
  foreach ($row in $rows) {
    $reverse = $reverseRows | Where-Object { [string]$_.assetId -eq [string]$row.assetId } | Select-Object -First 1
    Assert-Equal ([string]$reverse.decision) ([string]$row.decision) "${Scenario}: decision is input-order dependent for '$($row.assetId)'."
  }

  return $rows
}

function Assert-Decisions {
  param(
    [Parameter(Mandatory = $true)][object[]]$Rows,
    [string[]]$OutlierIds = @(),
    [string[]]$AmbiguousIds = @(),
    [string[]]$KeepIds = @(),
    [Parameter(Mandatory = $true)][string]$Scenario
  )

  foreach ($id in $OutlierIds) {
    $row = $Rows | Where-Object { [string]$_.assetId -eq $id } | Select-Object -First 1
    Assert-Equal ([string]$row.decision) 'outlier' "${Scenario}: '$id' must be excluded from route geometry."
  }
  foreach ($id in $AmbiguousIds) {
    $row = $Rows | Where-Object { [string]$_.assetId -eq $id } | Select-Object -First 1
    Assert-Equal ([string]$row.decision) 'ambiguous' "${Scenario}: '$id' is suspicious but not proven bad; it must be excluded from route geometry without being labelled outlier."
  }
  foreach ($id in $KeepIds) {
    $row = $Rows | Where-Object { [string]$_.assetId -eq $id } | Select-Object -First 1
    Assert-Equal ([string]$row.decision) 'keep' "${Scenario}: '$id' is legitimate route evidence and must stay."
  }
}

function Assert-AllKept {
  param([object[]]$Rows, [string]$Scenario)
  $nonKeep = @($Rows | Where-Object { [string]$_.decision -ne 'keep' })
  Assert-Equal $nonKeep.Count 0 "${Scenario}: every GPS point must be explicit keep."
}

$scenarioResults = [Collections.Generic.List[object]]::new()

# 1. Synthetic failure shape: an isolated remote point is sandwiched by a
# dense, continuous route on the same day.
$teleportAssets = @(
  (New-GpsAsset -Id 'route-a-1' -Time '2016-09-08T10:00:00Z' -Latitude 43.2630 -Longitude -2.9350 -Country 'Route Country' -City 'Route City'),
  (New-GpsAsset -Id 'route-a-2' -Time '2016-09-08T10:20:00Z' -Latitude 43.2670 -Longitude -2.9290 -Country 'Route Country' -City 'Route City'),
  (New-GpsAsset -Id 'remote-bad' -Time '2016-09-08T10:45:00Z' -Latitude 47.0020 -Longitude 12.6450 -Country 'Outlierland' -City 'Outlier City'),
  (New-GpsAsset -Id 'route-a-3' -Time '2016-09-08T11:10:00Z' -Latitude 43.2700 -Longitude -2.9300 -Country 'Route Country' -City 'Route City'),
  (New-GpsAsset -Id 'route-a-4' -Time '2016-09-08T12:00:00Z' -Latitude 43.3100 -Longitude -2.8800 -Country 'Route Country' -City 'Route City')
)
$rows = Invoke-AssessmentContract -Assets $teleportAssets -Scenario 'isolated remote teleport'
Assert-Decisions -Rows $rows -OutlierIds @('remote-bad') -KeepIds @('route-a-1','route-a-2','route-a-3','route-a-4') -Scenario 'isolated remote teleport'
$scenarioResults.Add([pscustomobject]@{ scenario = 'isolated remote teleport'; result = 'pass' })

# 1b. A short camera burst is one GPS moment, not independent destination
# evidence. Two distinct files carrying the same two-minute GPS glitch must be
# judged as a block against the surrounding route.
$shortBurstAssets = @(
  (New-GpsAsset -Id 'burst-route-1' -Time '2016-09-08T10:00:00Z' -Latitude 43.2630 -Longitude -2.9350 -Country 'Route Country' -City 'Route City'),
  (New-GpsAsset -Id 'burst-route-2' -Time '2016-09-08T10:20:00Z' -Latitude 43.2670 -Longitude -2.9290 -Country 'Route Country' -City 'Route City'),
  (New-GpsAsset -Id 'burst-bad-1' -Time '2016-09-08T10:45:00Z' -Latitude 47.0020 -Longitude 12.6450 -Country 'Outlierland' -City 'Outlier City'),
  (New-GpsAsset -Id 'burst-bad-2' -Time '2016-09-08T10:47:00Z' -Latitude 47.0030 -Longitude 12.6460 -Country 'Outlierland' -City 'Outlier City'),
  (New-GpsAsset -Id 'burst-route-3' -Time '2016-09-08T11:10:00Z' -Latitude 43.2700 -Longitude -2.9300 -Country 'Route Country' -City 'Route City'),
  (New-GpsAsset -Id 'burst-route-4' -Time '2016-09-08T12:00:00Z' -Latitude 43.3100 -Longitude -2.8800 -Country 'Route Country' -City 'Route City')
)
$rows = Invoke-AssessmentContract -Assets $shortBurstAssets -Scenario 'short trusted remote GPS-glitch burst'
Assert-Decisions -Rows $rows -OutlierIds @('burst-bad-1','burst-bad-2') -KeepIds @('burst-route-1','burst-route-2','burst-route-3','burst-route-4') -Scenario 'short trusted remote GPS-glitch burst'
$scenarioResults.Add([pscustomobject]@{ scenario = 'short trusted remote GPS-glitch burst'; result = 'pass' })

# Three files from one shutter burst are still only one independent location
# moment. Increasing the file count alone must not defeat the teleport filter.
$threeFileBurstAssets = @(
  (New-GpsAsset -Id 'burst3-route-1' -Time '2016-09-08T10:00:00Z' -Latitude 43.2630 -Longitude -2.9350 -Country 'Route Country' -City 'Route City'),
  (New-GpsAsset -Id 'burst3-route-2' -Time '2016-09-08T10:20:00Z' -Latitude 43.2670 -Longitude -2.9290 -Country 'Route Country' -City 'Route City'),
  (New-GpsAsset -Id 'burst3-bad-1' -Time '2016-09-08T10:45:00Z' -Latitude 47.0020 -Longitude 12.6450 -Country 'Outlierland' -City 'Outlier City'),
  (New-GpsAsset -Id 'burst3-bad-2' -Time '2016-09-08T10:45:20Z' -Latitude 47.0030 -Longitude 12.6460 -Country 'Outlierland' -City 'Outlier City'),
  (New-GpsAsset -Id 'burst3-bad-3' -Time '2016-09-08T10:45:40Z' -Latitude 47.0025 -Longitude 12.6455 -Country 'Outlierland' -City 'Outlier City'),
  (New-GpsAsset -Id 'burst3-route-3' -Time '2016-09-08T11:10:00Z' -Latitude 43.2700 -Longitude -2.9300 -Country 'Route Country' -City 'Route City'),
  (New-GpsAsset -Id 'burst3-route-4' -Time '2016-09-08T12:00:00Z' -Latitude 43.3100 -Longitude -2.8800 -Country 'Route Country' -City 'Route City')
)
$rows = Invoke-AssessmentContract -Assets $threeFileBurstAssets -Scenario 'three-file remote shutter burst'
Assert-Decisions -Rows $rows -OutlierIds @('burst3-bad-1','burst3-bad-2','burst3-bad-3') -KeepIds @('burst3-route-1','burst3-route-2','burst3-route-3','burst3-route-4') -Scenario 'three-file remote shutter burst'
$scenarioResults.Add([pscustomobject]@{ scenario = 'three-file remote shutter burst'; result = 'pass' })

# Conversely, a coherent destination observed in another independent moment
# 15+ minutes later is persistent route evidence, not a shutter burst.
$persistentDestinationAssets = @(
  (New-GpsAsset -Id 'persist-home-1' -Time '2022-01-08T05:30:00Z' -Latitude 50.0755 -Longitude 14.4378 -Country 'Exampleland' -City 'Example City'),
  (New-GpsAsset -Id 'persist-home-2' -Time '2022-01-08T06:00:00Z' -Latitude 50.1018 -Longitude 14.2632 -Country 'Exampleland' -City 'Example City'),
  (New-GpsAsset -Id 'persist-dst-1' -Time '2022-01-08T10:00:00Z' -Latitude 34.9003 -Longitude 33.6232 -Country 'Cyprus' -City 'Larnaca'),
  (New-GpsAsset -Id 'persist-dst-2' -Time '2022-01-08T10:00:20Z' -Latitude 34.9004 -Longitude 33.6233 -Country 'Cyprus' -City 'Larnaca'),
  (New-GpsAsset -Id 'persist-dst-3' -Time '2022-01-08T10:00:40Z' -Latitude 34.9005 -Longitude 33.6234 -Country 'Cyprus' -City 'Larnaca'),
  (New-GpsAsset -Id 'persist-dst-4' -Time '2022-01-08T10:20:00Z' -Latitude 34.9182 -Longitude 33.6233 -Country 'Cyprus' -City 'Larnaca')
)
$rows = Invoke-AssessmentContract -Assets $persistentDestinationAssets -Scenario 'independent destination moment after burst'
Assert-AllKept -Rows $rows -Scenario 'independent destination moment after burst'
foreach ($id in 'persist-dst-1','persist-dst-2','persist-dst-3','persist-dst-4') {
  $row = $rows | Where-Object { [string]$_.assetId -eq $id } | Select-Object -First 1
  Assert-Equal ([string]$row.reason) 'independent-local-route-support' "independent destination moment after burst: '$id' must be kept by persistence evidence."
}
$scenarioResults.Add([pscustomobject]@{ scenario = 'independent destination moment after burst'; result = 'pass' })

# 2. Synthetic failure shape: a remote point appears inside one coherent route
# while the next nearby leg remains continuous. It is not a second journey.
$batumiAssets = @(
  (New-GpsAsset -Id 'batumi-fr-1' -Time '2018-09-15T10:00:00Z' -Latitude 44.8060 -Longitude -0.5510 -Country 'France' -City 'Begles'),
  (New-GpsAsset -Id 'batumi-fr-2' -Time '2018-09-15T10:25:00Z' -Latitude 44.8100 -Longitude -0.5480 -Country 'France' -City 'Begles'),
  (New-GpsAsset -Id 'batumi-bad'  -Time '2018-09-15T11:00:00Z' -Latitude 41.6461 -Longitude 41.6405 -Country 'Georgia' -City 'Batumi'),
  (New-GpsAsset -Id 'batumi-fr-3' -Time '2018-09-15T11:35:00Z' -Latitude 44.8120 -Longitude -0.5450 -Country 'France' -City 'Begles'),
  (New-GpsAsset -Id 'batumi-fr-4' -Time '2018-09-15T12:00:00Z' -Latitude 44.8150 -Longitude -0.5400 -Country 'France' -City 'Begles'),
  (New-GpsAsset -Id 'batumi-es-1' -Time '2018-09-16T06:00:00Z' -Latitude 43.3390 -Longitude -1.7890 -Country 'Spain' -City 'Irun'),
  (New-GpsAsset -Id 'batumi-es-2' -Time '2018-09-16T06:30:00Z' -Latitude 43.3420 -Longitude -1.7860 -Country 'Spain' -City 'Irun')
)
$rows = Invoke-AssessmentContract -Assets $batumiAssets -Scenario 'isolated Batumi teleport'
Assert-Decisions -Rows $rows -OutlierIds @('batumi-bad') -KeepIds @('batumi-fr-1','batumi-fr-2','batumi-fr-3','batumi-fr-4','batumi-es-1','batumi-es-2') -Scenario 'isolated Batumi teleport'
$scenarioResults.Add([pscustomobject]@{ scenario = 'isolated Batumi teleport'; result = 'pass' })

# 3. A flight from home to a coherent destination is not a teleport.  Test both
# two different coherent long-distance destinations.
$cyprusAssets = @(
  (New-GpsAsset -Id 'cy-home-1' -Time '2022-01-08T05:30:00Z' -Latitude 50.0755 -Longitude 14.4378 -Country 'Exampleland' -City 'Example City'),
  (New-GpsAsset -Id 'cy-home-2' -Time '2022-01-08T06:00:00Z' -Latitude 50.1018 -Longitude 14.2632 -Country 'Exampleland' -City 'Example City'),
  (New-GpsAsset -Id 'cy-1' -Time '2022-01-08T10:30:00Z' -Latitude 34.9003 -Longitude 33.6232 -Country 'Cyprus' -City 'Larnaca'),
  (New-GpsAsset -Id 'cy-2' -Time '2022-01-08T11:00:00Z' -Latitude 34.9182 -Longitude 33.6233 -Country 'Cyprus' -City 'Larnaca'),
  (New-GpsAsset -Id 'cy-3' -Time '2022-01-08T15:00:00Z' -Latitude 34.7071 -Longitude 33.0226 -Country 'Cyprus' -City 'Limassol'),
  (New-GpsAsset -Id 'cy-4' -Time '2022-01-09T09:00:00Z' -Latitude 34.7078 -Longitude 33.0250 -Country 'Cyprus' -City 'Limassol')
)
$rows = Invoke-AssessmentContract -Assets $cyprusAssets -Scenario 'valid Example City-Cyprus flight'
Assert-AllKept -Rows $rows -Scenario 'valid Example City-Cyprus flight'
$scenarioResults.Add([pscustomobject]@{ scenario = 'valid Example City-Cyprus flight'; result = 'pass' })

$icelandAssets = @(
  (New-GpsAsset -Id 'is-home-1' -Time '2020-07-17T07:00:00Z' -Latitude 50.0755 -Longitude 14.4378 -Country 'Exampleland' -City 'Example City'),
  (New-GpsAsset -Id 'is-home-2' -Time '2020-07-17T07:30:00Z' -Latitude 50.1018 -Longitude 14.2632 -Country 'Exampleland' -City 'Example City'),
  (New-GpsAsset -Id 'is-1' -Time '2020-07-17T11:45:00Z' -Latitude 63.9850 -Longitude -22.6056 -Country 'Iceland' -City 'Keflavik'),
  (New-GpsAsset -Id 'is-2' -Time '2020-07-17T12:15:00Z' -Latitude 64.1466 -Longitude -21.9426 -Country 'Iceland' -City 'Reykjavik'),
  (New-GpsAsset -Id 'is-3' -Time '2020-07-17T15:00:00Z' -Latitude 64.1470 -Longitude -21.9400 -Country 'Iceland' -City 'Reykjavik'),
  (New-GpsAsset -Id 'is-4' -Time '2020-07-18T09:00:00Z' -Latitude 64.2550 -Longitude -21.1300 -Country 'Iceland' -City 'Thingvellir')
)
$rows = Invoke-AssessmentContract -Assets $icelandAssets -Scenario 'valid Example City-Iceland flight'
Assert-AllKept -Rows $rows -Scenario 'valid Example City-Iceland flight'
$scenarioResults.Add([pscustomobject]@{ scenario = 'valid Example City-Iceland flight'; result = 'pass' })

# 4. A fast international transition with a coherent destination cluster is a
# valid flight.  A plausible one-photo airport transit must remain conservative
# too; geometry alone cannot prove that it is bad data.
$flightAssets = @(
  (New-GpsAsset -Id 'flight-fr-1' -Time '2025-03-01T06:00:00Z' -Latitude 48.8566 -Longitude 2.3522 -Country 'France' -City 'Paris'),
  (New-GpsAsset -Id 'flight-fr-2' -Time '2025-03-01T06:20:00Z' -Latitude 49.0097 -Longitude 2.5479 -Country 'France' -City 'Paris CDG'),
  (New-GpsAsset -Id 'flight-transit-1' -Time '2025-03-01T10:10:00Z' -Latitude 41.2753 -Longitude 28.7519 -Country 'Transitland' -City 'Transit City'),
  (New-GpsAsset -Id 'flight-transit-2' -Time '2025-03-01T10:40:00Z' -Latitude 41.0082 -Longitude 28.9784 -Country 'Transitland' -City 'Transit City'),
  (New-GpsAsset -Id 'flight-transit-3' -Time '2025-03-01T12:00:00Z' -Latitude 41.0100 -Longitude 28.9800 -Country 'Transitland' -City 'Transit City')
)
$rows = Invoke-AssessmentContract -Assets $flightAssets -Scenario 'valid fast international flight'
Assert-AllKept -Rows $rows -Scenario 'valid fast international flight'
$scenarioResults.Add([pscustomobject]@{ scenario = 'valid fast international flight'; result = 'pass' })

$transitAssets = @(
  (New-GpsAsset -Id 'transit-home-1' -Time '2025-04-01T05:30:00Z' -Latitude 50.1018 -Longitude 14.2632 -Country 'Exampleland' -City 'Example City'),
  (New-GpsAsset -Id 'transit-it-1' -Time '2025-04-01T08:00:00Z' -Latitude 41.8003 -Longitude 12.2389 -Country 'Italy' -City 'Rome Fiumicino'),
  (New-GpsAsset -Id 'transit-es-1' -Time '2025-04-01T11:00:00Z' -Latitude 40.4983 -Longitude -3.5676 -Country 'Spain' -City 'Madrid'),
  (New-GpsAsset -Id 'transit-es-2' -Time '2025-04-01T11:30:00Z' -Latitude 40.4168 -Longitude -3.7038 -Country 'Spain' -City 'Madrid'),
  (New-GpsAsset -Id 'transit-es-3' -Time '2025-04-01T14:00:00Z' -Latitude 40.4200 -Longitude -3.7000 -Country 'Spain' -City 'Madrid')
)
$rows = Invoke-AssessmentContract -Assets $transitAssets -Scenario 'plausible one-point airport transit'
Assert-AllKept -Rows $rows -Scenario 'plausible one-point airport transit'
$scenarioResults.Add([pscustomobject]@{ scenario = 'plausible one-point airport transit'; result = 'pass' })

# A shutter burst is one dominant route moment, not three. Paris -> an
# untrusted Istanbul layover -> a coherent Madrid destination is unusual but
# physically plausible. The direct Paris-Madrid context is not a tight route
# corridor, so geometry cannot prove that Istanbul is false.
$layoverAssets = @(
  (New-GpsAsset -Id 'layover-fr-1' -Time '2025-04-10T06:00:00Z' -Latitude 48.8566 -Longitude 2.3522 -Country 'France' -City 'Paris'),
  (New-GpsAsset -Id 'layover-fr-2' -Time '2025-04-10T06:01:00Z' -Latitude 48.8568 -Longitude 2.3524 -Country 'France' -City 'Paris'),
  (New-GpsAsset -Id 'layover-fr-3' -Time '2025-04-10T06:02:00Z' -Latitude 48.8570 -Longitude 2.3526 -Country 'France' -City 'Paris'),
  (New-GpsAsset -Id 'layover-transit-1' -Time '2025-04-10T09:00:00Z' -Latitude 41.2753 -Longitude 28.7519 -Country 'Transitland' -City 'Transit City' -FileName 'received-layover.jpg' -Make '' -Model ''),
  (New-GpsAsset -Id 'layover-es-1' -Time '2025-04-10T13:00:00Z' -Latitude 40.4983 -Longitude -3.5676 -Country 'Spain' -City 'Madrid'),
  (New-GpsAsset -Id 'layover-es-2' -Time '2025-04-10T13:20:00Z' -Latitude 40.4168 -Longitude -3.7038 -Country 'Spain' -City 'Madrid')
)
$rows = Invoke-AssessmentContract -Assets $layoverAssets -Scenario 'plausible untrusted Istanbul layover'
Assert-AllKept -Rows $rows -Scenario 'plausible untrusted Istanbul layover'
$layoverRow = $rows | Where-Object { [string]$_.assetId -eq 'layover-transit-1' } | Select-Object -First 1
Assert-True ([int]$layoverRow.dominantSupportMoments -lt 3) 'plausible untrusted Istanbul layover: the Paris shutter burst must count as one dominant moment, not three groups.'
$scenarioResults.Add([pscustomobject]@{ scenario = 'plausible untrusted Istanbul layover'; result = 'pass' })

# The converse: a detour between a dense, spatially coherent France/Spain
# corridor is suspicious even when each individual leg is below the impossible-
# speed threshold. Geometry alone makes it ambiguous, not a proven outlier.
$coherentDoglegAssets = @(
  (New-GpsAsset -Id 'dogleg-fr-1' -Time '2025-04-11T05:00:00Z' -Latitude 44.8060 -Longitude -0.5510 -Country 'France' -City 'Begles'),
  (New-GpsAsset -Id 'dogleg-fr-2' -Time '2025-04-11T05:20:00Z' -Latitude 44.8100 -Longitude -0.5480 -Country 'France' -City 'Begles'),
  (New-GpsAsset -Id 'dogleg-fr-3' -Time '2025-04-11T06:00:00Z' -Latitude 44.8150 -Longitude -0.5400 -Country 'France' -City 'Begles'),
  (New-GpsAsset -Id 'dogleg-transit-bad' -Time '2025-04-11T09:00:00Z' -Latitude 41.2753 -Longitude 28.7519 -Country 'Transitland' -City 'Transit City' -FileName 'received-detour.jpg' -Make '' -Model ''),
  (New-GpsAsset -Id 'dogleg-es-1' -Time '2025-04-11T13:00:00Z' -Latitude 43.3390 -Longitude -1.7890 -Country 'Spain' -City 'Irun'),
  (New-GpsAsset -Id 'dogleg-es-2' -Time '2025-04-11T13:20:00Z' -Latitude 43.3420 -Longitude -1.7860 -Country 'Spain' -City 'Irun'),
  (New-GpsAsset -Id 'dogleg-es-3' -Time '2025-04-11T14:00:00Z' -Latitude 43.3500 -Longitude -1.7800 -Country 'Spain' -City 'Irun')
)
$rows = Invoke-AssessmentContract -Assets $coherentDoglegAssets -Scenario 'untrusted detour inside coherent route'
Assert-Decisions -Rows $rows -AmbiguousIds @('dogleg-transit-bad') -KeepIds @('dogleg-fr-1','dogleg-fr-2','dogleg-fr-3','dogleg-es-1','dogleg-es-2','dogleg-es-3') -Scenario 'untrusted detour inside coherent route'
$doglegRow = $rows | Where-Object { [string]$_.assetId -eq 'dogleg-transit-bad' } | Select-Object -First 1
Assert-True ([string]$doglegRow.reason -eq 'episode-two-sided-coherent-route-detour') 'coherent-route detour: decision must be geometric, not filename/provenance-assisted.'
Assert-True ([double]$doglegRow.directDistanceKm -le 500.0) 'untrusted detour inside coherent route: surrounding route anchors must be within the configured 500 km coherence limit.'
$scenarioResults.Add([pscustomobject]@{ scenario = 'untrusted detour inside coherent route'; result = 'pass' })

# 5. Multi-country roadtrip: sequential, physically plausible country changes
# must not be mistaken for isolated country noise.
$roadtripAssets = @(
  (New-GpsAsset -Id 'road-at-1' -Time '2025-07-26T08:00:00Z' -Latitude 48.2082 -Longitude 16.3738 -Country 'Austria' -City 'Vienna'),
  (New-GpsAsset -Id 'road-at-2' -Time '2025-07-26T09:00:00Z' -Latitude 47.0707 -Longitude 15.4395 -Country 'Austria' -City 'Graz'),
  (New-GpsAsset -Id 'road-si-1' -Time '2025-07-26T12:00:00Z' -Latitude 46.0569 -Longitude 14.5058 -Country 'Slovenia' -City 'Ljubljana'),
  (New-GpsAsset -Id 'road-si-2' -Time '2025-07-26T13:00:00Z' -Latitude 46.0500 -Longitude 14.5100 -Country 'Slovenia' -City 'Ljubljana'),
  (New-GpsAsset -Id 'road-hr-1' -Time '2025-07-26T16:00:00Z' -Latitude 45.8150 -Longitude 15.9819 -Country 'Croatia' -City 'Zagreb'),
  (New-GpsAsset -Id 'road-hr-2' -Time '2025-07-26T17:00:00Z' -Latitude 45.8100 -Longitude 15.9900 -Country 'Croatia' -City 'Zagreb')
)
$rows = Invoke-AssessmentContract -Assets $roadtripAssets -Scenario 'valid multi-country roadtrip'
Assert-AllKept -Rows $rows -Scenario 'valid multi-country roadtrip'
$scenarioResults.Add([pscustomobject]@{ scenario = 'valid multi-country roadtrip'; result = 'pass' })

# 6. Two real trips in one month separated by a confirmed home stay.  The GPS
# filter must keep the home evidence, so the existing boundary detector can
# still split them into two events.
$twoTripsAssets = @(
  (New-GpsAsset -Id 'two-it-1' -Time '2025-09-03T09:00:00Z' -Latitude 41.9028 -Longitude 12.4964 -Country 'Italy' -City 'Rome'),
  (New-GpsAsset -Id 'two-it-2' -Time '2025-09-03T10:00:00Z' -Latitude 41.9100 -Longitude 12.5000 -Country 'Italy' -City 'Rome'),
  (New-GpsAsset -Id 'two-home-1' -Time '2025-09-07T08:00:00Z' -Latitude 50.0755 -Longitude 14.4378 -Country 'Exampleland' -City 'Example City'),
  (New-GpsAsset -Id 'two-home-2' -Time '2025-09-07T13:00:00Z' -Latitude 50.0800 -Longitude 14.4400 -Country 'Exampleland' -City 'Example City'),
  (New-GpsAsset -Id 'two-de-1' -Time '2025-09-20T09:00:00Z' -Latitude 52.5200 -Longitude 13.4050 -Country 'Germany' -City 'Berlin'),
  (New-GpsAsset -Id 'two-de-2' -Time '2025-09-20T10:00:00Z' -Latitude 52.5250 -Longitude 13.4100 -Country 'Germany' -City 'Berlin')
)
$rows = Invoke-AssessmentContract -Assets $twoTripsAssets -Scenario 'two distinct trips in one month'
Assert-AllKept -Rows $rows -Scenario 'two distinct trips in one month'

$keptIds = @($rows | Where-Object { $_.decision -eq 'keep' } | ForEach-Object { [string]$_.assetId })
$keptAssets = @($twoTripsAssets | Where-Object { [string]$_.id -in $keptIds })
$homeGps = @($keptAssets | Where-Object { Test-IsHome $_ })
$foreign = @($keptAssets | Where-Object { -not (Test-IsHome $_) } | Sort-Object _time)
$boundary = Get-TripBoundaryDecision -PreviousForeign $foreign[1] -NextForeign $foreign[2] -HomeGpsAssets $homeGps
Assert-Equal $boundary.split $true 'two distinct trips in one month: confirmed home stay must still split the events.'
$scenarioResults.Add([pscustomobject]@{ scenario = 'two distinct trips in one month'; result = 'pass' })

# 7. A legitimate sparse trip near the minimum event threshold must survive.
# Endpoints must never be rejected merely because they lack two-sided context.
$sparseAssets = @(
  (New-GpsAsset -Id 'sparse-1' -Time '2025-05-10T08:00:00Z' -Latitude 37.5079 -Longitude 15.0830 -Country 'Italy' -City 'Catania'),
  (New-GpsAsset -Id 'sparse-2' -Time '2025-05-10T12:30:00Z' -Latitude 37.5100 -Longitude 15.0900 -Country 'Italy' -City 'Catania'),
  (New-GpsAsset -Id 'sparse-3' -Time '2025-05-11T09:00:00Z' -Latitude 37.7510 -Longitude 14.9934 -Country 'Italy' -City 'Etna')
)
$rows = Invoke-AssessmentContract -Assets $sparseAssets -Scenario 'sparse legitimate trip'
Assert-AllKept -Rows $rows -Scenario 'sparse legitimate trip'
$scenarioResults.Add([pscustomobject]@{ scenario = 'sparse legitimate trip'; result = 'pass' })

# 8. Received/unknown-source GPS cannot establish a remote route by itself.
# If it agrees with the route it may stay, but it must not be a trusted source;
# if it teleports to another continent it is excluded from route geometry only.
$receivedAssets = @(
  (New-GpsAsset -Id 'recv-route-1' -Time '2022-06-07T08:00:00Z' -Latitude 39.3211 -Longitude 9.1267 -Country 'Destinationland' -City 'Route City'),
  (New-GpsAsset -Id 'recv-route-2' -Time '2022-06-07T09:00:00Z' -Latitude 39.3220 -Longitude 9.1270 -Country 'Destinationland' -City 'Route City'),
  (New-GpsAsset -Id 'recv-local' -Time '2022-06-07T09:15:00Z' -Latitude 39.3211 -Longitude 9.1267 -Country 'Destinationland' -City 'Route City' -FileName 'received-local.jpg' -Make '' -Model ''),
  (New-GpsAsset -Id 'recv-remote' -Time '2022-06-07T09:30:00Z' -Latitude 40.7128 -Longitude -74.0060 -Country 'Remoteland' -City 'Remote City' -FileName 'received-remote-a.jpg' -Make '' -Model ''),
  (New-GpsAsset -Id 'recv-remote-2' -Time '2022-06-07T09:35:00Z' -Latitude 40.7130 -Longitude -74.0055 -Country 'Remoteland' -City 'Remote City' -FileName 'received-remote-b.jpg' -Make '' -Model ''),
  (New-GpsAsset -Id 'recv-route-3' -Time '2022-06-07T10:00:00Z' -Latitude 39.3250 -Longitude 9.1300 -Country 'Destinationland' -City 'Route City'),
  (New-GpsAsset -Id 'recv-route-4' -Time '2022-06-07T11:00:00Z' -Latitude 39.3300 -Longitude 9.1400 -Country 'Destinationland' -City 'Route City')
)
$rows = Invoke-AssessmentContract -Assets $receivedAssets -Scenario 'received photo with GPS'
Assert-Decisions -Rows $rows -OutlierIds @('recv-remote','recv-remote-2') -KeepIds @('recv-route-1','recv-route-2','recv-local','recv-route-3','recv-route-4') -Scenario 'received photo with GPS'
$receivedLocal = $rows | Where-Object { [string]$_.assetId -eq 'recv-local' } | Select-Object -First 1
Assert-Equal ([bool]$receivedLocal.trustedCamera) $false 'received photo with GPS: a spatially matching received image must not become a trusted route anchor.'
$scenarioResults.Add([pscustomobject]@{ scenario = 'received photo with GPS'; result = 'pass' })

# 9. Home coordinates are not automatically trustworthy. Two received home
# photos during a continuous Spain route must not simulate a confirmed return
# home and split one trip.  The earlier two-trip fixture proves the converse:
# trusted home evidence must remain available to the boundary detector.
$receivedHomeAssets = @(
  (New-GpsAsset -Id 'rh-es-1' -Time '2025-06-10T08:00:00Z' -Latitude 43.2630 -Longitude -2.9350 -Country 'Spain' -City 'Bilbao'),
  (New-GpsAsset -Id 'rh-es-2' -Time '2025-06-10T09:00:00Z' -Latitude 43.2670 -Longitude -2.9290 -Country 'Spain' -City 'Bilbao'),
  (New-GpsAsset -Id 'rh-home-1' -Time '2025-06-10T12:00:00Z' -Latitude 50.0755 -Longitude 14.4378 -Country 'Exampleland' -City 'Example City' -FileName 'received-home-a.jpg' -Make '' -Model ''),
  (New-GpsAsset -Id 'rh-home-2' -Time '2025-06-10T17:00:00Z' -Latitude 50.0800 -Longitude 14.4400 -Country 'Exampleland' -City 'Example City' -FileName 'received-home-b.jpg' -Make '' -Model ''),
  (New-GpsAsset -Id 'rh-es-3' -Time '2025-06-10T22:00:00Z' -Latitude 43.2700 -Longitude -2.9300 -Country 'Spain' -City 'Bilbao'),
  (New-GpsAsset -Id 'rh-es-4' -Time '2025-06-10T23:00:00Z' -Latitude 43.2750 -Longitude -2.9250 -Country 'Spain' -City 'Bilbao')
)
$rows = Invoke-AssessmentContract -Assets $receivedHomeAssets -Scenario 'received home photos during foreign trip'
Assert-Decisions -Rows $rows -AmbiguousIds @('rh-home-1','rh-home-2') -KeepIds @('rh-es-1','rh-es-2','rh-es-3','rh-es-4') -Scenario 'received home photos during foreign trip'
$keptIds = @($rows | Where-Object { $_.decision -eq 'keep' } | ForEach-Object { [string]$_.assetId })
$keptAssets = @($receivedHomeAssets | Where-Object { [string]$_.id -in $keptIds })
$keptHomeGps = @($keptAssets | Where-Object { Test-IsHome $_ })
$keptForeignGps = @($keptAssets | Where-Object { -not (Test-IsHome $_) } | Sort-Object _time)
$boundary = Get-TripBoundaryDecision -PreviousForeign $keptForeignGps[1] -NextForeign $keptForeignGps[2] -HomeGpsAssets $keptHomeGps
Assert-Equal $boundary.split $false 'received home photos during foreign trip: weak home photos must not split a continuous trip.'
$scenarioResults.Add([pscustomobject]@{ scenario = 'received home photos during foreign trip'; result = 'pass' })

# The same protection must hold for a short trusted-camera GPS glitch at home.
# Make/model alone is not proof of a physical return; two minutes is one moment.
$trustedHomeBurstAssets = @(
  (New-GpsAsset -Id 'th-es-1' -Time '2025-06-11T11:00:00Z' -Latitude 43.2630 -Longitude -2.9350 -Country 'Spain' -City 'Bilbao'),
  (New-GpsAsset -Id 'th-es-2' -Time '2025-06-11T11:30:00Z' -Latitude 43.2670 -Longitude -2.9290 -Country 'Spain' -City 'Bilbao'),
  (New-GpsAsset -Id 'th-home-1' -Time '2025-06-11T12:00:00Z' -Latitude 50.0755 -Longitude 14.4378 -Country 'Exampleland' -City 'Example City'),
  (New-GpsAsset -Id 'th-home-2' -Time '2025-06-11T12:02:00Z' -Latitude 50.0800 -Longitude 14.4400 -Country 'Exampleland' -City 'Example City'),
  (New-GpsAsset -Id 'th-es-3' -Time '2025-06-11T12:30:00Z' -Latitude 43.2700 -Longitude -2.9300 -Country 'Spain' -City 'Bilbao'),
  (New-GpsAsset -Id 'th-es-4' -Time '2025-06-11T13:00:00Z' -Latitude 43.2750 -Longitude -2.9250 -Country 'Spain' -City 'Bilbao')
)
$rows = Invoke-AssessmentContract -Assets $trustedHomeBurstAssets -Scenario 'trusted short home GPS-glitch burst'
Assert-Decisions -Rows $rows -OutlierIds @('th-home-1','th-home-2') -KeepIds @('th-es-1','th-es-2','th-es-3','th-es-4') -Scenario 'trusted short home GPS-glitch burst'
$keptIds = @($rows | Where-Object { $_.decision -eq 'keep' } | ForEach-Object { [string]$_.assetId })
$keptAssets = @($trustedHomeBurstAssets | Where-Object { [string]$_.id -in $keptIds })
$keptHomeGps = @($keptAssets | Where-Object { Test-IsHome $_ })
$keptForeignGps = @($keptAssets | Where-Object { -not (Test-IsHome $_) } | Sort-Object _time)
$boundary = Get-TripBoundaryDecision -PreviousForeign $keptForeignGps[1] -NextForeign $keptForeignGps[2] -HomeGpsAssets $keptHomeGps
Assert-Equal $boundary.split $false 'trusted short home GPS-glitch burst: one short home moment must not split a continuous Spain trip.'
$scenarioResults.Add([pscustomobject]@{ scenario = 'trusted short home GPS-glitch burst'; result = 'pass' })

# 10. If every GPS observation is weak/received, there is no trusted route
# against which an outlier can be proven. The classifier must stay conservative
# and, importantly, must not fail when the trusted-anchor array is empty.
$allWeakAssets = @(
  (New-GpsAsset -Id 'weak-only-1' -Time '2025-08-01T08:00:00Z' -Latitude 48.8566 -Longitude 2.3522 -Country 'France' -City 'Paris' -FileName 'received-only-a.jpg' -Make '' -Model ''),
  (New-GpsAsset -Id 'weak-only-2' -Time '2025-08-01T09:00:00Z' -Latitude 40.7128 -Longitude -74.0060 -Country 'Remoteland' -City 'Remote City' -FileName 'received-only-b.jpg' -Make '' -Model ''),
  (New-GpsAsset -Id 'weak-only-3' -Time '2025-08-01T10:00:00Z' -Latitude 35.6762 -Longitude 139.6503 -Country 'Farland' -City 'Far City' -FileName 'screen-capture-c.png' -Make '' -Model '')
)
$rows = Invoke-AssessmentContract -Assets $allWeakAssets -Scenario 'all-untrusted GPS without route anchor'
Assert-AllKept -Rows $rows -Scenario 'all-untrusted GPS without route anchor'
$scenarioResults.Add([pscustomobject]@{ scenario = 'all-untrusted GPS without route anchor'; result = 'pass' })

if ($RunPerformance) {
  # A medium-size library can contain roughly 10,000 GPS assets. This guard catches an
  # accidental global O(n^2)/O(n^3) implementation.  Fixture generation is not
  # timed; only the assessment itself is measured.
  $large = [Collections.Generic.List[object]]::new()
  $largeStart = [datetimeoffset]::Parse('2010-01-01T00:00:00Z')
  $expectedLargeOutliers = @('perf-2000','perf-5000','perf-8000')
  for ($i = 0; $i -lt 10000; $i++) {
    $id = "perf-$i"
    $isOutlier = $id -in $expectedLargeOutliers
    if ($isOutlier) {
      $large.Add((New-GpsAsset -Id $id -Time $largeStart.AddMinutes(30 * $i).ToString('o') -Latitude 41.6461 -Longitude 41.6405 -Country 'Georgia' -City 'Batumi'))
    } else {
      $jitter = ($i % 20) * 0.0001
      $large.Add((New-GpsAsset -Id $id -Time $largeStart.AddMinutes(30 * $i).ToString('o') -Latitude (43.2630 + $jitter) -Longitude (-2.9350 + $jitter) -Country 'Spain' -City 'Bilbao'))
    }
  }

  $watch = [Diagnostics.Stopwatch]::StartNew()
  $largeRows = @(Get-GpsRouteAssessment -GpsAssets @($large))
  $watch.Stop()
  Assert-Equal $largeRows.Count 10000 'performance: assessment must return all 10,000 audit rows.'
  foreach ($id in $expectedLargeOutliers) {
    $decision = [string](
      $largeRows |
        Where-Object { [string]$_.assetId -eq $id } |
        Select-Object -First 1
    ).decision
    Assert-Equal $decision 'outlier' "performance: synthetic teleport '$id' must still be detected."
  }
  Assert-True ($watch.Elapsed.TotalSeconds -lt 60) "performance: 10,000 points took $([Math]::Round($watch.Elapsed.TotalSeconds, 2)) s; acceptance limit is 60 s."
  $scenarioResults.Add([pscustomobject]@{
    scenario = '10k GPS performance (<60 s)'
    result = "pass ($([Math]::Round($watch.Elapsed.TotalSeconds, 2)) s)"
  })
}

$scenarioResults | Format-Table -AutoSize
'GPS_ROUTE_ASSESSMENT_TESTS_OK'
