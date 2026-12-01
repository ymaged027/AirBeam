$WshShell = New-Object -ComObject WScript.Shell

$pyw = (Get-Command pythonw.exe -ErrorAction SilentlyContinue).Source
if (-not $pyw -or -not (Test-Path $pyw)) {
    $pyw = "C:\Users\youssef\AppData\Local\Python\pythoncore-3.14-64\pythonw.exe"
}
$appRoot = "C:\Users\youssef\WirelessFileTransfer-v3.0"
$scriptArg = '"' + (Join-Path $appRoot "desktop-sender\sender.py") + '"'
$ico = (Join-Path $appRoot "desktop-sender\assets\airbeam.ico") + ",0"

foreach ($lnkPath in @(
    "C:\Users\youssef\Desktop\AirBeam v6.0.lnk",
    "C:\Users\youssef\Desktop\AirBeam.lnk",
    "$env:APPDATA\Microsoft\Windows\Start Menu\Programs\AirBeam.lnk"
)) {
    $sc = $WshShell.CreateShortcut($lnkPath)
    if (Test-Path $pyw) {
        $sc.TargetPath = $pyw
        $sc.Arguments = $scriptArg
    } else {
        $sc.TargetPath = Join-Path $appRoot "AirBeam.exe"
    }
    $sc.WorkingDirectory = $appRoot
    $sc.IconLocation = $ico
    $sc.Description = "AirBeam v6.0 - PC to PC, Android and iPhone Ultra-Speed Wireless Transfer"
    $sc.Save()
    Write-Host "Shortcut created: $lnkPath"
}

Get-ChildItem "C:\Users\youssef\Desktop\AirBeam*.lnk" | Where-Object { $_.Name -ne "AirBeam v6.0.lnk" -and $_.Name -ne "AirBeam.lnk" } | Remove-Item -Force
