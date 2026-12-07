param([string]$Archive)
$ErrorActionPreference = 'Stop'
$name = 'mbelib-neo-2.6.15-windows-x64.zip'
if (!$Archive) {
    $Archive = Join-Path ([IO.Path]::GetTempPath()) $name
    Invoke-WebRequest "https://github.com/arancormonk/mbelib-neo/releases/download/v2.6.15/$name" -OutFile $Archive
}
if ((Get-FileHash -Algorithm SHA256 -LiteralPath $Archive).Hash -ne 'fcb113c214517dcc5376c386a05542aa8826fb7d0da3a31d5147a30be20e9468') {
    throw 'Unexpected mbelib-neo release checksum'
}
Expand-Archive -LiteralPath $Archive -DestinationPath (Join-Path $PSScriptRoot 'vendor') -Force
