
$RTT_PYTHON = "python"

function Test-Command( [string] $CommandName ) {
    (Get-Command $CommandName -ErrorAction SilentlyContinue) -ne $null
}

foreach ($p_cmd in ("python3", "python", "py")) {
    cmd /c $p_cmd --version | findstr "Python" | Out-Null
    if (!$?) { continue }
    $RTT_PYTHON = $p_cmd
    break
}

cmd /c $RTT_PYTHON --version | findstr "Python" | Out-Null
if (!$?) {
    echo "Python is not installed. Will install python 3.11.2."
    echo "Downloading Python."
    wget -O Python_setup.exe https://www.python.org/ftp/python/3.11.2/python-3.11.2.exe
    echo "Installing Python."
    if (Test-Path -Path "D:\") {
        cmd /c Python_setup.exe /quiet TargetDir=D:\Progrem\Python311 InstallAllUsers=1 PrependPath=1 Include_test=0
    } else {
        cmd /c Python_setup.exe /quiet PrependPath=1 Include_test=0
    }
    echo "Install Python done. please close the current terminal and run this script again."
    exit
} else {
    echo "Python environment has installed. Jump this step."
}

try {
    $useGitee = (Invoke-RestMethod -Uri "https://ipinfo.io/json" -UseBasicParsing -TimeoutSec 3).country -eq "CN"
} catch {
    $useGitee = $false
}

$git_url = "https://github.com/git-for-windows/git/releases/download/v2.39.2.windows.1/Git-2.39.2-64-bit.exe"
if ($useGitee) {
    $git_url = "https://registry.npmmirror.com/-/binary/git-for-windows/v2.39.2.windows.1/Git-2.39.2-64-bit.exe"
}

if (!(Test-Command git)) {
    echo "Git is not installed. Will install Git."
    echo "Installing git."
    winget install --id Git.Git -e --source winget
    if (!$?) {
        echo "Can't find winget cmd, Will install git 2.39.2."
        echo "downloading git."
        wget -O Git64.exe $git_url
        echo "Please install git. when install done, close the current terminal and run this script again."
        cmd /c Git64.exe /quiet PrependPath=1
        exit
    }
} else {
    echo "Git environment has installed. Jump this step."
}

$url = "https://raw.githubusercontent.com/RT-Thread/env/master/touch_env.ps1"
if ($useGitee) {
    $url = "https://gitee.com/RT-Thread-Mirror/env/raw/master/touch_env.ps1"
}

wget $url -O touch_env.ps1
if (!$? -or (-not (Test-Path -LiteralPath "touch_env.ps1" -PathType Leaf))) {
    Write-Error "Failed to download touch_env.ps1 from $url. The Windows Env environment was not installed."
    exit 1
}

echo "run touch_env.ps1"
./touch_env.ps1
if (!$? -or $LASTEXITCODE -ne 0) {
    Write-Error "touch_env.ps1 failed with exit code $LASTEXITCODE. The Windows Env environment was not installed."
    exit 1
}

$entry_script = Join-Path $HOME ".env\env.ps1"
if (!(Test-Path -LiteralPath $entry_script -PathType Leaf)) {
    Write-Error "The Env entry script $entry_script was not found. The Windows Env environment was not installed."
    exit 1
}

if ($args.Count -ge 2 -and $args[1] -eq "-y") {
    echo "Windows Env environment installment has finished. (auto mode, no pause)"
} else {
    Read-Host -Prompt "Windows Env environment installment has finished. Press any key to continue..."
}
