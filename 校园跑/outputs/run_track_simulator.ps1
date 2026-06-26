$ErrorActionPreference = "Stop"

$isAdmin = ([Security.Principal.WindowsPrincipal] [Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
    [Security.Principal.WindowsBuiltInRole]::Administrator
)

if (-not $isAdmin) {
    Start-Process powershell.exe -Verb RunAs -ArgumentList @(
        "-NoProfile",
        "-ExecutionPolicy", "Bypass",
        "-File", "`"$PSCommandPath`""
    )
    exit
}

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$Simulator = Join-Path $ScriptDir "ios_track_location_simulator.py"
$DeviceUdid = "00008112-001A39582E22601E"
$TunnelStarter = Join-Path $ScriptDir "start_ios_tunneld_as_admin.ps1"

$TunnelListening = $false
try {
    $TunnelListening = [bool](Get-NetTCPConnection -LocalPort 49151 -State Listen -ErrorAction SilentlyContinue)
} catch {
    $TunnelListening = $false
}

if (-not $TunnelListening) {
    Write-Host "iOS tunnel is not running yet. Opening the administrator startup window..."
    powershell.exe -NoProfile -ExecutionPolicy Bypass -File $TunnelStarter
    Start-Sleep -Seconds 3
}

$TunnelInfo = $null
for ($i = 0; $i -lt 20; $i++) {
    try {
        $TunnelResponse = Invoke-RestMethod -Uri "http://127.0.0.1:49151/" -TimeoutSec 2
        $TunnelInfo = $TunnelResponse.$DeviceUdid | Select-Object -First 1
        if ($TunnelInfo) {
            break
        }
    } catch {
        Start-Sleep -Seconds 1
    }
}

if (-not $TunnelInfo) {
    Write-Host "Could not read the iOS tunnel address from http://127.0.0.1:49151/."
    Write-Host "Keep the administrator tunneld window open, then run this script again."
    exit 1
}

$RsdHost = $TunnelInfo."tunnel-address"
$RsdPort = $TunnelInfo."tunnel-port"
Write-Host "Using RSD tunnel ${RsdHost}:${RsdPort}"

python $Simulator --rsd-host $RsdHost --rsd-port $RsdPort
