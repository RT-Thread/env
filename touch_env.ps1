$DEFAULT_RTT_PACKAGE_URL = "https://github.com/RT-Thread/packages.git"
$ENV_URL = "https://github.com/RT-Thread/env.git"
$SDK_URL = "https://github.com/RT-Thread/sdk.git"

try {
    $useGitee = (Invoke-RestMethod -Uri "https://ipinfo.io/json" -UseBasicParsing -TimeoutSec 3).country -eq "CN"
} catch {
    $useGitee = $false
}

if ($useGitee) {
    $DEFAULT_RTT_PACKAGE_URL = "https://gitee.com/RT-Thread-Mirror/packages.git"
    $ENV_URL = "https://gitee.com/RT-Thread-Mirror/env.git"
    $SDK_URL = "https://gitee.com/RT-Thread-Mirror/sdk.git"
}

$env_dir = "$HOME\.env"
$env_entry = Join-Path $env_dir "env.ps1"

if (Test-Path -LiteralPath $env_dir) {
    $option = Read-Host ".env directory already exists. Would you like to remove and recreate .env directory? (Y/N) "
}
if (( $option -eq 'Y' ) -or ($option -eq 'y')) {
    Get-ChildItem $env_dir -Recurse | Remove-Item -Force -Recurse
    rm -r $env_dir
}

if (!(Test-Path -LiteralPath $env_dir)) {
    echo "creating .env folder!"
    $package_url = $DEFAULT_RTT_PACKAGE_URL
    mkdir $env_dir | Out-Null
    mkdir $env_dir\local_pkgs | Out-Null
    mkdir $env_dir\packages | Out-Null
    mkdir $env_dir\tools | Out-Null
    git clone $package_url $env_dir/packages/packages --depth=1
    if ($LASTEXITCODE -ne 0) {
        Write-Error "Failed to clone the RT-Thread packages repository from $package_url (git exit code $LASTEXITCODE)."
        exit 1
    }
    echo 'source "$PKGS_DIR/packages/Kconfig"' | Out-File -FilePath $env_dir/packages/Kconfig -Encoding ASCII
    git clone $SDK_URL $env_dir/packages/sdk --depth=1
    if ($LASTEXITCODE -ne 0) {
        Write-Error "Failed to clone the RT-Thread SDK repository from $SDK_URL (git exit code $LASTEXITCODE)."
        exit 1
    }
    git clone $ENV_URL $env_dir/tools/scripts --depth=1
    if ($LASTEXITCODE -ne 0) {
        Write-Error "Failed to clone the RT-Thread Env repository from $ENV_URL (git exit code $LASTEXITCODE)."
        exit 1
    }
    # Use the Gitee mirror for the initial download in China, then keep the
    # canonical GitHub remotes for subsequent updates and metadata. These three
    # calls are best effort: a mirror remote that stays in place still works, so
    # their result must not decide the exit code of this script.
    git -C $env_dir/packages/packages remote set-url origin https://github.com/RT-Thread/packages.git
    git -C $env_dir/packages/sdk remote set-url origin https://github.com/RT-Thread/sdk.git
    git -C $env_dir/tools/scripts remote set-url origin https://github.com/RT-Thread/env.git
    copy $env_dir/tools/scripts/env.ps1 $env_dir/env.ps1
} else {
    echo ".env folder has exsited. Jump this step."
}

# Both branches converge here. $LASTEXITCODE may still hold the result of the
# last native command, or a stale value inherited from the caller when no
# native command ran at all, so the entry script is verified explicitly and
# this script always ends with an explicit exit code.
if (!(Test-Path -LiteralPath $env_entry -PathType Leaf)) {
    Write-Error "Failed to install the Env entry script: $env_entry was not found."
    exit 1
}
exit 0
