param(
  [ValidateRange(1, 10000)]
  [int]$PageSize = 1000,

  [switch]$IncludeCurrentMonth,

  [string]$Workspace = (Join-Path $env:USERPROFILE 'Immich-AlbumAI-data'),

  [string]$AssetSnapshotPath,

  [string]$BaseUrl = $env:IMMICH_API_URL,

  [string]$ConfigPath,

  [string]$FamilyGroupsPath,

  [string]$ApiKeyPath,

  [string]$TripReportPath,

  [string]$SuppressedMonthsPath
)

$ErrorActionPreference = 'Stop'

$workDir = [IO.Path]::GetFullPath($Workspace)
$useAssetSnapshot = -not [string]::IsNullOrWhiteSpace($AssetSnapshotPath)
$baseUrl = ([string]$BaseUrl).TrimEnd('/')
if (-not $useAssetSnapshot -and [string]::IsNullOrWhiteSpace($baseUrl)) {
  throw 'Set -BaseUrl or the IMMICH_API_URL environment variable (for example, http://immich.local:2283/api).'
}
if ([string]::IsNullOrWhiteSpace($ConfigPath)) { $ConfigPath = Join-Path $workDir 'event-engine.json' }
if ([string]::IsNullOrWhiteSpace($FamilyGroupsPath)) { $FamilyGroupsPath = Join-Path $workDir 'family-groups.json' }
if ([string]::IsNullOrWhiteSpace($ApiKeyPath)) { $ApiKeyPath = Join-Path $workDir 'immich-api-key.txt' }
if ([string]::IsNullOrWhiteSpace($TripReportPath)) { $TripReportPath = Join-Path $workDir 'trip-report.json' }
if ([string]::IsNullOrWhiteSpace($SuppressedMonthsPath)) { $SuppressedMonthsPath = Join-Path $workDir 'suppressed-months.txt' }
$configPath = [IO.Path]::GetFullPath($ConfigPath)
$groupsPath = [IO.Path]::GetFullPath($FamilyGroupsPath)
$keyPath = [IO.Path]::GetFullPath($ApiKeyPath)
$tripReportPath = [IO.Path]::GetFullPath($TripReportPath)
$suppressedMonthsPath = [IO.Path]::GetFullPath($SuppressedMonthsPath)
$snapshotPath = $null
if ($useAssetSnapshot) {
  $snapshotPath = [IO.Path]::GetFullPath($AssetSnapshotPath)
}

foreach ($requiredPath in @(
  $configPath,
  $groupsPath,
  $tripReportPath,
  $suppressedMonthsPath,
  $snapshotPath
)) {
  if ([string]::IsNullOrWhiteSpace([string]$requiredPath)) {
    continue
  }
  if (-not (Test-Path -LiteralPath $requiredPath)) {
    throw "Missing file: $requiredPath"
  }
}

$config = Get-Content -LiteralPath $configPath -Raw | ConvertFrom-Json
$groups = Get-Content -LiteralPath $groupsPath -Raw | ConvertFrom-Json
$parsedEvents = Get-Content -LiteralPath $tripReportPath -Raw | ConvertFrom-Json
$eventList = [Collections.Generic.List[object]]::new()
foreach ($parsedEvent in $parsedEvents) {
  $eventList.Add($parsedEvent)
}
$events = @($eventList)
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

$script:coreNames = [Collections.Generic.HashSet[string]]::new(
  [StringComparer]::OrdinalIgnoreCase
)
$script:coreNameByIdentity = [Collections.Generic.Dictionary[string, string]]::new(
  [StringComparer]::OrdinalIgnoreCase
)
foreach ($name in @($groups.coreFamily)) {
  if (-not [string]::IsNullOrWhiteSpace([string]$name)) {
    $cleanName = ([string]$name).Trim()
    if ($script:coreNames.Add($cleanName)) {
      $script:coreNameByIdentity[$cleanName] = $cleanName
    }
  }
}

$suppressedMonths = [Collections.Generic.HashSet[string]]::new(
  [StringComparer]::OrdinalIgnoreCase
)
foreach ($month in @(Get-Content -LiteralPath $suppressedMonthsPath)) {
  $trimmedMonth = ([string]$month).Trim()
  if (-not [string]::IsNullOrWhiteSpace($trimmedMonth)) {
    [void]$suppressedMonths.Add($trimmedMonth)
  }
}

function Convert-ToAssetTime {
  param([Parameter(Mandatory = $true)][object]$Asset)

  $value = [string]$Asset.localDateTime
  if ([string]::IsNullOrWhiteSpace($value)) {
    $value = [string]$Asset.fileCreatedAt
  }

  return [datetimeoffset]::Parse(
    $value,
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

function Convert-ToReportTime {
  param(
    [Parameter(Mandatory = $true)][object]$Value,
    [Parameter(Mandatory = $true)][string]$EventId,
    [Parameter(Mandatory = $true)][string]$FieldName
  )

  if ($Value -is [datetimeoffset]) {
    return [datetimeoffset]$Value
  }

  if ($Value -is [datetime]) {
    return [datetimeoffset]$Value
  }

  foreach ($propertyName in @('DateTime', 'UtcDateTime', 'Value')) {
    if ($null -ne $Value.PSObject.Properties[$propertyName]) {
      return Convert-ToReportTime `
        -Value $Value.$propertyName `
        -EventId $EventId `
        -FieldName $FieldName
    }
  }

  $text = ([string]$Value).Trim().Trim('"')
  $parsed = [datetimeoffset]::MinValue
  $parsedOk = [datetimeoffset]::TryParse(
    $text,
    [Globalization.CultureInfo]::InvariantCulture,
    [Globalization.DateTimeStyles]::AllowWhiteSpaces,
    [ref]$parsed
  )

  if ($parsedOk) {
    return $parsed
  }

  if ($text -match '^/Date\(([-+]?\d+)(?:[-+]\d{4})?\)/$') {
    return [datetimeoffset]::FromUnixTimeMilliseconds([int64]$Matches[1])
  }

  $valueType = if ($null -eq $Value) { '<null>' } else { $Value.GetType().FullName }
  throw "Invalid date in event '$EventId', field '$FieldName'. Type: $valueType; value: '$text'"
}

function Test-HasCorePerson {
  param([Parameter(Mandatory = $true)][object]$Asset)

  foreach ($person in @($Asset.people)) {
    $name = ([string]$person.name).Trim()
    if ($script:coreNames.Contains($name)) {
      return $true
    }
  }

  return $false
}

function Get-CoreFamilyPeople {
  param([Parameter(Mandatory = $true)][AllowEmptyCollection()][object[]]$Assets)

  $people = [Collections.Generic.Dictionary[string, string]]::new(
    [StringComparer]::OrdinalIgnoreCase
  )
  foreach ($asset in $Assets) {
    foreach ($person in @($asset.people)) {
      $name = ([string]$person.name).Trim()
      if (
        -not [string]::IsNullOrWhiteSpace($name) -and
        $script:coreNames.Contains($name) -and
        -not $people.ContainsKey($name)
      ) {
        $people[$name] = [string]$script:coreNameByIdentity[$name]
      }
    }
  }

  return @($people.Values | Sort-Object)
}

function Get-MonthlyPlanIdentity {
  param(
    [Parameter(Mandatory = $true)][string]$Month,
    [Parameter(Mandatory = $true)][AllowEmptyCollection()][object[]]$CandidateAssets
  )

  $coreFamilyPeople = @(Get-CoreFamilyPeople -Assets $CandidateAssets)
  if ($coreFamilyPeople.Count -ge 2) {
    return [pscustomobject]@{
      proposedAlbumName = "Family - $Month"
      participantType = 'family'
      coreFamilyPeople = $coreFamilyPeople
    }
  }
  if ($coreFamilyPeople.Count -eq 1) {
    return [pscustomobject]@{
      proposedAlbumName = "$($coreFamilyPeople[0]) - $Month"
      participantType = 'individual'
      coreFamilyPeople = $coreFamilyPeople
    }
  }

  return [pscustomobject]@{
    proposedAlbumName = "Photos - $Month"
    participantType = 'unknown'
    coreFamilyPeople = @()
  }
}

function Add-FamilySessionCandidates {
  param(
    [Parameter(Mandatory = $true)][object[]]$SessionAssets,
    [Parameter(Mandatory = $true)][object]$TargetIds
  )

  $hasCorePerson = $false
  foreach ($asset in $SessionAssets) {
    if (Test-HasCorePerson $asset) {
      $hasCorePerson = $true
      break
    }
  }

  if (-not $hasCorePerson) {
    return
  }

  foreach ($asset in $SessionAssets) {
    [void]$TargetIds.Add([string]$asset.id)
  }
}

function Test-CreateTripAlbum {
  param([Parameter(Mandatory = $true)][object]$Event)

  if ($Event.status -ne 'closed') {
    return $false
  }

  if ($null -ne $Event.PSObject.Properties['createAlbum']) {
    return [bool]$Event.createAlbum
  }

  return ([string]$Event.tripType) -ne 'foreign-day-trip'
}

function Get-TripProposalName {
  param([Parameter(Mandatory = $true)][object]$Event)

  $start = [datetimeoffset]::Parse([string]$Event.firstForeign)
  $countries = @($Event.countries) -join ', '
  $prefix = if ([string]$Event.participantType -eq 'family') {
    'Family trip'
  } else {
    'Trip'
  }

  if ([string]::IsNullOrWhiteSpace($countries)) {
    return "$prefix - $($start.ToString('yyyy-MM-dd'))"
  }

  return "$prefix - $($start.ToString('yyyy-MM-dd')) - $countries"
}

function New-AlbumMembership {
  param(
    [Parameter(Mandatory = $true)][string]$Kind,
    [Parameter(Mandatory = $true)][AllowEmptyCollection()][string[]]$CandidateAssetIds
  )

  $assetIds = @(
    $CandidateAssetIds |
      Where-Object { -not [string]::IsNullOrWhiteSpace([string]$_) } |
      ForEach-Object { ([string]$_).Trim() } |
      Select-Object -Unique
  )
  if ($assetIds.Count -ne $CandidateAssetIds.Count) {
    throw "Album membership for '$Kind' must contain every candidate exactly once."
  }

  $policy = if ($Kind -eq 'trip') {
    'all-trip-candidates'
  } else {
    'all-planner-candidates'
  }

  return [pscustomobject]@{
    policy = $policy
    qualityFilteringAllowed = $false
    count = $assetIds.Count
    assetIds = $assetIds
  }
}

Write-Host 'Loading assets from Immich (read-only)...'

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
    $assetTime = Convert-ToAssetTime $asset
    $asset | Add-Member -NotePropertyName '_time' -NotePropertyValue $assetTime -Force
    $asset | Add-Member -NotePropertyName '_day' -NotePropertyValue $assetTime.ToString('yyyy-MM-dd') -Force
    $asset | Add-Member -NotePropertyName '_month' -NotePropertyValue $assetTime.ToString('yyyy-MM') -Force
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
      withExif = $true
      withPeople = $true
      withDeleted = $false
      withStacked = $true
      createdBefore = $scanCreatedBefore.ToString('o')
    } | ConvertTo-Json

    $response = Invoke-RestMethod -Method Post -Uri "$baseUrl/search/metadata" `
      -Headers $headers -ContentType 'application/json' -Body $searchBody

    $items = @($response.assets.items)
    foreach ($asset in $items) {
      if (-not $seenAssetIds.Add([string]$asset.id)) {
        $duplicatePageAssets++
        continue
      }
      $assetTime = Convert-ToAssetTime $asset
      $asset | Add-Member -NotePropertyName '_time' -NotePropertyValue $assetTime -Force
      $asset | Add-Member -NotePropertyName '_day' -NotePropertyValue $assetTime.ToString('yyyy-MM-dd') -Force
      $asset | Add-Member -NotePropertyName '_month' -NotePropertyValue $assetTime.ToString('yyyy-MM') -Force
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
    Write-Warning "The search returned $duplicatePageAssets duplicate assets across pages; they were deduplicated by asset ID."
  }
  Write-Host "Upload snapshot: $($scanCreatedBefore.ToString('o')); unique assets: $($allAssets.Count)"
}

$assets = @($allAssets | Sort-Object _time)
$assetById = [Collections.Generic.Dictionary[string, object]]::new(
  [StringComparer]::OrdinalIgnoreCase
)
$assetOrderById = [Collections.Generic.Dictionary[string, int]]::new(
  [StringComparer]::OrdinalIgnoreCase
)
for ($assetIndex = 0; $assetIndex -lt $assets.Count; $assetIndex++) {
  $assetId = [string]$assets[$assetIndex].id
  $assetById[$assetId] = $assets[$assetIndex]
  $assetOrderById[$assetId] = $assetIndex
}
$familyCandidateAssetIds = [Collections.Generic.HashSet[string]]::new(
  [StringComparer]::OrdinalIgnoreCase
)
$currentSession = [Collections.Generic.List[object]]::new()
$previousAsset = $null

foreach ($asset in $assets) {
  if (
    $currentSession.Count -gt 0 -and
    ($asset._time - $previousAsset._time).TotalHours -gt 3
  ) {
    Add-FamilySessionCandidates -SessionAssets @($currentSession) -TargetIds $familyCandidateAssetIds
    $currentSession = [Collections.Generic.List[object]]::new()
  }

  $currentSession.Add($asset)
  $previousAsset = $asset
}

if ($currentSession.Count -gt 0) {
  Add-FamilySessionCandidates -SessionAssets @($currentSession) -TargetIds $familyCandidateAssetIds
}

$plans = [Collections.Generic.List[object]]::new()
$standaloneTripAssetIds = [Collections.Generic.HashSet[string]]::new(
  [StringComparer]::OrdinalIgnoreCase
)

foreach ($event in $events) {
  if (-not (Test-CreateTripAlbum $event)) {
    continue
  }

  $firstForeign = Convert-ToReportTime `
    -Value $event.firstForeign `
    -EventId ([string]$event.eventId) `
    -FieldName 'firstForeign'
  $lastForeign = Convert-ToReportTime `
    -Value $event.lastForeign `
    -EventId ([string]$event.eventId) `
    -FieldName 'lastForeign'
  $windowStart = $firstForeign.AddHours(-6)
  $windowEndExclusive = $lastForeign.AddHours(24)

  # New detector reports authoritative, non-overlapping half-open windows.
  # Keep the fallback so an older report can still be inspected safely.
  if (
    $null -ne $event.PSObject.Properties['eventWindowStart'] -and
    -not [string]::IsNullOrWhiteSpace([string]$event.eventWindowStart) -and
    $null -ne $event.PSObject.Properties['eventWindowEndExclusive'] -and
    -not [string]::IsNullOrWhiteSpace([string]$event.eventWindowEndExclusive)
  ) {
    $windowStart = Convert-ToReportTime `
      -Value $event.eventWindowStart `
      -EventId ([string]$event.eventId) `
      -FieldName 'eventWindowStart'
    $windowEndExclusive = Convert-ToReportTime `
      -Value $event.eventWindowEndExclusive `
      -EventId ([string]$event.eventId) `
      -FieldName 'eventWindowEndExclusive'
  } elseif (-not [string]::IsNullOrWhiteSpace([string]$event.confirmedReturn)) {
    $confirmedReturn = Convert-ToReportTime `
      -Value $event.confirmedReturn `
      -EventId ([string]$event.eventId) `
      -FieldName 'confirmedReturn'
    $returnEndExclusive = $confirmedReturn.AddTicks(1)
    if ($returnEndExclusive -lt $windowEndExclusive) {
      $windowEndExclusive = $returnEndExclusive
    }
  }

  if ($windowEndExclusive -le $windowStart) {
    throw "Invalid event window '$([string]$event.eventId)': the end is not after the start."
  }

  $candidateAssets = @(
    Get-SortedTimeSlice `
      -Items $assets `
      -StartInclusive $windowStart `
      -EndExclusive $windowEndExclusive
  )

  if ($candidateAssets.Count -eq 0) {
    continue
  }

  $candidateIds = @(
    $candidateAssets |
      ForEach-Object { [string]$_.id } |
      Select-Object -Unique
  )
  foreach ($candidateId in $candidateIds) {
    [void]$standaloneTripAssetIds.Add($candidateId)
  }
  $coreFamilyPeople = @(Get-CoreFamilyPeople -Assets $candidateAssets)

  $plans.Add([pscustomobject]@{
    planId = "trip:$([string]$event.eventId)"
    kind = 'trip'
    proposedAlbumName = Get-TripProposalName $event
    eventId = [string]$event.eventId
    participantType = [string]$event.participantType
    tripType = [string]$event.tripType
    month = $null
    windowStart = $windowStart.ToString('o')
    windowEnd = $windowEndExclusive.ToString('o')
    candidateCount = $candidateIds.Count
    familyFaceAssetCount = @($candidateAssets | Where-Object { Test-HasCorePerson $_ }).Count
    coreFamilyPeople = $coreFamilyPeople
    candidateAssetIds = $candidateIds
    albumMembership = New-AlbumMembership -Kind 'trip' -CandidateAssetIds $candidateIds
  })
}

$minimumMonthlyAssets = [int]$config.albums.minimumMonthlyAssets
$carrySuppressedForward = $true
if ($null -ne $config.albums.PSObject.Properties['carrySuppressedMonthlyCandidatesForward']) {
  $carrySuppressedForward = [bool]$config.albums.carrySuppressedMonthlyCandidatesForward
}

$currentMonth = [datetimeoffset]::Now.ToString('yyyy-MM')
$monthGroups = @($assets | Group-Object _month | Sort-Object Name)
$carryOverAssetIds = [Collections.Generic.HashSet[string]]::new(
  [StringComparer]::OrdinalIgnoreCase
)
$carryOverSourceMonths = [Collections.Generic.HashSet[string]]::new(
  [StringComparer]::OrdinalIgnoreCase
)

foreach ($monthGroup in $monthGroups) {
  $month = [string]$monthGroup.Name

  if (-not $IncludeCurrentMonth -and $month -eq $currentMonth) {
    continue
  }

  $monthAssets = @($monthGroup.Group)
  $monthCandidateAssets = @(
    $monthAssets |
      Where-Object {
        $familyCandidateAssetIds.Contains([string]$_.id) -and
        -not $standaloneTripAssetIds.Contains([string]$_.id)
      }
  )

  if ($suppressedMonths.Contains($month)) {
    if ($carrySuppressedForward -and $monthCandidateAssets.Count -gt 0) {
      foreach ($candidateAsset in $monthCandidateAssets) {
        [void]$carryOverAssetIds.Add([string]$candidateAsset.id)
      }
      [void]$carryOverSourceMonths.Add($month)
    }
    continue
  }

  $combinedCandidateIds = [Collections.Generic.HashSet[string]]::new(
    [StringComparer]::OrdinalIgnoreCase
  )
  foreach ($candidateId in $carryOverAssetIds) {
    [void]$combinedCandidateIds.Add($candidateId)
  }
  foreach ($candidateAsset in $monthCandidateAssets) {
    [void]$combinedCandidateIds.Add([string]$candidateAsset.id)
  }

  $carriedCandidateCount = $carryOverAssetIds.Count
  $candidateAssets = @(
    @(
      foreach ($candidateId in $combinedCandidateIds) {
        $candidateKey = [string]$candidateId
        if (-not $assetById.ContainsKey($candidateKey)) {
          throw "Monthly candidate asset '$candidateKey' is missing from the loaded snapshot."
        }
        $assetById[$candidateKey]
      }
    ) |
      Sort-Object @{ Expression = { $assetOrderById[[string]$_.id] } }
  )

  if (
    $candidateAssets.Count -lt $minimumMonthlyAssets -and
    $carriedCandidateCount -eq 0
  ) {
    continue
  }

  $sourceMonths = [Collections.Generic.HashSet[string]]::new(
    [StringComparer]::OrdinalIgnoreCase
  )
  foreach ($sourceMonth in $carryOverSourceMonths) {
    [void]$sourceMonths.Add($sourceMonth)
  }
  if ($monthCandidateAssets.Count -gt 0) {
    [void]$sourceMonths.Add($month)
  }

  $familyFaceAssets = @($candidateAssets | Where-Object { Test-HasCorePerson $_ })
  $sourceDays = @(
    $candidateAssets |
      ForEach-Object { [string]$_._day } |
      Sort-Object -Unique
  )
  $monthlyCandidateIds = @(
    $candidateAssets |
      ForEach-Object { [string]$_.id } |
      Select-Object -Unique
  )
  $monthlyIdentity = Get-MonthlyPlanIdentity `
    -Month $month `
    -CandidateAssets $candidateAssets

  $plans.Add([pscustomobject]@{
    planId = "month:$month"
    kind = 'monthly-family'
    proposedAlbumName = [string]$monthlyIdentity.proposedAlbumName
    eventId = $null
    participantType = [string]$monthlyIdentity.participantType
    tripType = $null
    month = $month
    windowStart = "$month-01"
    windowEnd = $null
    candidateCount = $monthlyCandidateIds.Count
    carriedCandidateCount = $carriedCandidateCount
    familyFaceAssetCount = $familyFaceAssets.Count
    coreFamilyPeople = @($monthlyIdentity.coreFamilyPeople)
    sourceMonths = @($sourceMonths | Sort-Object)
    sourceDayCount = $sourceDays.Count
    sourceDays = $sourceDays
    candidateAssetIds = $monthlyCandidateIds
    albumMembership = New-AlbumMembership -Kind 'monthly-family' -CandidateAssetIds $monthlyCandidateIds
  })

  $carryOverAssetIds.Clear()
  $carryOverSourceMonths.Clear()
}

$orderedPlans = @(
  $plans |
    Sort-Object @{ Expression = {
      if ([string]::IsNullOrWhiteSpace([string]$_.windowStart)) {
        return '9999-99-99'
      }
      return [string]$_.windowStart
    } }, kind
)

$jsonPath = Join-Path $workDir 'album-plan.json'
$csvPath = Join-Path $workDir 'album-plan.csv'

ConvertTo-Json -InputObject $orderedPlans -Depth 8 |
  Set-Content -LiteralPath $jsonPath -Encoding utf8
$orderedPlans |
  Select-Object planId, kind, proposedAlbumName, eventId, participantType, tripType,
    month, windowStart, windowEnd, candidateCount, carriedCandidateCount,
    familyFaceAssetCount, sourceDayCount,
    @{Name = 'coreFamilyPeople'; Expression = { @($_.coreFamilyPeople) -join ', ' }},
    @{Name = 'membershipPolicy'; Expression = { [string]$_.albumMembership.policy }},
    @{Name = 'albumAssetCount'; Expression = { [int]$_.albumMembership.count }},
    @{Name = 'sourceMonths'; Expression = { @($_.sourceMonths) -join ', ' }} |
  Export-Csv -LiteralPath $csvPath -NoTypeInformation -Encoding utf8

$tripPlans = @($orderedPlans | Where-Object { $_.kind -eq 'trip' })
$monthlyPlans = @($orderedPlans | Where-Object { $_.kind -eq 'monthly-family' })

Write-Host ''
Write-Host "Planned trip albums: $($tripPlans.Count)"
$tripPlans |
  Select-Object proposedAlbumName, participantType, tripType, candidateCount |
  Format-Table -AutoSize

Write-Host "Planned monthly family albums: $($monthlyPlans.Count)"
$monthlyPlans |
  Select-Object month, candidateCount, carriedCandidateCount,
    familyFaceAssetCount, sourceDayCount,
    @{Name = 'sourceMonths'; Expression = { @($_.sourceMonths) -join ', ' }} |
  Format-Table -AutoSize

if ($carryOverAssetIds.Count -gt 0) {
  Write-Warning "$($carryOverAssetIds.Count) carried candidates are waiting for the next completed monthly album; source months: $(@($carryOverSourceMonths | Sort-Object) -join ', ')"
}

Write-Host "Plan JSON: $jsonPath"
Write-Host "Plan CSV:  $csvPath"
Write-Host 'Immich was not changed. No album has been created.'
