# CessAnime installer for a fresh Windows 10/11 PC. Run it again any time to update and start the app.
& {
    $ErrorActionPreference = "Stop"
    $Repo = "JanGHub/cessanime"
    $Branch = "main"
    $Dir = if ($env:ANI_GUI_DIR) { $env:ANI_GUI_DIR } else { Join-Path $env:LOCALAPPDATA "CessAnime" }

    function Say($m) { Write-Host ">> $m" -ForegroundColor Magenta }
    function Have($c) { [bool](Get-Command $c -ErrorAction SilentlyContinue) }
    function PyHas($mod) { cmd /c "python -c ""import $mod"" >nul 2>nul"; $LASTEXITCODE -eq 0 }

    $admin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
    if ($admin) { throw "Please run this in a normal PowerShell window (not 'as administrator'): scoop refuses to install as admin." }

    # 1. scoop = package manager that needs no admin rights
    if (-not (Have scoop)) {
        Say "Installing scoop (package manager)"
        Set-ExecutionPolicy RemoteSigned -Scope CurrentUser -Force
        Invoke-RestMethod https://get.scoop.sh | Invoke-Expression
    }
    $env:PATH = "$env:USERPROFILE\scoop\shims;$env:PATH"

    # 2. everything ani-cli needs (git brings bash, curl, sed, grep)
    if (-not (Have git)) { Say "Installing git"; scoop install git }
    if (-not ((scoop bucket list | Out-String) -match "extras")) { scoop bucket add extras }
    foreach ($p in @(@("fzf", "fzf"), @("mpv", "extras/mpv"), @("yt-dlp", "yt-dlp"), @("ffmpeg", "ffmpeg"), @("ani-cli.cmd", "extras/ani-cli"))) {
        if (-not (Have $p[0])) { Say "Installing $($p[1])"; scoop install $p[1] }
    }
    if (-not (PyHas "tkinter")) { Say "Installing python"; scoop install python }
    if (-not (PyHas "tkinter")) { throw "Python is installed but has no tkinter (the window toolkit). Please install Python from python.org with 'tcl/tk' ticked and run this again." }
    if (-not (PyHas "PIL")) { Say "Installing Pillow"; python -m pip install --quiet --disable-pip-version-check pillow }

    # 3. the app itself (your watch history stays in ani_gui_history.json next to it)
    Say "Downloading the app"
    New-Item -ItemType Directory -Force $Dir | Out-Null
    $script = Join-Path $Dir "ani_gui.py"
    $ico = Join-Path $Dir "ani.ico"
    if ($env:ANI_GUI_SRC) { Copy-Item $env:ANI_GUI_SRC $script -Force; Copy-Item (Join-Path (Split-Path $env:ANI_GUI_SRC) "ani.ico") $ico -Force }
    else {
        foreach ($f in @($script, $ico)) { Invoke-WebRequest "https://raw.githubusercontent.com/$Repo/$Branch/$(Split-Path $f -Leaf)" -OutFile $f -UseBasicParsing }
    }

    # 4. shortcuts without a console window
    $py = (python -c "import sys;print(sys.executable)").Trim()
    $pyw = $py -replace "python\.exe$", "pythonw.exe"
    if (-not (Test-Path $pyw)) { $pyw = $py }
    if (-not $env:ANI_GUI_NO_SHORTCUT) {
        $ws = New-Object -ComObject WScript.Shell
        foreach ($lnk in @("$([Environment]::GetFolderPath('Desktop'))\CessAnime.lnk", "$env:APPDATA\Microsoft\Windows\Start Menu\Programs\CessAnime.lnk")) {
            $s = $ws.CreateShortcut($lnk)
            $s.TargetPath = $pyw
            $s.Arguments = "`"$script`""
            $s.WorkingDirectory = $Dir
            $s.IconLocation = $ico
            $s.Save()
        }
    }

    Say "Done. Starting CessAnime - next time use the 'CessAnime' shortcut on your desktop."
    if (-not $env:ANI_GUI_NO_START) { Start-Process $pyw -ArgumentList "`"$script`"" -WorkingDirectory $Dir }
}
