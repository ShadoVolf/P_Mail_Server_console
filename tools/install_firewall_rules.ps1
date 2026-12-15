<#
.SYNOPSIS
    Adds Windows 10 firewall inbound rules for P Mail Server:
    SMTP + POP3 (mail) and the web console (FastAPI/uvicorn).

.DESCRIPTION
    Run as Administrator. Port numbers are read from config.json
    (next to the exe or next to this script). If config.json is not
    found, application defaults are used:
    SMTP 8025, POP3 8110, IMAP 8143, Web 8080.

    Usage:
      powershell -ExecutionPolicy Bypass -File .\install_firewall_rules.ps1
      powershell -ExecutionPolicy Bypass -File .\install_firewall_rules.ps1 -ConfigPath "C:\path\to\config.json"

    To remove the rules later:
      powershell -ExecutionPolicy Bypass -File .\remove_firewall_rules.ps1
#>

#Requires -RunAsAdministrator
param(
    [string]$ConfigPath = ""
)

$ErrorActionPreference = 'Stop'

# --- locate config.json -----------------------------------------------------
if (-not $ConfigPath) {
    $candidates = @()
    if ($PSScriptRoot) { $candidates += (Join-Path $PSScriptRoot 'config.json') }
    $candidates += (Join-Path (Get-Location) 'config.json')
    foreach ($c in $candidates) {
        if (Test-Path $c) { $ConfigPath = $c; break }
    }
}

$smtpPort = 8025
$pop3Port = 8110
$imapPort = 8143
$webPort  = 8080

if ($ConfigPath -and (Test-Path $ConfigPath)) {
    Write-Host "Reading ports from: $ConfigPath"
    $cfg = Get-Content $ConfigPath -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($cfg.settings.smtp_port) { $smtpPort = [int]$cfg.settings.smtp_port }
    if ($cfg.settings.pop3_port) { $pop3Port = [int]$cfg.settings.pop3_port }
    if ($cfg.settings.imap_port) { $imapPort = [int]$cfg.settings.imap_port }
    if ($cfg.webui.port)         { $webPort  = [int]$cfg.webui.port }
}
else {
    Write-Warning "config.json not found, using defaults: SMTP $smtpPort, POP3 $pop3Port, Web $webPort"
}

# --- rules -------------------------------------------------------------------
# All services are TCP. Inbound direction: clients (Outlook/Thunderbird,
# browsers) connect TO the server.
$rules = @(
    @{ Name = 'P Mail Server - SMTP (TCP)';        Port = $smtpPort },
    @{ Name = 'P Mail Server - POP3 (TCP)';        Port = $pop3Port },
    @{ Name = 'P Mail Server - IMAP (TCP)';        Port = $imapPort },
    @{ Name = 'P Mail Server - Web Console (TCP)'; Port = $webPort }
)

foreach ($r in $rules) {
    # idempotent: replace an existing rule with the same name
    $existing = Get-NetFirewallRule -DisplayName $r.Name -ErrorAction SilentlyContinue
    if ($existing) {
        Remove-NetFirewallRule -DisplayName $r.Name
        Write-Host ("Replaced existing rule: {0}" -f $r.Name)
    }
    $params = @{
        DisplayName = $r.Name
        Description = 'P Mail Server console (auto-generated)'
        Direction   = 'Inbound'
        Action      = 'Allow'
        Protocol    = 'TCP'
        LocalPort   = $r.Port
        Profile     = 'Any'
    }
    New-NetFirewallRule @params | Out-Null
    Write-Host ("OK: {0} -> TCP {1} (inbound allowed)" -f $r.Name, $r.Port)
}

Write-Host ''
Write-Host 'Done. Firewall rules created:'
foreach ($r in $rules) {
    Write-Host ("  {0}: TCP {1}" -f $r.Name, $r.Port)
}
Write-Host ''
Write-Host 'NOTE: for access from other computers the server must also LISTEN on'
Write-Host 'the LAN interface, not only on 127.0.0.1:'
Write-Host '  settings.smtp_host = "0.0.0.0", settings.pop3_host = "0.0.0.0",'
Write-Host '  settings.imap_host = "0.0.0.0",'
Write-Host '  webui.host = "0.0.0.0"  (in config.json)'
