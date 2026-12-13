param(
    [Parameter(Mandatory = $true)][string] $InnoSetupExe,
    [Parameter(Mandatory = $true)][string] $OutputExe
)

$ErrorActionPreference = 'Stop'
$payload = (Get-Item -LiteralPath $InnoSetupExe).FullName
$output = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($OutputExe)
if ($payload -eq $output) { throw 'The input and output installers need separate paths.' }
$compiler = Join-Path $env:WINDIR 'Microsoft.NET\Framework64\v4.0.30319\csc.exe'
$source = Join-Path $PSScriptRoot 'SetupLauncher.cs'
$icon = Join-Path $PSScriptRoot '..\..\ioc\图标.ico'
$options = @('/nologo', '/target:winexe', '/codepage:65001', '/reference:System.Windows.Forms.dll',
    "/win32icon:$icon", "/resource:$payload,Lexizx.Setup", "/out:$output")
& $compiler @options $source
if ($LASTEXITCODE -ne 0) { throw 'Failed to build the Windows installer launcher.' }
