param(
  [ValidateRange(1, 10000)]
  [int]$PageSize = 1000,

  [ValidateRange(1, 3)]
  [int]$PlanningWorkers = 1,

  [string]$Workspace = (Join-Path $env:USERPROFILE 'Immich-AlbumAI-data'),

  [string]$AssetSnapshotPath,

  [string]$BaseUrl = $env:IMMICH_API_URL,

  [string]$ConfigPath,

  [string]$FamilyGroupsPath,

  [string]$ApiKeyPath
)

# Provenance-aware participant inference; read-only and never writes to Immich.
$ErrorActionPreference = 'Stop'

$workDir = [IO.Path]::GetFullPath($Workspace)
$useAssetSnapshot = -not [string]::IsNullOrWhiteSpace($AssetSnapshotPath)
$baseUrl = ([string]$BaseUrl).TrimEnd('/')
if (-not $useAssetSnapshot -and [string]::IsNullOrWhiteSpace($baseUrl)) {
  throw 'Set -BaseUrl or the IMMICH_API_URL environment variable (for example, http://immich.local:2283/api).'
}
if ([string]::IsNullOrWhiteSpace($ConfigPath)) {
  $ConfigPath = Join-Path $workDir 'event-engine.json'
}
if ([string]::IsNullOrWhiteSpace($FamilyGroupsPath)) {
  $FamilyGroupsPath = Join-Path $workDir 'family-groups.json'
}
if ([string]::IsNullOrWhiteSpace($ApiKeyPath)) {
  $ApiKeyPath = Join-Path $workDir 'immich-api-key.txt'
}
$configPath = [IO.Path]::GetFullPath($ConfigPath)
$groupsPath = [IO.Path]::GetFullPath($FamilyGroupsPath)
$keyPath = [IO.Path]::GetFullPath($ApiKeyPath)
$snapshotPath = $null
if ($useAssetSnapshot) {
  $snapshotPath = [IO.Path]::GetFullPath($AssetSnapshotPath)
}

foreach ($requiredPath in @($configPath, $groupsPath, $snapshotPath)) {
  if ([string]::IsNullOrWhiteSpace([string]$requiredPath)) {
    continue
  }
  if (-not (Test-Path -LiteralPath $requiredPath)) {
    throw "Missing file: $requiredPath"
  }
}

$config = Get-Content -LiteralPath $configPath -Raw | ConvertFrom-Json
$groups = Get-Content -LiteralPath $groupsPath -Raw | ConvertFrom-Json
$secureKey = $null
$apiKey = $null
$headers = $null
if (-not $useAssetSnapshot) {
  $apiKey = [string]$env:IMMICH_API_KEY
  if ([string]::IsNullOrWhiteSpace($apiKey)) {
    if (-not (Test-Path -LiteralPath $keyPath)) {
      throw "Missing API key. Set IMMICH_API_KEY or create the DPAPI-protected file: $keyPath"
    }
    $secureKey = Get-Content -LiteralPath $keyPath | ConvertTo-SecureString
    $apiKey = [System.Net.NetworkCredential]::new('', $secureKey).Password
  }
  $headers = @{
    'x-api-key' = $apiKey
    'Accept' = 'application/json'
  }
}

$script:homeGeoCenter = $null
$script:homeGeoRadiusKm = 12.0
if ($null -ne $config.home.PSObject.Properties['radiusKm']) {
  $script:homeGeoRadiusKm = [double]$config.home.radiusKm
}

function Convert-ToTime {
  param([Parameter(Mandatory = $true)][object]$Value)
  return [datetimeoffset]::Parse(
    [string]$Value,
    [Globalization.CultureInfo]::InvariantCulture,
    [Globalization.DateTimeStyles]::RoundtripKind
  )
}

function Get-TimeLowerBound {
  param(
    [Parameter(Mandatory = $true)][AllowEmptyCollection()][object[]]$Items,
    [Parameter(Mandatory = $true)][datetimeoffset]$Time
  )

  $low = 0
  $high = $Items.Count
  while ($low -lt $high) {
    $middle = [int][Math]::Floor(($low + $high) / 2.0)
    if ([datetimeoffset]$Items[$middle]._time -lt $Time) {
      $low = $middle + 1
    } else {
      $high = $middle
    }
  }

  return $low
}

function Get-SortedTimeSlice {
  param(
    [Parameter(Mandatory = $true)][AllowEmptyCollection()][object[]]$Items,
    [Parameter(Mandatory = $true)][datetimeoffset]$StartInclusive,
    [Parameter(Mandatory = $true)][datetimeoffset]$EndExclusive
  )

  if ($Items.Count -eq 0 -or $EndExclusive -le $StartInclusive) {
    return @()
  }

  $startIndex = Get-TimeLowerBound -Items $Items -Time $StartInclusive
  $endIndex = Get-TimeLowerBound -Items $Items -Time $EndExclusive
  $count = $endIndex - $startIndex
  if ($count -le 0) {
    return @()
  }

  $result = [object[]]::new($count)
  [Array]::Copy($Items, $startIndex, $result, 0, $count)
  return $result
}

function Read-AssetSnapshot {
  param([Parameter(Mandatory = $true)][string]$Path)

  $raw = [string](Get-Content -LiteralPath $Path -Raw)
  $trimmed = $raw.TrimStart()
  if ([string]::IsNullOrWhiteSpace($trimmed)) {
    throw "Asset snapshot is empty: $Path"
  }

  $parsed = $raw | ConvertFrom-Json
  if ($trimmed.StartsWith('[')) {
    return @($parsed)
  }
  if (-not $trimmed.StartsWith('{')) {
    throw "Asset snapshot must be a top-level array or an immich-albumai-asset-snapshot/v1 object: $Path"
  }
  if (
    $null -eq $parsed.PSObject.Properties['schemaVersion'] -or
    [string]$parsed.schemaVersion -ne 'immich-albumai-asset-snapshot/v1'
  ) {
    throw "Asset snapshot object has an unsupported schemaVersion: $Path"
  }
  if ($null -eq $parsed.PSObject.Properties['assets']) {
    throw "Asset snapshot object is missing the 'assets' property: $Path"
  }

  return @($parsed.assets)
}

function Test-IsConfiguredHomeCity {
  param([Parameter(Mandatory = $true)][object]$Asset)

  $exif = $Asset.exifInfo
  if ($null -eq $exif) {
    return $false
  }

  $country = [string]$exif.country
  $city = [string]$exif.city

  foreach ($exception in @($config.home.cityExceptions)) {
    if ($country -eq [string]$exception.country -and $city -in @($exception.cities)) {
      return $true
    }
  }

  return $false
}

function Get-DistanceKm {
  param(
    [Parameter(Mandatory = $true)][double]$Latitude1,
    [Parameter(Mandatory = $true)][double]$Longitude1,
    [Parameter(Mandatory = $true)][double]$Latitude2,
    [Parameter(Mandatory = $true)][double]$Longitude2
  )

  $earthRadiusKm = 6371.0088
  $toRadians = [Math]::PI / 180.0
  $lat1 = $Latitude1 * $toRadians
  $lat2 = $Latitude2 * $toRadians
  $deltaLat = ($Latitude2 - $Latitude1) * $toRadians
  $deltaLon = ($Longitude2 - $Longitude1) * $toRadians
  $a = [Math]::Pow([Math]::Sin($deltaLat / 2.0), 2.0) +
    [Math]::Cos($lat1) * [Math]::Cos($lat2) *
    [Math]::Pow([Math]::Sin($deltaLon / 2.0), 2.0)
  $a = [Math]::Min(1.0, [Math]::Max(0.0, $a))
  return $earthRadiusKm * 2.0 * [Math]::Atan2([Math]::Sqrt($a), [Math]::Sqrt(1.0 - $a))
}

function Get-MedianNumber {
  param([Parameter(Mandatory = $true)][double[]]$Values)

  $sorted = @($Values | Sort-Object)
  if ($sorted.Count -eq 0) {
    throw 'Cannot calculate the median of an empty collection.'
  }

  $middle = [int][Math]::Floor($sorted.Count / 2.0)
  if (($sorted.Count % 2) -eq 1) {
    return [double]$sorted[$middle]
  }

  return ([double]$sorted[$middle - 1] + [double]$sorted[$middle]) / 2.0
}

function Test-IsHome {
  param([Parameter(Mandatory = $true)][object]$Asset)

  $exif = $Asset.exifInfo
  if ($null -eq $exif) {
    return $false
  }

  $country = [string]$exif.country
  $city = [string]$exif.city

  if ($country -and $country -in @($config.home.countries)) {
    return $true
  }

  if (Test-IsConfiguredHomeCity $Asset) {
    return $true
  }

  if (
    $null -ne $script:homeGeoCenter -and
    $null -ne $exif.latitude -and
    $null -ne $exif.longitude
  ) {
    $distanceKm = Get-DistanceKm `
      -Latitude1 ([double]$exif.latitude) `
      -Longitude1 ([double]$exif.longitude) `
      -Latitude2 ([double]$script:homeGeoCenter.latitude) `
      -Longitude2 ([double]$script:homeGeoCenter.longitude)

    if ($distanceKm -le $script:homeGeoRadiusKm) {
      return $true
    }
  }

  return $false
}

function Test-HasGps {
  param([Parameter(Mandatory = $true)][object]$Asset)

  return (
    $null -ne $Asset.exifInfo -and
    $null -ne $Asset.exifInfo.latitude -and
    $null -ne $Asset.exifInfo.longitude
  )
}

function Get-FirstConfirmedReturn {
  param(
    [Parameter(Mandatory = $true)][datetimeoffset]$After,
    [Parameter(Mandatory = $true)][AllowEmptyCollection()][object[]]$HomeGpsAssets,
    [AllowNull()][object]$Before = $null,
    [switch]$AssumeSorted
  )

  $orderedHomeAssets = @(
    if ($AssumeSorted) {
      $HomeGpsAssets
    } else {
      $HomeGpsAssets | Sort-Object _time
    }
  )
  if ($orderedHomeAssets.Count -eq 0) {
    return $null
  }

  $startIndex = Get-TimeLowerBound `
    -Items $orderedHomeAssets `
    -Time $After.AddTicks(1)
  $endIndex = $orderedHomeAssets.Count
  if ($null -ne $Before) {
    $endIndex = Get-TimeLowerBound `
      -Items $orderedHomeAssets `
      -Time ([datetimeoffset]$Before)
  }

  $required = [int]$config.trips.returnHomeGpsAssets
  $requiredSpan = [double]$config.trips.returnConfirmationHours
  $confirmationWindowHours = 48.0
  if ($null -ne $config.trips.PSObject.Properties['returnConfirmationWindowHours']) {
    $confirmationWindowHours = [double]$config.trips.returnConfirmationWindowHours
  }

  # Both the minimum-count index and the first point satisfying the required
  # span move only forward. This preserves the former bounded-window behavior
  # without rebuilding and sorting a window for every possible first point.
  $spanIndex = $startIndex
  for ($i = $startIndex; $i -lt $endIndex; $i++) {
    $minimumCountIndex = $i + $required - 1
    if ($minimumCountIndex -ge $endIndex) {
      break
    }
    if ($spanIndex -lt $minimumCountIndex) {
      $spanIndex = $minimumCountIndex
    }

    $first = $orderedHomeAssets[$i]
    while (
      $spanIndex -lt $endIndex -and
      ($orderedHomeAssets[$spanIndex]._time - $first._time).TotalHours -lt $requiredSpan
    ) {
      $spanIndex++
    }

    if (
      $spanIndex -lt $endIndex -and
      ($orderedHomeAssets[$spanIndex]._time - $first._time).TotalHours -le
        $confirmationWindowHours
    ) {
      return $first
    }
  }

  return $null
}

function Get-MidpointTime {
  param(
    [Parameter(Mandatory = $true)][datetimeoffset]$Left,
    [Parameter(Mandatory = $true)][datetimeoffset]$Right
  )

  if ($Right -le $Left) {
    return $Left
  }

  return $Left.AddTicks([long][Math]::Floor(($Right - $Left).Ticks / 2.0))
}

function Get-EventAssetWindow {
  param(
    [Parameter(Mandatory = $true)][datetimeoffset]$FirstForeign,
    [Parameter(Mandatory = $true)][datetimeoffset]$LastForeign,
    [AllowNull()][object]$PreviousForeignEnd = $null,
    [AllowNull()][object]$NextForeignStart = $null,
    [AllowNull()][object]$ConfirmedReturn = $null,
    [double]$LeadHours = 6,
    [double]$TailHours = 24
  )

  $startInclusive = $FirstForeign.AddHours(-$LeadHours)
  $endExclusive = $LastForeign.AddHours($TailHours)

  # A shared midpoint gives neighbouring trips non-overlapping half-open
  # windows while assigning the gap to whichever trip is temporally closer.
  if ($null -ne $PreviousForeignEnd) {
    $leftBoundary = Get-MidpointTime `
      -Left ([datetimeoffset]$PreviousForeignEnd) `
      -Right $FirstForeign
    if ($leftBoundary -gt $startInclusive) {
      $startInclusive = $leftBoundary
    }
  }

  if ($null -ne $NextForeignStart) {
    $rightBoundary = Get-MidpointTime `
      -Left $LastForeign `
      -Right ([datetimeoffset]$NextForeignStart)
    if ($rightBoundary -lt $endExclusive) {
      $endExclusive = $rightBoundary
    }
  }

  # Preserve the former behaviour of including the first confirmed home asset
  # by making the half-open end one tick later than that timestamp.
  if ($null -ne $ConfirmedReturn) {
    $returnEnd = ([datetimeoffset]$ConfirmedReturn).AddTicks(1)
    if ($returnEnd -lt $endExclusive) {
      $endExclusive = $returnEnd
    }
  }

  if ($endExclusive -le $LastForeign) {
    $endExclusive = $LastForeign.AddTicks(1)
  }

  return [pscustomobject]@{
    startInclusive = $startInclusive
    endExclusive = $endExclusive
  }
}

function Get-EventClosureDecision {
  param(
    [AllowNull()][object]$ReturnEvidence = $null,
    [AllowNull()][object]$ConfirmedReturn = $null,
    [AllowNull()][object]$NextForeignStart = $null
  )

  if ($null -ne $ConfirmedReturn) {
    return [pscustomobject]@{
      status = 'closed'
      reason = 'confirmed-home-return'
    }
  }

  if ($null -ne $ReturnEvidence) {
    return [pscustomobject]@{
      status = 'closed'
      reason = 'later-home-evidence'
    }
  }

  # NextForeignStart is supplied only for the next already accepted, distinct
  # candidate cluster.  At this point the boundary engine has either observed
  # a home return or a hard seven-day break in foreign evidence.  Keeping the
  # older event open while starting another event is internally contradictory
  # and leaks old travel photos back into monthly albums.  This closes the
  # event without pretending that the exact home-return time is known; its
  # asset window remains capped independently by Get-EventAssetWindow.
  if ($null -ne $NextForeignStart) {
    return [pscustomobject]@{
      status = 'closed'
      reason = 'next-distinct-trip'
    }
  }

  return [pscustomobject]@{
    status = 'open'
    reason = 'no-return-evidence'
  }
}

function Get-TouchedMonths {
  param(
    [Parameter(Mandatory = $true)][datetimeoffset]$Start,
    [Parameter(Mandatory = $true)][datetimeoffset]$End
  )

  $cursor = [datetime]::new($Start.Year, $Start.Month, 1)
  $lastMonth = [datetime]::new($End.Year, $End.Month, 1)
  $months = [Collections.Generic.List[string]]::new()

  while ($cursor -le $lastMonth) {
    $months.Add($cursor.ToString('yyyy-MM'))
    $cursor = $cursor.AddMonths(1)
  }

  return @($months)
}

function Get-DaySummary {
  param([Parameter(Mandatory = $true)][object[]]$InputAssets)

  return @(
    $InputAssets |
      Sort-Object _time |
      Group-Object { $_._time.ToString('yyyy-MM-dd') } |
      ForEach-Object {
        $dayAssets = @($_.Group | Sort-Object _time)
        [pscustomobject]@{
          date = [string]$_.Name
          firstTime = $dayAssets[0]._time.ToString('o')
          lastTime = $dayAssets[-1]._time.ToString('o')
          assetCount = $dayAssets.Count
          countries = @(
            $dayAssets |
              ForEach-Object { [string]$_.exifInfo.country } |
              Where-Object { -not [string]::IsNullOrWhiteSpace($_) } |
              Sort-Object -Unique
          )
          cities = @(
            $dayAssets |
              ForEach-Object { [string]$_.exifInfo.city } |
              Where-Object { -not [string]::IsNullOrWhiteSpace($_) } |
              Sort-Object -Unique
          )
        }
      }
  )
}

function Get-ForeignGapSummary {
  param([Parameter(Mandatory = $true)][object[]]$ForeignAssets)

  $ordered = @($ForeignAssets | Sort-Object _time)
  $gaps = [Collections.Generic.List[object]]::new()

  for ($i = 1; $i -lt $ordered.Count; $i++) {
    $before = $ordered[$i - 1]
    $after = $ordered[$i]
    $gapHours = ($after._time - $before._time).TotalHours

    if ($gapHours -ge 6) {
      $gaps.Add([pscustomobject]@{
        fromTime = $before._time.ToString('o')
        toTime = $after._time.ToString('o')
        hours = [Math]::Round($gapHours, 2)
        fromCountry = [string]$before.exifInfo.country
        fromCity = [string]$before.exifInfo.city
        toCountry = [string]$after.exifInfo.country
        toCity = [string]$after.exifInfo.city
      })
    }
  }

  return @($gaps | Sort-Object hours -Descending)
}

function Invoke-PureEventAnalysis {
  param([Parameter(Mandatory = $true)][object]$WorkItem)

  $eventIgnoredGpsAssets = @($WorkItem.eventIgnoredGpsAssets)
  $homeAssetsInsideForeignSpan = @($WorkItem.homeAssetsInsideForeignSpan)
  $cluster = @($WorkItem.cluster)

  $homeDaySummary = @()
  if ($homeAssetsInsideForeignSpan.Count -gt 0) {
    $homeDaySummary = @(
      Get-DaySummary -InputAssets $homeAssetsInsideForeignSpan
    )
  }

  return [pscustomobject]@{
    clusterIndex = [int]$WorkItem.clusterIndex
    ignoredGpsAssetIds = @(
      $eventIgnoredGpsAssets |
        ForEach-Object { [string]$_.id }
    )
    ignoredGpsCountries = @(
      $eventIgnoredGpsAssets |
        ForEach-Object { [string]$_.exifInfo.country } |
        Where-Object { -not [string]::IsNullOrWhiteSpace($_) } |
        Sort-Object -Unique
    )
    ignoredGpsCities = @(
      $eventIgnoredGpsAssets |
        ForEach-Object { [string]$_.exifInfo.city } |
        Where-Object { -not [string]::IsNullOrWhiteSpace($_) } |
        Sort-Object -Unique
    )
    foreignDaySummary = @(Get-DaySummary -InputAssets $cluster)
    homeDaySummary = $homeDaySummary
    foreignGapSummary = @(Get-ForeignGapSummary -ForeignAssets $cluster)
    countries = @(
      $cluster |
        ForEach-Object { [string]$_.exifInfo.country } |
        Where-Object { -not [string]::IsNullOrWhiteSpace($_) } |
        Sort-Object -Unique
    )
    cities = @(
      $cluster |
        ForEach-Object { [string]$_.exifInfo.city } |
        Where-Object { -not [string]::IsNullOrWhiteSpace($_) } |
        Sort-Object -Unique
    )
  }
}

function Get-TemporalSessions {
  param(
    [Parameter(Mandatory = $true)][object[]]$InputAssets,
    [double]$MaximumGapMinutes = 90
  )

  $ordered = @($InputAssets | Sort-Object _time)
  $sessions = [Collections.Generic.List[object]]::new()
  $current = [Collections.Generic.List[object]]::new()

  foreach ($asset in $ordered) {
    if (
      $current.Count -gt 0 -and
      ($asset._time - $current[-1]._time).TotalMinutes -gt $MaximumGapMinutes
    ) {
      $sessionAssets = @($current)
      $sessions.Add([pscustomobject]@{
        start = $sessionAssets[0]._time
        end = $sessionAssets[-1]._time
        assets = $sessionAssets
      })
      $current = [Collections.Generic.List[object]]::new()
    }

    $current.Add($asset)
  }

  if ($current.Count -gt 0) {
    $sessionAssets = @($current)
    $sessions.Add([pscustomobject]@{
      start = $sessionAssets[0]._time
      end = $sessionAssets[-1]._time
      assets = $sessionAssets
    })
  }

  return @($sessions)
}

function Get-CorePeopleFromAsset {
  param(
    [Parameter(Mandatory = $true)][object]$Asset,
    [Parameter(Mandatory = $true)][string[]]$CoreNames
  )

  return @(
    @($Asset.people) |
      ForEach-Object { ([string]$_.name).Trim() } |
      Where-Object {
        -not [string]::IsNullOrWhiteSpace($_) -and
        $_ -in $CoreNames
      } |
      Sort-Object -Unique
  )
}

function Test-AssetContainsPerson {
  param(
    [Parameter(Mandatory = $true)][object]$Asset,
    [Parameter(Mandatory = $true)][string]$PersonName
  )

  foreach ($person in @($Asset.people)) {
    if (([string]$person.name).Trim() -eq $PersonName) {
      return $true
    }
  }

  return $false
}

function Get-NearestAnchorMinutes {
  param(
    [Parameter(Mandatory = $true)][datetimeoffset]$Time,
    [Parameter(Mandatory = $true)][object[]]$Anchors
  )

  if ($Anchors.Count -eq 0) {
    return [double]::PositiveInfinity
  }

  # All callers pass the detector's time-ordered slices. Only the neighbours
  # around the insertion point can be nearest in time.
  $insertionIndex = Get-TimeLowerBound -Items $Anchors -Time $Time
  $nearest = [double]::PositiveInfinity
  foreach ($index in @(($insertionIndex - 1), $insertionIndex)) {
    if ($index -lt 0 -or $index -ge $Anchors.Count) {
      continue
    }
    $distance = [Math]::Abs(($Time - $Anchors[$index]._time).TotalMinutes)
    if ($distance -lt $nearest) {
      $nearest = $distance
    }
  }
  return $nearest
}

function Get-AssetCaptureGroupKey {
  param([Parameter(Mandatory = $true)][object]$Asset)

  $duplicateId = [string]$Asset.duplicateId
  if (-not [string]::IsNullOrWhiteSpace($duplicateId)) {
    return "duplicate:$duplicateId"
  }

  $livePhotoVideoId = [string]$Asset.livePhotoVideoId
  if (-not [string]::IsNullOrWhiteSpace($livePhotoVideoId)) {
    return "live:$livePhotoVideoId"
  }

  $checksum = [string]$Asset.checksum
  if (-not [string]::IsNullOrWhiteSpace($checksum)) {
    return "checksum:$checksum"
  }

  return "asset:$([string]$Asset.id)"
}

function Get-AssetProvenance {
  param([Parameter(Mandatory = $true)][object]$Asset)

  $exif = $Asset.exifInfo
  $make = ''
  $model = ''
  $lens = ''
  $modifyDate = $null
  $dateTimeOriginal = $null
  if ($null -ne $exif) {
    $make = ([string]$exif.make).Trim()
    $model = ([string]$exif.model).Trim()
    $lens = ([string]$exif.lensModel).Trim()
    $modifyDate = $exif.modifyDate
    $dateTimeOriginal = $exif.dateTimeOriginal
  }

  $hasCameraIdentity = (
    -not [string]::IsNullOrWhiteSpace($make) -or
    -not [string]::IsNullOrWhiteSpace($model)
  )
  $unknownSource = -not $hasCameraIdentity

  $modifyCaptureDeltaDays = $null
  if ($null -ne $modifyDate -and $null -ne $Asset.fileCreatedAt) {
    try {
      $modifyTime = Convert-ToTime $modifyDate
      $captureTime = Convert-ToTime $Asset.fileCreatedAt
      $modifyCaptureDeltaDays = [Math]::Round(
        [Math]::Abs(($modifyTime - $captureTime).TotalDays),
        2
      )
    } catch {
      $modifyCaptureDeltaDays = $null
    }
  }

  $ownerId = [string]$Asset.ownerId
  $sourceKey = if ($hasCameraIdentity) {
    # Lens changes (phone wide/tele or a DSLR lens swap) must not split one
    # physical camera stream into unrelated sources.
    '{0}|{1}|{2}' -f $ownerId, $make.ToLowerInvariant(),
      $model.ToLowerInvariant()
  } else {
    "unknown:$ownerId"
  }

  return [pscustomobject]@{
    captureGroup = Get-AssetCaptureGroupKey $Asset
    sourceKey = $sourceKey
    # Kept only as backwards-compatible diagnostic columns. Filename spelling
    # is deliberately absent from this function and cannot affect decisions.
    fileNameClass = 'not-used-for-decisions'
    receivedLike = $false
    unknownSource = [bool]$unknownSource
    hasCameraIdentity = [bool]$hasCameraIdentity
    trustedCameraCandidate = [bool]$hasCameraIdentity
    make = $make
    model = $model
    lensModel = $lens
    modifyCaptureDeltaDays = $modifyCaptureDeltaDays
    hasDateTimeOriginal = [bool]($null -ne $dateTimeOriginal)
  }
}

function Get-GpsRouteAssessmentLegacy {
  param(
    [Parameter(Mandatory = $true)][AllowEmptyCollection()][object[]]$GpsAssets,
    [double]$LocalWindowHours = 30,
    [double]$LocalRadiusKm = 100,
    [double]$DominantWindowHours = 30,
    [double]$DominantRadiusKm = 200,
    [int]$MinimumDominantMoments = 3,
    [double]$MinimumIndependentMomentMinutes = 15,
    [double]$MinimumCoherentSpanMinutes = 45,
    [double]$MinimumTeleportDistanceKm = 500,
    [double]$SpikeWindowHours = 30,
    [double]$MinimumExcessDetourKm = 1200,
    [double]$MinimumDetourRatio = 3,
    [double]$MaximumCoherentContextDistanceKm = 500,
    [double]$ImpossibleSpeedKmh = 1200
  )

  $ordered = @($GpsAssets | Sort-Object _time)
  if ($ordered.Count -eq 0) {
    return @()
  }

  $provenanceById = @{}
  foreach ($asset in $ordered) {
    $provenanceById[[string]$asset.id] = Get-AssetProvenance $asset
  }

  # One camera-metadata representative per capture group prevents a burst,
  # edited copy or live-photo pair from manufacturing route support. Filename
  # spelling is never considered; sources without camera identity may be kept
  # by coherent route evidence but do not establish the backbone themselves.
  $trustedGroupRepresentatives = @{}
  foreach ($asset in $ordered) {
    $assetProvenance = $provenanceById[[string]$asset.id]
    if (-not [bool]$assetProvenance.trustedCameraCandidate) {
      continue
    }
    $groupKey = [string]$assetProvenance.captureGroup
    if (-not $trustedGroupRepresentatives.ContainsKey($groupKey)) {
      $trustedGroupRepresentatives[$groupKey] = $asset
    }
  }
  $trustedAnchors = @($trustedGroupRepresentatives.Values | Sort-Object _time)

  # Binary search keeps all neighbourhood scans bounded by their time window.
  # This replaces the previous all-assets/all-centres/all-anchors O(n^3) loop.
  function Get-TimeLowerBound {
    param(
      [Parameter(Mandatory = $true)][object[]]$Items,
      [Parameter(Mandatory = $true)][datetimeoffset]$Time
    )
    $low = 0
    $high = $Items.Count
    while ($low -lt $high) {
      # A direct [int] cast rounds .5 to even in PowerShell/.NET and can make
      # middle equal high forever. Binary search requires mathematical floor.
      $middle = [int][Math]::Floor(($low + $high) / 2.0)
      if ($Items[$middle]._time -lt $Time) {
        $low = $middle + 1
      } else {
        $high = $middle
      }
    }
    return $low
  }

  $rows = [Collections.Generic.List[object]]::new()
  $localTicks = [TimeSpan]::FromHours($LocalWindowHours).Ticks
  $dominantTicks = [TimeSpan]::FromHours($DominantWindowHours).Ticks

  foreach ($asset in $ordered) {
    $assetId = [string]$asset.id
    $provenance = $provenanceById[$assetId]
    $captureGroup = [string]$provenance.captureGroup
    $assetTime = [datetimeoffset]$asset._time
    $isHome = Test-IsHome $asset

    $coherentLocalGroups = [Collections.Generic.HashSet[string]]::new(
      [StringComparer]::OrdinalIgnoreCase
    )
    $trustedLocalGroups = [Collections.Generic.HashSet[string]]::new(
      [StringComparer]::OrdinalIgnoreCase
    )
    [void]$coherentLocalGroups.Add($captureGroup)
    $localMinimumTime = $assetTime
    $localMaximumTime = $assetTime

    $localStartTime = $assetTime.AddTicks(-$localTicks)
    $localEndTime = $assetTime.AddTicks($localTicks)
    $localStartIndex = Get-TimeLowerBound -Items $ordered -Time $localStartTime
    $localEndIndex = Get-TimeLowerBound -Items $ordered -Time $localEndTime
    while (
      $localEndIndex -lt $ordered.Count -and
      $ordered[$localEndIndex]._time -eq $localEndTime
    ) {
      $localEndIndex++
    }

    for ($index = $localStartIndex; $index -lt $localEndIndex; $index++) {
      $other = $ordered[$index]
      if ([string]$other.id -eq $assetId) {
        continue
      }
      $otherProvenance = $provenanceById[[string]$other.id]
      $otherGroup = [string]$otherProvenance.captureGroup
      if ($otherGroup -eq $captureGroup) {
        continue
      }
      $distanceKm = Get-DistanceKm `
        -Latitude1 ([double]$asset.exifInfo.latitude) `
        -Longitude1 ([double]$asset.exifInfo.longitude) `
        -Latitude2 ([double]$other.exifInfo.latitude) `
        -Longitude2 ([double]$other.exifInfo.longitude)
      if ($distanceKm -gt $LocalRadiusKm) {
        continue
      }
      if ($coherentLocalGroups.Add($otherGroup)) {
        $otherTime = [datetimeoffset]$other._time
        if ($otherTime -lt $localMinimumTime) { $localMinimumTime = $otherTime }
        if ($otherTime -gt $localMaximumTime) { $localMaximumTime = $otherTime }
      }
      $otherTime = [datetimeoffset]$other._time
      $momentGapMinutes = [Math]::Abs(($otherTime - $assetTime).TotalMinutes)
      if (
        [bool]$otherProvenance.trustedCameraCandidate -and
        $momentGapMinutes -ge $MinimumIndependentMomentMinutes
      ) {
        [void]$trustedLocalGroups.Add($otherGroup)
      }

      # Fast path: once independent trusted support exists, no later neighbour
      # can turn this point into an isolated teleport. For weak non-home files,
      # two distinct moments need a real time span before they can protect one
      # another. Weak home coordinates deliberately do not use that shortcut.
      $currentLocalSpanMinutes = ($localMaximumTime - $localMinimumTime).TotalMinutes
      if (
        $trustedLocalGroups.Count -ge 1 -or
        (
          -not $isHome -and
          $coherentLocalGroups.Count -ge 2 -and
          $currentLocalSpanMinutes -ge $MinimumCoherentSpanMinutes
        )
      ) {
        break
      }
    }
    $localSpanMinutes = ($localMaximumTime - $localMinimumTime).TotalMinutes

    # A received point at the route location is retained by a trusted local
    # neighbour, but weak files cannot mutually validate the location unless
    # they form separate moments spanning at least 45 minutes.
    $coherentDestination = (
      $trustedLocalGroups.Count -ge 1 -or
      (
        $coherentLocalGroups.Count -ge 2 -and
        $localSpanMinutes -ge $MinimumCoherentSpanMinutes
      )
    )
    $trustedHomeEvidence = (
      $isHome -and
      $trustedLocalGroups.Count -ge 1
    )
    $locallyProtected = (
      $trustedHomeEvidence -or
      (-not $isHome -and $coherentDestination)
    )

    $previousAnchor = $null
    $nextAnchor = $null
    if (-not $locallyProtected -and $trustedAnchors.Count -gt 0) {
      $anchorInsertIndex = Get-TimeLowerBound -Items $trustedAnchors -Time $assetTime
      for ($index = $anchorInsertIndex - 1; $index -ge 0; $index--) {
        $candidate = $trustedAnchors[$index]
        if ([string]$provenanceById[[string]$candidate.id].captureGroup -eq $captureGroup) {
          continue
        }
        $candidateGapMinutes = [Math]::Abs(($candidate._time - $assetTime).TotalMinutes)
        if ($candidateGapMinutes -lt $MinimumIndependentMomentMinutes) {
          $candidateDistanceKm = Get-DistanceKm `
            -Latitude1 ([double]$asset.exifInfo.latitude) `
            -Longitude1 ([double]$asset.exifInfo.longitude) `
            -Latitude2 ([double]$candidate.exifInfo.latitude) `
            -Longitude2 ([double]$candidate.exifInfo.longitude)
          if ($candidateDistanceKm -le $LocalRadiusKm) {
            # Separate files in one short burst are one GPS moment. They cannot
            # serve as the trusted route anchor for one another.
            continue
          }
        }
        $previousAnchor = $candidate
        break
      }
      for ($index = $anchorInsertIndex; $index -lt $trustedAnchors.Count; $index++) {
        $candidate = $trustedAnchors[$index]
        if (
          $candidate._time -le $assetTime -or
          [string]$provenanceById[[string]$candidate.id].captureGroup -eq $captureGroup
        ) {
          continue
        }
        $candidateGapMinutes = [Math]::Abs(($candidate._time - $assetTime).TotalMinutes)
        if ($candidateGapMinutes -lt $MinimumIndependentMomentMinutes) {
          $candidateDistanceKm = Get-DistanceKm `
            -Latitude1 ([double]$asset.exifInfo.latitude) `
            -Longitude1 ([double]$asset.exifInfo.longitude) `
            -Latitude2 ([double]$candidate.exifInfo.latitude) `
            -Longitude2 ([double]$candidate.exifInfo.longitude)
          if ($candidateDistanceKm -le $LocalRadiusKm) {
            continue
          }
        }
        $nextAnchor = $candidate
        break
      }
    }

    # The relevant dominant route must surround the candidate. Counting only
    # neighbourhoods around its nearest trusted anchors is both conservative
    # and O(n*w), where w is the bounded 30-hour window.
    $dominantAnchor = $null
    $dominantMoments = 0
    if (-not $locallyProtected -and $trustedAnchors.Count -gt 0) {
      $dominantStartTime = $assetTime.AddTicks(-$dominantTicks)
      $dominantEndTime = $assetTime.AddTicks($dominantTicks)
      $dominantStartIndex = Get-TimeLowerBound -Items $trustedAnchors -Time $dominantStartTime
      $dominantEndIndex = Get-TimeLowerBound -Items $trustedAnchors -Time $dominantEndTime
      while (
        $dominantEndIndex -lt $trustedAnchors.Count -and
        $trustedAnchors[$dominantEndIndex]._time -eq $dominantEndTime
      ) {
        $dominantEndIndex++
      }
      foreach ($center in @($previousAnchor, $nextAnchor)) {
        if ($null -eq $center) {
          continue
        }
        $centerGroups = [Collections.Generic.HashSet[string]]::new(
          [StringComparer]::OrdinalIgnoreCase
        )
        $centerMoments = 0
        $lastCenterMomentTime = $null
        for ($index = $dominantStartIndex; $index -lt $dominantEndIndex; $index++) {
          $other = $trustedAnchors[$index]
          $distanceKm = Get-DistanceKm `
            -Latitude1 ([double]$center.exifInfo.latitude) `
            -Longitude1 ([double]$center.exifInfo.longitude) `
            -Latitude2 ([double]$other.exifInfo.latitude) `
            -Longitude2 ([double]$other.exifInfo.longitude)
          if ($distanceKm -le $DominantRadiusKm) {
            $otherGroup = [string]$provenanceById[[string]$other.id].captureGroup
            if (-not $centerGroups.Add($otherGroup)) {
              continue
            }
            $otherTime = [datetimeoffset]$other._time
            if (
              $null -eq $lastCenterMomentTime -or
              ($otherTime - $lastCenterMomentTime).TotalMinutes -ge $MinimumIndependentMomentMinutes
            ) {
              $centerMoments++
              $lastCenterMomentTime = $otherTime
            }
            if ($centerMoments -ge $MinimumDominantMoments) {
              # Only the threshold is used by the classifier. Capping the audit
              # count avoids thousands of redundant distance calculations in a
              # dense 30-hour route window.
              break
            }
          }
        }
        if ($centerMoments -gt $dominantMoments) {
          $dominantMoments = $centerMoments
          $dominantAnchor = $center
        }
      }
    }

    $decision = 'keep'
    $reason = 'no-two-sided-teleport-evidence'
    $previousGapHours = $null
    $nextGapHours = $null
    $contextSpanHours = $null
    $previousDistanceKm = $null
    $nextDistanceKm = $null
    $directDistanceKm = $null
    $excessDetourKm = $null
    $detourRatio = $null
    $previousSpeedKmh = $null
    $nextSpeedKmh = $null
    $spike = $false

    if ($trustedHomeEvidence) {
      $reason = 'trusted-home-evidence'
    } elseif (-not $isHome -and $coherentDestination) {
      $reason = if ($trustedLocalGroups.Count -ge 1) {
        'independent-local-route-support'
      } else {
        'coherent-multi-moment-destination'
      }
    } elseif ($null -eq $previousAnchor -or $null -eq $nextAnchor) {
      # A one-way endpoint can be a real departure, arrival or separate trip.
      $reason = 'one-way-endpoint-protected'
    } else {
      $previousGapHours = ($assetTime - $previousAnchor._time).TotalHours
      $nextGapHours = ($nextAnchor._time - $assetTime).TotalHours
      $contextSpanHours = $previousGapHours + $nextGapHours
      if ($contextSpanHours -le $SpikeWindowHours) {
        $previousDistanceKm = Get-DistanceKm `
          -Latitude1 ([double]$previousAnchor.exifInfo.latitude) `
          -Longitude1 ([double]$previousAnchor.exifInfo.longitude) `
          -Latitude2 ([double]$asset.exifInfo.latitude) `
          -Longitude2 ([double]$asset.exifInfo.longitude)
        $nextDistanceKm = Get-DistanceKm `
          -Latitude1 ([double]$asset.exifInfo.latitude) `
          -Longitude1 ([double]$asset.exifInfo.longitude) `
          -Latitude2 ([double]$nextAnchor.exifInfo.latitude) `
          -Longitude2 ([double]$nextAnchor.exifInfo.longitude)
        $directDistanceKm = Get-DistanceKm `
          -Latitude1 ([double]$previousAnchor.exifInfo.latitude) `
          -Longitude1 ([double]$previousAnchor.exifInfo.longitude) `
          -Latitude2 ([double]$nextAnchor.exifInfo.latitude) `
          -Longitude2 ([double]$nextAnchor.exifInfo.longitude)
        $excessDetourKm = (
          $previousDistanceKm + $nextDistanceKm - $directDistanceKm
        )
        $detourRatio = (
          $previousDistanceKm + $nextDistanceKm
        ) / [Math]::Max(50.0, $directDistanceKm)
        if ($previousGapHours -gt 0) {
          $previousSpeedKmh = $previousDistanceKm / $previousGapHours
        }
        if ($nextGapHours -gt 0) {
          $nextSpeedKmh = $nextDistanceKm / $nextGapHours
        }

        $remoteOnBothSides = (
          $previousDistanceKm -ge $MinimumTeleportDistanceKm -and
          $nextDistanceKm -ge $MinimumTeleportDistanceKm
        )
        $implausibleSpeed = (
          ($null -ne $previousSpeedKmh -and $previousSpeedKmh -gt $ImpossibleSpeedKmh) -or
          ($null -ne $nextSpeedKmh -and $nextSpeedKmh -gt $ImpossibleSpeedKmh)
        )
        $dominantRouteExists = $dominantMoments -ge $MinimumDominantMoments
        $coherentSurroundingRoute = (
          $directDistanceKm -le $MaximumCoherentContextDistanceKm
        )
        # A tight A -> X -> A/B dogleg is route-inconsistent regardless of how
        # the file happens to be named or whether its EXIF carries a camera
        # model. Plausible one-way endpoints and wide flight corridors remain
        # protected by the surrounding-route and two-sided requirements.
        $teleportCorroborated = (
          $implausibleSpeed -or
          $coherentSurroundingRoute
        )

        $spike = (
          $remoteOnBothSides -and
          $excessDetourKm -ge $MinimumExcessDetourKm -and
          $detourRatio -ge $MinimumDetourRatio -and
          $dominantRouteExists -and
          $teleportCorroborated
        )
        if ($spike) {
          $decision = 'outlier'
          $reason = if ($implausibleSpeed) {
            'two-sided-impossible-teleport'
          } else {
            'two-sided-coherent-route-detour'
          }
        } else {
          $reason = 'two-sided-transition-not-proven-outlier'
        }
      } else {
        $reason = 'two-sided-anchors-outside-spike-window'
      }
    }

    $dominantDistanceKm = $null
    if ($null -ne $dominantAnchor) {
      $dominantDistanceKm = Get-DistanceKm `
        -Latitude1 ([double]$asset.exifInfo.latitude) `
        -Longitude1 ([double]$asset.exifInfo.longitude) `
        -Latitude2 ([double]$dominantAnchor.exifInfo.latitude) `
        -Longitude2 ([double]$dominantAnchor.exifInfo.longitude)
    }

    $rows.Add([pscustomobject]@{
      assetId = $assetId
      time = $assetTime.ToString('o')
      country = [string]$asset.exifInfo.country
      city = [string]$asset.exifInfo.city
      latitude = $asset.exifInfo.latitude
      longitude = $asset.exifInfo.longitude
      captureGroup = $captureGroup
      sourceKey = [string]$provenance.sourceKey
      receivedLike = [bool]$provenance.receivedLike
      unknownSource = [bool]$provenance.unknownSource
      trustedCamera = [bool]$provenance.trustedCameraCandidate
      coherentLocalGroups = $coherentLocalGroups.Count
      trustedLocalSupportGroups = $trustedLocalGroups.Count
      minimumIndependentMomentMinutes = $MinimumIndependentMomentMinutes
      localSpanMinutes = [Math]::Round($localSpanMinutes, 2)
      dominantSupportMoments = $dominantMoments
      maximumCoherentContextDistanceKm = $MaximumCoherentContextDistanceKm
      dominantCountry = if ($null -ne $dominantAnchor) {
        [string]$dominantAnchor.exifInfo.country
      } else {
        $null
      }
      dominantCity = if ($null -ne $dominantAnchor) {
        [string]$dominantAnchor.exifInfo.city
      } else {
        $null
      }
      dominantDistanceKm = if ($null -ne $dominantDistanceKm) {
        [Math]::Round($dominantDistanceKm, 2)
      } else {
        $null
      }
      previousAnchorId = if ($null -ne $previousAnchor) { [string]$previousAnchor.id } else { $null }
      nextAnchorId = if ($null -ne $nextAnchor) { [string]$nextAnchor.id } else { $null }
      previousGapHours = if ($null -ne $previousGapHours) { [Math]::Round($previousGapHours, 2) } else { $null }
      nextGapHours = if ($null -ne $nextGapHours) { [Math]::Round($nextGapHours, 2) } else { $null }
      contextSpanHours = if ($null -ne $contextSpanHours) { [Math]::Round($contextSpanHours, 2) } else { $null }
      previousDistanceKm = if ($null -ne $previousDistanceKm) { [Math]::Round($previousDistanceKm, 2) } else { $null }
      nextDistanceKm = if ($null -ne $nextDistanceKm) { [Math]::Round($nextDistanceKm, 2) } else { $null }
      directDistanceKm = if ($null -ne $directDistanceKm) { [Math]::Round($directDistanceKm, 2) } else { $null }
      coherentSurroundingRoute = [bool](
        $null -ne $directDistanceKm -and
        $directDistanceKm -le $MaximumCoherentContextDistanceKm
      )
      excessDetourKm = if ($null -ne $excessDetourKm) { [Math]::Round($excessDetourKm, 2) } else { $null }
      detourRatio = if ($null -ne $detourRatio) { [Math]::Round($detourRatio, 2) } else { $null }
      previousSpeedKmh = if ($null -ne $previousSpeedKmh) { [Math]::Round($previousSpeedKmh, 2) } else { $null }
      nextSpeedKmh = if ($null -ne $nextSpeedKmh) { [Math]::Round($nextSpeedKmh, 2) } else { $null }
      spike = [bool]$spike
      decision = $decision
      reason = $reason
    })
  }

  return @($rows)
}

# Classify GPS evidence as complete space-time episodes instead of judging
# individual files.  This is intentionally filename-independent: a compact
# burst of equally wrong coordinates must not be able to validate itself just
# because it contains two files or camera EXIF.  Only established episodes
# (independent moments over a real time span) form the route backbone.
#
# Decisions:
#   keep      - reliable route evidence, or insufficient evidence to exclude
#   outlier   - a two-sided, physically impossible teleport
#   ambiguous - a physically possible but uncorroborated A -> X -> A/B dogleg
#
# Both non-keep states are excluded from route geometry only.  The underlying
# Immich assets remain untouched and are still available to album planning.
function Get-GpsRouteAssessment {
  param(
    [Parameter(Mandatory = $true)][AllowEmptyCollection()][object[]]$GpsAssets,
    [double]$LocalWindowHours = 30,
    [double]$LocalRadiusKm = 100,
    [double]$DominantWindowHours = 30,
    [double]$DominantRadiusKm = 200,
    [int]$MinimumDominantMoments = 3,
    [double]$MinimumIndependentMomentMinutes = 15,
    [double]$MinimumCoherentSpanMinutes = 45,
    [double]$MinimumTeleportDistanceKm = 500,
    [double]$SpikeWindowHours = 30,
    [double]$MinimumExcessDetourKm = 1200,
    [double]$MinimumDetourRatio = 3,
    [double]$MaximumCoherentContextDistanceKm = 500,
    [double]$ImpossibleSpeedKmh = 1200
  )

  $ordered = @($GpsAssets | Sort-Object _time, id)
  if ($ordered.Count -eq 0) {
    return @()
  }

  $provenanceById = @{}
  foreach ($asset in $ordered) {
    $provenanceById[[string]$asset.id] = Get-AssetProvenance $asset
  }

  # One representative per actual capture prevents live-photo pairs, edited
  # copies and exact duplicates from manufacturing independent observations.
  # Prefer the member with camera identity when a capture group is mixed, but
  # never inspect its filename.
  $representativeByGroup = @{}
  foreach ($asset in $ordered) {
    $provenance = $provenanceById[[string]$asset.id]
    $groupKey = [string]$provenance.captureGroup
    if (-not $representativeByGroup.ContainsKey($groupKey)) {
      $representativeByGroup[$groupKey] = $asset
      continue
    }

    $existing = $representativeByGroup[$groupKey]
    $existingProvenance = $provenanceById[[string]$existing.id]
    if (
      -not [bool]$existingProvenance.hasCameraIdentity -and
      [bool]$provenance.hasCameraIdentity
    ) {
      $representativeByGroup[$groupKey] = $asset
    }
  }
  $representatives = @($representativeByGroup.Values | Sort-Object _time, id)

  # Build non-transitive space-time episodes.  The spatial seed never moves,
  # so a long chain of nearby points cannot accidentally bridge two places.
  # Interleaved observations work correctly: A, bad-X, bad-X, A produces two
  # episodes and the bad-X block is assessed as one unit.
  $episodes = [Collections.Generic.List[object]]::new()
  $activeEpisodes = [Collections.Generic.List[object]]::new()
  $episodeByCaptureGroup = @{}
  foreach ($representative in $representatives) {
    $representativeTime = [datetimeoffset]$representative._time
    $latitude = [double]$representative.exifInfo.latitude
    $longitude = [double]$representative.exifInfo.longitude
    $bestEpisode = $null
    $bestDistanceKm = [double]::PositiveInfinity

    # Retain only episodes that can still accept this observation.  Runtime is
    # bounded by the active 30-hour window rather than all historical places.
    $stillActiveEpisodes = [Collections.Generic.List[object]]::new()
    foreach ($candidateEpisode in $activeEpisodes) {
      $gapHours = ($representativeTime - [datetimeoffset]$candidateEpisode.lastTime).TotalHours
      if ($gapHours -lt 0 -or $gapHours -gt $LocalWindowHours) {
        continue
      }
      $stillActiveEpisodes.Add($candidateEpisode)

      $distanceKm = Get-DistanceKm `
        -Latitude1 $latitude `
        -Longitude1 $longitude `
        -Latitude2 ([double]$candidateEpisode.seedLatitude) `
        -Longitude2 ([double]$candidateEpisode.seedLongitude)
      if (
        $distanceKm -le $LocalRadiusKm -and
        $distanceKm -lt $bestDistanceKm
      ) {
        $bestEpisode = $candidateEpisode
        $bestDistanceKm = $distanceKm
      }
    }
    $activeEpisodes = $stillActiveEpisodes

    if ($null -eq $bestEpisode) {
      $representativeList = [Collections.Generic.List[object]]::new()
      $captureGroupSet = [Collections.Generic.HashSet[string]]::new(
        [StringComparer]::OrdinalIgnoreCase
      )
      $bestEpisode = [pscustomobject]@{
        episodeId = 'gps-episode-{0:d6}' -f ($episodes.Count + 1)
        seedLatitude = $latitude
        seedLongitude = $longitude
        firstTime = $representativeTime
        lastTime = $representativeTime
        representatives = $representativeList
        captureGroups = $captureGroupSet
        hasCameraIdentity = $false
        cameraCaptureGroups = 0
        independentMoments = 0
        spanMinutes = 0.0
        established = $false
        backboneEligible = $false
      }
      $episodes.Add($bestEpisode)
      $activeEpisodes.Add($bestEpisode)
    }

    $bestEpisode.representatives.Add($representative)
    $groupKey = [string]$provenanceById[[string]$representative.id].captureGroup
    [void]$bestEpisode.captureGroups.Add($groupKey)
    $episodeByCaptureGroup[$groupKey] = $bestEpisode
    if ($representativeTime -lt [datetimeoffset]$bestEpisode.firstTime) {
      $bestEpisode.firstTime = $representativeTime
    }
    if ($representativeTime -gt [datetimeoffset]$bestEpisode.lastTime) {
      $bestEpisode.lastTime = $representativeTime
    }
    if ([bool]$provenanceById[[string]$representative.id].hasCameraIdentity) {
      $bestEpisode.hasCameraIdentity = $true
      $bestEpisode.cameraCaptureGroups = [int]$bestEpisode.cameraCaptureGroups + 1
    }
  }

  foreach ($episode in $episodes) {
    $episodeRepresentatives = @($episode.representatives | Sort-Object _time, id)
    $momentCount = 0
    $lastMomentTime = $null
    foreach ($representative in $episodeRepresentatives) {
      $representativeTime = [datetimeoffset]$representative._time
      if (
        $null -eq $lastMomentTime -or
        ($representativeTime - [datetimeoffset]$lastMomentTime).TotalMinutes -ge
          $MinimumIndependentMomentMinutes
      ) {
        $momentCount++
        $lastMomentTime = $representativeTime
      }
    }

    $episode.independentMoments = $momentCount
    $episode.spanMinutes = (
      ([datetimeoffset]$episode.lastTime - [datetimeoffset]$episode.firstTime).TotalMinutes
    )
    $episode.established = [bool](
      $momentCount -ge 2 -and
      [double]$episode.spanMinutes -ge $MinimumCoherentSpanMinutes
    )
    $episode.backboneEligible = [bool](
      [bool]$episode.established -and
      [bool]$episode.hasCameraIdentity
    )
  }

  # Backbone anchors are annotated with their episode.  An episode is always
  # assessed against anchors from other episodes (leave-one-episode-out), so
  # its own suspect members can never validate one another.
  $backboneAnchors = [Collections.Generic.List[object]]::new()
  foreach ($episode in $episodes) {
    if (-not [bool]$episode.backboneEligible) {
      continue
    }
    foreach ($representative in @($episode.representatives)) {
      if (-not [bool]$provenanceById[[string]$representative.id].hasCameraIdentity) {
        continue
      }
      $backboneAnchors.Add([pscustomobject]@{
        asset = $representative
        episodeId = [string]$episode.episodeId
        time = [datetimeoffset]$representative._time
      })
    }
  }
  $orderedBackboneAnchors = @($backboneAnchors | Sort-Object time, @{ Expression = { [string]$_.asset.id } })

  function Get-BackboneLowerBound {
    param(
      [Parameter(Mandatory = $true)][object[]]$Items,
      [Parameter(Mandatory = $true)][datetimeoffset]$Time
    )
    $low = 0
    $high = $Items.Count
    while ($low -lt $high) {
      $middle = [int][Math]::Floor(($low + $high) / 2.0)
      if ([datetimeoffset]$Items[$middle].time -lt $Time) {
        $low = $middle + 1
      } else {
        $high = $middle
      }
    }
    return $low
  }

  $episodeAssessments = @{}
  $dominantTicks = [TimeSpan]::FromHours($DominantWindowHours).Ticks

  foreach ($episode in $episodes) {
    $episodeId = [string]$episode.episodeId
    $episodeRepresentatives = @($episode.representatives | Sort-Object _time, id)
    $firstRepresentative = $episodeRepresentatives[0]
    $lastRepresentative = $episodeRepresentatives[$episodeRepresentatives.Count - 1]
    $firstTime = [datetimeoffset]$episode.firstTime
    $lastTime = [datetimeoffset]$episode.lastTime
    $previousAnchor = $null
    $nextAnchor = $null

    if ($orderedBackboneAnchors.Count -gt 0) {
      $previousIndex = (Get-BackboneLowerBound -Items $orderedBackboneAnchors -Time $firstTime) - 1
      for ($index = $previousIndex; $index -ge 0; $index--) {
        $candidateAnchor = $orderedBackboneAnchors[$index]
        if ([string]$candidateAnchor.episodeId -ne $episodeId) {
          $previousAnchor = $candidateAnchor
          break
        }
      }

      $nextIndex = Get-BackboneLowerBound -Items $orderedBackboneAnchors -Time $lastTime
      for ($index = $nextIndex; $index -lt $orderedBackboneAnchors.Count; $index++) {
        $candidateAnchor = $orderedBackboneAnchors[$index]
        if (
          [datetimeoffset]$candidateAnchor.time -gt $lastTime -and
          [string]$candidateAnchor.episodeId -ne $episodeId
        ) {
          $nextAnchor = $candidateAnchor
          break
        }
      }
    }

    $dominantAnchor = $null
    $dominantMoments = 0
    if (
      $null -ne $previousAnchor -and
      $null -ne $nextAnchor -and
      $orderedBackboneAnchors.Count -gt 0
    ) {
      $windowStart = $firstTime.AddTicks(-$dominantTicks)
      $windowEnd = $lastTime.AddTicks($dominantTicks)
      $windowStartIndex = Get-BackboneLowerBound -Items $orderedBackboneAnchors -Time $windowStart
      $windowEndIndex = Get-BackboneLowerBound -Items $orderedBackboneAnchors -Time $windowEnd
      while (
        $windowEndIndex -lt $orderedBackboneAnchors.Count -and
        [datetimeoffset]$orderedBackboneAnchors[$windowEndIndex].time -eq $windowEnd
      ) {
        $windowEndIndex++
      }

      foreach ($centerAnchor in @($previousAnchor, $nextAnchor)) {
        $centerMoments = 0
        $lastCenterMomentTime = $null
        $seenCenterGroups = [Collections.Generic.HashSet[string]]::new(
          [StringComparer]::OrdinalIgnoreCase
        )
        for ($index = $windowStartIndex; $index -lt $windowEndIndex; $index++) {
          $candidateAnchor = $orderedBackboneAnchors[$index]
          if ([string]$candidateAnchor.episodeId -eq $episodeId) {
            continue
          }
          $candidateAsset = $candidateAnchor.asset
          $distanceKm = Get-DistanceKm `
            -Latitude1 ([double]$centerAnchor.asset.exifInfo.latitude) `
            -Longitude1 ([double]$centerAnchor.asset.exifInfo.longitude) `
            -Latitude2 ([double]$candidateAsset.exifInfo.latitude) `
            -Longitude2 ([double]$candidateAsset.exifInfo.longitude)
          if ($distanceKm -gt $DominantRadiusKm) {
            continue
          }

          $captureGroup = [string]$provenanceById[[string]$candidateAsset.id].captureGroup
          if (-not $seenCenterGroups.Add($captureGroup)) {
            continue
          }
          $candidateTime = [datetimeoffset]$candidateAnchor.time
          if (
            $null -eq $lastCenterMomentTime -or
            ($candidateTime - [datetimeoffset]$lastCenterMomentTime).TotalMinutes -ge
              $MinimumIndependentMomentMinutes
          ) {
            $centerMoments++
            $lastCenterMomentTime = $candidateTime
          }
          if ($centerMoments -ge $MinimumDominantMoments) {
            break
          }
        }

        if ($centerMoments -gt $dominantMoments) {
          $dominantMoments = $centerMoments
          $dominantAnchor = $centerAnchor
        }
      }
    }

    $decision = 'keep'
    $reason = 'no-two-sided-episode-evidence'
    $previousGapHours = $null
    $nextGapHours = $null
    $contextSpanHours = $null
    $previousDistanceKm = $null
    $nextDistanceKm = $null
    $directDistanceKm = $null
    $excessDetourKm = $null
    $detourRatio = $null
    $previousSpeedKmh = $null
    $nextSpeedKmh = $null
    $coherentSurroundingRoute = $false
    $spike = $false

    if ($null -eq $previousAnchor -or $null -eq $nextAnchor) {
      $reason = if ([int]$episode.independentMoments -ge 2) {
        'independent-local-route-support'
      } else {
        'one-way-endpoint-protected'
      }
    } else {
      $previousGapHours = (
        $firstTime - [datetimeoffset]$previousAnchor.time
      ).TotalHours
      $nextGapHours = (
        [datetimeoffset]$nextAnchor.time - $lastTime
      ).TotalHours
      $contextSpanHours = (
        [datetimeoffset]$nextAnchor.time - [datetimeoffset]$previousAnchor.time
      ).TotalHours

      if (
        $previousGapHours -gt 0 -and
        $nextGapHours -gt 0 -and
        $contextSpanHours -le $SpikeWindowHours
      ) {
        $previousDistanceKm = Get-DistanceKm `
          -Latitude1 ([double]$previousAnchor.asset.exifInfo.latitude) `
          -Longitude1 ([double]$previousAnchor.asset.exifInfo.longitude) `
          -Latitude2 ([double]$firstRepresentative.exifInfo.latitude) `
          -Longitude2 ([double]$firstRepresentative.exifInfo.longitude)
        $nextDistanceKm = Get-DistanceKm `
          -Latitude1 ([double]$lastRepresentative.exifInfo.latitude) `
          -Longitude1 ([double]$lastRepresentative.exifInfo.longitude) `
          -Latitude2 ([double]$nextAnchor.asset.exifInfo.latitude) `
          -Longitude2 ([double]$nextAnchor.asset.exifInfo.longitude)
        $directDistanceKm = Get-DistanceKm `
          -Latitude1 ([double]$previousAnchor.asset.exifInfo.latitude) `
          -Longitude1 ([double]$previousAnchor.asset.exifInfo.longitude) `
          -Latitude2 ([double]$nextAnchor.asset.exifInfo.latitude) `
          -Longitude2 ([double]$nextAnchor.asset.exifInfo.longitude)
        $previousSpeedKmh = $previousDistanceKm / $previousGapHours
        $nextSpeedKmh = $nextDistanceKm / $nextGapHours
        $excessDetourKm = (
          $previousDistanceKm + $nextDistanceKm - $directDistanceKm
        )
        $detourRatio = (
          $previousDistanceKm + $nextDistanceKm
        ) / [Math]::Max(50.0, $directDistanceKm)
        $coherentSurroundingRoute = [bool](
          $directDistanceKm -le $MaximumCoherentContextDistanceKm
        )

        $remoteOnBothSides = [bool](
          $previousDistanceKm -ge $MinimumTeleportDistanceKm -and
          $nextDistanceKm -ge $MinimumTeleportDistanceKm
        )
        $strongDoglegShape = [bool](
          $remoteOnBothSides -and
          $excessDetourKm -ge $MinimumExcessDetourKm -and
          $detourRatio -ge $MinimumDetourRatio -and
          $dominantMoments -ge $MinimumDominantMoments
        )
        $impossibleBoundary = [bool](
          $previousSpeedKmh -gt $ImpossibleSpeedKmh -or
          $nextSpeedKmh -gt $ImpossibleSpeedKmh
        )

        if ($strongDoglegShape -and $impossibleBoundary) {
          $decision = 'outlier'
          $reason = 'episode-two-sided-impossible-teleport'
          $spike = $true
        } elseif (
          $strongDoglegShape -and
          $coherentSurroundingRoute -and
          -not [bool]$episode.backboneEligible
        ) {
          # The geometry conflicts with the surrounding route, but realistic
          # travel speed means metadata alone cannot prove that the photo is
          # wrong.  Exclude it from route inference and preserve uncertainty.
          $decision = 'ambiguous'
          $reason = 'episode-two-sided-coherent-route-detour'
          $spike = $true
        } elseif ([bool]$episode.backboneEligible) {
          $reason = 'coherent-multi-moment-destination'
        } else {
          $reason = 'two-sided-transition-not-proven-outlier'
        }
      } else {
        $reason = 'two-sided-anchors-outside-spike-window'
      }
    }

    $dominantDistanceKm = $null
    if ($null -ne $dominantAnchor) {
      $dominantDistanceKm = Get-DistanceKm `
        -Latitude1 ([double]$firstRepresentative.exifInfo.latitude) `
        -Longitude1 ([double]$firstRepresentative.exifInfo.longitude) `
        -Latitude2 ([double]$dominantAnchor.asset.exifInfo.latitude) `
        -Longitude2 ([double]$dominantAnchor.asset.exifInfo.longitude)
    }

    $episodeAssessments[$episodeId] = [pscustomobject]@{
      decision = $decision
      reason = $reason
      dominantAnchor = $dominantAnchor
      dominantMoments = $dominantMoments
      dominantDistanceKm = $dominantDistanceKm
      previousAnchor = $previousAnchor
      nextAnchor = $nextAnchor
      previousGapHours = $previousGapHours
      nextGapHours = $nextGapHours
      contextSpanHours = $contextSpanHours
      previousDistanceKm = $previousDistanceKm
      nextDistanceKm = $nextDistanceKm
      directDistanceKm = $directDistanceKm
      coherentSurroundingRoute = $coherentSurroundingRoute
      excessDetourKm = $excessDetourKm
      detourRatio = $detourRatio
      previousSpeedKmh = $previousSpeedKmh
      nextSpeedKmh = $nextSpeedKmh
      spike = $spike
    }
  }

  $rows = [Collections.Generic.List[object]]::new()
  foreach ($asset in $ordered) {
    $assetId = [string]$asset.id
    $provenance = $provenanceById[$assetId]
    $captureGroup = [string]$provenance.captureGroup
    $episode = $episodeByCaptureGroup[$captureGroup]
    $assessment = $episodeAssessments[[string]$episode.episodeId]
    $dominantAnchor = $assessment.dominantAnchor
    $previousAnchor = $assessment.previousAnchor
    $nextAnchor = $assessment.nextAnchor

    $rows.Add([pscustomobject]@{
      assetId = $assetId
      time = ([datetimeoffset]$asset._time).ToString('o')
      country = [string]$asset.exifInfo.country
      city = [string]$asset.exifInfo.city
      latitude = $asset.exifInfo.latitude
      longitude = $asset.exifInfo.longitude
      captureGroup = $captureGroup
      sourceKey = [string]$provenance.sourceKey
      receivedLike = [bool]$provenance.receivedLike
      unknownSource = [bool]$provenance.unknownSource
      trustedCamera = [bool]$provenance.trustedCameraCandidate
      episodeId = [string]$episode.episodeId
      episodeAssets = @($episode.representatives).Count
      episodeCaptureGroups = [int]$episode.captureGroups.Count
      episodeIndependentMoments = [int]$episode.independentMoments
      episodeSpanMinutes = [Math]::Round([double]$episode.spanMinutes, 2)
      episodeEstablished = [bool]$episode.established
      episodeBackboneEligible = [bool]$episode.backboneEligible
      coherentLocalGroups = [int]$episode.captureGroups.Count
      trustedLocalSupportGroups = if ([bool]$episode.hasCameraIdentity) {
        [Math]::Max(
          0,
          [int]$episode.cameraCaptureGroups -
            $(if ([bool]$provenance.hasCameraIdentity) { 1 } else { 0 })
        )
      } else {
        0
      }
      minimumIndependentMomentMinutes = $MinimumIndependentMomentMinutes
      localSpanMinutes = [Math]::Round([double]$episode.spanMinutes, 2)
      dominantSupportMoments = [int]$assessment.dominantMoments
      maximumCoherentContextDistanceKm = $MaximumCoherentContextDistanceKm
      dominantCountry = if ($null -ne $dominantAnchor) {
        [string]$dominantAnchor.asset.exifInfo.country
      } else { $null }
      dominantCity = if ($null -ne $dominantAnchor) {
        [string]$dominantAnchor.asset.exifInfo.city
      } else { $null }
      dominantDistanceKm = if ($null -ne $assessment.dominantDistanceKm) {
        [Math]::Round([double]$assessment.dominantDistanceKm, 2)
      } else { $null }
      previousAnchorId = if ($null -ne $previousAnchor) {
        [string]$previousAnchor.asset.id
      } else { $null }
      nextAnchorId = if ($null -ne $nextAnchor) {
        [string]$nextAnchor.asset.id
      } else { $null }
      previousGapHours = if ($null -ne $assessment.previousGapHours) {
        [Math]::Round([double]$assessment.previousGapHours, 2)
      } else { $null }
      nextGapHours = if ($null -ne $assessment.nextGapHours) {
        [Math]::Round([double]$assessment.nextGapHours, 2)
      } else { $null }
      contextSpanHours = if ($null -ne $assessment.contextSpanHours) {
        [Math]::Round([double]$assessment.contextSpanHours, 2)
      } else { $null }
      previousDistanceKm = if ($null -ne $assessment.previousDistanceKm) {
        [Math]::Round([double]$assessment.previousDistanceKm, 2)
      } else { $null }
      nextDistanceKm = if ($null -ne $assessment.nextDistanceKm) {
        [Math]::Round([double]$assessment.nextDistanceKm, 2)
      } else { $null }
      directDistanceKm = if ($null -ne $assessment.directDistanceKm) {
        [Math]::Round([double]$assessment.directDistanceKm, 2)
      } else { $null }
      coherentSurroundingRoute = [bool]$assessment.coherentSurroundingRoute
      excessDetourKm = if ($null -ne $assessment.excessDetourKm) {
        [Math]::Round([double]$assessment.excessDetourKm, 2)
      } else { $null }
      detourRatio = if ($null -ne $assessment.detourRatio) {
        [Math]::Round([double]$assessment.detourRatio, 2)
      } else { $null }
      previousSpeedKmh = if ($null -ne $assessment.previousSpeedKmh) {
        [Math]::Round([double]$assessment.previousSpeedKmh, 2)
      } else { $null }
      nextSpeedKmh = if ($null -ne $assessment.nextSpeedKmh) {
        [Math]::Round([double]$assessment.nextSpeedKmh, 2)
      } else { $null }
      spike = [bool]$assessment.spike
      decision = [string]$assessment.decision
      reason = [string]$assessment.reason
    })
  }

  return @($rows)
}

function Test-IsIndependentRouteNeighbour {
  param(
    [Parameter(Mandatory = $true)][object]$Asset,
    [Parameter(Mandatory = $true)][object]$Other,
    [Parameter(Mandatory = $true)][hashtable]$ProvenanceById,
    [double]$MaximumDistanceKm = 200,
    [double]$MinimumSameSourceMinutes = 5
  )

  if (
    -not (Test-HasGps $Asset) -or
    -not (Test-HasGps $Other) -or
    [string]$Other.id -eq [string]$Asset.id
  ) {
    return $false
  }

  $assetProvenance = $ProvenanceById[[string]$Asset.id]
  $otherProvenance = $ProvenanceById[[string]$Other.id]
  if (
    $null -ne $assetProvenance -and
    $null -ne $otherProvenance -and
    $assetProvenance.captureGroup -eq $otherProvenance.captureGroup
  ) {
    return $false
  }

  $minutes = [Math]::Abs(($Asset._time - $Other._time).TotalMinutes)
  if (
    $null -ne $assetProvenance -and
    $null -ne $otherProvenance -and
    $assetProvenance.sourceKey -eq $otherProvenance.sourceKey -and
    $minutes -lt $MinimumSameSourceMinutes
  ) {
    return $false
  }

  $distanceKm = Get-DistanceKm `
    -Latitude1 ([double]$Asset.exifInfo.latitude) `
    -Longitude1 ([double]$Asset.exifInfo.longitude) `
    -Latitude2 ([double]$Other.exifInfo.latitude) `
    -Longitude2 ([double]$Other.exifInfo.longitude)
  return $distanceKm -le $MaximumDistanceKm
}

function Get-RouteSupportMap {
  param(
    [Parameter(Mandatory = $true)][object[]]$ForeignAssets,
    [Parameter(Mandatory = $true)][hashtable]$ProvenanceById,
    [double]$MaximumMinutes = 360,
    [double]$MaximumDistanceKm = 200,
    [double]$MinimumSameSourceMinutes = 5
  )

  $ordered = @($ForeignAssets | Sort-Object _time)
  $support = @{}

  for ($i = 0; $i -lt $ordered.Count; $i++) {
    $asset = $ordered[$i]
    $isSupported = $false

    for ($j = $i - 1; $j -ge 0; $j--) {
      $minutes = ($asset._time - $ordered[$j]._time).TotalMinutes
      if ($minutes -gt $MaximumMinutes) {
        break
      }
      if (
        Test-IsIndependentRouteNeighbour `
          -Asset $asset `
          -Other $ordered[$j] `
          -ProvenanceById $ProvenanceById `
          -MaximumDistanceKm $MaximumDistanceKm `
          -MinimumSameSourceMinutes $MinimumSameSourceMinutes
      ) {
        $isSupported = $true
        break
      }
    }

    if (-not $isSupported) {
      for ($j = $i + 1; $j -lt $ordered.Count; $j++) {
        $minutes = ($ordered[$j]._time - $asset._time).TotalMinutes
        if ($minutes -gt $MaximumMinutes) {
          break
        }
        if (
          Test-IsIndependentRouteNeighbour `
            -Asset $asset `
            -Other $ordered[$j] `
            -ProvenanceById $ProvenanceById `
            -MaximumDistanceKm $MaximumDistanceKm `
            -MinimumSameSourceMinutes $MinimumSameSourceMinutes
        ) {
          $isSupported = $true
          break
        }
      }
    }

    $support[[string]$asset.id] = $isSupported
  }

  return $support
}

function Get-UniqueEvidenceCount {
  param(
    [Parameter(Mandatory = $true)][AllowEmptyCollection()][object[]]$Evidence,
    [Parameter(Mandatory = $true)][string]$PropertyName
  )

  return @(
    $Evidence |
      ForEach-Object { [string]$_.$PropertyName } |
      Where-Object { -not [string]::IsNullOrWhiteSpace($_) } |
      Sort-Object -Unique
  ).Count
}

function Get-ParticipantInference {
  param(
    [Parameter(Mandatory = $true)][object[]]$StrictIntervalAssets,
    [Parameter(Mandatory = $true)][object[]]$BroadIntervalAssets,
    [Parameter(Mandatory = $true)][object[]]$ForeignAssets,
    [Parameter(Mandatory = $true)][AllowEmptyCollection()][object[]]$HomeGpsAssets,
    [Parameter(Mandatory = $true)][string[]]$CoreNames,
    [double]$LinkMinutes = 90,
    [double]$MomentGapMinutes = 30,
    [double]$RouteSupportMinutes = 360,
    [double]$RouteSupportDistanceKm = 100,
    [int]$ActiveSourceMinimumCaptureGroups = 3,
    [int]$ActiveSourceMinimumSessions = 2
  )

  $directAssets = @($ForeignAssets | Sort-Object _time)
  $directAssetIds = [Collections.Generic.HashSet[string]]::new(
    [StringComparer]::OrdinalIgnoreCase
  )
  foreach ($asset in $directAssets) {
    [void]$directAssetIds.Add([string]$asset.id)
  }

  $provenanceById = @{}
  foreach ($asset in @($StrictIntervalAssets) + @($directAssets)) {
    $assetId = [string]$asset.id
    if (-not $provenanceById.ContainsKey($assetId)) {
      $provenanceById[$assetId] = Get-AssetProvenance $asset
    }
  }

  # Immich stores the image -> video relation on the still image. Apply the
  # same capture group to both sides so a Live Photo cannot count twice.
  foreach ($asset in @($StrictIntervalAssets) + @($directAssets)) {
    $liveVideoId = [string]$asset.livePhotoVideoId
    if ([string]::IsNullOrWhiteSpace($liveVideoId)) {
      continue
    }

    $liveGroup = "live:$liveVideoId"
    $assetId = [string]$asset.id
    if ($provenanceById.ContainsKey($assetId)) {
      $provenanceById[$assetId].captureGroup = $liveGroup
    }
    if ($provenanceById.ContainsKey($liveVideoId)) {
      $provenanceById[$liveVideoId].captureGroup = $liveGroup
    }
  }

  $sourceStats = @{}
  foreach ($asset in $directAssets) {
    $provenance = $provenanceById[[string]$asset.id]
    $sourceKey = [string]$provenance.sourceKey
    if (-not $sourceStats.ContainsKey($sourceKey)) {
      $sourceStats[$sourceKey] = [Collections.Generic.List[object]]::new()
    }
    $sourceStats[$sourceKey].Add($asset)
  }

  $activeSources = [Collections.Generic.HashSet[string]]::new(
    [StringComparer]::OrdinalIgnoreCase
  )
  foreach ($sourceKey in @($sourceStats.Keys)) {
    $sourceAssets = @($sourceStats[$sourceKey] | Sort-Object _time)
    if ($sourceAssets.Count -eq 0) {
      continue
    }

    $trustedSourceAssets = @(
      $sourceAssets |
        Where-Object {
          [bool]$provenanceById[[string]$_.id].trustedCameraCandidate
        } |
        Sort-Object _time
    )
    if ($trustedSourceAssets.Count -eq 0) {
      continue
    }

    $captureGroups = @(
      $trustedSourceAssets |
        ForEach-Object { $provenanceById[[string]$_.id].captureGroup } |
        Sort-Object -Unique
    )
    $sourceSessions = @(
      Get-TemporalSessions -InputAssets $trustedSourceAssets -MaximumGapMinutes 90
    )
    if (
      $captureGroups.Count -ge $ActiveSourceMinimumCaptureGroups -and
      $sourceSessions.Count -ge $ActiveSourceMinimumSessions
    ) {
      [void]$activeSources.Add($sourceKey)
    }
  }

  $routeSupportById = Get-RouteSupportMap `
    -ForeignAssets $directAssets `
    -ProvenanceById $provenanceById `
    -MaximumMinutes $RouteSupportMinutes `
    -MaximumDistanceKm $RouteSupportDistanceKm

  $linkedAssets = [Collections.Generic.List[object]]::new()
  foreach ($asset in $StrictIntervalAssets) {
    if (Test-HasGps $asset) {
      continue
    }

    $assetPeople = @(Get-CorePeopleFromAsset -Asset $asset -CoreNames $CoreNames)
    if ($assetPeople.Count -eq 0) {
      continue
    }

    $nearestMinutes = Get-NearestAnchorMinutes -Time $asset._time -Anchors $directAssets
    $nearestHomeMinutes = [double]::PositiveInfinity
    if ($HomeGpsAssets.Count -gt 0) {
      $nearestHomeMinutes = Get-NearestAnchorMinutes `
        -Time $asset._time `
        -Anchors $HomeGpsAssets
    }
    if (
      $nearestMinutes -le $LinkMinutes -and
      $nearestMinutes -lt $nearestHomeMinutes
    ) {
      $linkedAssets.Add($asset)
    }
  }

  foreach ($asset in @($linkedAssets)) {
    $assetId = [string]$asset.id
    if (-not $provenanceById.ContainsKey($assetId)) {
      $provenanceById[$assetId] = Get-AssetProvenance $asset
    }
  }

  $evidenceRows = [Collections.Generic.List[object]]::new()
  foreach ($asset in @($directAssets) + @($linkedAssets)) {
    $assetId = [string]$asset.id
    $isDirect = $directAssetIds.Contains($assetId)
    $assetCorePeople = @(
      Get-CorePeopleFromAsset -Asset $asset -CoreNames $CoreNames
    )
    if ($assetCorePeople.Count -eq 0) {
      continue
    }

    $provenance = $provenanceById[$assetId]
    $sourceActive = $activeSources.Contains([string]$provenance.sourceKey)
    $routeSupported = $false
    if ($isDirect -and $routeSupportById.ContainsKey($assetId)) {
      $routeSupported = [bool]$routeSupportById[$assetId]
    }
    $nearestForeignMinutes = if ($isDirect) {
      0.0
    } else {
      Get-NearestAnchorMinutes -Time $asset._time -Anchors $directAssets
    }
    $nearestHomeMinutes = [double]::PositiveInfinity
    if ($HomeGpsAssets.Count -gt 0) {
      $nearestHomeMinutes = Get-NearestAnchorMinutes `
        -Time $asset._time `
        -Anchors $HomeGpsAssets
    }

    $baseStrong = (
      [bool]$provenance.trustedCameraCandidate -and
      $sourceActive -and
      (
        ($isDirect -and $routeSupported) -or
        (-not $isDirect -and $nearestForeignMinutes -le $LinkMinutes)
      )
    )

    $strengthReason = 'weak-untrusted-or-route-unsupported'
    if ($baseStrong) {
      $strengthReason = if ($isDirect) {
        'strong-trusted-source-route-supported'
      } else {
        'strong-trusted-source-time-linked'
      }
    } elseif ([bool]$provenance.receivedLike) {
      $strengthReason = 'weak-received-like'
    } elseif ([bool]$provenance.unknownSource) {
      $strengthReason = 'weak-unknown-source'
    } elseif (-not $sourceActive) {
      $strengthReason = 'weak-source-not-trip-active'
    } elseif ($isDirect -and -not $routeSupported) {
      $strengthReason = 'weak-gps-without-independent-route-support'
    }

    foreach ($personName in $assetCorePeople) {
      $evidenceRows.Add([pscustomobject]@{
        person = $personName
        asset = $asset
        assetId = $assetId
        time = $asset._time
        isDirect = [bool]$isDirect
        isLinked = [bool](-not $isDirect)
        captureGroup = [string]$provenance.captureGroup
        sourceKey = [string]$provenance.sourceKey
        fileNameClass = [string]$provenance.fileNameClass
        receivedLike = [bool]$provenance.receivedLike
        unknownSource = [bool]$provenance.unknownSource
        trustedCamera = [bool]$provenance.trustedCameraCandidate
        sourceActive = [bool]$sourceActive
        routeSupported = [bool]$routeSupported
        nearestForeignMinutes = [Math]::Round($nearestForeignMinutes, 2)
        nearestHomeMinutes = if ([double]::IsPositiveInfinity($nearestHomeMinutes)) {
          $null
        } else {
          [Math]::Round($nearestHomeMinutes, 2)
        }
        baseStrong = [bool]$baseStrong
        cooccurrenceUpgraded = $false
        finalStrong = [bool]$baseStrong
        reason = $strengthReason
        originalFileName = [string]$asset.originalFileName
        originalPath = [string]$asset.originalPath
        country = [string]$asset.exifInfo.country
        city = [string]$asset.exifInfo.city
        latitude = $asset.exifInfo.latitude
        longitude = $asset.exifInfo.longitude
        make = [string]$provenance.make
        model = [string]$provenance.model
        modifyCaptureDeltaDays = $provenance.modifyCaptureDeltaDays
      })
    }
  }

  $baseConfirmed = [Collections.Generic.HashSet[string]]::new(
    [StringComparer]::OrdinalIgnoreCase
  )
  foreach ($personName in $CoreNames) {
    $strongRows = @(
      $evidenceRows |
        Where-Object { $_.person -eq $personName -and $_.baseStrong }
    )
    $strongGroups = Get-UniqueEvidenceCount `
      -Evidence $strongRows `
      -PropertyName 'captureGroup'
    $strongAssets = @(
      $strongRows |
        Group-Object captureGroup |
        ForEach-Object { $_.Group | Sort-Object time | Select-Object -First 1 } |
        ForEach-Object { $_.asset } |
        Sort-Object _time
    )
    $strongSessions = @()
    if ($strongAssets.Count -gt 0) {
      $strongSessions = @(
        Get-TemporalSessions `
          -InputAssets $strongAssets `
          -MaximumGapMinutes $MomentGapMinutes
      )
    }
    $strongDays = @(
      $strongRows |
        ForEach-Object { $_.time.ToString('yyyy-MM-dd') } |
        Sort-Object -Unique
    )
    if (
      $strongGroups -ge 2 -and
      ($strongSessions.Count -ge 2 -or $strongDays.Count -ge 2)
    ) {
      [void]$baseConfirmed.Add($personName)
    }
  }

  foreach ($row in $evidenceRows) {
    if ($row.baseStrong) {
      continue
    }

    $corePeopleInFrame = @(
      Get-CorePeopleFromAsset -Asset $row.asset -CoreNames $CoreNames
    )
    $otherCorePeople = @(
      $corePeopleInFrame |
        Where-Object { $_ -ne $row.person -and $baseConfirmed.Contains($_) }
    )
    $credibleShortEventGroup = (
      $corePeopleInFrame.Count -ge 2 -and
      $row.isDirect -and
      $row.routeSupported -and
      $row.trustedCamera -and
      -not $row.receivedLike
    )
    if ($otherCorePeople.Count -gt 0 -or $credibleShortEventGroup) {
      $row.cooccurrenceUpgraded = $true
      $row.finalStrong = $true
      $row.reason = if ($otherCorePeople.Count -gt 0) {
        'strong-same-frame-with-confirmed-traveler'
      } else {
        'strong-route-supported-group-frame'
      }
    }
  }

  $confirmedParticipants = [Collections.Generic.List[string]]::new()
  $possibleParticipants = [Collections.Generic.List[string]]::new()
  $participantEvidence = [Collections.Generic.List[object]]::new()

  foreach ($personName in $CoreNames) {
    $rawAssets = @(
      $BroadIntervalAssets |
        Where-Object { Test-AssetContainsPerson -Asset $_ -PersonName $personName }
    )
    $directPersonAssets = @(
      $directAssets |
        Where-Object { Test-AssetContainsPerson -Asset $_ -PersonName $personName }
    )
    $linkedPersonAssets = @(
      @($linkedAssets) |
        Where-Object { Test-AssetContainsPerson -Asset $_ -PersonName $personName }
    )

    $personRows = @($evidenceRows | Where-Object { $_.person -eq $personName })
    $strongPersonRows = @($personRows | Where-Object { $_.finalStrong })
    $personEvidenceAssets = @(
      $personRows |
        Group-Object captureGroup |
        ForEach-Object { $_.Group | Sort-Object time | Select-Object -First 1 } |
        ForEach-Object { $_.asset } |
        Sort-Object _time
    )
    $strongPersonAssets = @(
      $strongPersonRows |
        Group-Object captureGroup |
        ForEach-Object { $_.Group | Sort-Object time | Select-Object -First 1 } |
        ForEach-Object { $_.asset } |
        Sort-Object _time
    )

    $momentSessions = @()
    if ($personEvidenceAssets.Count -gt 0) {
      $momentSessions = @(
        Get-TemporalSessions `
          -InputAssets $personEvidenceAssets `
          -MaximumGapMinutes $MomentGapMinutes
      )
    }
    $strongMomentSessions = @()
    if ($strongPersonAssets.Count -gt 0) {
      $strongMomentSessions = @(
        Get-TemporalSessions `
          -InputAssets $strongPersonAssets `
          -MaximumGapMinutes $MomentGapMinutes
      )
    }

    $distinctDays = @(
      $personEvidenceAssets |
        ForEach-Object { $_._time.ToString('yyyy-MM-dd') } |
        Sort-Object -Unique
    )
    $strongDays = @(
      $strongPersonRows |
        ForEach-Object { $_.time.ToString('yyyy-MM-dd') } |
        Sort-Object -Unique
    )
    $uniqueCaptureGroups = Get-UniqueEvidenceCount `
      -Evidence $personRows `
      -PropertyName 'captureGroup'
    $strongCaptureGroups = Get-UniqueEvidenceCount `
      -Evidence $strongPersonRows `
      -PropertyName 'captureGroup'
    $cooccurrenceUpgradedGroups = Get-UniqueEvidenceCount `
      -Evidence @($personRows | Where-Object { $_.cooccurrenceUpgraded }) `
      -PropertyName 'captureGroup'
    $cooccurrenceUpgradedAssets = @(
      $personRows |
        Where-Object { $_.cooccurrenceUpgraded } |
        Group-Object captureGroup |
        ForEach-Object { $_.Group | Sort-Object time | Select-Object -First 1 } |
        ForEach-Object { $_.asset } |
        Sort-Object _time
    )
    $cooccurrenceUpgradedMoments = @()
    if ($cooccurrenceUpgradedAssets.Count -gt 0) {
      $cooccurrenceUpgradedMoments = @(
        Get-TemporalSessions `
          -InputAssets $cooccurrenceUpgradedAssets `
          -MaximumGapMinutes $MomentGapMinutes
      )
    }

    $confirmed = (
      $strongCaptureGroups -ge 2 -and
      (
        $strongDays.Count -ge 2 -or
        $strongMomentSessions.Count -ge 2 -or
        $cooccurrenceUpgradedMoments.Count -ge 2
      )
    )
    # Weak/received/parallel sightings are deliberately not "possible"
    # participants. Otherwise one confirmed traveller plus one unrelated
    # received photo would make the whole event ambiguous instead of
    # individual. They remain visible in the provenance diagnostics.
    $possible = $strongCaptureGroups -gt 0

    if ($confirmed) {
      $confirmedParticipants.Add($personName)
    }
    if ($possible) {
      $possibleParticipants.Add($personName)
    }

    if ($rawAssets.Count -gt 0 -or $possible) {
      $homeExcluded = @(
        $rawAssets |
          Where-Object { (Test-HasGps $_) -and (Test-IsHome $_) }
      ).Count
      $participantEvidence.Add([pscustomobject]@{
        person = $personName
        rawIntervalAssets = $rawAssets.Count
        directForeignAssets = $directPersonAssets.Count
        linkedAssets = $linkedPersonAssets.Count
        uniqueCaptureGroups = $uniqueCaptureGroups
        strongCaptureGroups = $strongCaptureGroups
        independentMoments = $momentSessions.Count
        strongMoments = $strongMomentSessions.Count
        distinctDays = $distinctDays.Count
        strongDistinctDays = $strongDays.Count
        cooccurrenceUpgradedGroups = $cooccurrenceUpgradedGroups
        cooccurrenceUpgradedMoments = $cooccurrenceUpgradedMoments.Count
        receivedLikeAssets = @($personRows | Where-Object { $_.receivedLike }).Count
        unknownSourceAssets = @($personRows | Where-Object { $_.unknownSource }).Count
        routeUnsupportedAssets = @(
          $personRows |
            Where-Object { $_.isDirect -and -not $_.routeSupported }
        ).Count
        weakParallelAssets = @(
          $personRows |
            Where-Object { -not $_.finalStrong }
        ).Count
        homeExcludedAssets = $homeExcluded
        otherExcludedAssets = [Math]::Max(
          0,
          $rawAssets.Count - $personEvidenceAssets.Count - $homeExcluded
        )
        possible = $possible
        confirmed = $confirmed
      })
    }
  }

  $participantType = 'unknown'
  $confidence = 'low'
  $coreParticipants = @()

  # A family classification needs at least one physical co-occurrence frame.
  # Multiple solo streams (including two phones of the same make/model) can
  # therefore never silently suppress a monthly album.
  $familyCooccurrenceGroups = [Collections.Generic.HashSet[string]]::new(
    [StringComparer]::OrdinalIgnoreCase
  )
  foreach ($row in @($evidenceRows | Where-Object { $_.finalStrong })) {
    $peopleInFrame = @(
      Get-CorePeopleFromAsset -Asset $row.asset -CoreNames $CoreNames
    )
    if ($peopleInFrame.Count -ge 2) {
      [void]$familyCooccurrenceGroups.Add([string]$row.captureGroup)
    }
  }

  if (
    $confirmedParticipants.Count -ge 2 -and
    $familyCooccurrenceGroups.Count -ge 1
  ) {
    $participantType = 'family'
    $confidence = 'high'
    $coreParticipants = @($confirmedParticipants)
  } elseif (
    $possibleParticipants.Count -ge 2 -and
    $familyCooccurrenceGroups.Count -ge 1
  ) {
    $participantType = 'family'
    $confidence = 'medium'
    $coreParticipants = @($possibleParticipants)
  } elseif ($possibleParticipants.Count -eq 1) {
    $participantType = 'individual'
    $coreParticipants = @($possibleParticipants)
    if ($confirmedParticipants.Count -eq 1) {
      $confidence = 'high'
    }
  } elseif ($possibleParticipants.Count -gt 1) {
    $coreParticipants = @($possibleParticipants)
    $confidence = 'ambiguous'
  }

  return [pscustomobject]@{
    participantType = $participantType
    participantConfidence = $confidence
    coreParticipants = $coreParticipants
    confirmedCoreParticipants = @($confirmedParticipants)
    possibleCoreParticipants = @($possibleParticipants)
    participantEvidence = @($participantEvidence)
    participantProvenance = @($evidenceRows)
    familyCooccurrenceGroups = $familyCooccurrenceGroups.Count
    directEvidenceAssetCount = $directAssets.Count
    linkedEvidenceAssetCount = $linkedAssets.Count
  }
}

function Get-TripBoundaryDecision {
  param(
    [Parameter(Mandatory = $true)][object]$PreviousForeign,
    [Parameter(Mandatory = $true)][object]$NextForeign,
    [Parameter(Mandatory = $true)][AllowEmptyCollection()][object[]]$HomeGpsAssets,
    [double]$HomeSessionGapMinutes = 90,
    [double]$MinimumBoundaryGapHours = 12,
    [double]$MinimumTravelBufferHours = 1,
    [double]$ConfirmedHomeSpanHours = 4,
    [double]$HardSplitGapHours = 168,
    [switch]$AssumeSorted
  )

  $gapHours = ($NextForeign._time - $PreviousForeign._time).TotalHours
  $orderedHomeAssets = @(
    if ($AssumeSorted) {
      $HomeGpsAssets
    } else {
      $HomeGpsAssets | Sort-Object _time
    }
  )
  $homeBetween = @(
    Get-SortedTimeSlice `
      -Items $orderedHomeAssets `
      -StartInclusive $PreviousForeign._time.AddTicks(1) `
      -EndExclusive $NextForeign._time
  )
  $homeSessions = @()
  if ($homeBetween.Count -gt 0) {
    $homeSessions = @(
      Get-TemporalSessions `
        -InputAssets $homeBetween `
        -MaximumGapMinutes $HomeSessionGapMinutes
    )
  }

  $homeSpanHours = 0.0
  $hoursBeforeHome = 0.0
  $hoursAfterHome = 0.0
  if ($homeSessions.Count -gt 0) {
    $homeSpanHours = ($homeSessions[-1].end - $homeSessions[0].start).TotalHours
    $hoursBeforeHome = ($homeSessions[0].start - $PreviousForeign._time).TotalHours
    $hoursAfterHome = ($NextForeign._time - $homeSessions[-1].end).TotalHours
  }

  $split = $false
  $confidence = 'none'
  $reason = 'continuous-foreign-evidence'

  if ($homeSessions.Count -ge 2 -and $homeSpanHours -ge $ConfirmedHomeSpanHours) {
    $split = $true
    $confidence = 'high'
    $reason = 'confirmed-home-stay'
  } elseif (
    $homeSessions.Count -ge 1 -and
    $gapHours -ge $MinimumBoundaryGapHours -and
    $hoursBeforeHome -ge $MinimumTravelBufferHours -and
    $hoursAfterHome -ge $MinimumTravelBufferHours
  ) {
    $split = $true
    $confidence = 'high'
    $reason = 'home-return-between-trips'
  } elseif ($gapHours -ge $HardSplitGapHours) {
    $split = $true
    $confidence = 'medium'
    $reason = 'long-gap-without-foreign-evidence'
  } elseif ($gapHours -ge 36) {
    $confidence = 'ambiguous'
    $reason = 'long-gap-no-confirmed-home-return'
  }

  return [pscustomobject]@{
    split = $split
    confidence = $confidence
    reason = $reason
    gapHours = [Math]::Round($gapHours, 2)
    homeGpsAssets = $homeBetween.Count
    homeSessions = $homeSessions.Count
    homeSpanHours = [Math]::Round($homeSpanHours, 2)
    hoursBeforeHome = [Math]::Round($hoursBeforeHome, 2)
    hoursAfterHome = [Math]::Round($hoursAfterHome, 2)
  }
}

function Get-TripType {
  param(
    [Parameter(Mandatory = $true)][double]$DurationHours,
    [Parameter(Mandatory = $true)][string[]]$Countries,
    [Parameter(Mandatory = $true)][string[]]$Cities
  )

  if ($DurationHours -lt [double]$config.trips.foreignDayTripMaximumHours) {
    return 'foreign-day-trip'
  }

  if ($Countries.Count -ge 3 -or $Cities.Count -ge 4) {
    return 'roadtrip'
  }

  return 'vacation'
}

function Test-ShouldSuppressMonthly {
  param(
    [Parameter(Mandatory = $true)][string]$Status,
    [Parameter(Mandatory = $true)][string]$ParticipantType,
    [Parameter(Mandatory = $true)][string]$ParticipantConfidence,
    [Parameter(Mandatory = $true)][string]$TripType
  )

  if (
    $Status -ne 'closed' -or
    $ParticipantType -ne 'family' -or
    -not [bool]$config.albums.suppressMonthlyForFamilyForeignTrip
  ) {
    return $false
  }

  $minimumConfidence = 'high'
  if ($null -ne $config.albums.PSObject.Properties['suppressMonthlyMinimumParticipantConfidence']) {
    $minimumConfidence = [string]$config.albums.suppressMonthlyMinimumParticipantConfidence
  }
  $confidenceRank = @{
    low = 0
    ambiguous = 1
    medium = 2
    high = 3
  }
  if (
    -not $confidenceRank.ContainsKey($ParticipantConfidence) -or
    -not $confidenceRank.ContainsKey($minimumConfidence) -or
    $confidenceRank[$ParticipantConfidence] -lt $confidenceRank[$minimumConfidence]
  ) {
    return $false
  }

  $suppressTypes = @('vacation', 'roadtrip')
  if ($null -ne $config.albums.PSObject.Properties['suppressMonthlyTripTypes']) {
    $suppressTypes = @($config.albums.suppressMonthlyTripTypes)
  } elseif (
    $TripType -eq 'foreign-day-trip' -and
    $null -ne $config.albums.PSObject.Properties['suppressMonthlyDayTrips']
  ) {
    return [bool]$config.albums.suppressMonthlyDayTrips
  }

  return $TripType -in $suppressTypes
}

function Test-ShouldCreateTripAlbum {
  param([Parameter(Mandatory = $true)][string]$TripType)

  if ($TripType -ne 'foreign-day-trip') {
    return $true
  }

  if ($null -ne $config.albums.PSObject.Properties['createAlbumForDayTrips']) {
    return [bool]$config.albums.createAlbumForDayTrips
  }

  return $false
}

Write-Host 'Loading Immich metadata (read-only)...'

$allAssets = [Collections.Generic.List[object]]::new()
$seenAssetIds = [Collections.Generic.HashSet[string]]::new(
  [StringComparer]::OrdinalIgnoreCase
)
$duplicatePageAssets = 0
$scanCreatedBefore = [datetimeoffset]::UtcNow

if ($useAssetSnapshot) {
  Write-Host "Loading Immich metadata from asset snapshot: $snapshotPath"
  $snapshotAssets = @(Read-AssetSnapshot -Path $snapshotPath)
  foreach ($asset in $snapshotAssets) {
    $assetId = ([string]$asset.id).Trim()
    if ([string]::IsNullOrWhiteSpace($assetId)) {
      throw "Asset snapshot contains an asset with an empty ID: $snapshotPath"
    }
    if (-not $seenAssetIds.Add($assetId)) {
      throw "Asset snapshot contains duplicate asset ID '$assetId': $snapshotPath"
    }
    $asset | Add-Member -NotePropertyName '_time' -NotePropertyValue (Convert-ToTime $asset.fileCreatedAt) -Force
    $allAssets.Add($asset)
  }
  Write-Host "Asset snapshot loaded: $snapshotPath; unique assets: $($allAssets.Count)"
} else {
  $page = 1

  while ($true) {
    $searchBody = @{
      page = $page
      size = $PageSize
      order = 'asc'
      # Freeze the upload-time upper bound so a phone upload cannot insert old
      # photos into already-read pages and silently shift pagination mid-run.
      createdBefore = $scanCreatedBefore.ToString('o')
      withExif = $true
      withPeople = $true
      withDeleted = $false
      withStacked = $true
    } | ConvertTo-Json

    $response = Invoke-RestMethod -Method Post -Uri "$baseUrl/search/metadata" `
      -Headers $headers -ContentType 'application/json' -Body $searchBody

    $items = @($response.assets.items)
    foreach ($asset in $items) {
      if (-not $seenAssetIds.Add([string]$asset.id)) {
        $duplicatePageAssets++
        continue
      }
      $asset | Add-Member -NotePropertyName '_time' -NotePropertyValue (Convert-ToTime $asset.fileCreatedAt) -Force
      $allAssets.Add($asset)
    }

    Write-Host "  Page ${page}: $($items.Count) assets"

    if ($items.Count -eq 0) {
      break
    }
    if (-not $response.assets.nextPage -and $items.Count -lt $PageSize) {
      break
    }
    $page++
  }

  if ($duplicatePageAssets -gt 0) {
    Write-Warning "The search returned $duplicatePageAssets duplicate assets across pages; they were safely deduplicated by asset ID."
  }
  Write-Host "Upload snapshot: $($scanCreatedBefore.ToString('o')); unique assets: $($allAssets.Count)"
}

$assets = @($allAssets | Sort-Object _time)
$gpsAssets = @($assets | Where-Object { Test-HasGps $_ })

$homeAnchorAssets = @($gpsAssets | Where-Object { Test-IsConfiguredHomeCity $_ })
if ($homeAnchorAssets.Count -ge 3) {
  $script:homeGeoCenter = [pscustomobject]@{
    latitude = Get-MedianNumber @($homeAnchorAssets | ForEach-Object { [double]$_.exifInfo.latitude })
    longitude = Get-MedianNumber @($homeAnchorAssets | ForEach-Object { [double]$_.exifInfo.longitude })
  }
  Write-Host "Home area: derived from $($homeAnchorAssets.Count) points; radius $($script:homeGeoRadiusKm) km."
} else {
  Write-Warning "Only $($homeAnchorAssets.Count) anchor points were found for the home geofence; city names will be used without a derived center."
}

$gpsOutlierEnabled = $false
$localWindowHours = 30.0
$localRadiusKm = 100.0
$dominantWindowHours = 30.0
$dominantRadiusKm = 200.0
$minimumDominantMoments = 3
$minimumIndependentMomentMinutes = 15.0
$minimumCoherentSpanMinutes = 45.0
$minimumTeleportDistanceKm = 500.0
$spikeWindowHours = 30.0
$minimumExcessDetourKm = 1200.0
$minimumDetourRatio = 3.0
$maximumCoherentContextDistanceKm = 500.0
$impossibleSpeedKmh = 1200.0

if ($null -ne $config.trips.PSObject.Properties['gpsOutliers']) {
  $gpsOutlierConfig = $config.trips.gpsOutliers
  if ($null -ne $gpsOutlierConfig.PSObject.Properties['enabled']) {
    $gpsOutlierEnabled = [bool]$gpsOutlierConfig.enabled
  }
  if ($null -ne $gpsOutlierConfig.PSObject.Properties['localWindowHours']) {
    $localWindowHours = [double]$gpsOutlierConfig.localWindowHours
  }
  if ($null -ne $gpsOutlierConfig.PSObject.Properties['localRadiusKm']) {
    $localRadiusKm = [double]$gpsOutlierConfig.localRadiusKm
  }
  if ($null -ne $gpsOutlierConfig.PSObject.Properties['dominantWindowHours']) {
    $dominantWindowHours = [double]$gpsOutlierConfig.dominantWindowHours
  }
  if ($null -ne $gpsOutlierConfig.PSObject.Properties['dominantRadiusKm']) {
    $dominantRadiusKm = [double]$gpsOutlierConfig.dominantRadiusKm
  }
  if ($null -ne $gpsOutlierConfig.PSObject.Properties['minimumDominantMoments']) {
    $minimumDominantMoments = [int]$gpsOutlierConfig.minimumDominantMoments
  }
  if ($null -ne $gpsOutlierConfig.PSObject.Properties['minimumIndependentMomentMinutes']) {
    $minimumIndependentMomentMinutes = [double]$gpsOutlierConfig.minimumIndependentMomentMinutes
  }
  if ($null -ne $gpsOutlierConfig.PSObject.Properties['minimumCoherentSpanMinutes']) {
    $minimumCoherentSpanMinutes = [double]$gpsOutlierConfig.minimumCoherentSpanMinutes
  }
  if ($null -ne $gpsOutlierConfig.PSObject.Properties['minimumTeleportDistanceKm']) {
    $minimumTeleportDistanceKm = [double]$gpsOutlierConfig.minimumTeleportDistanceKm
  }
  if ($null -ne $gpsOutlierConfig.PSObject.Properties['spikeWindowHours']) {
    $spikeWindowHours = [double]$gpsOutlierConfig.spikeWindowHours
  }
  if ($null -ne $gpsOutlierConfig.PSObject.Properties['minimumExcessDetourKm']) {
    $minimumExcessDetourKm = [double]$gpsOutlierConfig.minimumExcessDetourKm
  }
  if ($null -ne $gpsOutlierConfig.PSObject.Properties['minimumDetourRatio']) {
    $minimumDetourRatio = [double]$gpsOutlierConfig.minimumDetourRatio
  }
  if ($null -ne $gpsOutlierConfig.PSObject.Properties['maximumCoherentContextDistanceKm']) {
    $maximumCoherentContextDistanceKm = [double]$gpsOutlierConfig.maximumCoherentContextDistanceKm
  }
  if ($null -ne $gpsOutlierConfig.PSObject.Properties['impossibleSpeedKmh']) {
    $impossibleSpeedKmh = [double]$gpsOutlierConfig.impossibleSpeedKmh
  }
}

$gpsRouteAssessment = @()
if ($gpsOutlierEnabled -and $gpsAssets.Count -gt 0) {
  Write-Host "Evaluating the GPS route: $($gpsAssets.Count) points..."
  $gpsRouteAssessment = @(
    Get-GpsRouteAssessment `
      -GpsAssets $gpsAssets `
      -LocalWindowHours $localWindowHours `
      -LocalRadiusKm $localRadiusKm `
      -DominantWindowHours $dominantWindowHours `
      -DominantRadiusKm $dominantRadiusKm `
      -MinimumDominantMoments $minimumDominantMoments `
      -MinimumIndependentMomentMinutes $minimumIndependentMomentMinutes `
      -MinimumCoherentSpanMinutes $minimumCoherentSpanMinutes `
      -MinimumTeleportDistanceKm $minimumTeleportDistanceKm `
      -SpikeWindowHours $spikeWindowHours `
      -MinimumExcessDetourKm $minimumExcessDetourKm `
      -MinimumDetourRatio $minimumDetourRatio `
      -MaximumCoherentContextDistanceKm $maximumCoherentContextDistanceKm `
      -ImpossibleSpeedKmh $impossibleSpeedKmh
  )
}

$gpsRouteIdSet = [Collections.Generic.HashSet[string]]::new(
  [StringComparer]::OrdinalIgnoreCase
)
$gpsIgnoredIdSet = [Collections.Generic.HashSet[string]]::new(
  [StringComparer]::OrdinalIgnoreCase
)
$gpsOutlierIdSet = [Collections.Generic.HashSet[string]]::new(
  [StringComparer]::OrdinalIgnoreCase
)
$gpsAmbiguousIdSet = [Collections.Generic.HashSet[string]]::new(
  [StringComparer]::OrdinalIgnoreCase
)

# Positive allow-list: only an explicit keep decision may influence home,
# foreign-route, boundary or trip geometry.  Ambiguous and outlier assets stay
# in $assets for albums, but neither can leak into $gpsRouteAssets.
foreach ($row in @($gpsRouteAssessment | Where-Object { [string]$_.decision -eq 'keep' })) {
  [void]$gpsRouteIdSet.Add([string]$row.assetId)
}
foreach ($row in $gpsRouteAssessment) {
  $assetId = [string]$row.assetId
  switch ([string]$row.decision) {
    'keep' {
      # Already added by the explicit positive allow-list above.
    }
    'outlier' {
      [void]$gpsIgnoredIdSet.Add($assetId)
      [void]$gpsOutlierIdSet.Add($assetId)
    }
    'ambiguous' {
      [void]$gpsIgnoredIdSet.Add($assetId)
      [void]$gpsAmbiguousIdSet.Add($assetId)
    }
    default {
      throw "Unknown GPS decision '$([string]$row.decision)' for asset '$assetId'."
    }
  }
}

if (-not $gpsOutlierEnabled) {
  foreach ($asset in $gpsAssets) {
    [void]$gpsRouteIdSet.Add([string]$asset.id)
  }
}

$gpsRouteAssets = @(
  $gpsAssets |
    Where-Object { $gpsRouteIdSet.Contains([string]$_.id) } |
    Sort-Object _time
)
$gpsIgnoredAssets = @(
  $gpsAssets |
    Where-Object { $gpsIgnoredIdSet.Contains([string]$_.id) } |
    Sort-Object _time
)
$gpsOutlierAssets = @(
  $gpsAssets |
    Where-Object { $gpsOutlierIdSet.Contains([string]$_.id) } |
    Sort-Object _time
)
$gpsAmbiguousAssets = @(
  $gpsAssets |
    Where-Object { $gpsAmbiguousIdSet.Contains([string]$_.id) } |
    Sort-Object _time
)

# Only GPS route evidence is filtered. $assets remains the untouched Immich
# result and still supplies every event/album candidate, including outliers.
$homeGpsAssets = @($gpsRouteAssets | Where-Object { Test-IsHome $_ })
$rawForeignGpsAssets = @(
  $gpsAssets |
    Where-Object {
      -not (Test-IsHome $_) -and
      -not [string]::IsNullOrWhiteSpace([string]$_.exifInfo.country)
    } |
    Sort-Object _time
)
$foreignGpsAssets = @(
  $gpsRouteAssets |
    Where-Object {
      -not (Test-IsHome $_) -and
      -not [string]::IsNullOrWhiteSpace([string]$_.exifInfo.country)
    } |
    Sort-Object _time
)

Write-Host (
  "Total: {0}, GPS raw/route: {1}/{2}, ignored: {3} (outlier {4}, ambiguous {5}), foreign raw/route: {6}/{7}" -f `
    $assets.Count,
    $gpsAssets.Count,
    $gpsRouteAssets.Count,
    $gpsIgnoredAssets.Count,
    $gpsOutlierAssets.Count,
    $gpsAmbiguousAssets.Count,
    $rawForeignGpsAssets.Count,
    $foreignGpsAssets.Count
)

$clusters = [Collections.Generic.List[object]]::new()
$current = [Collections.Generic.List[object]]::new()
$boundaryDiagnostics = [Collections.Generic.List[object]]::new()

$homeSessionGapMinutes = 90.0
$minimumBoundaryGapHours = 12.0
$minimumTravelBufferHours = 1.0
$confirmedHomeSpanHours = 4.0
$hardSplitGapHours = 168.0
if ($null -ne $config.trips.PSObject.Properties['homeSessionGapMinutes']) {
  $homeSessionGapMinutes = [double]$config.trips.homeSessionGapMinutes
}
if ($null -ne $config.trips.PSObject.Properties['minimumBoundaryGapHours']) {
  $minimumBoundaryGapHours = [double]$config.trips.minimumBoundaryGapHours
}
if ($null -ne $config.trips.PSObject.Properties['minimumTravelBufferHours']) {
  $minimumTravelBufferHours = [double]$config.trips.minimumTravelBufferHours
}
if ($null -ne $config.trips.PSObject.Properties['confirmedHomeSpanHours']) {
  $confirmedHomeSpanHours = [double]$config.trips.confirmedHomeSpanHours
}
if ($null -ne $config.trips.PSObject.Properties['hardSplitGapHours']) {
  $hardSplitGapHours = [double]$config.trips.hardSplitGapHours
}

foreach ($foreignAsset in $foreignGpsAssets) {
  if ($current.Count -eq 0) {
    $current.Add($foreignAsset)
    continue
  }

  $previous = $current[$current.Count - 1]
  $boundary = Get-TripBoundaryDecision `
    -PreviousForeign $previous `
    -NextForeign $foreignAsset `
    -HomeGpsAssets $homeGpsAssets `
    -HomeSessionGapMinutes $homeSessionGapMinutes `
    -MinimumBoundaryGapHours $minimumBoundaryGapHours `
    -MinimumTravelBufferHours $minimumTravelBufferHours `
    -ConfirmedHomeSpanHours $confirmedHomeSpanHours `
    -HardSplitGapHours $hardSplitGapHours `
    -AssumeSorted

  if (
    $boundary.split -or
    $boundary.confidence -eq 'ambiguous' -or
    $boundary.gapHours -ge 6
  ) {
    $boundaryDiagnostics.Add([pscustomobject]@{
      leftTime = $previous._time.ToString('o')
      leftCountry = [string]$previous.exifInfo.country
      leftCity = [string]$previous.exifInfo.city
      rightTime = $foreignAsset._time.ToString('o')
      rightCountry = [string]$foreignAsset.exifInfo.country
      rightCity = [string]$foreignAsset.exifInfo.city
      gapHours = $boundary.gapHours
      homeGpsAssets = $boundary.homeGpsAssets
      homeSessions = $boundary.homeSessions
      homeSpanHours = $boundary.homeSpanHours
      hoursBeforeHome = $boundary.hoursBeforeHome
      hoursAfterHome = $boundary.hoursAfterHome
      split = $boundary.split
      confidence = $boundary.confidence
      reason = $boundary.reason
    })
  }

  if ($boundary.split) {
    $clusters.Add(@($current))
    $current = [Collections.Generic.List[object]]::new()
  }

  $current.Add($foreignAsset)
}

if ($current.Count -gt 0) {
  $clusters.Add(@($current))
}

$coreNames = @($groups.coreFamily)
$events = [Collections.Generic.List[object]]::new()
$suppressedMonths = [Collections.Generic.HashSet[string]]::new()
$eventNumber = 0

# Validate and materialize candidate clusters first.  Event windows and return
# evidence can then be bounded by the next accepted route instead of leaking
# into an unrelated journey months later.
$candidateClusters = [Collections.Generic.List[object]]::new()
foreach ($clusterValue in $clusters) {
  $cluster = @($clusterValue | Sort-Object _time)
  if ($cluster.Count -lt [int]$config.trips.minimumGpsAssets) {
    continue
  }

  $firstForeign = $cluster[0]
  $lastForeign = $cluster[-1]
  $foreignSpanHours = ($lastForeign._time - $firstForeign._time).TotalHours
  $foreignSessions = @(
    Get-TemporalSessions `
      -InputAssets $cluster `
      -MaximumGapMinutes $homeSessionGapMinutes
  )
  if (
    $foreignSessions.Count -lt 2 -and
    $foreignSpanHours -lt [double]$config.trips.minimumSpanHours
  ) {
    continue
  }

  $candidateClusters.Add([pscustomobject]@{
    assets = @($cluster)
    foreignSpanHours = $foreignSpanHours
    foreignSessions = @($foreignSessions)
  })
}

$maximumConfirmedReturnGapHours = $hardSplitGapHours
$eventLeadHours = 6.0
$eventTailHours = 24.0
if ($null -ne $config.trips.PSObject.Properties['maximumConfirmedReturnGapHours']) {
  $maximumConfirmedReturnGapHours = [double]$config.trips.maximumConfirmedReturnGapHours
}
if ($null -ne $config.trips.PSObject.Properties['eventLeadHours']) {
  $eventLeadHours = [double]$config.trips.eventLeadHours
}
if ($null -ne $config.trips.PSObject.Properties['eventTailHours']) {
  $eventTailHours = [double]$config.trips.eventTailHours
}

$participantLinkMinutes = 90.0
$participantMomentGapMinutes = 30.0
$participantRouteSupportMinutes = 360.0
$participantRouteSupportDistanceKm = 100.0
$participantActiveSourceMinimumCaptureGroups = 3
$participantActiveSourceMinimumSessions = 2
if ($null -ne $config.trips.PSObject.Properties['participantLinkMinutes']) {
  $participantLinkMinutes = [double]$config.trips.participantLinkMinutes
}
if ($null -ne $config.trips.PSObject.Properties['participantMomentGapMinutes']) {
  $participantMomentGapMinutes = [double]$config.trips.participantMomentGapMinutes
}
if ($null -ne $config.trips.PSObject.Properties['participantRouteSupportMinutes']) {
  $participantRouteSupportMinutes = [double]$config.trips.participantRouteSupportMinutes
}
if ($null -ne $config.trips.PSObject.Properties['participantRouteSupportDistanceKm']) {
  $participantRouteSupportDistanceKm = [double]$config.trips.participantRouteSupportDistanceKm
}
if ($null -ne $config.trips.PSObject.Properties['participantActiveSourceMinimumCaptureGroups']) {
  $participantActiveSourceMinimumCaptureGroups = [int]$config.trips.participantActiveSourceMinimumCaptureGroups
}
if ($null -ne $config.trips.PSObject.Properties['participantActiveSourceMinimumSessions']) {
  $participantActiveSourceMinimumSessions = [int]$config.trips.participantActiveSourceMinimumSessions
}

# Boundary selection and all shared collection access stay sequential. The
# resulting work items are immutable inputs for the optional pure analysis
# phase below.
$eventWorkItems = [Collections.Generic.List[object]]::new()

for ($clusterIndex = 0; $clusterIndex -lt $candidateClusters.Count; $clusterIndex++) {
  $clusterInfo = $candidateClusters[$clusterIndex]
  $cluster = @($clusterInfo.assets)
  $firstForeign = $cluster[0]
  $lastForeign = $cluster[-1]
  $foreignSpanHours = [double]$clusterInfo.foreignSpanHours
  $foreignSessions = @($clusterInfo.foreignSessions)

  $previousForeignEnd = $null
  if ($clusterIndex -gt 0) {
    $previousCluster = @($candidateClusters[$clusterIndex - 1].assets)
    $previousForeignEnd = $previousCluster[-1]._time
  }

  $nextForeignStart = $null
  if ($clusterIndex + 1 -lt $candidateClusters.Count) {
    $nextCluster = @($candidateClusters[$clusterIndex + 1].assets)
    $nextForeignStart = $nextCluster[0]._time
  }

  $returnParameters = @{
    After = $lastForeign._time
    HomeGpsAssets = $homeGpsAssets
    AssumeSorted = $true
  }
  if ($null -ne $nextForeignStart) {
    $returnParameters.Before = $nextForeignStart
  }
  $returnEvidence = Get-FirstConfirmedReturn @returnParameters
  $confirmedReturn = $null
  if (
    $null -ne $returnEvidence -and
    ($returnEvidence._time - $lastForeign._time).TotalHours -le $maximumConfirmedReturnGapHours
  ) {
    $confirmedReturn = $returnEvidence
  }

  $closureDecision = Get-EventClosureDecision `
    -ReturnEvidence $returnEvidence `
    -ConfirmedReturn $confirmedReturn `
    -NextForeignStart $nextForeignStart
  $status = [string]$closureDecision.status
  $closureReason = [string]$closureDecision.reason

  $windowParameters = @{
    FirstForeign = $firstForeign._time
    LastForeign = $lastForeign._time
    LeadHours = $eventLeadHours
    TailHours = $eventTailHours
  }
  if ($null -ne $previousForeignEnd) {
    $windowParameters.PreviousForeignEnd = $previousForeignEnd
  }
  if ($null -ne $nextForeignStart) {
    $windowParameters.NextForeignStart = $nextForeignStart
  }
  if ($null -ne $confirmedReturn) {
    $windowParameters.ConfirmedReturn = $confirmedReturn._time
  }
  $eventWindow = Get-EventAssetWindow @windowParameters
  $eventStart = [datetimeoffset]$eventWindow.startInclusive
  $eventEndExclusive = [datetimeoffset]$eventWindow.endExclusive

  $eventAssets = @(
    Get-SortedTimeSlice `
      -Items $assets `
      -StartInclusive $eventStart `
      -EndExclusive $eventEndExclusive
  )
  $eventRawGpsAssets = @(
    Get-SortedTimeSlice `
      -Items $gpsAssets `
      -StartInclusive $eventStart `
      -EndExclusive $eventEndExclusive
  )
  $eventRouteGpsAssets = @(
    Get-SortedTimeSlice `
      -Items $gpsRouteAssets `
      -StartInclusive $eventStart `
      -EndExclusive $eventEndExclusive
  )
  $eventIgnoredGpsAssets = @(
    Get-SortedTimeSlice `
      -Items $gpsIgnoredAssets `
      -StartInclusive $eventStart `
      -EndExclusive $eventEndExclusive
  )
  $eventGpsOutlierAssets = @(
    Get-SortedTimeSlice `
      -Items $gpsOutlierAssets `
      -StartInclusive $eventStart `
      -EndExclusive $eventEndExclusive
  )
  $eventGpsAmbiguousAssets = @(
    Get-SortedTimeSlice `
      -Items $gpsAmbiguousAssets `
      -StartInclusive $eventStart `
      -EndExclusive $eventEndExclusive
  )
  $strictIntervalAssets = @(
    Get-SortedTimeSlice `
      -Items $assets `
      -StartInclusive $firstForeign._time `
      -EndExclusive $lastForeign._time.AddTicks(1)
  )
  $homeAssetsInsideForeignSpan = @(
    Get-SortedTimeSlice `
      -Items $homeGpsAssets `
      -StartInclusive $firstForeign._time.AddTicks(1) `
      -EndExclusive $lastForeign._time
  )

  $eventWorkItems.Add([pscustomobject]@{
    clusterIndex = $clusterIndex
    cluster = $cluster
    firstForeign = $firstForeign
    lastForeign = $lastForeign
    foreignSpanHours = $foreignSpanHours
    foreignSessions = $foreignSessions
    returnEvidence = $returnEvidence
    confirmedReturn = $confirmedReturn
    nextForeignStart = $nextForeignStart
    status = $status
    closureReason = $closureReason
    eventStart = $eventStart
    eventEndExclusive = $eventEndExclusive
    eventAssets = $eventAssets
    eventRawGpsAssets = $eventRawGpsAssets
    eventRouteGpsAssets = $eventRouteGpsAssets
    eventIgnoredGpsAssets = $eventIgnoredGpsAssets
    eventGpsOutlierAssets = $eventGpsOutlierAssets
    eventGpsAmbiguousAssets = $eventGpsAmbiguousAssets
    strictIntervalAssets = $strictIntervalAssets
    homeAssetsInsideForeignSpan = $homeAssetsInsideForeignSpan
  })
}

$eventAnalysisResults = @()
$parallelEventAnalysis = (
  $PlanningWorkers -gt 1 -and
  $PSVersionTable.PSVersion.Major -ge 7 -and
  $eventWorkItems.Count -gt 1
)
if ($PlanningWorkers -gt 1 -and $PSVersionTable.PSVersion.Major -lt 7) {
  Write-Warning 'PlanningWorkers requires PowerShell 7; using deterministic sequential event analysis.'
}

if ($parallelEventAnalysis) {
  Write-Host "Analyzing pure event summaries with $PlanningWorkers workers..."
  $eventAnalysisWorkerDefinition = @(
    'function Get-DaySummary {'
    ${function:Get-DaySummary}.ToString()
    '}'
    'function Get-ForeignGapSummary {'
    ${function:Get-ForeignGapSummary}.ToString()
    '}'
    'function Invoke-PureEventAnalysis {'
    ${function:Invoke-PureEventAnalysis}.ToString()
    '}'
  ) -join [Environment]::NewLine

  $eventAnalysisResults = @(
    $eventWorkItems |
      ForEach-Object -Parallel {
        $workerDefinition = $using:eventAnalysisWorkerDefinition
        . ([scriptblock]::Create($workerDefinition))
        Invoke-PureEventAnalysis -WorkItem $_
      } -ThrottleLimit $PlanningWorkers
  )
} else {
  foreach ($workItem in $eventWorkItems) {
    $eventAnalysisResults += Invoke-PureEventAnalysis -WorkItem $workItem
  }
}

$eventAnalysisByClusterIndex = @{}
foreach ($analysisResult in @($eventAnalysisResults | Sort-Object clusterIndex)) {
  $analysisKey = [string][int]$analysisResult.clusterIndex
  if ($eventAnalysisByClusterIndex.ContainsKey($analysisKey)) {
    throw "Pure event analysis returned duplicate cluster index '$analysisKey'."
  }
  $eventAnalysisByClusterIndex[$analysisKey] = $analysisResult
}
if ($eventAnalysisByClusterIndex.Count -ne $eventWorkItems.Count) {
  throw 'Pure event analysis did not return exactly one result for every fixed event boundary.'
}

# Merge by the original cluster index. Event numbering, suppression state and
# report writes remain single-threaded and deterministic.
foreach ($workItem in $eventWorkItems) {
  $clusterIndex = [int]$workItem.clusterIndex
  $analysisResult = $eventAnalysisByClusterIndex[[string]$clusterIndex]
  $cluster = @($workItem.cluster)
  $firstForeign = $workItem.firstForeign
  $lastForeign = $workItem.lastForeign
  $foreignSpanHours = [double]$workItem.foreignSpanHours
  $foreignSessions = @($workItem.foreignSessions)
  $returnEvidence = $workItem.returnEvidence
  $confirmedReturn = $workItem.confirmedReturn
  $nextForeignStart = $workItem.nextForeignStart
  $status = [string]$workItem.status
  $closureReason = [string]$workItem.closureReason
  $eventStart = [datetimeoffset]$workItem.eventStart
  $eventEndExclusive = [datetimeoffset]$workItem.eventEndExclusive
  $eventAssets = @($workItem.eventAssets)
  $eventRawGpsAssets = @($workItem.eventRawGpsAssets)
  $eventRouteGpsAssets = @($workItem.eventRouteGpsAssets)
  $eventIgnoredGpsAssets = @($workItem.eventIgnoredGpsAssets)
  $eventGpsOutlierAssets = @($workItem.eventGpsOutlierAssets)
  $eventGpsAmbiguousAssets = @($workItem.eventGpsAmbiguousAssets)
  $strictIntervalAssets = @($workItem.strictIntervalAssets)
  $homeAssetsInsideForeignSpan = @($workItem.homeAssetsInsideForeignSpan)
  $ignoredGpsAssetIds = @($analysisResult.ignoredGpsAssetIds)
  $ignoredGpsCountries = @($analysisResult.ignoredGpsCountries)
  $ignoredGpsCities = @($analysisResult.ignoredGpsCities)
  $foreignDaySummary = @($analysisResult.foreignDaySummary)
  $homeDaySummary = @($analysisResult.homeDaySummary)
  $foreignGapSummary = @($analysisResult.foreignGapSummary)
  $countries = @($analysisResult.countries)
  $cities = @($analysisResult.cities)

  $participantInference = Get-ParticipantInference `
    -StrictIntervalAssets $strictIntervalAssets `
    -BroadIntervalAssets $eventAssets `
    -ForeignAssets $cluster `
    -HomeGpsAssets $homeAssetsInsideForeignSpan `
    -CoreNames $coreNames `
    -LinkMinutes $participantLinkMinutes `
    -MomentGapMinutes $participantMomentGapMinutes `
    -RouteSupportMinutes $participantRouteSupportMinutes `
    -RouteSupportDistanceKm $participantRouteSupportDistanceKm `
    -ActiveSourceMinimumCaptureGroups $participantActiveSourceMinimumCaptureGroups `
    -ActiveSourceMinimumSessions $participantActiveSourceMinimumSessions
  $participantType = [string]$participantInference.participantType
  $coreParticipants = @($participantInference.coreParticipants)
  $participantProvenance = @(
    $participantInference.participantProvenance |
      ForEach-Object {
        [pscustomobject]@{
          person = [string]$_.person
          assetId = [string]$_.assetId
          time = $_.time.ToString('o')
          isDirect = [bool]$_.isDirect
          isLinked = [bool]$_.isLinked
          captureGroup = [string]$_.captureGroup
          sourceKey = [string]$_.sourceKey
          fileNameClass = [string]$_.fileNameClass
          receivedLike = [bool]$_.receivedLike
          unknownSource = [bool]$_.unknownSource
          trustedCamera = [bool]$_.trustedCamera
          sourceActive = [bool]$_.sourceActive
          routeSupported = [bool]$_.routeSupported
          nearestForeignMinutes = $_.nearestForeignMinutes
          nearestHomeMinutes = $_.nearestHomeMinutes
          baseStrong = [bool]$_.baseStrong
          cooccurrenceUpgraded = [bool]$_.cooccurrenceUpgraded
          finalStrong = [bool]$_.finalStrong
          reason = [string]$_.reason
          originalFileName = [string]$_.originalFileName
          originalPath = [string]$_.originalPath
          country = [string]$_.country
          city = [string]$_.city
          latitude = $_.latitude
          longitude = $_.longitude
          make = [string]$_.make
          model = [string]$_.model
          modifyCaptureDeltaDays = $_.modifyCaptureDeltaDays
        }
      }
  )
  $durationHours = $foreignSpanHours
  $tripType = Get-TripType -DurationHours $durationHours -Countries $countries -Cities $cities
  $touchedMonths = Get-TouchedMonths -Start $firstForeign._time -End $lastForeign._time
  $shouldSuppressMonthly = Test-ShouldSuppressMonthly `
    -Status $status `
    -ParticipantType $participantType `
    -ParticipantConfidence ([string]$participantInference.participantConfidence) `
    -TripType $tripType
  $shouldCreateAlbum = Test-ShouldCreateTripAlbum -TripType $tripType

  $eventNumber++
  $eventId = 'trip-{0:D3}-{1}' -f $eventNumber, $firstForeign._time.ToString('yyyyMMdd')

  if ($shouldSuppressMonthly) {
    foreach ($month in $touchedMonths) {
      [void]$suppressedMonths.Add($month)
    }
  }

  $events.Add([pscustomobject]@{
    eventId = $eventId
    status = $status
    participantType = $participantType
    tripType = $tripType
    firstForeign = $firstForeign._time.ToString('o')
    lastForeign = $lastForeign._time.ToString('o')
    confirmedReturn = if ($null -ne $confirmedReturn) { $confirmedReturn._time.ToString('o') } else { $null }
    closureReason = $closureReason
    closureEvidenceTime = if ($null -ne $returnEvidence) { $returnEvidence._time.ToString('o') } else { $null }
    nextForeignStart = if ($null -ne $nextForeignStart) { ([datetimeoffset]$nextForeignStart).ToString('o') } else { $null }
    eventWindowStart = $eventStart.ToString('o')
    eventWindowEndExclusive = $eventEndExclusive.ToString('o')
    countries = $countries
    cities = $cities
    coreParticipants = $coreParticipants
    confirmedCoreParticipants = @($participantInference.confirmedCoreParticipants)
    possibleCoreParticipants = @($participantInference.possibleCoreParticipants)
    participantConfidence = [string]$participantInference.participantConfidence
    participantEvidence = @($participantInference.participantEvidence)
    participantProvenance = $participantProvenance
    familyCooccurrenceGroups = [int]$participantInference.familyCooccurrenceGroups
    directParticipantEvidenceAssets = [int]$participantInference.directEvidenceAssetCount
    linkedParticipantEvidenceAssets = [int]$participantInference.linkedEvidenceAssetCount
    foreignGpsAssets = $cluster.Count
    foreignGpsSessions = $foreignSessions.Count
    allAssetsInWindow = $eventAssets.Count
    rawGpsAssetsInWindow = $eventRawGpsAssets.Count
    routeGpsAssetsInWindow = $eventRouteGpsAssets.Count
    ignoredGpsAssetsInWindow = $eventIgnoredGpsAssets.Count
    provenGpsOutlierAssetsInWindow = $eventGpsOutlierAssets.Count
    ambiguousGpsAssetsInWindow = $eventGpsAmbiguousAssets.Count
    ignoredGpsAssetIds = $ignoredGpsAssetIds
    ignoredGpsCountries = $ignoredGpsCountries
    ignoredGpsCities = $ignoredGpsCities
    foreignDaySummary = $foreignDaySummary
    homeDaySummary = $homeDaySummary
    foreignGapSummary = $foreignGapSummary
    touchedMonths = $touchedMonths
    createAlbum = $shouldCreateAlbum
    suppressMonthly = $shouldSuppressMonthly
  })
}

$jsonPath = Join-Path $workDir 'trip-report.json'
$csvPath = Join-Path $workDir 'trip-report.csv'
$monthsPath = Join-Path $workDir 'suppressed-months.txt'
$participantDiagnosticsPath = Join-Path $workDir 'participant-diagnostics.csv'
$participantProvenancePath = Join-Path $workDir 'participant-provenance.csv'
$boundaryDiagnosticsPath = Join-Path $workDir 'boundary-diagnostics.csv'
$gpsOutlierDiagnosticsPath = Join-Path $workDir 'gps-outlier-diagnostics.csv'

ConvertTo-Json -InputObject @($events) -Depth 8 |
  Set-Content -LiteralPath $jsonPath -Encoding utf8
@($events) |
  Select-Object eventId, status, participantType, participantConfidence, tripType,
    firstForeign, lastForeign, confirmedReturn, closureReason, closureEvidenceTime,
    nextForeignStart,
    eventWindowStart, eventWindowEndExclusive,
    @{Name = 'countries'; Expression = { $_.countries -join ', ' }},
    @{Name = 'cities'; Expression = { $_.cities -join ', ' }},
    @{Name = 'coreParticipants'; Expression = { $_.coreParticipants -join ', ' }},
    @{Name = 'confirmedCoreParticipants'; Expression = { $_.confirmedCoreParticipants -join ', ' }},
    @{Name = 'possibleCoreParticipants'; Expression = { $_.possibleCoreParticipants -join ', ' }},
    foreignGpsAssets, allAssetsInWindow,
    rawGpsAssetsInWindow, routeGpsAssetsInWindow, ignoredGpsAssetsInWindow,
    provenGpsOutlierAssetsInWindow, ambiguousGpsAssetsInWindow,
    @{Name = 'ignoredGpsAssetIds'; Expression = { $_.ignoredGpsAssetIds -join ', ' }},
    @{Name = 'ignoredGpsCountries'; Expression = { $_.ignoredGpsCountries -join ', ' }},
    @{Name = 'ignoredGpsCities'; Expression = { $_.ignoredGpsCities -join ', ' }},
    @{Name = 'touchedMonths'; Expression = { $_.touchedMonths -join ', ' }},
    createAlbum, suppressMonthly |
  Export-Csv -LiteralPath $csvPath -NoTypeInformation -Encoding utf8
$suppressedMonthLines = @($suppressedMonths | Sort-Object)
if ($suppressedMonthLines.Count -eq 0) {
  [IO.File]::WriteAllText($monthsPath, '', (New-Object Text.UTF8Encoding($false)))
} else {
  $suppressedMonthLines | Set-Content -LiteralPath $monthsPath -Encoding utf8
}

$participantDiagnosticRows = [Collections.Generic.List[object]]::new()
foreach ($event in @($events)) {
  foreach ($evidence in @($event.participantEvidence)) {
    $participantDiagnosticRows.Add([pscustomobject]@{
      eventId = [string]$event.eventId
      firstForeign = [string]$event.firstForeign
      participantType = [string]$event.participantType
      participantConfidence = [string]$event.participantConfidence
      person = [string]$evidence.person
      rawIntervalAssets = [int]$evidence.rawIntervalAssets
      directForeignAssets = [int]$evidence.directForeignAssets
      linkedAssets = [int]$evidence.linkedAssets
      uniqueCaptureGroups = [int]$evidence.uniqueCaptureGroups
      strongCaptureGroups = [int]$evidence.strongCaptureGroups
      independentMoments = [int]$evidence.independentMoments
      strongMoments = [int]$evidence.strongMoments
      distinctDays = [int]$evidence.distinctDays
      strongDistinctDays = [int]$evidence.strongDistinctDays
      cooccurrenceUpgradedGroups = [int]$evidence.cooccurrenceUpgradedGroups
      cooccurrenceUpgradedMoments = [int]$evidence.cooccurrenceUpgradedMoments
      receivedLikeAssets = [int]$evidence.receivedLikeAssets
      unknownSourceAssets = [int]$evidence.unknownSourceAssets
      routeUnsupportedAssets = [int]$evidence.routeUnsupportedAssets
      weakParallelAssets = [int]$evidence.weakParallelAssets
      homeExcludedAssets = [int]$evidence.homeExcludedAssets
      otherExcludedAssets = [int]$evidence.otherExcludedAssets
      possible = [bool]$evidence.possible
      confirmed = [bool]$evidence.confirmed
    })
  }
}
@($participantDiagnosticRows) |
  Export-Csv -LiteralPath $participantDiagnosticsPath -NoTypeInformation -Encoding utf8

$participantProvenanceRows = [Collections.Generic.List[object]]::new()
foreach ($event in @($events)) {
  foreach ($row in @($event.participantProvenance)) {
    $participantProvenanceRows.Add([pscustomobject]@{
      eventId = [string]$event.eventId
      participantType = [string]$event.participantType
      participantConfidence = [string]$event.participantConfidence
      person = [string]$row.person
      assetId = [string]$row.assetId
      time = [string]$row.time
      isDirect = [bool]$row.isDirect
      isLinked = [bool]$row.isLinked
      originalFileName = [string]$row.originalFileName
      originalPath = [string]$row.originalPath
      country = [string]$row.country
      city = [string]$row.city
      latitude = $row.latitude
      longitude = $row.longitude
      captureGroup = [string]$row.captureGroup
      sourceKey = [string]$row.sourceKey
      fileNameClass = [string]$row.fileNameClass
      make = [string]$row.make
      model = [string]$row.model
      receivedLike = [bool]$row.receivedLike
      unknownSource = [bool]$row.unknownSource
      trustedCamera = [bool]$row.trustedCamera
      sourceActive = [bool]$row.sourceActive
      routeSupported = [bool]$row.routeSupported
      nearestForeignMinutes = $row.nearestForeignMinutes
      nearestHomeMinutes = $row.nearestHomeMinutes
      baseStrong = [bool]$row.baseStrong
      cooccurrenceUpgraded = [bool]$row.cooccurrenceUpgraded
      finalStrong = [bool]$row.finalStrong
      reason = [string]$row.reason
      modifyCaptureDeltaDays = $row.modifyCaptureDeltaDays
    })
  }
}
@($participantProvenanceRows) |
  Export-Csv -LiteralPath $participantProvenancePath -NoTypeInformation -Encoding utf8

@($boundaryDiagnostics) |
  Export-Csv -LiteralPath $boundaryDiagnosticsPath -NoTypeInformation -Encoding utf8

@($gpsRouteAssessment) |
  Export-Csv -LiteralPath $gpsOutlierDiagnosticsPath -NoTypeInformation -Encoding utf8

Write-Host ''
Write-Host "Detected trip candidates: $($events.Count)"
@($events) |
  Select-Object eventId, status, participantType, participantConfidence, tripType,
    @{Name = 'from'; Expression = { ([datetimeoffset]$_.firstForeign).ToString('yyyy-MM-dd') }},
    @{Name = 'to'; Expression = { ([datetimeoffset]$_.lastForeign).ToString('yyyy-MM-dd') }},
    @{Name = 'countries'; Expression = { $_.countries -join ', ' }},
    @{Name = 'people'; Expression = { $_.coreParticipants -join ', ' }},
    createAlbum, suppressMonthly |
  Format-Table -AutoSize

Write-Host "Report JSON: $jsonPath"
Write-Host "Report CSV:  $csvPath"
Write-Host "Suppressed months: $monthsPath"
Write-Host "Participant diagnostics: $participantDiagnosticsPath"
Write-Host "Participant provenance: $participantProvenancePath"
Write-Host "Trip-boundary diagnostics: $boundaryDiagnosticsPath"
Write-Host "GPS outlier diagnostics: $gpsOutlierDiagnosticsPath"
Write-Host 'Immich was not changed.'
