param(
    [string]$TvHost = "192.168.8.203",
    [int]$Port = 18099
)

$ErrorActionPreference = "Stop"
$url = "http://${TvHost}:${Port}/registry"
$r = Invoke-RestMethod -Uri $url -TimeoutSec 10

# 1.41 当前已验收顺序的基线快照；这里只防“顺序被改动”，不新增排序规则。
$baselineOrder = @("oas", "obs", "ocs", "ods", "201", "202")
$names = @($r.servers | ForEach-Object { $_.name })
Write-Host ("order actual  : " + ($names -join "/"))
Write-Host ("order baseline: " + ($baselineOrder -join "/"))
if (($names -join ",") -ne ($baselineOrder -join ",")) {
    throw "server order changed from 1.41 baseline: $($names -join ',')"
}

Write-Host ("probe_audit: " + $r.probe_audit)
foreach ($s in $r.servers) {
    Write-Host ("{0,-3} lan={1,-32} public={2,-30} probed={3} status={4}" -f `
        $s.name, $s.lan, $s.public, $s.probed, $s.status)
    if ([string]::IsNullOrWhiteSpace($s.lan) -and [string]::IsNullOrWhiteSpace($s.public)) {
        throw "$($s.name) has neither LAN nor public address"
    }
}

$mustReach = @("oas", "obs", "ocs", "ods", "202")
foreach ($name in $mustReach) {
    $s = $r.servers | Where-Object { $_.name -eq $name }
    if (-not $s) { throw "missing server $name" }
    if (-not $s.reachable) { throw "$name is not reachable: $($s.status)" }
    if ($s.status -notin @("内网", "公网")) { throw "$name unexpected status: $($s.status)" }
    if (-not $s.probed) { throw "$name must be actually probed" }
}

$s201 = $r.servers | Where-Object { $_.name -eq "201" }
if (-not $s201) { throw "missing server 201" }
if ($s201.probed) { throw "201 must never be probed" }
if ($s201.reachable -or $s201.selectable) { throw "201 must stay registry-only" }
if ($s201.status -ne "未探测（201 禁测）") { throw "201 status mismatch: $($s201.status)" }
if ([string]::IsNullOrWhiteSpace($s201.lan) -and [string]::IsNullOrWhiteSpace($s201.public)) {
    throw "201 registry address was dropped"
}
if ($r.probe_audit -match "201:(LAN|PUB)") { throw "201 appears in probe targets" }
if ($r.probe_audit -notmatch "201=SKIP") { throw "201 skip marker missing from probe audit" }
if ($r.probed_count -ne 5) { throw "probed_count expected 5, got $($r.probed_count)" }
if ($r.unprobed_count -ne 1) { throw "unprobed_count expected 1, got $($r.unprobed_count)" }
if ($r.reachable_count -ne 5) { throw "reachable_count expected 5, got $($r.reachable_count)" }

Write-Host "PASS: 1.41 order unchanged, all registry items kept, 5 probed/reachable, 201 unprobed/zero-HTTP"
