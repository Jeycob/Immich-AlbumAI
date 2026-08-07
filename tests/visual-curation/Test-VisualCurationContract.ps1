# All identifiers, filenames, people, and events in these fixtures are synthetic.
# The suite is offline by default and must not contact an Immich server.
param(
  [string]$FixtureRoot = (Join-Path $PSScriptRoot 'fixtures'),
  [string]$ResultPath,
  [string]$RunnerScript,
  [ValidateRange(1, 100)][int]$ShuffleRuns = 20,
  [ValidateRange(0.0, 1.0)][double]$QualityEpsilon = 0.02,
  [ValidateRange(0.0, 1.0)][double]$MinimumPreferredQuality = 0.55
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

$albumPlanPath = Join-Path $FixtureRoot 'album-plan.fixture.json'
$assetFeaturesPath = Join-Path $FixtureRoot 'asset-features.fixture.json'
$goldenResultPath = Join-Path $FixtureRoot 'curation-result.golden.json'

if ([string]::IsNullOrWhiteSpace($ResultPath)) {
  $ResultPath = $goldenResultPath
}

foreach ($requiredPath in @(
  $albumPlanPath,
  $assetFeaturesPath,
  $goldenResultPath,
  $ResultPath
)) {
  if (-not (Test-Path -LiteralPath $requiredPath -PathType Leaf)) {
    throw "Missing test input: $requiredPath"
  }
}

function Assert-True {
  param(
    [bool]$Condition,
    [Parameter(Mandatory = $true)][string]$Message
  )

  if (-not $Condition) {
    throw "ASSERTION FAILED: $Message"
  }
}

function Assert-Equal {
  param(
    [AllowNull()][object]$Actual,
    [AllowNull()][object]$Expected,
    [Parameter(Mandatory = $true)][string]$Message
  )

  if ([string]$Actual -cne [string]$Expected) {
    throw "ASSERTION FAILED: $Message Expected='$Expected' Actual='$Actual'"
  }
}

function Assert-SetEqual {
  param(
    [AllowEmptyCollection()][object[]]$Actual,
    [AllowEmptyCollection()][object[]]$Expected,
    [Parameter(Mandatory = $true)][string]$Message
  )

  $actualText = @($Actual | ForEach-Object { [string]$_ } | Sort-Object -Unique) -join "`n"
  $expectedText = @($Expected | ForEach-Object { [string]$_ } | Sort-Object -Unique) -join "`n"
  if ($actualText -cne $expectedText) {
    throw "ASSERTION FAILED: $Message`nExpected:`n$expectedText`nActual:`n$actualText"
  }
}

function Read-JsonFile {
  param([Parameter(Mandatory = $true)][string]$Path)

  return Get-Content -LiteralPath $Path -Raw -Encoding UTF8 | ConvertFrom-Json
}

function Get-FileDigest {
  param([Parameter(Mandatory = $true)][string]$Path)

  return (Get-FileHash -LiteralPath $Path -Algorithm SHA256).Hash
}

function New-ObjectIndex {
  param(
    [Parameter(Mandatory = $true)][object[]]$Items,
    [Parameter(Mandatory = $true)][string]$PropertyName,
    [Parameter(Mandatory = $true)][string]$Description
  )

  $index = [Collections.Generic.Dictionary[string, object]]::new(
    [StringComparer]::OrdinalIgnoreCase
  )
  foreach ($item in $Items) {
    $key = ([string]$item.$PropertyName).Trim()
    Assert-True (-not [string]::IsNullOrWhiteSpace($key)) "$Description has an empty $PropertyName."
    Assert-True (-not $index.ContainsKey($key)) `
      "$Description contains duplicate $PropertyName '$key'."
    $index.Add($key, $item)
  }
  # A generic Dictionary is enumerable. The leading comma prevents PowerShell
  # 5.1 from unrolling it into KeyValuePair objects at the function boundary.
  return ,$index
}

function Get-DecisionIndex {
  param(
    [Parameter(Mandatory = $true)][object[]]$Decisions,
    [Parameter(Mandatory = $true)][string]$PlanId
  )

  return ,(New-ObjectIndex -Items $Decisions -PropertyName 'assetId' `
    -Description "Decisions for plan '$PlanId'")
}

function Test-HighlightOwnedByAnotherPlan {
  param(
    [Parameter(Mandatory = $true)][object]$Decision,
    [Parameter(Mandatory = $true)][string]$PlanId
  )

  $highlightOwnerPlanId = ([string]$Decision.highlightOwnerPlanId).Trim()
  return (
    -not [string]::IsNullOrWhiteSpace($highlightOwnerPlanId) -and
    $highlightOwnerPlanId -ine $PlanId
  )
}

function Get-HighlightReviewDaySet {
  param([AllowEmptyCollection()][object[]]$HighlightReviewDays)

  $set = [Collections.Generic.HashSet[string]]::new(
    [StringComparer]::OrdinalIgnoreCase
  )
  foreach ($review in @($HighlightReviewDays)) {
    $day = ([string]$review.day).Trim()
    Assert-True (-not [string]::IsNullOrWhiteSpace($day)) 'A highlight-review entry has no day.'
    Assert-True (-not [string]::IsNullOrWhiteSpace([string]$review.reason)) `
      "Highlight-review day '$day' has no reason."
    [void]$set.Add($day)
  }
  return ,$set
}

function Get-IdSignature {
  param([Parameter(Mandatory = $true)][object]$Result)

  $lines = [Collections.Generic.List[string]]::new()
  foreach ($planResult in @($Result.plans | Sort-Object planId)) {
    $albumAssets = @($planResult.albumAssetIds | ForEach-Object { [string]$_ } | Sort-Object)
    $highlights = @($planResult.highlightAssetIds | ForEach-Object { [string]$_ } | Sort-Object)
    $reviews = @($planResult.highlightReviewDays | ForEach-Object { [string]$_.day } | Sort-Object)
    $lines.Add(
      "$([string]$planResult.planId)|album=$($albumAssets -join ',')|highlights=$($highlights -join ',')|review=$($reviews -join ',')"
    )
  }
  return $lines -join "`n"
}

function Get-SemanticSignature {
  param(
    [Parameter(Mandatory = $true)][object]$Result,
    [Parameter(Mandatory = $true)][Collections.Generic.Dictionary[string, object]]$AssetsById
  )

  $lines = [Collections.Generic.List[string]]::new()
  foreach ($planResult in @($Result.plans | Sort-Object planId)) {
    $albumContentKeys = [Collections.Generic.List[string]]::new()
    foreach ($assetIdValue in @($planResult.albumAssetIds)) {
      $assetId = [string]$assetIdValue
      Assert-True ($AssetsById.ContainsKey($assetId)) `
        "Semantic album signature references unknown asset '$assetId'."
      $albumContentKeys.Add([string]$AssetsById[$assetId].contentKey)
    }
    $highlightContentKeys = [Collections.Generic.List[string]]::new()
    foreach ($assetIdValue in @($planResult.highlightAssetIds)) {
      $assetId = [string]$assetIdValue
      Assert-True ($AssetsById.ContainsKey($assetId)) `
        "Semantic highlight signature references unknown asset '$assetId'."
      $highlightContentKeys.Add([string]$AssetsById[$assetId].contentKey)
    }
    $albumContent = @($albumContentKeys | Sort-Object -Unique)
    $highlightContent = @($highlightContentKeys | Sort-Object -Unique)
    $reviews = @($planResult.highlightReviewDays | ForEach-Object { [string]$_.day } | Sort-Object)
    $lines.Add(
      "$([string]$planResult.planId)|album-content=$($albumContent -join ',')|highlight-content=$($highlightContent -join ',')|review=$($reviews -join ',')"
    )
  }
  return $lines -join "`n"
}

function Test-VisualCurationResult {
  param(
    [Parameter(Mandatory = $true)][object[]]$Plans,
    [Parameter(Mandatory = $true)][object[]]$Assets,
    [Parameter(Mandatory = $true)][object]$Result,
    [double]$WinnerEpsilon = 0.02,
    [double]$PreferredQuality = 0.55
  )

  Assert-Equal ([int]$Result.schemaVersion) 2 `
    'Curation output must use schemaVersion=2.'
  Assert-True (([string]$Result.pipelineVersion) -match 'v2$') `
    'Curation output pipelineVersion must identify the v2 contract.'
  Assert-Equal ([string]$Result.mutationMode) 'none' `
    'Curation output must explicitly declare mutationMode=none.'
  Assert-Equal ([int]$Result.apiWriteOperations) 0 `
    'Curation output must report zero API write operations.'

  $plansById = New-ObjectIndex -Items $Plans -PropertyName 'planId' -Description 'Album plan'
  $assetsById = New-ObjectIndex -Items $Assets -PropertyName 'assetId' -Description 'Feature snapshot'
  $resultPlans = @($Result.plans)
  $resultPlansById = New-ObjectIndex -Items $resultPlans -PropertyName 'planId' `
    -Description 'Curation result'

  Assert-Equal $resultPlansById.Count $plansById.Count `
    'Curation result must contain exactly one result for every input plan.'
  foreach ($planId in $plansById.Keys) {
    Assert-True ($resultPlansById.ContainsKey($planId)) "Missing result for plan '$planId'."
  }
  foreach ($planId in $resultPlansById.Keys) {
    Assert-True ($plansById.ContainsKey($planId)) "Unexpected result plan '$planId'."
  }

  $highlightsGlobally = [Collections.Generic.List[object]]::new()
  $candidateTotal = 0
  $albumMemberTotal = 0
  $highlightTotal = 0
  $notHighlightedTotal = 0
  $highlightReviewDayTotal = 0
  $largeClusterHighlightCompression = [Collections.Generic.List[double]]::new()

  foreach ($planId in @($plansById.Keys | Sort-Object)) {
    $plan = $plansById[$planId]
    $planResult = $resultPlansById[$planId]
    $candidateIds = @($plan.candidateAssetIds | ForEach-Object { [string]$_ })
    $candidateTotal += $candidateIds.Count

    Assert-Equal ([int]$plan.candidateCount) $candidateIds.Count `
      "Plan '$planId' candidateCount does not match candidateAssetIds."
    Assert-Equal @($candidateIds | Sort-Object -Unique).Count $candidateIds.Count `
      "Plan '$planId' contains duplicate candidate IDs."
    foreach ($candidateId in $candidateIds) {
      Assert-True ($assetsById.ContainsKey($candidateId)) `
        "Plan '$planId' references asset '$candidateId' missing from feature snapshot."
    }

    $decisions = @($planResult.decisions)
    $decisionsById = Get-DecisionIndex -Decisions $decisions -PlanId $planId
    Assert-Equal $decisionsById.Count $candidateIds.Count `
      "Plan '$planId' must audit every candidate exactly once."
    Assert-SetEqual -Actual @($decisionsById.Keys) -Expected $candidateIds `
      -Message "Plan '$planId' decision IDs do not reconcile with candidate IDs."

    foreach ($decision in $decisions) {
      $highlightStatus = ([string]$decision.highlightStatus).Trim().ToLowerInvariant()
      Assert-True ($highlightStatus -in @('highlighted', 'not-highlighted')) `
        "Plan '$planId' asset '$([string]$decision.assetId)' has invalid highlight status '$highlightStatus'."
      Assert-True (-not [string]::IsNullOrWhiteSpace([string]$decision.reason)) `
        "Plan '$planId' asset '$([string]$decision.assetId)' has no audit reason."
    }

    $albumAssetIds = @($planResult.albumAssetIds | ForEach-Object { [string]$_ })
    Assert-Equal @($albumAssetIds | Sort-Object -Unique).Count $albumAssetIds.Count `
      "Plan '$planId' contains duplicate album asset IDs."
    Assert-SetEqual -Actual $albumAssetIds -Expected $candidateIds `
      -Message "Plan '$planId' albumAssetIds must equal its authoritative candidate IDs."

    $highlightIds = @($planResult.highlightAssetIds | ForEach-Object { [string]$_ })
    Assert-Equal @($highlightIds | Sort-Object -Unique).Count $highlightIds.Count `
      "Plan '$planId' contains duplicate highlight IDs."
    foreach ($highlightId in $highlightIds) {
      Assert-True ($decisionsById.ContainsKey($highlightId)) `
        "Plan '$planId' highlight '$highlightId' is not an authoritative candidate."
    }
    $highlightedFromDecisions = @(
      $decisions |
        Where-Object { ([string]$_.highlightStatus) -ieq 'highlighted' } |
        ForEach-Object { [string]$_.assetId }
    )
    Assert-SetEqual -Actual $highlightIds -Expected $highlightedFromDecisions `
      -Message "Plan '$planId' highlightAssetIds disagree with decision highlight statuses."

    $albumMemberTotal += $albumAssetIds.Count
    $highlightTotal += $highlightIds.Count
    $notHighlightedTotal += ($candidateIds.Count - $highlightIds.Count)
    $highlightReviews = Get-HighlightReviewDaySet `
      -HighlightReviewDays @($planResult.highlightReviewDays)
    $highlightReviewDayTotal += $highlightReviews.Count

    foreach ($highlightId in $highlightIds) {
      $feature = $assetsById[$highlightId]
      $decision = $decisionsById[$highlightId]
      Assert-True (-not [bool]$feature.hardReject) `
        "Hard-rejected asset '$highlightId' was highlighted in plan '$planId'."
      if ([double]$feature.qualityScore -lt $PreferredQuality) {
        Assert-True ([bool]$decision.coverageOverride) `
          "Low-quality highlighted asset '$highlightId' must be an explicit coverage override."
      }
      $highlightsGlobally.Add([pscustomobject]@{
        planId = $planId
        assetId = $highlightId
        feature = $feature
      })
    }

    $candidateFeatures = @($candidateIds | ForEach-Object { $assetsById[$_] })

    # Every day with an eligible, plan-owned candidate must have a highlight.
    # A day with only hard rejects must be surfaced for highlight review.
    foreach ($dayGroup in @($candidateFeatures | Group-Object sourceDay)) {
      $day = [string]$dayGroup.Name
      $active = @(
        $dayGroup.Group |
          Where-Object {
            -not (Test-HighlightOwnedByAnotherPlan `
              -Decision $decisionsById[[string]$_.assetId] `
              -PlanId $planId)
          }
      )
      if ($active.Count -eq 0) {
        continue
      }

      $eligible = @($active | Where-Object { -not [bool]$_.hardReject })
      $highlightedOnDay = @(
        $eligible |
          Where-Object {
            ([string]$decisionsById[[string]$_.assetId].highlightStatus) -ieq 'highlighted'
          }
      )
      if ($eligible.Count -gt 0) {
        Assert-True ($highlightedOnDay.Count -ge 1) `
          "Plan '$planId' has no eligible highlight for day '$day'."
      } else {
        Assert-True ($highlightReviews.Contains($day)) `
          "Plan '$planId' day '$day' has only hard rejects but is not marked for highlight review."
      }
    }

    # Required story beats receive a highlight unless every candidate is a hard
    # reject or its highlight is owned by a more specific plan.
    $requiredStoryAssets = @($candidateFeatures | Where-Object { [bool]$_.storyRequired })
    foreach ($storyGroup in @($requiredStoryAssets | Group-Object storyKey)) {
      $eligible = @(
        $storyGroup.Group |
          Where-Object {
            -not [bool]$_.hardReject -and
            -not (Test-HighlightOwnedByAnotherPlan `
              -Decision $decisionsById[[string]$_.assetId] `
              -PlanId $planId)
          }
      )
      if ($eligible.Count -eq 0) {
        continue
      }
      $highlightedForStory = @(
        $eligible |
          Where-Object {
            ([string]$decisionsById[[string]$_.assetId].highlightStatus) -ieq 'highlighted'
          }
      )
      Assert-True ($highlightedForStory.Count -ge 1) `
        "Plan '$planId' has no highlight for required story beat '$([string]$storyGroup.Name)'."
    }

    # Redundancy caps apply to exact copies, perceptual near-duplicates, shutter
    # bursts, and Live Photo/video capture units. The advisory highlight must be
    # at most WinnerEpsilon below the best eligible frame in that group.
    foreach ($groupField in @(
      'exactDuplicateKey',
      'nearDuplicateKey',
      'burstKey',
      'captureUnitKey'
    )) {
      $groupable = @(
        $candidateFeatures |
          Where-Object { -not [string]::IsNullOrWhiteSpace([string]$_.$groupField) }
      )
      foreach ($redundancyGroup in @($groupable | Group-Object -Property $groupField)) {
        $eligible = @(
          $redundancyGroup.Group |
            Where-Object {
              -not [bool]$_.hardReject -and
              -not (Test-HighlightOwnedByAnotherPlan `
                -Decision $decisionsById[[string]$_.assetId] `
                -PlanId $planId)
            }
        )
        if ($eligible.Count -eq 0) {
          continue
        }
        $highlightedInGroup = @(
          $eligible |
            Where-Object {
              ([string]$decisionsById[[string]$_.assetId].highlightStatus) -ieq 'highlighted'
            }
        )
        Assert-True ($highlightedInGroup.Count -le 1) `
          "Plan '$planId' highlighted more than one item from $groupField '$([string]$redundancyGroup.Name)'."
        if ($highlightedInGroup.Count -eq 1) {
          $bestScore = [double](
            $eligible |
              Measure-Object -Property qualityScore -Maximum
          ).Maximum
          $winnerScore = [double]$highlightedInGroup[0].qualityScore
          Assert-True ($winnerScore + $WinnerEpsilon -ge $bestScore) `
            "Plan '$planId' highlighted quality $winnerScore instead of $bestScore in $groupField '$([string]$redundancyGroup.Name)'."
        }

        if (
          $eligible.Count -ge 5 -and
          $groupField -in @('nearDuplicateKey', 'burstKey')
        ) {
          $compression = 1.0 - ($highlightedInGroup.Count / [double]$eligible.Count)
          $largeClusterHighlightCompression.Add($compression)
          Assert-True ($compression -ge 0.80) `
            "Plan '$planId' compressed large cluster '$([string]$redundancyGroup.Name)' by less than 80%."
        }
      }
    }
  }

  # No raw asset and no canonical content may be highlighted in two plans unless
  # the feature explicitly opts into sharing.
  foreach ($assetGroup in @($highlightsGlobally | Group-Object assetId)) {
    $sharingAllowed = @($assetGroup.Group | Where-Object { [bool]$_.feature.allowShared }).Count -gt 0
    if (-not $sharingAllowed) {
      Assert-True ($assetGroup.Count -le 1) `
        "Asset '$([string]$assetGroup.Name)' is highlighted across multiple plans."
    }
  }
  foreach ($contentGroup in @($highlightsGlobally | Group-Object { [string]$_.feature.contentKey })) {
    $sharingAllowed = @($contentGroup.Group | Where-Object { [bool]$_.feature.allowShared }).Count -gt 0
    if (-not $sharingAllowed) {
      Assert-True ($contentGroup.Count -le 1) `
        "Content '$([string]$contentGroup.Name)' is highlighted across multiple plans."
    }
  }

  $minimumHighlightCompression = if ($largeClusterHighlightCompression.Count -gt 0) {
    [Math]::Round(
      [double]($largeClusterHighlightCompression | Measure-Object -Minimum).Minimum,
      4
    )
  } else {
    $null
  }

  return [pscustomobject]@{
    planCount = $plansById.Count
    candidateCount = $candidateTotal
    albumMemberCount = $albumMemberTotal
    highlightCount = $highlightTotal
    notHighlightedCount = $notHighlightedTotal
    highlightReviewDayCount = $highlightReviewDayTotal
    minimumLargeClusterHighlightCompression = $minimumHighlightCompression
    idSignature = Get-IdSignature -Result $Result
    semanticSignature = Get-SemanticSignature -Result $Result -AssetsById $assetsById
  }
}

function Copy-JsonObject {
  param([Parameter(Mandatory = $true)][object]$Value)

  return $Value | ConvertTo-Json -Depth 30 -Compress | ConvertFrom-Json
}

function Get-ShuffledArray {
  param(
    [AllowEmptyCollection()][object[]]$Items,
    [Parameter(Mandatory = $true)][int]$Seed
  )

  $result = @($Items)
  $random = [Random]::new($Seed)
  for ($i = $result.Count - 1; $i -gt 0; $i--) {
    $j = $random.Next($i + 1)
    $temporary = $result[$i]
    $result[$i] = $result[$j]
    $result[$j] = $temporary
  }
  return @($result)
}

function Assert-RunnerIsOffline {
  param([Parameter(Mandatory = $true)][string]$Path)

  if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) {
    throw "Runner script does not exist: $Path"
  }

  $tokens = $null
  $parseErrors = $null
  $ast = [Management.Automation.Language.Parser]::ParseFile(
    $Path,
    [ref]$tokens,
    [ref]$parseErrors
  )
  Assert-Equal @($parseErrors).Count 0 'Runner script has PowerShell parse errors.'

  $forbiddenCommands = @(
    'Invoke-RestMethod',
    'Invoke-WebRequest',
    'Start-BitsTransfer',
    'curl',
    'curl.exe',
    'wget',
    'wget.exe',
    'ssh',
    'ssh.exe',
    'scp',
    'scp.exe',
    'docker',
    'docker.exe'
  )
  $commandAsts = @(
    $ast.FindAll({
      param($node)
      return $node -is [Management.Automation.Language.CommandAst]
    }, $true)
  )
  foreach ($commandAst in $commandAsts) {
    $commandName = $commandAst.GetCommandName()
    if (-not [string]::IsNullOrWhiteSpace($commandName)) {
      Assert-True ($commandName -notin $forbiddenCommands) `
        "Offline runner contains forbidden command '$commandName'."
    }
  }

  $source = Get-Content -LiteralPath $Path -Raw -Encoding UTF8
  Assert-True ($source -notmatch '(?i)System\.Net\.(?:Http\.HttpClient|WebClient)') `
    'Offline runner contains a direct .NET network client.'
}

function Invoke-OfflineRunner {
  param(
    [Parameter(Mandatory = $true)][string]$Path,
    [Parameter(Mandatory = $true)][string]$PlanPath,
    [Parameter(Mandatory = $true)][string]$FeaturesPath,
    [Parameter(Mandatory = $true)][string]$OutputPath
  )

  Assert-True ($OutputPath -cne $PlanPath -and $OutputPath -cne $FeaturesPath) `
    'Runner output must not overwrite either input.'
  $planHashBefore = Get-FileDigest $PlanPath
  $featuresHashBefore = Get-FileDigest $FeaturesPath

  # These functions shadow the standard commands in the runner's child scope.
  # The AST check above is the first guard; these are a runtime tripwire.
  function Invoke-RestMethod { throw 'NETWORK ACCESS FORBIDDEN IN CURATION CONTRACT TEST' }
  function Invoke-WebRequest { throw 'NETWORK ACCESS FORBIDDEN IN CURATION CONTRACT TEST' }

  & $Path `
    -AlbumPlanPath $PlanPath `
    -AssetFeaturesPath $FeaturesPath `
    -OutputPath $OutputPath `
    -Offline

  Assert-True (Test-Path -LiteralPath $OutputPath -PathType Leaf) `
    "Runner did not create expected output '$OutputPath'."
  Assert-Equal (Get-FileDigest $PlanPath) $planHashBefore `
    'Runner modified album-plan input.'
  Assert-Equal (Get-FileDigest $FeaturesPath) $featuresHashBefore `
    'Runner modified feature-snapshot input.'

  return Read-JsonFile $OutputPath
}

function Assert-ContractRejects {
  param(
    [Parameter(Mandatory = $true)][string]$Name,
    [Parameter(Mandatory = $true)][object]$InvalidResult,
    [Parameter(Mandatory = $true)][string]$ExpectedMessagePattern,
    [Parameter(Mandatory = $true)][object[]]$Plans,
    [Parameter(Mandatory = $true)][object[]]$Assets,
    [double]$WinnerEpsilon = 0.02,
    [double]$PreferredQuality = 0.55
  )

  $caught = $null
  try {
    $null = Test-VisualCurationResult `
      -Plans $Plans `
      -Assets $Assets `
      -Result $InvalidResult `
      -WinnerEpsilon $WinnerEpsilon `
      -PreferredQuality $PreferredQuality
  } catch {
    $caught = $_
  }

  Assert-True ($null -ne $caught) "Negative control '$Name' was incorrectly accepted."
  Assert-True ($caught.Exception.Message -match $ExpectedMessagePattern) `
    "Negative control '$Name' failed for an unexpected reason: $($caught.Exception.Message)"
}

$plans = Read-JsonFile $albumPlanPath
$featureDocument = Read-JsonFile $assetFeaturesPath
$assets = @($featureDocument.assets)
$goldenResult = Read-JsonFile $goldenResultPath
$candidateResult = Read-JsonFile $ResultPath

$inputHashesBefore = @{
  albumPlan = Get-FileDigest $albumPlanPath
  assetFeatures = Get-FileDigest $assetFeaturesPath
  goldenResult = Get-FileDigest $goldenResultPath
}

$goldenMetrics = Test-VisualCurationResult `
  -Plans $plans `
  -Assets $assets `
  -Result $goldenResult `
  -WinnerEpsilon $QualityEpsilon `
  -PreferredQuality $MinimumPreferredQuality

$candidateMetrics = Test-VisualCurationResult `
  -Plans $plans `
  -Assets $assets `
  -Result $candidateResult `
  -WinnerEpsilon $QualityEpsilon `
  -PreferredQuality $MinimumPreferredQuality

Assert-Equal $candidateMetrics.idSignature $goldenMetrics.idSignature `
  'Candidate membership or highlights do not match the golden contract fixture.'

Assert-Equal (Get-FileDigest $albumPlanPath) $inputHashesBefore.albumPlan `
  'Contract validation modified album-plan fixture.'
Assert-Equal (Get-FileDigest $assetFeaturesPath) $inputHashesBefore.assetFeatures `
  'Contract validation modified asset-feature fixture.'
Assert-Equal (Get-FileDigest $goldenResultPath) $inputHashesBefore.goldenResult `
  'Contract validation modified golden-result fixture.'

# Negative controls prove that the important gates are live. These objects
# exist only in memory; the golden fixture itself remains byte-for-byte intact.
$negativeControlsPassed = 0

$badBurst = Copy-JsonObject -Value $goldenResult
$badBurstPlan = @($badBurst.plans | Where-Object { $_.planId -eq 'month:2025-07' })[0]
$badBurstDecision = @($badBurstPlan.decisions | Where-Object { $_.assetId -eq 'm-burst-05' })[0]
$badBurstDecision.highlightStatus = 'highlighted'
$badBurstDecision.reason = 'incorrect-second-burst-frame'
$badBurstPlan.highlightAssetIds = @($badBurstPlan.highlightAssetIds) + @('m-burst-05')
Assert-ContractRejects `
  -Name 'burst cap' `
  -InvalidResult $badBurst `
  -ExpectedMessagePattern 'highlighted more than one item from nearDuplicateKey' `
  -Plans $plans `
  -Assets $assets `
  -WinnerEpsilon $QualityEpsilon `
  -PreferredQuality $MinimumPreferredQuality
$negativeControlsPassed++

$badStory = Copy-JsonObject -Value $goldenResult
$badStoryPlan = @($badStory.plans | Where-Object { $_.planId -eq 'trip:fixture-roadtrip' })[0]
$badStoryDecision = @($badStoryPlan.decisions | Where-Object { $_.assetId -eq 't-day2-evening' })[0]
$badStoryDecision.highlightStatus = 'not-highlighted'
$badStoryDecision.reason = 'incorrect-story-loss'
$badStoryPlan.highlightAssetIds = @(
  $badStoryPlan.highlightAssetIds | Where-Object { $_ -ne 't-day2-evening' }
)
Assert-ContractRejects `
  -Name 'required story coverage' `
  -InvalidResult $badStory `
  -ExpectedMessagePattern "no highlight for required story beat 'day2-evening'" `
  -Plans $plans `
  -Assets $assets `
  -WinnerEpsilon $QualityEpsilon `
  -PreferredQuality $MinimumPreferredQuality
$negativeControlsPassed++

$badMembership = Copy-JsonObject -Value $goldenResult
$badMembershipPlan = @(
  $badMembership.plans | Where-Object { $_.planId -eq 'trip:fixture-roadtrip' }
)[0]
$badMembershipPlan.albumAssetIds = @($badMembershipPlan.highlightAssetIds)
Assert-ContractRejects `
  -Name 'album membership pruning' `
  -InvalidResult $badMembership `
  -ExpectedMessagePattern 'albumAssetIds must equal its authoritative candidate IDs' `
  -Plans $plans `
  -Assets $assets `
  -WinnerEpsilon $QualityEpsilon `
  -PreferredQuality $MinimumPreferredQuality
$negativeControlsPassed++

$badOverlapPlans = Copy-JsonObject -Value $plans
$badOverlapInputPlan = @(
  $badOverlapPlans | Where-Object { $_.planId -eq 'month:2025-07' }
)[0]
$badOverlapInputPlan.candidateCount = 12
$badOverlapInputPlan.candidateAssetIds = @(
  $badOverlapInputPlan.candidateAssetIds
) + @('shared-landmark')
$badOverlap = Copy-JsonObject -Value $goldenResult
$badOverlapPlan = @($badOverlap.plans | Where-Object { $_.planId -eq 'month:2025-07' })[0]
$badOverlapPlan.albumAssetIds = @($badOverlapPlan.albumAssetIds) + @('shared-landmark')
$badOverlapPlan.highlightAssetIds = @($badOverlapPlan.highlightAssetIds) + @('shared-landmark')
$badOverlapPlan.decisions = @($badOverlapPlan.decisions) + @(
  [pscustomobject]@{
    assetId = 'shared-landmark'
    highlightStatus = 'highlighted'
    reason = 'incorrect-cross-plan-highlight'
    coverageOverride = $false
    highlightOwnerPlanId = 'month:2025-07'
  }
)
Assert-ContractRejects `
  -Name 'cross-plan highlight overlap' `
  -InvalidResult $badOverlap `
  -ExpectedMessagePattern "Asset 'shared-landmark' is highlighted across multiple plans" `
  -Plans $badOverlapPlans `
  -Assets $assets `
  -WinnerEpsilon $QualityEpsilon `
  -PreferredQuality $MinimumPreferredQuality
$negativeControlsPassed++

$badHardReject = Copy-JsonObject -Value $goldenResult
$badHardRejectPlan = @($badHardReject.plans | Where-Object { $_.planId -eq 'trip:fixture-roadtrip' })[0]
$badHardRejectDecision = @($badHardRejectPlan.decisions | Where-Object { $_.assetId -eq 't-day2-corrupt' })[0]
$badHardRejectDecision.highlightStatus = 'highlighted'
$badHardRejectDecision.reason = 'incorrect-high-score-winner'
$badHardRejectPlan.highlightAssetIds = @(
  $badHardRejectPlan.highlightAssetIds
) + @('t-day2-corrupt')
Assert-ContractRejects `
  -Name 'hard reject safety' `
  -InvalidResult $badHardReject `
  -ExpectedMessagePattern "Hard-rejected asset 't-day2-corrupt'" `
  -Plans $plans `
  -Assets $assets `
  -WinnerEpsilon $QualityEpsilon `
  -PreferredQuality $MinimumPreferredQuality
$negativeControlsPassed++

$badMutation = Copy-JsonObject -Value $goldenResult
$badMutation.apiWriteOperations = 1
Assert-ContractRejects `
  -Name 'Immich write operation' `
  -InvalidResult $badMutation `
  -ExpectedMessagePattern 'zero API write operations' `
  -Plans $plans `
  -Assets $assets `
  -WinnerEpsilon $QualityEpsilon `
  -PreferredQuality $MinimumPreferredQuality
$negativeControlsPassed++

$badAudit = Copy-JsonObject -Value $goldenResult
$badAuditPlan = @($badAudit.plans | Where-Object { $_.planId -eq 'month:2025-07' })[0]
$badAuditPlan.decisions = @(
  $badAuditPlan.decisions | Where-Object { $_.assetId -ne 'm-portrait' }
)
Assert-ContractRejects `
  -Name 'candidate audit reconciliation' `
  -InvalidResult $badAudit `
  -ExpectedMessagePattern 'audit every candidate exactly once' `
  -Plans $plans `
  -Assets $assets `
  -WinnerEpsilon $QualityEpsilon `
  -PreferredQuality $MinimumPreferredQuality
$negativeControlsPassed++

$invarianceRunsPassed = 0
$renameInvariancePassed = $false

if (-not [string]::IsNullOrWhiteSpace($RunnerScript)) {
  $resolvedRunner = (Resolve-Path -LiteralPath $RunnerScript).Path
  Assert-RunnerIsOffline -Path $resolvedRunner

  $testRoot = Join-Path ([IO.Path]::GetTempPath()) (
    'immich-visual-curation-contract-' + [guid]::NewGuid().ToString('N')
  )
  [void](New-Item -ItemType Directory -Path $testRoot)
  try {
    $basePlanPath = Join-Path $testRoot 'base-plan.json'
    $baseFeaturesPath = Join-Path $testRoot 'base-features.json'
    $baseOutputPath = Join-Path $testRoot 'base-result.json'
    $plans | ConvertTo-Json -Depth 30 | Set-Content -LiteralPath $basePlanPath -Encoding UTF8
    $featureDocument | ConvertTo-Json -Depth 30 | Set-Content -LiteralPath $baseFeaturesPath -Encoding UTF8

    $baseRunnerResult = Invoke-OfflineRunner `
      -Path $resolvedRunner `
      -PlanPath $basePlanPath `
      -FeaturesPath $baseFeaturesPath `
      -OutputPath $baseOutputPath
    $baseRunnerMetrics = Test-VisualCurationResult `
      -Plans $plans `
      -Assets $assets `
      -Result $baseRunnerResult `
      -WinnerEpsilon $QualityEpsilon `
      -PreferredQuality $MinimumPreferredQuality
    Assert-Equal $baseRunnerMetrics.idSignature $goldenMetrics.idSignature `
      'Runner base membership or highlights do not match the golden contract fixture.'

    for ($run = 1; $run -le $ShuffleRuns; $run++) {
      $shuffledPlans = Copy-JsonObject $plans
      foreach ($plan in $shuffledPlans) {
        $plan.candidateAssetIds = @(
          Get-ShuffledArray -Items @($plan.candidateAssetIds) -Seed (10000 + ($run * 31))
        )
      }
      $shuffledPlans = @(
        Get-ShuffledArray -Items $shuffledPlans -Seed (20000 + ($run * 37))
      )

      $shuffledFeatures = Copy-JsonObject $featureDocument
      $shuffledFeatures.assets = @(
        Get-ShuffledArray -Items @($shuffledFeatures.assets) -Seed (30000 + ($run * 41))
      )

      $shufflePlanPath = Join-Path $testRoot "shuffle-$run-plan.json"
      $shuffleFeaturesPath = Join-Path $testRoot "shuffle-$run-features.json"
      $shuffleOutputPath = Join-Path $testRoot "shuffle-$run-result.json"
      $shuffledPlans | ConvertTo-Json -Depth 30 | Set-Content -LiteralPath $shufflePlanPath -Encoding UTF8
      $shuffledFeatures | ConvertTo-Json -Depth 30 | Set-Content -LiteralPath $shuffleFeaturesPath -Encoding UTF8

      $shuffleResult = Invoke-OfflineRunner `
        -Path $resolvedRunner `
        -PlanPath $shufflePlanPath `
        -FeaturesPath $shuffleFeaturesPath `
        -OutputPath $shuffleOutputPath
      $shuffleMetrics = Test-VisualCurationResult `
        -Plans $shuffledPlans `
        -Assets @($shuffledFeatures.assets) `
        -Result $shuffleResult `
        -WinnerEpsilon $QualityEpsilon `
        -PreferredQuality $MinimumPreferredQuality
      Assert-Equal $shuffleMetrics.idSignature $baseRunnerMetrics.idSignature `
        "Input-order invariance failed on shuffle run $run."
      $invarianceRunsPassed++
    }

    # Rename every filename and asset ID while preserving content and visual
    # features. Compare semantic content, not the arbitrary representative ID
    # chosen among byte-identical copies.
    $renamedPlans = Copy-JsonObject $plans
    $renamedFeatures = Copy-JsonObject $featureDocument
    $renameMap = [Collections.Generic.Dictionary[string, string]]::new(
      [StringComparer]::OrdinalIgnoreCase
    )
    $renameCounter = 1
    foreach ($asset in @($renamedFeatures.assets | Sort-Object assetId)) {
      $oldId = [string]$asset.assetId
      $newId = 'renamed-asset-{0:d3}' -f $renameCounter
      $renameMap.Add($oldId, $newId)
      $asset.assetId = $newId
      $asset.originalFileName = 'unrelated-name-{0:d3}.bin' -f $renameCounter
      $renameCounter++
    }
    foreach ($plan in $renamedPlans) {
      $mappedIds = [Collections.Generic.List[string]]::new()
      foreach ($oldCandidateId in @($plan.candidateAssetIds)) {
        $mappedIds.Add($renameMap[[string]$oldCandidateId])
      }
      $plan.candidateAssetIds = @($mappedIds)
    }

    $renamedPlanPath = Join-Path $testRoot 'renamed-plan.json'
    $renamedFeaturesPath = Join-Path $testRoot 'renamed-features.json'
    $renamedOutputPath = Join-Path $testRoot 'renamed-result.json'
    $renamedPlans | ConvertTo-Json -Depth 30 | Set-Content -LiteralPath $renamedPlanPath -Encoding UTF8
    $renamedFeatures | ConvertTo-Json -Depth 30 | Set-Content -LiteralPath $renamedFeaturesPath -Encoding UTF8

    $renamedResult = Invoke-OfflineRunner `
      -Path $resolvedRunner `
      -PlanPath $renamedPlanPath `
      -FeaturesPath $renamedFeaturesPath `
      -OutputPath $renamedOutputPath
    $renamedMetrics = Test-VisualCurationResult `
      -Plans $renamedPlans `
      -Assets @($renamedFeatures.assets) `
      -Result $renamedResult `
      -WinnerEpsilon $QualityEpsilon `
      -PreferredQuality $MinimumPreferredQuality
    Assert-Equal $renamedMetrics.semanticSignature $baseRunnerMetrics.semanticSignature `
      'Asset-ID/filename rename invariance failed.'
    $renameInvariancePassed = $true
  } finally {
    if (
      (Test-Path -LiteralPath $testRoot) -and
      ([IO.Path]::GetFullPath($testRoot)).StartsWith([IO.Path]::GetFullPath([IO.Path]::GetTempPath())) -and
      (Split-Path -Leaf $testRoot) -like 'immich-visual-curation-contract-*'
    ) {
      Remove-Item -LiteralPath $testRoot -Recurse -Force
    }
  }
}

Write-Host ''
Write-Host 'Visual curation contract: PASS'
Write-Host "  Plans: $($candidateMetrics.planCount)"
Write-Host "  Candidates audited: $($candidateMetrics.candidateCount)"
Write-Host "  Album members: $($candidateMetrics.albumMemberCount)"
Write-Host "  Highlights: $($candidateMetrics.highlightCount)"
Write-Host "  Not highlighted: $($candidateMetrics.notHighlightedCount)"
Write-Host "  Highlight-review days: $($candidateMetrics.highlightReviewDayCount)"
Write-Host "  Minimum large-cluster highlight compression: $($candidateMetrics.minimumLargeClusterHighlightCompression)"
Write-Host '  Cross-plan highlight raw/content overlap: 0'
Write-Host '  Immich API writes: 0'
Write-Host "  Negative controls rejected: $negativeControlsPassed/7"
if (-not [string]::IsNullOrWhiteSpace($RunnerScript)) {
  Write-Host "  Input-order invariance runs: $invarianceRunsPassed/$ShuffleRuns"
  Write-Host "  ID/filename rename invariance: $renameInvariancePassed"
} else {
  Write-Host '  Runner not supplied: golden contract and validator self-test only.'
}
