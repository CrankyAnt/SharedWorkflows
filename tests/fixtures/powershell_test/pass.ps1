$ErrorActionPreference = 'Stop'
$arguments = [Environment]::GetCommandLineArgs()
foreach ($flag in '-NoProfile', '-NonInteractive', '-File') {
    if ($flag -notin $arguments) {
        throw "The PowerShell process lacks $flag."
    }
}

$checkout = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '../../..')).Path
if ((Get-Location).Path -ne $checkout) {
    throw 'The script is not running from the checkout root.'
}

if ($env:POWERSHELL_TEST_FIXTURE_PROCESS_MARKER) {
    throw 'An earlier script ran in this PowerShell process.'
}

Write-Output 'PowerShell fixture passed.'
