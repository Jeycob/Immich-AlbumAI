param(
  [string]$SourcePath = (Join-Path (Split-Path (Split-Path $PSScriptRoot -Parent) -Parent) 'scripts\Find-ImmichTrips.ps1')
)

$ErrorActionPreference = 'Stop'

if (-not (Test-Path -LiteralPath $SourcePath)) {
  throw "Missing production detector with GPS filtering: $SourcePath"
}

# Import function definitions only. Never execute the detector's API/export
# section from a regression test.
$source = Get-Content -LiteralPath $SourcePath -Raw -Encoding UTF8
$functionStart = $source.IndexOf('function Convert-ToTime')
$executionStart = $source.IndexOf("Write-Host 'Loading Immich metadata (read-only)...'")
if ($functionStart -lt 0 -or $executionStart -le $functionStart) {
  throw 'Could not safely extract functions from the production detector.'
}
Invoke-Expression $source.Substring($functionStart, $executionStart - $functionStart)

if ($null -eq (Get-Command Get-GpsRouteAssessment -ErrorAction SilentlyContinue)) {
  throw 'The production detector does not expose Get-GpsRouteAssessment.'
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
  trips = [pscustomobject]@{}
}
$script:homeGeoCenter = $null
$script:homeGeoRadiusKm = 12.0

function Assert-True {
  param([bool]$Condition, [string]$Message)
  if (-not $Condition) {
    throw $Message
  }
}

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
    [string]$Model = 'iPhone 15 Pro'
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
    ownerId = 'owner-primary'
    duplicateId = ''
    livePhotoVideoId = ''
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

function Copy-GpsAssetWithFileName {
  param(
    [Parameter(Mandatory = $true)][object]$Asset,
    [Parameter(Mandatory = $true)][string]$FileName
  )

  return [pscustomobject]@{
    id = [string]$Asset.id
    ownerId = [string]$Asset.ownerId
    duplicateId = [string]$Asset.duplicateId
    livePhotoVideoId = [string]$Asset.livePhotoVideoId
    checksum = [string]$Asset.checksum
    originalFileName = $FileName
    originalPath = "/upload/$FileName"
    fileCreatedAt = [string]$Asset.fileCreatedAt
    _time = [datetimeoffset]$Asset._time
    people = @($Asset.people)
    exifInfo = [pscustomobject]@{
      make = [string]$Asset.exifInfo.make
      model = [string]$Asset.exifInfo.model
      lensModel = [string]$Asset.exifInfo.lensModel
      modifyDate = [string]$Asset.exifInfo.modifyDate
      dateTimeOriginal = [string]$Asset.exifInfo.dateTimeOriginal
      latitude = [double]$Asset.exifInfo.latitude
      longitude = [double]$Asset.exifInfo.longitude
      country = [string]$Asset.exifInfo.country
      city = [string]$Asset.exifInfo.city
    }
  }
}

function Get-VariantFileName {
  param(
    [Parameter(Mandatory = $true)][string]$Profile,
    [Parameter(Mandatory = $true)][int]$Index,
    [Parameter(Mandatory = $true)][string]$AssetId,
    [string[]]$FocusIds = @()
  )

  $effectiveProfile = $Profile
  if ($Profile -eq 'focus-messaging') {
    $effectiveProfile = if ($AssetId -in $FocusIds) { 'messaging' } else { 'neutral' }
  } elseif ($Profile -eq 'anchors-messaging') {
    $effectiveProfile = if ($AssetId -in $FocusIds) { 'neutral' } else { 'messaging' }
  } elseif ($Profile -eq 'mixed') {
    $effectiveProfile = @('camera','neutral','messaging','uuid','screenshot')[$Index % 5]
  }

  switch ($effectiveProfile) {
    'camera' { return ('camera-{0:D6}.jpg' -f $Index) }
    'neutral' { return ('renamed holiday asset {0}.jpg' -f $Index) }
    'messaging' { return ('message-export-{0:D6}.jpg' -f $Index) }
    'uuid' { return ('identifier-{0:D12}.jpg' -f $Index) }
    'screenshot' { return ('screen-capture-{0:D4}.png' -f $Index) }
    default { throw "Unknown rename profile: $Profile" }
  }
}

function Get-RenamedAssets {
  param(
    [Parameter(Mandatory = $true)][object[]]$Assets,
    [Parameter(Mandatory = $true)][string]$Profile,
    [string[]]$FocusIds = @()
  )

  $renamed = [Collections.Generic.List[object]]::new()
  for ($index = 0; $index -lt $Assets.Count; $index++) {
    $asset = $Assets[$index]
    $name = Get-VariantFileName `
      -Profile $Profile `
      -Index ($index + 1) `
      -AssetId ([string]$asset.id) `
      -FocusIds $FocusIds
    $renamed.Add((Copy-GpsAssetWithFileName -Asset $asset -FileName $name))
  }
  return @($renamed)
}

function Get-DecisionMap {
  param([Parameter(Mandatory = $true)][object[]]$Assets)

  $rows = @(Get-GpsRouteAssessment -GpsAssets $Assets)
  if ($rows.Count -ne $Assets.Count) {
    throw "GPS assessment returned $($rows.Count) rows for $($Assets.Count) assets."
  }
  $map = @{}
  foreach ($row in $rows) {
    $map[[string]$row.assetId] = [string]$row.decision
  }
  return $map
}

function Assert-DecisionReason {
  param(
    [Parameter(Mandatory = $true)][object[]]$Assets,
    [Parameter(Mandatory = $true)][string]$AssetId,
    [Parameter(Mandatory = $true)][string]$Decision,
    [Parameter(Mandatory = $true)][string]$Reason,
    [Parameter(Mandatory = $true)][string]$Scenario
  )

  $rows = @(Get-GpsRouteAssessment -GpsAssets $Assets)
  $row = $rows |
    Where-Object { [string]$_.assetId -eq $AssetId } |
    Select-Object -First 1
  Assert-True ($null -ne $row) "${Scenario}: missing assessment row for '$AssetId'."
  Assert-True `
    ([string]$row.decision -eq $Decision) `
    "${Scenario}: expected '$AssetId' decision '$Decision', got '$($row.decision)'."
  Assert-True `
    ([string]$row.reason -eq $Reason) `
    "${Scenario}: expected '$AssetId' reason '$Reason', got '$($row.reason)'."
}

function Assert-FilenameInvariantScenario {
  param(
    [Parameter(Mandatory = $true)][string]$Scenario,
    [Parameter(Mandatory = $true)][object[]]$Assets,
    [string[]]$OutlierIds = @(),
    [string[]]$AmbiguousIds = @(),
    [string[]]$KeepIds = @(),
    [string[]]$FocusIds = @()
  )

  $profiles = @(
    'camera',
    'neutral',
    'messaging',
    'uuid',
    'screenshot',
    'mixed',
    'focus-messaging',
    'anchors-messaging'
  )
  $problems = [Collections.Generic.List[string]]::new()
  $baseline = $null

  foreach ($profile in $profiles) {
    $variantAssets = @(
      Get-RenamedAssets -Assets $Assets -Profile $profile -FocusIds $FocusIds
    )
    $decisions = Get-DecisionMap -Assets $variantAssets
    if ($null -eq $baseline) {
      $baseline = $decisions
    }

    foreach ($asset in $Assets) {
      $id = [string]$asset.id
      if ([string]$decisions[$id] -ne [string]$baseline[$id]) {
        $problems.Add(
          "profile '$profile' changed '$id' from '$($baseline[$id])' to '$($decisions[$id])'"
        )
      }
    }
    foreach ($id in $OutlierIds) {
      if ([string]$decisions[$id] -ne 'outlier') {
        $problems.Add("profile '$profile' expected '$id' = outlier, got '$($decisions[$id])'")
      }
    }
    foreach ($id in $AmbiguousIds) {
      if ([string]$decisions[$id] -ne 'ambiguous') {
        $problems.Add("profile '$profile' expected '$id' = ambiguous, got '$($decisions[$id])'")
      }
    }
    foreach ($id in $KeepIds) {
      if ([string]$decisions[$id] -ne 'keep') {
        $problems.Add("profile '$profile' expected '$id' = keep, got '$($decisions[$id])'")
      }
    }
  }

  if ($problems.Count -gt 0) {
    throw "${Scenario}:`n - $($problems -join "`n - ")"
  }
}

function Get-ReachableOriginalFileNameReads {
  param(
    [Parameter(Mandatory = $true)][string]$ScriptSource,
    [string]$EntryFunction = 'Get-GpsRouteAssessment'
  )

  $tokens = $null
  $parseErrors = $null
  $ast = [Management.Automation.Language.Parser]::ParseInput(
    $ScriptSource,
    [ref]$tokens,
    [ref]$parseErrors
  )
  if ($parseErrors.Count -gt 0) {
    throw "The production detector cannot be parsed: $($parseErrors[0].Message)"
  }

  $functionMap = @{}
  $functions = @(
    $ast.FindAll(
      { param($node) $node -is [Management.Automation.Language.FunctionDefinitionAst] },
      $true
    )
  )
  foreach ($function in $functions) {
    $functionMap[[string]$function.Name] = $function
  }
  if (-not $functionMap.ContainsKey($EntryFunction)) {
    throw "The production detector does not contain function $EntryFunction."
  }

  $visited = [Collections.Generic.HashSet[string]]::new(
    [StringComparer]::OrdinalIgnoreCase
  )
  $pending = [Collections.Generic.Stack[string]]::new()
  $pending.Push($EntryFunction)
  $reads = [Collections.Generic.List[object]]::new()

  while ($pending.Count -gt 0) {
    $functionName = $pending.Pop()
    if (-not $visited.Add($functionName)) {
      continue
    }
    $function = $functionMap[$functionName]

    $memberReads = @(
      $function.Body.FindAll(
        {
          param($node)
          $node -is [Management.Automation.Language.MemberExpressionAst] -and
          [string]$node.Member.Value -ieq 'originalFileName'
        },
        $true
      )
    )
    foreach ($read in $memberReads) {
      $reads.Add([pscustomobject]@{
        function = $functionName
        line = $read.Extent.StartLineNumber
        text = $read.Extent.Text
      })
    }

    $commands = @(
      $function.Body.FindAll(
        { param($node) $node -is [Management.Automation.Language.CommandAst] },
        $true
      )
    )
    foreach ($command in $commands) {
      $calledName = [string]$command.GetCommandName()
      if (
        -not [string]::IsNullOrWhiteSpace($calledName) -and
        $functionMap.ContainsKey($calledName) -and
        -not $visited.Contains($calledName)
      ) {
        $pending.Push($calledName)
      }
    }
  }

  return @($reads)
}

$results = [Collections.Generic.List[object]]::new()
$failures = [Collections.Generic.List[string]]::new()

function Invoke-RegressionCase {
  param(
    [Parameter(Mandatory = $true)][string]$Name,
    [Parameter(Mandatory = $true)][scriptblock]$Body
  )

  try {
    & $Body
    $results.Add([pscustomobject]@{ scenario = $Name; result = 'pass' })
  } catch {
    $results.Add([pscustomobject]@{ scenario = $Name; result = 'FAIL' })
    $failures.Add("${Name}: $($_.Exception.Message)")
  }
}

# Static contract: GPS geometry may expose a filename for diagnostics, but its
# decision call graph must never read originalFileName. A filesystem rename is
# not evidence that latitude/longitude became more or less trustworthy.
Invoke-RegressionCase -Name 'static GPS decision call graph ignores originalFileName' -Body {
  $reads = @(Get-ReachableOriginalFileNameReads -ScriptSource $source)
  if ($reads.Count -gt 0) {
    $details = @(
      $reads |
        ForEach-Object { "$($_.function):$($_.line) $($_.text)" }
    )
    throw "reachable filename reads:`n - $($details -join "`n - ")"
  }
}

# Route clustering may consume only explicit keep decisions. Both outlier and
# ambiguous observations remain available as untouched album assets and audit
# rows, but neither may become home/foreign route geometry.
Invoke-RegressionCase -Name 'route geometry consumes keep decisions only' -Body {
  $assessmentIndex = $source.IndexOf('$gpsRouteAssessment = @()')
  $routeAssetsIndex = $source.IndexOf('$gpsRouteAssets = @(', $assessmentIndex)
  $routeSectionEnd = $source.IndexOf('# Only GPS route evidence', $routeAssetsIndex)
  if ($assessmentIndex -lt 0 -or $routeAssetsIndex -lt 0 -or $routeSectionEnd -le $routeAssetsIndex) {
    throw 'cannot locate production GPS decision-to-route selection section.'
  }
  $selectionSection = $source.Substring(
    $assessmentIndex,
    $routeSectionEnd - $assessmentIndex
  )
  $routeBlockEnd = $source.IndexOf("`n)", $routeAssetsIndex)
  if ($routeBlockEnd -lt 0 -or $routeBlockEnd -ge $routeSectionEnd) {
    throw 'cannot isolate gpsRouteAssets selection block.'
  }
  $routeBlock = $source.Substring(
    $routeAssetsIndex,
    $routeBlockEnd - $routeAssetsIndex
  )

  $explicitKeepBranch = (
    [regex]::IsMatch($selectionSection, "(?is)decision\s+-eq\s+'keep'") -or
    [regex]::IsMatch(
      $selectionSection,
      "(?is)switch\s*\([^)]*row\.decision[^)]*\)\s*\{.*?'keep'\s*\{"
    )
  )
  Assert-True `
    $explicitKeepBranch `
    'production does not build route geometry from an explicit keep decision.'
  Assert-True `
    ([regex]::IsMatch($routeBlock, '(?is)Where-Object\s*\{[^}]*\.Contains\(')) `
    'gpsRouteAssets is not selected positively from the explicit keep set.'
  Assert-True `
    (-not [regex]::IsMatch($routeBlock, '(?is)Where-Object\s*\{\s*-not\s+')) `
    'gpsRouteAssets uses a negative exclusion; ambiguous would leak into route geometry.'
}

# Immich validates enum values case-sensitively.  The live API accepts only
# `asc`/`desc`; uppercase values fail before the read-only metadata scan starts.
Invoke-RegressionCase -Name 'Immich metadata order uses lowercase API enum' -Body {
  Assert-True `
    ([regex]::IsMatch($source, "(?m)^\s*order\s*=\s*'asc'\s*$")) `
    'production metadata search must send order=asc exactly.'
}

# Moderate-speed dogleg: a point roughly 600 km away from a dense route is
# suspicious, but neither leg exceeds the hard impossible-
# speed threshold. Geometry alone therefore marks it ambiguous, never outlier.
$ravennaAssets = @(
  (New-GpsAsset -Id 'rav-route-1' -Time '2022-06-07T08:00:00Z' -Latitude 39.3211 -Longitude 9.1267 -Country 'Destinationland' -City 'Route City'),
  (New-GpsAsset -Id 'rav-route-2' -Time '2022-06-07T08:30:00Z' -Latitude 39.3250 -Longitude 9.1300 -Country 'Destinationland' -City 'Route City'),
  (New-GpsAsset -Id 'rav-route-3' -Time '2022-06-07T09:00:00Z' -Latitude 39.3300 -Longitude 9.1400 -Country 'Destinationland' -City 'Route City'),
  (New-GpsAsset -Id 'rav-detour' -Time '2022-06-07T11:00:00Z' -Latitude 44.4184 -Longitude 12.2035 -Country 'Destinationland' -City 'Detour City'),
  (New-GpsAsset -Id 'rav-route-4' -Time '2022-06-07T13:00:00Z' -Latitude 39.3310 -Longitude 9.1410 -Country 'Destinationland' -City 'Route City'),
  (New-GpsAsset -Id 'rav-route-5' -Time '2022-06-07T13:30:00Z' -Latitude 39.3350 -Longitude 9.1450 -Country 'Destinationland' -City 'Route City'),
  (New-GpsAsset -Id 'rav-route-6' -Time '2022-06-07T14:00:00Z' -Latitude 39.3400 -Longitude 9.1500 -Country 'Destinationland' -City 'Route City')
)
Invoke-RegressionCase -Name 'moderate-speed detour rename invariance' -Body {
  Assert-FilenameInvariantScenario `
    -Scenario 'moderate-speed detour' `
    -Assets $ravennaAssets `
    -AmbiguousIds @('rav-detour') `
    -KeepIds @('rav-route-1','rav-route-2','rav-route-3','rav-route-4','rav-route-5','rav-route-6') `
    -FocusIds @('rav-detour')
  Assert-DecisionReason `
    -Assets $ravennaAssets `
    -AssetId 'rav-detour' `
    -Decision 'ambiguous' `
    -Reason 'episode-two-sided-coherent-route-detour' `
    -Scenario 'moderate-speed detour'
}

# The converse must remain safe: a real same-day A -> X -> A journey has
# multiple independent moments at X. Persistence at the remote destination is
# stronger evidence than the superficial round-trip geometry.
$sameDayRoundtripAssets = @(
  (New-GpsAsset -Id 'rt-route-1' -Time '2022-06-08T06:00:00Z' -Latitude 39.3211 -Longitude 9.1267 -Country 'Destinationland' -City 'Route City'),
  (New-GpsAsset -Id 'rt-route-2' -Time '2022-06-08T06:30:00Z' -Latitude 39.3250 -Longitude 9.1300 -Country 'Destinationland' -City 'Route City'),
  (New-GpsAsset -Id 'rt-detour-1' -Time '2022-06-08T09:30:00Z' -Latitude 44.4184 -Longitude 12.2035 -Country 'Destinationland' -City 'Detour City'),
  (New-GpsAsset -Id 'rt-detour-2' -Time '2022-06-08T10:00:00Z' -Latitude 44.4200 -Longitude 12.2050 -Country 'Destinationland' -City 'Detour City'),
  (New-GpsAsset -Id 'rt-detour-3' -Time '2022-06-08T11:00:00Z' -Latitude 44.4250 -Longitude 12.2100 -Country 'Destinationland' -City 'Detour City'),
  (New-GpsAsset -Id 'rt-route-3' -Time '2022-06-08T14:00:00Z' -Latitude 39.3310 -Longitude 9.1410 -Country 'Destinationland' -City 'Route City'),
  (New-GpsAsset -Id 'rt-route-4' -Time '2022-06-08T14:30:00Z' -Latitude 39.3350 -Longitude 9.1450 -Country 'Destinationland' -City 'Route City')
)
Invoke-RegressionCase -Name 'same-day remote roundtrip rename invariance' -Body {
  Assert-FilenameInvariantScenario `
    -Scenario 'same-day Route City Detour City Route City roundtrip' `
    -Assets $sameDayRoundtripAssets `
    -KeepIds @(
      'rt-route-1','rt-route-2',
      'rt-detour-1','rt-detour-2','rt-detour-3',
      'rt-route-3','rt-route-4'
    ) `
    -FocusIds @('rt-detour-1','rt-detour-2','rt-detour-3')
  Assert-DecisionReason `
    -Assets $sameDayRoundtripAssets `
    -AssetId 'rt-detour-2' `
    -Decision 'keep' `
    -Reason 'coherent-multi-moment-destination' `
    -Scenario 'same-day persistent remote roundtrip'
}

# A single remote observation on a physically possible same-day return journey
# is ambiguous, not proven bad data. At roughly 220 km/h on each leg it must be
# kept conservatively under every filename spelling. This guards against
# treating all tight A -> X -> A geometry as a GPS fault.
$singlePointRoundtripAssets = @(
  (New-GpsAsset -Id 'spr-paris-1' -Time '2025-05-01T06:00:00Z' -Latitude 48.8566 -Longitude 2.3522 -Country 'France' -City 'Paris'),
  (New-GpsAsset -Id 'spr-paris-2' -Time '2025-05-01T06:30:00Z' -Latitude 48.8570 -Longitude 2.3530 -Country 'France' -City 'Paris'),
  (New-GpsAsset -Id 'spr-paris-3' -Time '2025-05-01T07:00:00Z' -Latitude 48.8580 -Longitude 2.3540 -Country 'France' -City 'Paris'),
  (New-GpsAsset -Id 'spr-rome' -Time '2025-05-01T12:00:00Z' -Latitude 41.9028 -Longitude 12.4964 -Country 'Italy' -City 'Rome'),
  (New-GpsAsset -Id 'spr-paris-4' -Time '2025-05-01T17:00:00Z' -Latitude 48.8590 -Longitude 2.3550 -Country 'France' -City 'Paris'),
  (New-GpsAsset -Id 'spr-paris-5' -Time '2025-05-01T17:30:00Z' -Latitude 48.8600 -Longitude 2.3560 -Country 'France' -City 'Paris'),
  (New-GpsAsset -Id 'spr-paris-6' -Time '2025-05-01T18:00:00Z' -Latitude 48.8610 -Longitude 2.3570 -Country 'France' -City 'Paris')
)
Invoke-RegressionCase -Name 'single-point plausible same-day roundtrip' -Body {
  Assert-FilenameInvariantScenario `
    -Scenario 'single-point plausible Paris Rome Paris roundtrip' `
    -Assets $singlePointRoundtripAssets `
    -AmbiguousIds @('spr-rome') `
    -KeepIds @('spr-paris-1','spr-paris-2','spr-paris-3','spr-paris-4','spr-paris-5','spr-paris-6') `
    -FocusIds @('spr-rome')
  Assert-DecisionReason `
    -Assets $singlePointRoundtripAssets `
    -AssetId 'spr-rome' `
    -Decision 'ambiguous' `
    -Reason 'episode-two-sided-coherent-route-detour' `
    -Scenario 'single-point plausible Paris Rome Paris roundtrip'
}

# Three camera-tagged files a few seconds apart are still one suspicious GPS
# moment. Their moderate-speed geometry is ambiguous rather than proven bad;
# make/model and shutter count must not self-promote the burst to keep.
$cameraBurstAssets = @(
  (New-GpsAsset -Id 'cam-route-1' -Time '2022-06-09T08:00:00Z' -Latitude 39.3211 -Longitude 9.1267 -Country 'Destinationland' -City 'Route City'),
  (New-GpsAsset -Id 'cam-route-2' -Time '2022-06-09T08:30:00Z' -Latitude 39.3250 -Longitude 9.1300 -Country 'Destinationland' -City 'Route City'),
  (New-GpsAsset -Id 'cam-route-3' -Time '2022-06-09T09:00:00Z' -Latitude 39.3300 -Longitude 9.1400 -Country 'Destinationland' -City 'Route City'),
  (New-GpsAsset -Id 'cam-detour-1' -Time '2022-06-09T11:00:00Z' -Latitude 44.4184 -Longitude 12.2035 -Country 'Destinationland' -City 'Detour City'),
  (New-GpsAsset -Id 'cam-detour-2' -Time '2022-06-09T11:00:20Z' -Latitude 44.4185 -Longitude 12.2036 -Country 'Destinationland' -City 'Detour City'),
  (New-GpsAsset -Id 'cam-detour-3' -Time '2022-06-09T11:00:40Z' -Latitude 44.4186 -Longitude 12.2037 -Country 'Destinationland' -City 'Detour City'),
  (New-GpsAsset -Id 'cam-route-4' -Time '2022-06-09T13:00:00Z' -Latitude 39.3310 -Longitude 9.1410 -Country 'Destinationland' -City 'Route City'),
  (New-GpsAsset -Id 'cam-route-5' -Time '2022-06-09T13:30:00Z' -Latitude 39.3350 -Longitude 9.1450 -Country 'Destinationland' -City 'Route City'),
  (New-GpsAsset -Id 'cam-route-6' -Time '2022-06-09T14:00:00Z' -Latitude 39.3400 -Longitude 9.1500 -Country 'Destinationland' -City 'Route City')
)
Invoke-RegressionCase -Name 'camera-tagged moderate burst rename invariance' -Body {
  Assert-FilenameInvariantScenario `
    -Scenario 'camera-tagged moderate detour burst' `
    -Assets $cameraBurstAssets `
    -AmbiguousIds @('cam-detour-1','cam-detour-2','cam-detour-3') `
    -KeepIds @('cam-route-1','cam-route-2','cam-route-3','cam-route-4','cam-route-5','cam-route-6') `
    -FocusIds @('cam-detour-1','cam-detour-2','cam-detour-3')
  foreach ($id in 'cam-detour-1','cam-detour-2','cam-detour-3') {
    Assert-DecisionReason `
      -Assets $cameraBurstAssets `
      -AssetId $id `
      -Decision 'ambiguous' `
      -Reason 'episode-two-sided-coherent-route-detour' `
      -Scenario 'camera-tagged moderate detour burst'
  }
}

# Two files 16 minutes apart are still a short suspicious burst. The current
# independent-moment threshold is 15 minutes, so this boundary case verifies
# that camera EXIF plus a barely-separated pair cannot self-certify a remote
# destination against a dense surrounding route.
$sixteenMinuteBurstAssets = @(
  (New-GpsAsset -Id 'b16-es-1' -Time '2016-09-08T10:00:00Z' -Latitude 43.2630 -Longitude -2.9350 -Country 'Spain' -City 'Bilbao'),
  (New-GpsAsset -Id 'b16-es-2' -Time '2016-09-08T10:20:00Z' -Latitude 43.2670 -Longitude -2.9290 -Country 'Spain' -City 'Bilbao'),
  (New-GpsAsset -Id 'b16-kals-1' -Time '2016-09-08T10:45:00Z' -Latitude 47.0020 -Longitude 12.6450 -Country 'Austria' -City 'Kals'),
  (New-GpsAsset -Id 'b16-kals-2' -Time '2016-09-08T11:01:00Z' -Latitude 47.0030 -Longitude 12.6460 -Country 'Austria' -City 'Kals'),
  (New-GpsAsset -Id 'b16-es-3' -Time '2016-09-08T11:25:00Z' -Latitude 43.2700 -Longitude -2.9300 -Country 'Spain' -City 'Bilbao'),
  (New-GpsAsset -Id 'b16-es-4' -Time '2016-09-08T12:00:00Z' -Latitude 43.3100 -Longitude -2.8800 -Country 'Spain' -City 'Bilbao')
)
Invoke-RegressionCase -Name 'camera-tagged 16-minute false burst' -Body {
  Assert-FilenameInvariantScenario `
    -Scenario 'camera-tagged 16-minute Kals false burst' `
    -Assets $sixteenMinuteBurstAssets `
    -OutlierIds @('b16-kals-1','b16-kals-2') `
    -KeepIds @('b16-es-1','b16-es-2','b16-es-3','b16-es-4') `
    -FocusIds @('b16-kals-1','b16-kals-2')
  foreach ($id in 'b16-kals-1','b16-kals-2') {
    Assert-DecisionReason `
      -Assets $sixteenMinuteBurstAssets `
      -AssetId $id `
      -Decision 'outlier' `
      -Reason 'episode-two-sided-impossible-teleport' `
      -Scenario 'camera-tagged 16-minute Kals false burst'
  }
}

# Impossible two-sided teleport: filename changes must neither rescue the bad
# Kals point nor destroy the surrounding coherent Bilbao route.
$teleportAssets = @(
  (New-GpsAsset -Id 'tel-es-1' -Time '2016-09-08T10:00:00Z' -Latitude 43.2630 -Longitude -2.9350 -Country 'Spain' -City 'Bilbao'),
  (New-GpsAsset -Id 'tel-es-2' -Time '2016-09-08T10:20:00Z' -Latitude 43.2670 -Longitude -2.9290 -Country 'Spain' -City 'Bilbao'),
  (New-GpsAsset -Id 'tel-kals' -Time '2016-09-08T10:45:00Z' -Latitude 47.0020 -Longitude 12.6450 -Country 'Austria' -City 'Kals am Grossglockner'),
  (New-GpsAsset -Id 'tel-es-3' -Time '2016-09-08T11:10:00Z' -Latitude 43.2700 -Longitude -2.9300 -Country 'Spain' -City 'Bilbao'),
  (New-GpsAsset -Id 'tel-es-4' -Time '2016-09-08T12:00:00Z' -Latitude 43.3100 -Longitude -2.8800 -Country 'Spain' -City 'Bilbao')
)
Invoke-RegressionCase -Name 'impossible teleport rename invariance' -Body {
  Assert-FilenameInvariantScenario `
    -Scenario 'impossible Kals teleport' `
    -Assets $teleportAssets `
    -OutlierIds @('tel-kals') `
    -KeepIds @('tel-es-1','tel-es-2','tel-es-3','tel-es-4') `
    -FocusIds @('tel-kals')
  Assert-DecisionReason `
    -Assets $teleportAssets `
    -AssetId 'tel-kals' `
    -Decision 'outlier' `
    -Reason 'episode-two-sided-impossible-teleport' `
    -Scenario 'impossible Kals teleport'
}

# Renaming one legitimate anchor must not erase the third independent route
# moment and thereby rescue the teleport. This is deliberately placed exactly
# on the configured three-moment dominance threshold.
$anchorThresholdAssets = @(
  (New-GpsAsset -Id 'anchor-es-1' -Time '2016-09-08T10:00:00Z' -Latitude 43.2630 -Longitude -2.9350 -Country 'Spain' -City 'Bilbao'),
  (New-GpsAsset -Id 'anchor-es-2' -Time '2016-09-08T10:20:00Z' -Latitude 43.2670 -Longitude -2.9290 -Country 'Spain' -City 'Bilbao'),
  (New-GpsAsset -Id 'anchor-kals' -Time '2016-09-08T10:45:00Z' -Latitude 47.0020 -Longitude 12.6450 -Country 'Austria' -City 'Kals am Grossglockner'),
  (New-GpsAsset -Id 'anchor-es-3' -Time '2016-09-08T11:10:00Z' -Latitude 43.2700 -Longitude -2.9300 -Country 'Spain' -City 'Bilbao')
)
Invoke-RegressionCase -Name 'single dominant-anchor rename invariance' -Body {
  Assert-FilenameInvariantScenario `
    -Scenario 'single dominant anchor renamed at threshold' `
    -Assets $anchorThresholdAssets `
    -OutlierIds @('anchor-kals') `
    -KeepIds @('anchor-es-1','anchor-es-2','anchor-es-3') `
    -FocusIds @('anchor-es-2')
}

# Physically plausible Paris -> Transit City -> Madrid flight/layover. Renaming
# the layover as a message export, screen capture, identifier, or camera output
# must never turn it into
# a GPS error; its surrounding route is not a tight local corridor.
$layoverAssets = @(
  (New-GpsAsset -Id 'fly-fr-1' -Time '2025-04-10T06:00:00Z' -Latitude 48.8566 -Longitude 2.3522 -Country 'France' -City 'Paris'),
  (New-GpsAsset -Id 'fly-fr-2' -Time '2025-04-10T06:20:00Z' -Latitude 49.0097 -Longitude 2.5479 -Country 'France' -City 'Paris CDG'),
  (New-GpsAsset -Id 'fly-transit' -Time '2025-04-10T10:10:00Z' -Latitude 41.2753 -Longitude 28.7519 -Country 'Transitland' -City 'Transit City'),
  (New-GpsAsset -Id 'fly-es-1' -Time '2025-04-10T14:00:00Z' -Latitude 40.4983 -Longitude -3.5676 -Country 'Spain' -City 'Madrid'),
  (New-GpsAsset -Id 'fly-es-2' -Time '2025-04-10T14:30:00Z' -Latitude 40.4168 -Longitude -3.7038 -Country 'Spain' -City 'Madrid'),
  (New-GpsAsset -Id 'fly-es-3' -Time '2025-04-10T15:30:00Z' -Latitude 40.4200 -Longitude -3.7000 -Country 'Spain' -City 'Madrid')
)
Invoke-RegressionCase -Name 'valid flight and layover rename invariance' -Body {
  Assert-FilenameInvariantScenario `
    -Scenario 'valid Paris Transit City Madrid flight' `
    -Assets $layoverAssets `
    -KeepIds @('fly-fr-1','fly-fr-2','fly-transit','fly-es-1','fly-es-2','fly-es-3') `
    -FocusIds @('fly-transit')
}

# Received/unknown-source shape: lack of camera EXIF is stable metadata, while
# message-export/identifier/camera filenames are not. A local unknown file
# stays on route and a remote teleport stays excluded under every profile.
$unknownAssets = @(
  (New-GpsAsset -Id 'unk-route-1' -Time '2022-06-07T08:00:00Z' -Latitude 39.3211 -Longitude 9.1267 -Country 'Destinationland' -City 'Route City'),
  (New-GpsAsset -Id 'unk-route-2' -Time '2022-06-07T09:00:00Z' -Latitude 39.3220 -Longitude 9.1270 -Country 'Destinationland' -City 'Route City'),
  (New-GpsAsset -Id 'unk-local' -Time '2022-06-07T09:15:00Z' -Latitude 39.3211 -Longitude 9.1267 -Country 'Destinationland' -City 'Route City' -Make '' -Model ''),
  (New-GpsAsset -Id 'unk-remote' -Time '2022-06-07T09:30:00Z' -Latitude 40.7128 -Longitude -74.0060 -Country 'Remoteland' -City 'Remote City' -Make '' -Model ''),
  (New-GpsAsset -Id 'unk-route-3' -Time '2022-06-07T10:00:00Z' -Latitude 39.3250 -Longitude 9.1300 -Country 'Destinationland' -City 'Route City'),
  (New-GpsAsset -Id 'unk-route-4' -Time '2022-06-07T11:00:00Z' -Latitude 39.3300 -Longitude 9.1400 -Country 'Destinationland' -City 'Route City')
)
Invoke-RegressionCase -Name 'received and unknown-source rename invariance' -Body {
  Assert-FilenameInvariantScenario `
    -Scenario 'received and unknown-source route evidence' `
    -Assets $unknownAssets `
    -OutlierIds @('unk-remote') `
    -KeepIds @('unk-route-1','unk-route-2','unk-local','unk-route-3','unk-route-4') `
    -FocusIds @('unk-local','unk-remote')
}

$results | Format-Table -AutoSize
if ($failures.Count -gt 0) {
  throw "GPS_FILENAME_INVARIANCE_TESTS_FAILED ($($failures.Count)):`n - $($failures -join "`n - ")"
}

'GPS_FILENAME_INVARIANCE_TESTS_OK'
