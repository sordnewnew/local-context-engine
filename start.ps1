param([string]$HomeDirectory = '', [int]$Port = 8765, [string[]]$AllowImport = @())
$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
$PythonPath = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $PythonPath)) {
    python -m venv .venv
    & $PythonPath -m pip install -r requirements.txt
    if ($LASTEXITCODE -ne 0) { throw '依赖安装失败' }
}
$LaunchArguments = @('-m', 'app.cli', 'serve', '--port', "$Port")
if ($HomeDirectory) { $LaunchArguments += @('--home', $HomeDirectory) }
foreach ($ImportDirectory in $AllowImport) { $LaunchArguments += @('--allow-import', $ImportDirectory) }
& $PythonPath @LaunchArguments
