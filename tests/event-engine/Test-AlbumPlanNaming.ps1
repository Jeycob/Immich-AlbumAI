param(
  [string]$PlannerPath = (Join-Path (Split-Path (Split-Path $PSScriptRoot -Parent) -Parent) 'scripts\New-ImmichAlbumPlan.ps1')
)

$ErrorActionPreference = 'Stop'

if (-not (Test-Path -LiteralPath $PlannerPath)) {
  throw "Missing production planner: $PlannerPath"
}

function Assert-Equal {
  param(
    [Parameter(Mandatory = $true)][object]$Actual,
    [Parameter(Mandatory = $true)][object]$Expected,
    [Parameter(Mandatory = $true)][string]$Message
  )

  if ($Actual -ne $Expected) {
    throw "$Message Expected='$Expected'; Actual='$Actual'."
  }
}

function Assert-True {
  param(
    [Parameter(Mandatory = $true)][bool]$Condition,
    [Parameter(Mandatory = $true)][string]$Message
  )

  if (-not $Condition) {
    throw $Message
  }
}

function New-NamingAsset {
  param([string[]]$People = @())

  return [pscustomobject]@{
    people = @(
      $People |
        ForEach-Object { [pscustomobject]@{ name = $_ } }
    )
  }
}

# Import only the planner's no-I/O function section.
$plannerSource = Get-Content -LiteralPath $PlannerPath -Raw -Encoding UTF8
$functionStart = $plannerSource.IndexOf('function Convert-ToAssetTime')
$functionEnd = $plannerSource.IndexOf("Write-Host 'Loading assets from Immich (read-only)...'")
if ($functionStart -lt 0 -or $functionEnd -le $functionStart) {
  throw 'Could not safely extract functions from the production planner.'
}
Invoke-Expression $plannerSource.Substring($functionStart, $functionEnd - $functionStart)

$script:coreNames = [Collections.Generic.HashSet[string]]::new(
  [StringComparer]::OrdinalIgnoreCase
)
$script:coreNameByIdentity = [Collections.Generic.Dictionary[string, string]]::new(
  [StringComparer]::OrdinalIgnoreCase
)
foreach ($name in @('Alice', 'Bob')) {
  [void]$script:coreNames.Add($name)
  $script:coreNameByIdentity[$name] = $name
}

$familyIdentity = Get-MonthlyPlanIdentity `
  -Month '2026-01' `
  -CandidateAssets @(
    (New-NamingAsset -People @('alice', 'Friend')),
    (New-NamingAsset -People @('Bob'))
  )
Assert-Equal ([string]$familyIdentity.proposedAlbumName) 'Family - 2026-01' `
  'Two distinct core-family people must produce a family album name.'
Assert-Equal ([string]$familyIdentity.participantType) 'family' `
  'Two distinct core-family people must be classified as family.'
Assert-Equal (@($familyIdentity.coreFamilyPeople) -join ',') 'Alice,Bob' `
  'Family evidence must contain distinct canonical core-family names.'

$individualIdentity = Get-MonthlyPlanIdentity `
  -Month '2026-02' `
  -CandidateAssets @(
    (New-NamingAsset -People @('Alice')),
    (New-NamingAsset -People @('ALICE', 'Friend'))
  )
Assert-Equal ([string]$individualIdentity.proposedAlbumName) 'Alice - 2026-02' `
  'Exactly one distinct core-family person must produce a personal album name.'
Assert-Equal ([string]$individualIdentity.participantType) 'individual' `
  'Exactly one distinct core-family person must be classified as individual.'
Assert-Equal (@($individualIdentity.coreFamilyPeople).Count) 1 `
  'Repeated face evidence for one person must remain one distinct participant.'

$unknownIdentity = Get-MonthlyPlanIdentity `
  -Month '2026-03' `
  -CandidateAssets @((New-NamingAsset -People @('Friend')))
Assert-Equal ([string]$unknownIdentity.proposedAlbumName) 'Photos - 2026-03' `
  'No core-family evidence must use the safe generic album name.'
Assert-Equal ([string]$unknownIdentity.participantType) 'unknown' `
  'No core-family evidence must be classified as unknown.'
Assert-Equal @($unknownIdentity.coreFamilyPeople).Count 0 `
  'Unknown monthly identity must expose empty core-family evidence.'

$familyTripName = Get-TripProposalName ([pscustomobject]@{
  firstForeign = '2026-04-01T10:00:00.000Z'
  countries = @('Spain', 'Portugal')
  participantType = 'family'
})
Assert-Equal $familyTripName 'Family trip - 2026-04-01 - Spain, Portugal' `
  'Family trip names must not include a draft prefix.'

$individualTripName = Get-TripProposalName ([pscustomobject]@{
  firstForeign = '2026-05-02T10:00:00.000Z'
  countries = @()
  participantType = 'individual'
})
Assert-Equal $individualTripName 'Trip - 2026-05-02' `
  'Individual trip names must not include a draft prefix.'

Assert-True (-not $plannerSource.Contains('AI draft - ')) `
  'The production planner still contains the obsolete draft album prefix.'
Assert-True ([regex]::IsMatch(
  $plannerSource,
  '(?s)\$monthlyIdentity\s*=\s*Get-MonthlyPlanIdentity.*?proposedAlbumName\s*=\s*\[string\]\$monthlyIdentity\.proposedAlbumName.*?participantType\s*=\s*\[string\]\$monthlyIdentity\.participantType'
)) 'Monthly plans are not wired to the naming and participant identity helper.'
Assert-True ([regex]::IsMatch(
  $plannerSource,
  "Name\s*=\s*'coreFamilyPeople'.*?coreFamilyPeople"
)) 'The CSV export does not include coreFamilyPeople evidence.'

Write-Host 'Album plan naming tests passed.'
'ALBUM_PLAN_NAMING_TESTS_OK'
