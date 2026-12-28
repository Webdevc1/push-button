# Makes a "Push button" shortcut with the red button icon on your desktop.
$desktop = [Environment]::GetFolderPath('Desktop')
$link = Join-Path $desktop 'Push button.lnk'
$s = (New-Object -ComObject WScript.Shell).CreateShortcut($link)
$s.TargetPath = Join-Path $PSScriptRoot 'PUSH.bat'
$s.WorkingDirectory = $PSScriptRoot
$s.IconLocation = Join-Path $PSScriptRoot 'push.ico'
$s.WindowStyle = 7
$s.Description = 'Commit and push all my projects'
$s.Save()
Write-Host "Made $link"
