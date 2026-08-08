param(
  [string]$SourcePath = (Join-Path (Split-Path (Split-Path $PSScriptRoot -Parent) -Parent) 'scripts\Find-ImmichTrips.ps1'),
  [string]$PlannerPath = (Join-Path (Split-Path (Split-Path $PSScriptRoot -Parent) -Parent) 'scripts\New-ImmichAlbumPlan.ps1'),
  [switch]$UseReferenceImplementation
)

$ErrorActionPreference = 'Stop'

if (-not (Test-Path -LiteralPath $SourcePath)) {
  throw "Missing production detector: $SourcePath"
}
if (-not (Test-Path -LiteralPath $PlannerPath)) {
  throw "Missing production planner: $PlannerPath"
}

# Import functions only. Never run the detector's API/export section.
$source = Get-Content -LiteralPath $SourcePath -Raw -Encoding UTF8
$plannerSource = Get-Content -LiteralPath $PlannerPath -Raw -Encoding UTF8
$start = $source.IndexOf('function Convert-ToTime')
$end = $source.IndexOf("Write-Host 'Loading Immich metadata (read-only)...'")
if ($start -lt 0 -or $end -le $start) {
  throw 'Could not safely extract functions from the production detector.'
}
Invoke-Expression $source.Substring($start, $end - $start)

$plannerFunctionStart = $plannerSource.IndexOf('function Convert-ToAssetTime')
$plannerFunctionEnd = $plannerSource.IndexOf("Write-Host 'Loading assets from Immich (read-only)...'")
if ($plannerFunctionStart -lt 0 -or $plannerFunctionEnd -le $plannerFunctionStart) {
  throw 'Could not safely extract functions from the production planner.'
}
Invoke-Expression $plannerSource.Substring(
  $plannerFunctionStart,
  $plannerFunctionEnd - $plannerFunctionStart
)

if (
  $UseReferenceImplementation -and
  $null -eq (Get-Command Get-EventAssetWindow -ErrorAction SilentlyContinue)
) {
  # Executable specification. Production must expose the same half-open
  # contract so every caller uses one bounded event window implementation.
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

    $windowStart = $FirstForeign.AddHours(-$LeadHours)
    $windowEndExclusive = $LastForeign.AddHours($TailHours)

    if ($null -ne $PreviousForeignEnd) {
      $previous = [datetimeoffset]$PreviousForeignEnd
      $leftBoundary = $previous.AddTicks(
        [long][Math]::Floor(($FirstForeign - $previous).Ticks / 2.0)
      )
      if ($leftBoundary -gt $windowStart) {
        $windowStart = $leftBoundary
      }
    }
    if ($null -ne $NextForeignStart) {
      $next = [datetimeoffset]$NextForeignStart
      $rightBoundary = $LastForeign.AddTicks(
        [long][Math]::Floor(($next - $LastForeign).Ticks / 2.0)
      )
      if ($rightBoundary -lt $windowEndExclusive) {
        $windowEndExclusive = $rightBoundary
      }
    }

    if ($null -ne $ConfirmedReturn) {
      $returnTime = [datetimeoffset]$ConfirmedReturn
      $returnEndExclusive = $returnTime.AddTicks(1)
      if ($returnEndExclusive -lt $windowEndExclusive) {
        $windowEndExclusive = $returnEndExclusive
      }
    }

    if ($windowEndExclusive -le $LastForeign) {
      $windowEndExclusive = $LastForeign.AddTicks(1)
    }

    return [pscustomobject]@{
      startInclusive = $windowStart
      endExclusive = $windowEndExclusive
    }
  }
}

if ($null -eq (Get-Command Get-EventAssetWindow -ErrorAction SilentlyContinue)) {
  throw 'The production detector does not expose Get-EventAssetWindow. Use -UseReferenceImplementation only to validate the test itself.'
}

$config = [pscustomobject]@{
  home = [pscustomobject]@{
    countries = @('Exampleland')
    cityExceptions = @()
    radiusKm = 12
  }
  trips = [pscustomobject]@{
    returnHomeGpsAssets = 2
    returnConfirmationHours = 6
  }
}
$script:homeGeoCenter = $null
$script:homeGeoRadiusKm = 12.0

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

function Assert-TimeEqual {
  param([datetimeoffset]$Actual, [datetimeoffset]$Expected, [string]$Message)
  if ($Actual.UtcTicks -ne $Expected.UtcTicks) {
    throw "$Message Expected='$($Expected.ToString('o'))'; Actual='$($Actual.ToString('o'))'."
  }
}

function New-WindowAsset {
  param(
    [Parameter(Mandatory = $true)][string]$Id,
    [Parameter(Mandatory = $true)][datetimeoffset]$Time,
    [string[]]$People = @(),
    [bool]$HasGps = $true,
    [string]$Country = 'Spain',
    [string]$City = 'Bilbao',
    [double]$Latitude = 43.2630,
    [double]$Longitude = -2.9350,
    [string]$Make = 'Apple',
    [string]$Model = 'iPhone 15 Pro',
    [string]$FileName,
    [bool]$IgnoredGps = $false
  )

  if ([string]::IsNullOrWhiteSpace($FileName)) {
    $FileName = "camera-$Id.jpg"
  }
  $exif = [pscustomobject]@{
    make = $Make
    model = $Model
    lensModel = ''
    modifyDate = $Time.ToString('o')
    dateTimeOriginal = $Time.ToString('o')
    latitude = if ($HasGps) { $Latitude } else { $null }
    longitude = if ($HasGps) { $Longitude } else { $null }
    country = if ($HasGps) { $Country } else { '' }
    city = if ($HasGps) { $City } else { '' }
  }

  return [pscustomobject]@{
    id = $Id
    ownerId = 'owner-primary'
    duplicateId = $null
    livePhotoVideoId = $null
    checksum = "checksum-$Id"
    originalFileName = $FileName
    originalPath = "/upload/$FileName"
    fileCreatedAt = $Time.ToString('o')
    _time = $Time
    ignoredGps = $IgnoredGps
    people = @($People | ForEach-Object { [pscustomobject]@{ name = $_ } })
    exifInfo = $exif
  }
}

function Select-InEventWindow {
  param(
    [Parameter(Mandatory = $true)][object[]]$Assets,
    [Parameter(Mandatory = $true)][object]$Window
  )

  return @(
    $Assets |
      Where-Object {
        $_._time -ge [datetimeoffset]$Window.startInclusive -and
        $_._time -lt [datetimeoffset]$Window.endExclusive
      } |
      Sort-Object _time
  )
}

function Assert-AssetMembership {
  param(
    [Parameter(Mandatory = $true)][object[]]$Assets,
    [string[]]$IncludedIds = @(),
    [string[]]$ExcludedIds = @(),
    [Parameter(Mandatory = $true)][string]$Scenario
  )

  $ids = @($Assets | ForEach-Object { [string]$_.id })
  foreach ($id in $IncludedIds) {
    Assert-True ($ids -contains $id) "${Scenario}: expected '$id' inside event window."
  }
  foreach ($id in $ExcludedIds) {
    Assert-True ($ids -notcontains $id) "${Scenario}: unrelated '$id' leaked into event window."
  }
}

$results = [Collections.Generic.List[object]]::new()

# Album membership is a planner invariant, not a quality-curation decision.
# Exercise the production helper directly from the no-I/O function section.
Assert-True `
  ($null -ne (Get-Command New-AlbumMembership -ErrorAction SilentlyContinue)) `
  'planner membership: production does not expose New-AlbumMembership.'

$tripCandidateIds = @('trip-asset-a', 'trip-asset-b', 'trip-asset-c')
$tripMembership = New-AlbumMembership `
  -Kind 'trip' `
  -CandidateAssetIds $tripCandidateIds
Assert-Equal ([string]$tripMembership.policy) 'all-trip-candidates' `
  'trip membership: wrong membership policy.'
Assert-Equal ([bool]$tripMembership.qualityFilteringAllowed) $false `
  'trip membership: quality filtering must be disabled.'
Assert-Equal ([int]$tripMembership.count) $tripCandidateIds.Count `
  'trip membership: count must equal the candidate count.'
Assert-Equal @($tripMembership.assetIds | Sort-Object -Unique).Count $tripCandidateIds.Count `
  'trip membership: asset IDs must be unique.'
Assert-Equal `
  (@($tripMembership.assetIds | Sort-Object) -join '|') `
  (@($tripCandidateIds | Sort-Object) -join '|') `
  'trip membership: every candidate ID must be present.'
$results.Add([pscustomobject]@{ scenario = 'all trip candidates are album members'; result = 'pass' })

$monthlyCandidateIds = @('month-asset-a', 'month-asset-b', 'month-asset-c', 'month-asset-d')
$monthlyMembership = New-AlbumMembership `
  -Kind 'monthly-family' `
  -CandidateAssetIds $monthlyCandidateIds
Assert-Equal ([string]$monthlyMembership.policy) 'all-planner-candidates' `
  'monthly membership: wrong membership policy.'
Assert-Equal ([bool]$monthlyMembership.qualityFilteringAllowed) $false `
  'monthly membership: quality filtering must be disabled.'
Assert-Equal ([int]$monthlyMembership.count) $monthlyCandidateIds.Count `
  'monthly membership: count must equal the candidate count.'
Assert-Equal @($monthlyMembership.assetIds | Sort-Object -Unique).Count $monthlyCandidateIds.Count `
  'monthly membership: asset IDs must be unique.'
Assert-Equal `
  (@($monthlyMembership.assetIds | Sort-Object) -join '|') `
  (@($monthlyCandidateIds | Sort-Object) -join '|') `
  'monthly membership: every candidate ID must be present.'
$results.Add([pscustomobject]@{ scenario = 'all monthly candidates are album members'; result = 'pass' })

$invalidMembershipRejected = $false
try {
  $null = New-AlbumMembership `
    -Kind 'trip' `
    -CandidateAssetIds @('duplicate-asset', 'duplicate-asset')
} catch {
  $invalidMembershipRejected = $true
}
Assert-True $invalidMembershipRejected `
  'planner membership: duplicate candidate IDs must be rejected instead of silently reducing membership.'

$blankMembershipRejected = $false
try {
  $null = New-AlbumMembership `
    -Kind 'monthly-family' `
    -CandidateAssetIds @('valid-asset', '  ')
} catch {
  $blankMembershipRejected = $true
}
Assert-True $blankMembershipRejected `
  'planner membership: blank candidate IDs must be rejected instead of silently reducing membership.'
$results.Add([pscustomobject]@{ scenario = 'invalid membership cannot shrink candidates'; result = 'pass' })

# The helper must actually own the production event selection.  These narrow
# wiring checks prevent a future refactor from leaving the bounded helper dead
# while participant inference silently returns to an unbounded interval.
Assert-True `
  ([regex]::IsMatch($source, '\$eventWindow\s*=\s*Get-EventAssetWindow\s+@windowParameters')) `
  'production wiring: event loop does not call Get-EventAssetWindow.'
Assert-True `
  ([regex]::IsMatch($source, '-BroadIntervalAssets\s+\$eventAssets')) `
  'production wiring: participant inference does not use bounded eventAssets.'
Assert-True `
  ([regex]::IsMatch(
    $source,
    '(?s)\$eventAssets\s*=\s*@\(\s*Get-SortedTimeSlice.*?-Items\s+\$assets.*?-StartInclusive\s+\$eventStart.*?-EndExclusive\s+\$eventEndExclusive'
  )) `
  'production wiring: event assets are not selected by the indexed half-open time slice.'
Assert-True `
  ([regex]::IsMatch($plannerSource, "PSObject\.Properties\['eventWindowStart'\]")) `
  'planner wiring: planner does not consume detector eventWindowStart.'
Assert-True `
  ([regex]::IsMatch($plannerSource, "PSObject\.Properties\['eventWindowEndExclusive'\]")) `
  'planner wiring: planner does not consume detector eventWindowEndExclusive.'
Assert-True `
  ([regex]::IsMatch(
    $plannerSource,
    '(?s)\$candidateAssets\s*=\s*@\(\s*Get-SortedTimeSlice.*?-Items\s+\$assets.*?-StartInclusive\s+\$windowStart.*?-EndExclusive\s+\$windowEndExclusive'
  )) `
  'planner wiring: planner does not apply the detector half-open window through the indexed slice.'
Assert-True `
  ([regex]::IsMatch($plannerSource, "(?m)^\s*order\s*=\s*'asc'\s*$")) `
  'planner wiring: Immich metadata order must use the lowercase API enum.'
Assert-True `
  ([regex]::IsMatch($plannerSource, '(?m)^\s*createdBefore\s*=\s*\$scanCreatedBefore\.ToString\(''o''\)\s*$')) `
  'planner wiring: metadata pagination is not bounded by a stable upload snapshot.'
Assert-True `
  ([regex]::IsMatch($plannerSource, '\$seenAssetIds\.Add\(\[string\]\$asset\.id\)')) `
  'planner wiring: metadata pages are not deduplicated by asset ID.'
Assert-True `
  ([regex]::IsMatch($plannerSource, 'albumMembership\s*=\s*New-AlbumMembership\s+-Kind\s+''trip''\s+-CandidateAssetIds\s+\$candidateIds')) `
  'planner wiring: trip plans do not bind album membership to every trip candidate.'
Assert-True `
  ([regex]::IsMatch($plannerSource, 'albumMembership\s*=\s*New-AlbumMembership\s+-Kind\s+''monthly-family''\s+-CandidateAssetIds\s+\$monthlyCandidateIds')) `
  'planner wiring: monthly plans do not bind album membership to every planner candidate.'
$results.Add([pscustomobject]@{ scenario = 'production event-window wiring'; result = 'pass' })

# 0. Return confirmation must consider the complete bounded home window, not
# only the second chronological photo.  A later point may provide the required
# six-hour span, while evidence beyond the next accepted trip must be ignored.
$returnAfter = [datetimeoffset]::Parse('2018-01-13T18:00:00Z')
$homeEvidence = @(
  (New-WindowAsset -Id 'home-0h' -Time $returnAfter.AddHours(1) -Country 'Exampleland' -City 'Example City' -Latitude 10.0000 -Longitude 20.0000),
  (New-WindowAsset -Id 'home-1h' -Time $returnAfter.AddHours(2) -Country 'Exampleland' -City 'Example City' -Latitude 10.0010 -Longitude 20.0010),
  (New-WindowAsset -Id 'home-7h' -Time $returnAfter.AddHours(8) -Country 'Exampleland' -City 'Example City' -Latitude 10.0020 -Longitude 20.0020)
)
$confirmed = Get-FirstConfirmedReturn `
  -After $returnAfter `
  -HomeGpsAssets $homeEvidence `
  -Before $returnAfter.AddDays(1)
Assert-True ($null -ne $confirmed) 'return confirmation: dense early photos followed by a six-hour-spanning photo must confirm the return.'
Assert-TimeEqual ([datetimeoffset]$confirmed._time) $returnAfter.AddHours(1) 'return confirmation: expected the first home observation.'

$boundedOut = Get-FirstConfirmedReturn `
  -After $returnAfter `
  -HomeGpsAssets $homeEvidence `
  -Before $returnAfter.AddHours(7)
Assert-True ($null -eq $boundedOut) 'return confirmation: evidence at or beyond the next-route bound must not close the older trip.'

$noHomeEvidence = Get-FirstConfirmedReturn `
  -After $returnAfter `
  -HomeGpsAssets @() `
  -Before $returnAfter.AddDays(1)
Assert-True ($null -eq $noHomeEvidence) 'return confirmation: an empty home-GPS collection must be accepted and return null.'
$results.Add([pscustomobject]@{ scenario = 'bounded full-window return confirmation'; result = 'pass' })

$confirmedClosure = Get-EventClosureDecision `
  -ReturnEvidence $homeEvidence[0] `
  -ConfirmedReturn $homeEvidence[0]
Assert-Equal ([string]$confirmedClosure.status) 'closed' 'closure policy: confirmed home return must close the event.'
Assert-Equal ([string]$confirmedClosure.reason) 'confirmed-home-return' 'closure policy: wrong confirmed-return reason.'

$lateHomeClosure = Get-EventClosureDecision -ReturnEvidence $homeEvidence[0]
Assert-Equal ([string]$lateHomeClosure.status) 'closed' 'closure policy: later actual home evidence must close a historical event.'
Assert-Equal ([string]$lateHomeClosure.reason) 'later-home-evidence' 'closure policy: wrong late-home reason.'

$laterForeignOnly = Get-EventClosureDecision `
  -NextForeignStart $returnAfter.AddDays(30)
Assert-Equal ([string]$laterForeignOnly.status) 'closed' 'closure policy: an already-separated later trip must close the internally older event.'
Assert-Equal ([string]$laterForeignOnly.reason) 'next-distinct-trip' 'closure policy: wrong distinct-later-trip reason.'

$stillCurrent = Get-EventClosureDecision
Assert-Equal ([string]$stillCurrent.status) 'open' 'closure policy: the latest event without return evidence must remain open.'
Assert-Equal ([string]$stillCurrent.reason) 'no-return-evidence' 'closure policy: wrong current-event reason.'

$olderEvent = [pscustomobject]@{
  status = [string]$laterForeignOnly.status
  createAlbum = $true
  tripType = 'vacation'
}
$currentEvent = [pscustomobject]@{
  status = [string]$stillCurrent.status
  createAlbum = $true
  tripType = 'vacation'
}
Assert-Equal (Test-CreateTripAlbum $olderEvent) $true 'closure/planner integration: the prior distinct trip must be plannable.'
Assert-Equal (Test-CreateTripAlbum $currentEvent) $false 'closure/planner integration: the current open trip must not be planned.'
$results.Add([pscustomobject]@{ scenario = 'consistent distinct-trip closure policy'; result = 'pass' })

# 1. Root-cause regression: the first confirmed home cluster can be months
# later. It may close the historical report, but it must never expand broad
# event/participant/ignored-GPS assets beyond the fixed post-trip tail.
$first = [datetimeoffset]::Parse('2020-01-01T08:00:00Z')
$last = [datetimeoffset]::Parse('2020-01-05T18:00:00Z')
$farReturn = [datetimeoffset]::Parse('2020-04-01T08:00:00Z')
$window = Get-EventAssetWindow `
  -FirstForeign $first `
  -LastForeign $last `
  -ConfirmedReturn $farReturn `
  -LeadHours 6 `
  -TailHours 24

Assert-TimeEqual ([datetimeoffset]$window.startInclusive) $first.AddHours(-6) 'delayed return: wrong event start.'
Assert-TimeEqual ([datetimeoffset]$window.endExclusive) $last.AddHours(24) 'delayed return: event end must be capped at lastForeign + 24 h.'

$routeAssets = @(
  (New-WindowAsset -Id 'route-primary-1' -Time $first -People @('PrimaryUser')),
  (New-WindowAsset -Id 'route-s1' -Time $first.AddMinutes(10)),
  (New-WindowAsset -Id 'route-primary-2' -Time $first.AddDays(1) -People @('PrimaryUser')),
  (New-WindowAsset -Id 'route-s2' -Time $first.AddDays(1).AddMinutes(10)),
  (New-WindowAsset -Id 'route-primary-3' -Time $last -People @('PrimaryUser')),
  (New-WindowAsset -Id 'route-s3' -Time $last.AddMinutes(-10))
)
$otherAssets = @(
  (New-WindowAsset -Id 'pre-departure' -Time $first.AddHours(-5) -HasGps $false),
  (New-WindowAsset -Id 'legitimate-tail' -Time $last.AddHours(16) -HasGps $false),
  (New-WindowAsset -Id 'outlier-1' -Time ([datetimeoffset]::Parse('2020-03-01T10:00:00Z')) -Country 'Outlierland' -City 'Outlier City' -Latitude 38.0 -Longitude 30.0 -IgnoredGps $true),
  (New-WindowAsset -Id 'outlier-2' -Time ([datetimeoffset]::Parse('2020-03-15T10:00:00Z')) -Country 'Outlierland' -City 'Outlier City' -Latitude 38.0 -Longitude 30.0 -IgnoredGps $true),
  (New-WindowAsset -Id 'outlier-3' -Time ([datetimeoffset]::Parse('2020-03-30T10:00:00Z')) -Country 'Outlierland' -City 'Outlier City' -Latitude 38.0 -Longitude 30.0 -IgnoredGps $true),
  (New-WindowAsset -Id 'unrelated-partner' -Time ([datetimeoffset]::Parse('2020-03-15T10:05:00Z')) -People @('Partner') -HasGps $false),
  (New-WindowAsset -Id 'far-home-return-1' -Time $farReturn -Country 'Exampleland' -City 'Example City' -Latitude 10.0000 -Longitude 20.0000),
  (New-WindowAsset -Id 'far-home-return-2' -Time $farReturn.AddHours(7) -Country 'Exampleland' -City 'Example City' -Latitude 10.0100 -Longitude 20.0100)
)
$allAssets = @($routeAssets + $otherAssets | Sort-Object _time)
$eventAssets = @(Select-InEventWindow -Assets $allAssets -Window $window)
Assert-AssetMembership `
  -Assets $eventAssets `
  -IncludedIds @('pre-departure','route-primary-1','route-primary-2','route-primary-3','legitimate-tail') `
  -ExcludedIds @('outlier-1','outlier-2','outlier-3','unrelated-partner','far-home-return-1','far-home-return-2') `
  -Scenario 'months-late return isolation'

$ignoredInEvent = @($eventAssets | Where-Object { [bool]$_.ignoredGps })
Assert-Equal $ignoredInEvent.Count 0 'months-late return isolation: repeated GPS outliers must not contaminate old event diagnostics.'

$strictAssets = @(
  $allAssets |
    Where-Object { $_._time -ge $first -and $_._time -le $last }
)
$participant = Get-ParticipantInference `
  -StrictIntervalAssets $strictAssets `
  -BroadIntervalAssets $eventAssets `
  -ForeignAssets $routeAssets `
  -HomeGpsAssets @() `
  -CoreNames @('PrimaryUser','Partner')
$partnerEvidence = $participant.participantEvidence |
  Where-Object { [string]$_.person -eq 'Partner' } |
  Select-Object -First 1
Assert-Equal ([int]$partnerEvidence.rawIntervalAssets) 0 'months-late return isolation: an unrelated Partner photo leaked into the participant broad interval.'
Assert-Equal ([string]$participant.participantType) 'individual' 'months-late return isolation: the old trip must remain individual.'
$results.Add([pscustomobject]@{ scenario = 'months-late return and repeated outlier isolation'; result = 'pass' })

# 2. A genuine confirmed return shortly after the last foreign point shortens
# the event, but remains included under the explicit half-open contract.
$shortFirst = [datetimeoffset]::Parse('2025-07-26T08:00:00Z')
$shortLast = [datetimeoffset]::Parse('2025-08-02T18:00:00Z')
$shortReturn = $shortLast.AddHours(8)
$shortWindow = Get-EventAssetWindow `
  -FirstForeign $shortFirst `
  -LastForeign $shortLast `
  -ConfirmedReturn $shortReturn `
  -LeadHours 6 `
  -TailHours 24
Assert-TimeEqual ([datetimeoffset]$shortWindow.endExclusive) $shortReturn.AddTicks(1) 'near return: confirmed return must shorten the event and remain inclusive.'

$shortAssets = @(
  (New-WindowAsset -Id 'short-last' -Time $shortLast),
  (New-WindowAsset -Id 'short-event-tail' -Time $shortLast.AddHours(4) -HasGps $false),
  (New-WindowAsset -Id 'short-return' -Time $shortReturn -Country 'Exampleland' -City 'Example City' -Latitude 10.0000 -Longitude 20.0000),
  (New-WindowAsset -Id 'after-short-return' -Time $shortReturn.AddMinutes(1) -HasGps $false)
)
$selected = @(Select-InEventWindow -Assets $shortAssets -Window $shortWindow)
Assert-AssetMembership -Assets $selected -IncludedIds @('short-last','short-event-tail','short-return') -ExcludedIds @('after-short-return') -Scenario 'near confirmed return'
$results.Add([pscustomobject]@{ scenario = 'near confirmed return remains in event'; result = 'pass' })

# 3. Without a confirmed return, retain a bounded 24-hour event tail. This
# matches the planner's current candidate window and preserves late uploads or
# return-day photos without creating an unbounded interval.
$noReturnWindow = Get-EventAssetWindow `
  -FirstForeign $shortFirst `
  -LastForeign $shortLast `
  -LeadHours 6 `
  -TailHours 24
Assert-TimeEqual ([datetimeoffset]$noReturnWindow.endExclusive) $shortLast.AddHours(24) 'no return: expected bounded 24-hour tail.'
$noReturnAssets = @(
  (New-WindowAsset -Id 'tail-20h' -Time $shortLast.AddHours(20) -HasGps $false),
  (New-WindowAsset -Id 'tail-before-24h' -Time $shortLast.AddHours(24).AddTicks(-1) -HasGps $false),
  (New-WindowAsset -Id 'tail-24h' -Time $shortLast.AddHours(24) -HasGps $false),
  (New-WindowAsset -Id 'tail-over' -Time $shortLast.AddHours(24).AddSeconds(1) -HasGps $false)
)
$selected = @(Select-InEventWindow -Assets $noReturnAssets -Window $noReturnWindow)
Assert-AssetMembership -Assets $selected -IncludedIds @('tail-20h','tail-before-24h') -ExcludedIds @('tail-24h','tail-over') -Scenario 'bounded no-return tail'
$results.Add([pscustomobject]@{ scenario = 'bounded tail without confirmed return'; result = 'pass' })

# 4. Optional neighbouring-cluster bounds prevent two close but distinct trips
# from sharing event/planner candidates even when their fixed buffers overlap.
$event1First = [datetimeoffset]::Parse('2025-09-01T08:00:00Z')
$event1Last = [datetimeoffset]::Parse('2025-09-03T18:00:00Z')
$event2First = [datetimeoffset]::Parse('2025-09-04T06:00:00Z')
$expectedMidpoint = $event1Last.AddHours(6)
$boundedWindow = Get-EventAssetWindow `
  -FirstForeign $event1First `
  -LastForeign $event1Last `
  -LeadHours 6 `
  -TailHours 24 `
  -NextForeignStart $event2First
Assert-TimeEqual ([datetimeoffset]$boundedWindow.endExclusive) $expectedMidpoint 'neighbour bound: old event must stop at the midpoint before the next event.'
$closeAssets = @(
  (New-WindowAsset -Id 'event1-tail' -Time $expectedMidpoint.AddMinutes(-1) -HasGps $false),
  (New-WindowAsset -Id 'event2-pre' -Time $expectedMidpoint -HasGps $false),
  (New-WindowAsset -Id 'event2-first' -Time $event2First)
)
$selected = @(Select-InEventWindow -Assets $closeAssets -Window $boundedWindow)
Assert-AssetMembership -Assets $selected -IncludedIds @('event1-tail') -ExcludedIds @('event2-pre','event2-first') -Scenario 'neighbouring event isolation'
$results.Add([pscustomobject]@{ scenario = 'neighbouring event upper bound'; result = 'pass' })

$results | Format-Table -AutoSize
'EVENT_WINDOW_ISOLATION_TESTS_OK'
