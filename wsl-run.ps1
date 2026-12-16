param(
    [Parameter(Mandatory = $true, Position = 0)]
    [ValidateSet("deploy", "fleet", "ui", "emulator")]
    [string] $Tool,

    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]] $ToolArguments
)

$scripts = @{
    deploy = "deploy-libremesh.py"
    fleet = "fleet-libremesh.py"
    ui = "fleet-config-ui.py"
    emulator = "emulator/run_scenarios.py"
}

$wslArguments = @()
if ($env:PICOT_WSL_DISTRIBUTION) {
    $wslArguments += @("--distribution", $env:PICOT_WSL_DISTRIBUTION)
}
$wslArguments += @("--cd", $PSScriptRoot, "--exec", "python3", $scripts[$Tool])
$wslArguments += $ToolArguments

& wsl.exe @wslArguments
exit $LASTEXITCODE
