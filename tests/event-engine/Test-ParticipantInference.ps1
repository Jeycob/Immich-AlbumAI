$ErrorActionPreference = 'Stop'

$sourcePath = Join-Path (Split-Path (Split-Path $PSScriptRoot -Parent) -Parent) 'scripts\Find-ImmichTrips.ps1'
$source = Get-Content -LiteralPath $sourcePath -Raw -Encoding UTF8
$start = $source.IndexOf('function Convert-ToTime')
$end = $source.IndexOf("Write-Host 'Loading Immich metadata (read-only)...'")
if ($start -lt 0 -or $end -le $start) {
  throw 'Could not safely extract functions from the production detector.'
}
Invoke-Expression $source.Substring($start, $end - $start)

$config = [pscustomobject]@{
  home = [pscustomobject]@{
    countries = @('Exampleland')
    cityExceptions = @()
  }
}
$script:homeGeoCenter = $null
$script:homeGeoRadiusKm = 12.0

function New-TestAsset {
  param(
    [string]$Id,
    [datetimeoffset]$Time,
    [string[]]$People = @(),
    [string]$Make = 'Apple',
    [string]$Model = 'iPhone',
    [double]$Latitude = 35.0000,
    [double]$Longitude = 25.0000,
    [string]$Country = 'Destinationland',
    [string]$City = 'Route City',
    [string]$FileName = 'camera-default.jpg'
  )

  return [pscustomobject]@{
    id = $Id
    ownerId = 'owner-1'
    duplicateId = $null
    livePhotoVideoId = $null
    checksum = "checksum-$Id"
    originalFileName = $FileName
    originalPath = "/upload/$FileName"
    fileCreatedAt = $Time.ToString('o')
    _time = $Time
    people = @(
      $People | ForEach-Object { [pscustomobject]@{ name = $_ } }
    )
    exifInfo = [pscustomobject]@{
      make = $Make
      model = $Model
      lensModel = ''
      modifyDate = $Time.ToString('o')
      dateTimeOriginal = $Time.ToString('o')
      latitude = $Latitude
      longitude = $Longitude
      country = $Country
      city = $City
    }
  }
}

function Assert-Equal {
  param([object]$Actual, [object]$Expected, [string]$Message)
  if ($Actual -ne $Expected) {
    throw "$Message Expected: '$Expected'; actual: '$Actual'."
  }
}

function Assert-True {
  param([bool]$Condition, [string]$Message)
  if (-not $Condition) {
    throw $Message
  }
}

$d1 = [datetimeoffset]::Parse('2022-06-07T08:00:00Z')
$d2 = [datetimeoffset]::Parse('2022-06-14T08:00:00Z')

# Main traveller and route scenery use a stable, active camera source.
$mainTrip = @(
  (New-TestAsset -Id 'primary-1' -Time $d1 -People @('PrimaryUser') -FileName 'camera-1001.jpg'),
  (New-TestAsset -Id 's1' -Time $d1.AddMinutes(10) -People @() -FileName 'scenery-a.jpg'),
  (New-TestAsset -Id 'primary-2' -Time $d1.AddHours(2) -People @('PrimaryUser') -FileName 'camera-1003.jpg'),
  (New-TestAsset -Id 's2' -Time $d1.AddHours(2).AddMinutes(10) -People @() -FileName 'scenery-b.jpg'),
  (New-TestAsset -Id 'primary-3' -Time $d2 -People @('PrimaryUser') -FileName 'camera-1005.jpg'),
  (New-TestAsset -Id 's3' -Time $d2.AddMinutes(10) -People @() -FileName 'scenery-c.jpg')
)

# Two received solo Partner photos have GPS but no trustworthy capture source.
$receivedPartner = @(
  (New-TestAsset -Id 'partner-1' -Time $d1.AddHours(11) -People @('Partner') -Make '' -Model '' -FileName 'received-a.jpg'),
  (New-TestAsset -Id 'partner-2' -Time $d2.AddHours(11) -People @('Partner') -Make '' -Model '' -FileName 'received-b.jpg')
)

$individualAssets = @($mainTrip + $receivedPartner | Sort-Object _time)
$individual = Get-ParticipantInference `
  -StrictIntervalAssets $individualAssets `
  -BroadIntervalAssets $individualAssets `
  -ForeignAssets $individualAssets `
  -HomeGpsAssets @() `
  -CoreNames @('ChildA', 'ChildB', 'Partner', 'PrimaryUser')

Assert-Equal $individual.participantType 'individual' 'Received solo photos must not create a family trip.'
Assert-Equal $individual.participantConfidence 'high' 'The primary traveler must retain high confidence.'
Assert-Equal (@($individual.confirmedCoreParticipants) -join ',') 'PrimaryUser' 'Only PrimaryUser should be confirmed.'

# A real family member appears in the same trusted trip-camera stream.
$familyAssets = @(
  $mainTrip +
  (New-TestAsset -Id 'family-1' -Time $d1.AddMinutes(20) -People @('PrimaryUser', 'Partner') -FileName 'camera-1010.jpg'),
  (New-TestAsset -Id 'family-2' -Time $d2.AddMinutes(20) -People @('PrimaryUser', 'Partner') -FileName 'camera-1011.jpg') |
    Sort-Object _time
)
$family = Get-ParticipantInference `
  -StrictIntervalAssets $familyAssets `
  -BroadIntervalAssets $familyAssets `
  -ForeignAssets $familyAssets `
  -HomeGpsAssets @() `
  -CoreNames @('ChildA', 'ChildB', 'Partner', 'PrimaryUser')

Assert-Equal $family.participantType 'family' 'A real family trip must remain a family trip.'
Assert-Equal $family.participantConfidence 'high' 'A family trip must have high confidence.'

# Renaming every file must not change participant classification. Names remain
# available in provenance CSV for human audit, but are not evidence.
$renameProfiles = @(
  'camera-{0:D4}.jpg',
  'message-export-{0:D4}.jpg',
  'identifier-{0:D12}.jpg',
  'screen-capture-{0:D4}.png',
  'arbitrary renamed file {0}.bin'
)
foreach ($profile in $renameProfiles) {
  $renamedFamily = [Collections.Generic.List[object]]::new()
  for ($renameIndex = 0; $renameIndex -lt $familyAssets.Count; $renameIndex++) {
    $renamed = $familyAssets[$renameIndex].PSObject.Copy()
    $renamed.originalFileName = $profile -f ($renameIndex + 1)
    $renamed.originalPath = "/upload/$($renamed.originalFileName)"
    $renamedFamily.Add($renamed)
  }
  $renamedResult = Get-ParticipantInference `
    -StrictIntervalAssets @($renamedFamily) `
    -BroadIntervalAssets @($renamedFamily) `
    -ForeignAssets @($renamedFamily) `
    -HomeGpsAssets @() `
    -CoreNames @('ChildA', 'ChildB', 'Partner', 'PrimaryUser')

  Assert-Equal $renamedResult.participantType $family.participantType "Filename profile '$profile' changed participant type."
  Assert-Equal $renamedResult.participantConfidence $family.participantConfidence "Filename profile '$profile' changed participant confidence."
  Assert-Equal (@($renamedResult.confirmedCoreParticipants | Sort-Object) -join ',') (@($family.confirmedCoreParticipants | Sort-Object) -join ',') "Filename profile '$profile' changed confirmed participants."
}

# The negative participant case needs the same guarantee. Renaming a solo
# parallel photo stream to look like camera output must not promote Partner into
# the journey or turn an individual trip into a family trip.
foreach ($profile in $renameProfiles) {
  $renamedIndividual = [Collections.Generic.List[object]]::new()
  for ($renameIndex = 0; $renameIndex -lt $individualAssets.Count; $renameIndex++) {
    $renamed = $individualAssets[$renameIndex].PSObject.Copy()
    $renamed.originalFileName = $profile -f ($renameIndex + 1)
    $renamed.originalPath = "/upload/$($renamed.originalFileName)"
    $renamedIndividual.Add($renamed)
  }
  $renamedResult = Get-ParticipantInference `
    -StrictIntervalAssets @($renamedIndividual) `
    -BroadIntervalAssets @($renamedIndividual) `
    -ForeignAssets @($renamedIndividual) `
    -HomeGpsAssets @() `
    -CoreNames @('ChildA', 'ChildB', 'Partner', 'PrimaryUser')

  Assert-Equal $renamedResult.participantType $individual.participantType "Filename profile '$profile' changed individual participant type."
  Assert-Equal $renamedResult.participantConfidence $individual.participantConfidence "Filename profile '$profile' changed individual confidence."
  Assert-Equal (@($renamedResult.confirmedCoreParticipants | Sort-Object) -join ',') (@($individual.confirmedCoreParticipants | Sort-Object) -join ',') "Filename profile '$profile' promoted a renamed parallel participant."
}

# Even preserved EXIF from another phone of the same model must not turn two
# solo streams into a high-confidence family trip without a shared frame.
$sameModelParallel = @(
  $mainTrip +
  (New-TestAsset -Id 'parallel-1' -Time $d1.AddHours(1) -People @('Partner') -FileName 'parallel-a.jpg'),
  (New-TestAsset -Id 'parallel-2' -Time $d2.AddHours(1) -People @('Partner') -FileName 'parallel-b.jpg') |
    Sort-Object _time
)
$sameModelResult = Get-ParticipantInference `
  -StrictIntervalAssets $sameModelParallel `
  -BroadIntervalAssets $sameModelParallel `
  -ForeignAssets $sameModelParallel `
  -HomeGpsAssets @() `
  -CoreNames @('ChildA', 'ChildB', 'Partner', 'PrimaryUser')

Assert-True ($sameModelResult.participantType -ne 'family') 'Parallel solo streams of the same camera model must not become a family trip.'

# A short real group event should be retained as medium-confidence family,
# while a single burst must not become high confidence.
$shortStart = [datetimeoffset]::Parse('2024-04-20T10:00:00Z')
$shortFamilyAssets = @(
  (New-TestAsset -Id 'short-family-1' -Time $shortStart -People @('PrimaryUser', 'Partner') -FileName 'short-family-a.jpg'),
  (New-TestAsset -Id 'short-family-2' -Time $shortStart.AddMinutes(20) -People @('PrimaryUser', 'Partner') -FileName 'short-family-b.jpg'),
  (New-TestAsset -Id 'short-family-3' -Time $shortStart.AddMinutes(40) -People @('PrimaryUser', 'Partner') -FileName 'short-family-c.jpg')
)
$shortFamily = Get-ParticipantInference `
  -StrictIntervalAssets $shortFamilyAssets `
  -BroadIntervalAssets $shortFamilyAssets `
  -ForeignAssets $shortFamilyAssets `
  -HomeGpsAssets @() `
  -CoreNames @('ChildA', 'ChildB', 'Partner', 'PrimaryUser')

Assert-Equal $shortFamily.participantType 'family' 'A real short shared-frame event must remain family.'
Assert-Equal $shortFamily.participantConfidence 'medium' 'A single short burst must be medium, not high confidence.'

$config | Add-Member -NotePropertyName albums -NotePropertyValue ([pscustomobject]@{
  suppressMonthlyForFamilyForeignTrip = $true
  suppressMonthlyMinimumParticipantConfidence = 'high'
  suppressMonthlyDayTrips = $false
}) -Force

$mediumSuppresses = Test-ShouldSuppressMonthly `
  -Status 'closed' `
  -ParticipantType $shortFamily.participantType `
  -ParticipantConfidence $shortFamily.participantConfidence `
  -TripType 'roadtrip'
Assert-Equal $mediumSuppresses $false 'Medium family evidence must not suppress a monthly album.'

$highSuppresses = Test-ShouldSuppressMonthly `
  -Status 'closed' `
  -ParticipantType $family.participantType `
  -ParticipantConfidence $family.participantConfidence `
  -TripType 'roadtrip'
Assert-Equal $highSuppresses $true 'High family evidence should suppress a monthly album.'

'SYNTHETIC_TESTS_OK'
