# FLLink installer - creates Start menu shortcuts. Does not change any FL Studio settings.
$ErrorActionPreference = 'Stop'
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
Write-Host "== FLLink setup ==" -ForegroundColor Cyan

foreach ($f in @('FLLink.exe', 'FLLink Hub.exe')) {
    if (-not (Test-Path (Join-Path $here $f))) { Write-Host "$f is missing next to setup.ps1" -ForegroundColor Red; exit 1 }
}
if (-not (Get-ChildItem (Join-Path $here 'core') -Filter 'fllink_core*.dll' -ErrorAction SilentlyContinue)) {
    Write-Host "core\fllink_core.dll is missing" -ForegroundColor Red; exit 1
}

# Leftovers from the old MIDI-script version (only entries FLLink itself created)
$docs = [Environment]::GetFolderPath('MyDocuments')
$old = Join-Path $docs 'Image-Line\FL Studio\Settings\Hardware\FLLink'
if (Test-Path $old) { Remove-Item $old -Recurse -Force; Write-Host "Removed old FLLink MIDI script" }
Get-ChildItem 'HKCU:\Software\Image-Line' -ErrorAction SilentlyContinue | Where-Object { $_.PSChildName -match '^FL Studio \d+$' } | ForEach-Object {
    foreach ($sub in @('Devices\MIDI input\FLLink', 'Plugin version specific\Devices\MIDI input\FLLink')) {
        $k = Join-Path $_.PSPath $sub
        if (Test-Path $k) { Remove-Item $k -Recurse -Force; Write-Host "Removed old FLLink MIDI entry ($($_.PSChildName))" }
    }
}

# Start menu
$dir = Join-Path ([Environment]::GetFolderPath('Programs')) 'FLLink'
New-Item -ItemType Directory -Force -Path $dir | Out-Null
Get-ChildItem $dir -Filter *.lnk | Remove-Item -Force
$ws = New-Object -ComObject WScript.Shell
function Add-Link($name, $target, $icon) {
    $s = $ws.CreateShortcut((Join-Path $dir "$name.lnk"))
    $s.TargetPath = $target; $s.WorkingDirectory = $here; $s.IconLocation = "$icon,0"; $s.Save()
}
$fl = Get-ChildItem "$env:ProgramW6432\Image-Line" -Directory -Filter 'FL Studio*' -ErrorAction SilentlyContinue |
      ForEach-Object { Join-Path $_.FullName 'FL64.exe' } | Where-Object { Test-Path $_ } | Sort-Object | Select-Object -Last 1
$flIcon = if ($fl) { $fl } else { Join-Path $here 'FLLink.exe' }
Add-Link 'FL Studio (FLLink)' (Join-Path $here 'FLLink.exe') $flIcon
Add-Link 'FLLink Hub' (Join-Path $here 'FLLink Hub.exe') (Join-Path $here 'FLLink Hub.exe')
Add-Link 'FLLink Test on one PC' (Join-Path $here 'Test on one PC.bat') (Join-Path $here 'FLLink Hub.exe')
Write-Host "Start menu -> $dir"

Write-Host ""
Write-Host "Done. Start FL with 'FL Studio (FLLink)', then open 'FLLink Hub'." -ForegroundColor Green
