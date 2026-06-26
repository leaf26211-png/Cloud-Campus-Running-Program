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

python -m pymobiledevice3 remote tunneld --daemonize --host 127.0.0.1 --port 49151 --protocol tcp

Write-Host ""
Write-Host "pymobiledevice3 tunneld has been started on 127.0.0.1:49151."
Write-Host "You can now run run_track_simulator.ps1 from a normal PowerShell window."
Read-Host "Press Enter to close"
