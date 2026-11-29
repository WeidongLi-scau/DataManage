[CmdletBinding()]
param(
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$Rest
)

$ErrorActionPreference = "Stop"
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$InstallPy = Join-Path $ScriptDir "install.py"

$PythonCmd = $null
$PythonPrefixArgs = @()

foreach ($Candidate in @("python", "python3", "py")) {
    $CmdInfo = Get-Command $Candidate -ErrorAction SilentlyContinue
    if ($null -eq $CmdInfo) {
        continue
    }
    $ProbeArgs = if ($Candidate -eq "py") { @("-3", "-c", "import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)") } else { @("-c", "import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)") }
    & $Candidate @ProbeArgs *> $null
    if ($LASTEXITCODE -eq 0) {
        $PythonCmd = $Candidate
        if ($Candidate -eq "py") {
            $PythonPrefixArgs = @("-3")
        }
        break
    }
}

if ($null -eq $PythonCmd) {
    Write-Error "Python 3.9 or newer is required to run TeamInfo skill installer."
    exit 2
}

& $PythonCmd @PythonPrefixArgs $InstallPy @Rest
exit $LASTEXITCODE
