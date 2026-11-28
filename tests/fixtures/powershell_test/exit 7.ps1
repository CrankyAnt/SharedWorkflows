$env:POWERSHELL_TEST_FIXTURE_PROCESS_MARKER = 'set only in this PowerShell process'
Write-Output 'PowerShell fixture exiting with 7.'
exit 7
