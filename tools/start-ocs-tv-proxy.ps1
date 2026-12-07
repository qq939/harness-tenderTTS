$ErrorActionPreference = 'SilentlyContinue'
$port = 18199
$listening = Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue
if (-not $listening) {
    $py = (Get-Command py -ErrorAction SilentlyContinue).Source
    if (-not $py) { $py = (Get-Command python -ErrorAction SilentlyContinue).Source }
    if ($py) {
        Start-Process -FilePath $py -ArgumentList 'C:\Users\qq939\Downloads\hermitclaw\tools\ocs-tv-proxy.py' -WindowStyle Hidden
    }
}
