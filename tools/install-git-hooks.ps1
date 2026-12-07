# 把 harness/hermit 的 commit-msg 三段式校验装进某个 git 仓库（Windows 版）。
# 用法：
#   powershell -ExecutionPolicy Bypass -File tools\install-git-hooks.ps1
#   powershell -ExecutionPolicy Bypass -File tools\install-git-hooks.ps1 -Repo C:\path\to\repo
# 说明：复制到 <repo>\.git\hooks\commit-msg，不改 core.hooksPath；幂等，可重复执行。
param(
    [string]$Repo = ""
)

$ErrorActionPreference = "Stop"

$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$repoRoot = Split-Path -Parent $scriptDir
if (-not $Repo) { $Repo = $repoRoot }

$hookSrc = Join-Path $repoRoot "config\rules\commit-msg"
if (-not (Test-Path $hookSrc)) {
    throw "找不到 hook 源文件：$hookSrc"
}

git -C $Repo rev-parse --is-inside-work-tree 2>$null | Out-Null
if ($LASTEXITCODE -ne 0) { throw "不是 git 仓库：$Repo" }

$hooksDir = (git -C $Repo rev-parse --git-path hooks).Trim()
if (-not [System.IO.Path]::IsPathRooted($hooksDir)) {
    $hooksDir = Join-Path $Repo $hooksDir
}
New-Item -ItemType Directory -Force -Path $hooksDir | Out-Null

$hookDst = Join-Path $hooksDir "commit-msg"
# 统一成 LF，避免 Git for Windows 的 sh 读到 CRLF 后 shebang 失效
$content = (Get-Content -Raw -Encoding UTF8 $hookSrc) -replace "`r`n", "`n"
[System.IO.File]::WriteAllText($hookDst, $content, (New-Object System.Text.UTF8Encoding($false)))

Write-Host "已安装 commit-msg -> $hookDst"
Write-Host "自测：git commit --allow-empty -m 'x' 应被拒绝（缺三段式）"
