# Stage6 QA detached long-duration harness. Run only after root confirms candidate.
[CmdletBinding()]
param(
    [Parameter(Mandatory=$true)][ValidatePattern('^[a-f0-9]{7,40}$')][string]$ExpectedCommit,
    [Parameter(Mandatory=$true)][ValidatePattern('^[a-zA-Z0-9-]{1,60}$')][string]$RunName,
    [ValidateRange(1,3600)][int]$Seconds=3600,
    [ValidateRange(1,1000)][int]$MinimumTransitions=100
)
$ErrorActionPreference='Stop'
$root=(Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
if ($root -notlike '*\freedom-web') { throw 'Unexpected QA checkout root' }
Push-Location -LiteralPath $root
try {
    $commit=(git rev-parse HEAD).Trim()
    if ($LASTEXITCODE -ne 0 -or -not $commit.StartsWith($ExpectedCommit)) { throw "Wrong source: $commit" }
    $python=(Resolve-Path -LiteralPath (Join-Path $root '.stage\venv\Scripts\python.exe')).Path
    $evidence=Join-Path $root 'evidence-stage6'
    if (-not (Test-Path -LiteralPath $evidence -PathType Container)) { throw 'Missing QA evidence root' }
    $out=Join-Path $evidence $RunName
    if (Test-Path -LiteralPath $out) { throw 'Run name exists; never overwrite another run' }
    $built=Get-ChildItem -LiteralPath (Join-Path $root 'web\dist\assets') -File | Where-Object Name -Like 'index-*' | Select-Object Name,Length
    if (-not $built) { throw 'Missing preview build' }
    # Preflight: do not touch an existing QA process or an occupied port.
    & $python -c 'import socket,psutil; assert psutil.virtual_memory().percent<85,"RAM headroom low"; s=socket.socket(); s.setsockopt(socket.SOL_SOCKET,socket.SO_EXCLUSIVEADDRUSE,1); s.bind(("127.0.0.1",8786)); s.close()'
    if ($LASTEXITCODE -ne 0) { throw 'QA port or headroom preflight failed' }
    New-Item -ItemType Directory -Path $out | Out-Null
    $stdout=Join-Path $out 'stdout.log'
    $stderr=Join-Path $out 'stderr.log'
    $env:PYTHONIOENCODING='utf8'
    $env:PYTHONUNBUFFERED='1'
    $env:FM_STAGE6_QA_PORT='8786'
    $args=@('-u','-m','web_tests.browser_stage6_audio','native','--seconds',[string]$Seconds,'--minimum',[string]$MinimumTransitions,'--capture','--mixed','--out',('"' + $out + '"'))
    $p=Start-Process -FilePath $python -ArgumentList $args -WorkingDirectory $root -WindowStyle Hidden -RedirectStandardOutput $stdout -RedirectStandardError $stderr -PassThru
    $metadata=[ordered]@{
        source_commit=$commit
        assets=$built
        pid=$p.Id
        created_local=(Get-Date).ToString('o')
        expected_seconds=$Seconds
        minimum_natural_transitions=$MinimumTransitions
        mode='synthetic local Chromium iPhone UA, native MediaElement capture, not hardware'
        port=8786
        stdout='stdout.log'
        stderr='stderr.log'
        checkpoint='native-endurance-mixed.json'
        status='launched_not_verified'
    }
    $metadata | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath (Join-Path $out 'launch.json') -Encoding utf8
    $metadata | ConvertTo-Json -Depth 4
}
finally { Pop-Location }
