#Requires -RunAsAdministrator
# Removes the firewall rules created by install_firewall_rules.ps1.
$ErrorActionPreference = 'Continue'
$names = @(
    'P Mail Server - SMTP (TCP)',
    'P Mail Server - POP3 (TCP)',
    'P Mail Server - IMAP (TCP)',
    'P Mail Server - Web Console (TCP)'
)
foreach ($n in $names) {
    if (Get-NetFirewallRule -DisplayName $n -ErrorAction SilentlyContinue) {
        Remove-NetFirewallRule -DisplayName $n
        Write-Host "Removed: $n"
    }
    else {
        Write-Host "Not found (skipped): $n"
    }
}
