# Run from the repository root with the Python version to test on PATH.
param(
    [Parameter(Mandatory)]
    [string] $TestRoot
)

$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true
$TestRoot = [IO.Path]::GetFullPath($TestRoot)
New-Item -ItemType Directory -Force $TestRoot | Out-Null

$release = 'https://github.com/zellij-org/zellij/releases/download/v0.46.2'
$asset = 'zellij-x86_64-pc-windows-msvc'
# GitHub's digest of the release archive and Zellij's published digest of zellij.exe.
$zipHash = '056524ff3f8b9a45e132c5c0c932646c675f1e082f56500271e7338b9f447035'
$exeHash = '5430bd0645722aa5abf57f0c5a9d58b8ee30474e355cdc573f02b2eb8857cc3f'
$archive = Join-Path $TestRoot "$asset.zip"
$zellijDir = Join-Path $TestRoot 'zellij'
Invoke-WebRequest "$release/$asset.zip" -OutFile $archive
if ((Get-FileHash -Algorithm SHA256 $archive).Hash -ne $zipHash) {
    throw 'Zellij release archive SHA-256 mismatch'
}
Expand-Archive $archive -DestinationPath $zellijDir -Force
$zellij = Join-Path $zellijDir 'zellij.exe'
if ((Get-FileHash -Algorithm SHA256 $zellij).Hash -ne $exeHash) {
    throw 'zellij.exe SHA-256 mismatch'
}
& $zellij --version

python -m venv (Join-Path $TestRoot 'venv')
$python = Join-Path $TestRoot 'venv\Scripts\python.exe'
& $python -m pip install build
& $python -m build
$wheel = Get-ChildItem dist\portula-*-py3-none-any.whl | Select-Object -ExpandProperty FullName
if (@($wheel).Count -ne 1) {
    throw 'Expected one portula wheel in dist/'
}
& $python -m pip install "${wheel}[test]" distlib==0.4.5 pywinpty==3.1.2
& $python --version
Write-Host "Windows build $([Environment]::OSVersion.Version) on $([Runtime.InteropServices.RuntimeInformation]::OSArchitecture)"
