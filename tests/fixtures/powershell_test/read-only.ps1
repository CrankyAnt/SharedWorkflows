if ($env:GITHUB_TOKEN -or $env:GH_TOKEN) {
    throw 'A checkout token is available to the script.'
}

$probe = Join-Path (Get-Location) '.powershell-test-write-probe'
try {
    [IO.File]::WriteAllText($probe, 'The checkout must reject this write.')
} catch [IO.IOException], [UnauthorizedAccessException] {
    Write-Output 'PowerShell fixture confirmed that the checkout is read-only.'
    exit 0
}
Remove-Item -LiteralPath $probe
throw 'The checkout allows writes.'
