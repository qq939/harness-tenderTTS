$ErrorActionPreference = 'Stop'
$log = 'C:\Users\qq939\Downloads\hermitclaw\logs\ocs-lan-update.log'
$targets = @(
    'C:\Users\qq939\Downloads\hermitclaw\workspaces\19082-ocs\lan_base.txt',
    'C:\Users\qq939\Downloads\hermitclaw\workspaces\19086-obsvideo\lan_base.txt'
)
try {
    $ip = Get-NetIPAddress -AddressFamily IPv4 |
        Where-Object {
            $_.IPAddress -notmatch '^(127\.|169\.254\.|172\.)' -and
            $_.InterfaceAlias -notmatch 'WSL|Tailscale|Loopback|vEthernet'
        } |
        Sort-Object -Property @{Expression = { if ($_.InterfaceAlias -eq 'Ethernet') { 0 } else { 1 } }} |
        Select-Object -First 1 -ExpandProperty IPAddress
    if (-not $ip) { throw 'no LAN IPv4 found' }
    $stamp = Get-Date -Format 'yyyy-MM-dd HH:mm:ss'
    foreach ($p in $targets) {
        $port = if ($p -match '19082') { '19082' } else { '19086' }
        $base = "http://${ip}:${port}"
        # 原子替换：先写同目录临时文件再 rename，避免容器轮询时读到写一半/空文件
        $tmp = "$p.tmp-$PID"
        Set-Content -Path $tmp -Value $base -Encoding ASCII -NoNewline
        Move-Item -LiteralPath $tmp -Destination $p -Force
        Add-Content -Path $log -Value "[$stamp] $p -> $base" -Encoding UTF8
    }
} catch {
    Add-Content -Path $log -Value "[$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] ERROR $_" -Encoding UTF8
    exit 1
}
