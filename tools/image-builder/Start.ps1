# Windows PowerShell 5.1. Only this process uses the script execution policy from Build.cmd.
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$root = $PSScriptRoot
$output = Join-Path $root 'output'
$cache = Join-Path $output 'downloads'
[void][IO.Directory]::CreateDirectory($cache)
$runtime = Join-Path $output ('.python-' + [guid]::NewGuid().ToString('N'))
$download = Join-Path $cache 'python-3.14.1-embed-amd64.zip'
$pin = '0e613b6c5f332ce3278b6250d56ab0bdbbbacb61b9028b9b0865efe80fca1529'
$url = 'https://www.python.org/ftp/python/3.14.1/python-3.14.1-embed-amd64.zip'
$partial = $download + '.' + [guid]::NewGuid().ToString('N') + '.partial'
function Get-Digest([string] $path) {
    $stream = [IO.File]::OpenRead($path)
    $sha = [Security.Cryptography.SHA256]::Create()
    try { return ([BitConverter]::ToString($sha.ComputeHash($stream))).Replace('-', '').ToLowerInvariant() }
    finally { $sha.Dispose(); $stream.Dispose() }
}
try {
    if (-not [Environment]::Is64BitOperatingSystem) { throw '64-bit Windows is required.' }
    if (!(Test-Path -LiteralPath $download) -or (Get-Digest $download) -ne $pin) {
        Write-Host 'Downloading the pinned Windows build runtime...'
        & "$env:SystemRoot\System32\curl.exe" --fail --location --show-error --silent --retry 2 --proto '=https' --proto-redir '=https' --output $partial $url
        if ($LASTEXITCODE -ne 0 -or (Get-Digest $partial) -ne $pin) { throw 'Python download or checksum failed.' }
        [IO.File]::Copy($partial, $download, $true)
    }
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    [IO.Compression.ZipFile]::ExtractToDirectory($download, $runtime)
    & (Join-Path $runtime 'python.exe') -X utf8 (Join-Path $root 'build_image.py') --output-dir $output
    if ($LASTEXITCODE -ne 0) { throw "Image builder exited with code $LASTEXITCODE." }
} catch {
    [Console]::Error.WriteLine($_.Exception.Message)
    exit 1
} finally {
    if (Test-Path -LiteralPath $partial) { Remove-Item -LiteralPath $partial -Force }
    $verified = [IO.Path]::GetFullPath($runtime)
    if ([IO.Path]::GetDirectoryName($verified) -eq [IO.Path]::GetFullPath($output) -and
        [IO.Path]::GetFileName($verified) -match '^\.python-[0-9a-f]{32}$' -and (Test-Path -LiteralPath $verified)) {
        Remove-Item -LiteralPath $verified -Recurse -Force
    }
}

