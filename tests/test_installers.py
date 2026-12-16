import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

import pytest


REPOSITORY = Path(__file__).resolve().parents[1]
SHELL_INSTALLERS = (
    'install_ubuntu.sh',
    'install_suse.sh',
    'install_arch.sh',
    'install_macos.sh',
)
INSTALLERS = SHELL_INSTALLERS + ('install_windows.ps1',)
HOST_PYTHON_PACKAGES = frozenset((
    'pip', 'pip3', 'python-pip', 'python3-pip', 'scons',
    'requests', 'psutil', 'tqdm', 'kconfiglib', 'pyyaml',
    'python-requests', 'python-tqdm', 'python-kconfiglib',
))
FORBIDDEN_COMMANDS = frozenset(('pip', 'pip3', 'yay', 'pyocd', 'openocd'))

# Automatic variables a PowerShell script must never assign to, because the
# assignment would hide the state the script later reads back.
POWERSHELL_AUTOMATIC_VARIABLES = frozenset((
    'args', 'input', 'error', 'host', 'matches', 'this', 'psitem', 'pid',
    'profile', 'pwd', 'psscriptroot', 'pscommandpath', 'lastexitcode', 'true',
    'false', 'null', 'home', 'executioncontext', 'myinvocation', 'foreach',
    'switch', 'sender', 'eventargs', 'stacktrace', 'nestedpromptlevel',
    'lastargs', 'erroractionpreference', 'warningpreference',
    'verbosepreference', 'debugpreference', 'informationpreference',
    'progresspreference', 'psculture', 'psuiculture', 'psedition',
    'psversiontable', 'shellid', 'iswindows', 'islinux', 'ismacos',
    'iscoreclr', 'psboundparameters', 'pscmdlet', 'psdebugcontext',
))


# Intercept package managers and downloads without changing the host system.
COMMAND_STUB = '''import json
import os
from pathlib import Path
import sys

name = Path(sys.argv[0]).name
arguments = sys.argv[1:]
with open(os.environ['ENV_TEST_COMMAND_LOG'], 'a', encoding='utf-8') as output:
    output.write(json.dumps({'command': name, 'arguments': arguments}) + '\\n')

if name == 'wget' and 'https://ipinfo.io/country' in arguments:
    country = os.environ['ENV_TEST_COUNTRY']
    print(country)
    sys.exit(0 if country else 1)
elif name in ('wget', 'curl'):
    option = '-O' if name == 'wget' else '-o'
    destination = Path(arguments[arguments.index(option) + 1])
    destination.write_text(
        '#!/usr/bin/env bash\\nprintf "%s\\\\n" "$PWD" > "$ENV_TEST_BOOTSTRAP_MARKER"\\n',
        encoding='utf-8',
    )
elif name in ('python', 'python3'):
    if arguments[0] != '--version':
        sys.exit('Unexpected host Python operation: %s' % arguments)
    print('Python 3.12.0')
elif name in ('pip', 'pip3', 'yay', 'pyocd', 'openocd'):
    sys.exit('Unexpected host package or debugger command: %s' % name)
'''


@pytest.mark.parametrize('filename', INSTALLERS)
def test_installers_do_not_manage_host_python_packages(filename):
    source = (REPOSITORY / filename).read_text(encoding='utf-8')
    assert not re.search(r'\b(?:pip3?|ensurepip)\b', source)
    assert not re.search(r'\bpython-(?:requests|tqdm|kconfiglib)\b', source)


@pytest.mark.parametrize('filename', INSTALLERS)
def test_installers_do_not_bundle_debuggers(filename):
    source = (REPOSITORY / filename).read_text(encoding='utf-8')
    assert not re.search(r'\b(?:pyocd|openocd)\b', source, re.IGNORECASE)


def test_arch_installer_does_not_use_an_aur_meta_package():
    source = (REPOSITORY / 'install_arch.sh').read_text(encoding='utf-8')
    assert 'yay' not in source
    assert 'rt-thread-env-meta' not in source


@pytest.mark.parametrize('filename, package', (
    ('install_ubuntu.sh', 'libncurses5-dev'),
    ('install_suse.sh', 'ncurses-devel'),
))
def test_installers_do_not_require_native_kconfig_build_dependencies(filename, package):
    source = (REPOSITORY / filename).read_text(encoding='utf-8')
    assert package not in source


def test_windows_installer_keeps_the_repository_bootstrap():
    source = (REPOSITORY / 'install_windows.ps1').read_text(encoding='utf-8')
    assert './touch_env.ps1' in source
    assert 'https://raw.githubusercontent.com/RT-Thread/env/master/touch_env.ps1' in source
    assert 'https://gitee.com/RT-Thread-Mirror/env/raw/master/touch_env.ps1' in source


@pytest.mark.skipif(os.name == 'nt', reason='POSIX shell test')
@pytest.mark.parametrize('filename', SHELL_INSTALLERS)
@pytest.mark.parametrize('country', ('US', 'CN', ''))
def test_shell_installers_prepare_system_tools_and_delegate_python_dependencies(tmp_path, filename, country):
    binaries = tmp_path / 'bin'
    binaries.mkdir()
    stub = binaries / 'command_stub.py'
    stub.write_text('#!%s\n%s' % (sys.executable, COMMAND_STUB), encoding='utf-8')
    stub.chmod(0o755)
    for name in ('sudo', 'wget', 'curl', 'brew', 'python', 'python3') + tuple(FORBIDDEN_COMMANDS):
        (binaries / name).symlink_to(stub)

    workspace = tmp_path / 'installer workspace'
    workspace.mkdir()
    log = tmp_path / 'commands.jsonl'
    marker = tmp_path / 'bootstrap.txt'
    environment = dict(os.environ, PATH=str(binaries) + os.pathsep + os.environ.get('PATH', ''),
                       HOME=str(tmp_path), ENV_TEST_COMMAND_LOG=str(log),
                       ENV_TEST_BOOTSTRAP_MARKER=str(marker), ENV_TEST_COUNTRY=country)
    result = subprocess.run(
        ['bash', str(REPOSITORY / filename)], cwd=workspace, env=environment,
        input='', stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True, timeout=15,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert marker.read_text(encoding='utf-8').strip() == str(workspace)
    assert not (workspace / 'touch_env.sh').exists()
    commands = [json.loads(line) for line in log.read_text(encoding='utf-8').splitlines()]
    for command in commands:
        assert command['command'] not in FORBIDDEN_COMMANDS
        assert HOST_PYTHON_PACKAGES.isdisjoint(command['arguments'])

    if filename == 'install_macos.sh':
        downloader = next(command for command in commands if command['command'] == 'curl')
    else:
        downloader = next(command for command in commands
                          if command['command'] == 'wget' and '-O' in command['arguments'])
        if filename == 'install_arch.sh':
            system = next(command for command in commands if command['command'] == 'sudo')
        else:
            system = next(command for command in commands
                          if command['command'] == 'sudo' and 'install' in command['arguments'])
        assert 'git' in system['arguments']
        if filename == 'install_arch.sh':
            assert 'python' in system['arguments']
        else:
            assert 'python3' in system['arguments']
            assert 'python3-venv' in system['arguments']

    use_gitee = filename != 'install_macos.sh' and country == 'CN'
    expected_url = (
        'https://gitee.com/RT-Thread-Mirror/env/raw/master/touch_env.sh' if use_gitee
        else 'https://raw.githubusercontent.com/RT-Thread/env/master/touch_env.sh'
    )
    assert expected_url in downloader['arguments']


def test_windows_installer_checks_the_bootstrap_download():
    source = (REPOSITORY / 'install_windows.ps1').read_text(encoding='utf-8')
    lines = source.splitlines()
    download = next(i for i, line in enumerate(lines) if line.strip() == 'wget $url -O touch_env.ps1')
    run = next(i for i, line in enumerate(lines) if line.strip() == './touch_env.ps1')
    guard = '\n'.join(lines[download + 1:run])
    assert '$?' in guard
    assert 'Test-Path -LiteralPath' in guard
    assert 'exit 1' in guard


def test_windows_installer_does_not_report_success_without_a_working_env_script():
    source = (REPOSITORY / 'install_windows.ps1').read_text(encoding='utf-8')
    lines = source.splitlines()
    finished = next(i for i, line in enumerate(lines) if 'installment has finished' in line)
    run = next(i for i, line in enumerate(lines) if line.strip() == './touch_env.ps1')
    assert run < finished
    guard = '\n'.join(lines[run + 1:finished])
    # The bootstrap may fail to start at all, which leaves $LASTEXITCODE at a
    # stale value, so both the invocation status and the exit code are checked.
    assert 'if (!$? -or $LASTEXITCODE -ne 0)' in guard
    assert 'env.ps1' in guard
    assert 'Test-Path -LiteralPath' in guard
    assert guard.count('exit 1') >= 2


def test_touch_env_checks_every_clone_exit_code():
    source = (REPOSITORY / 'touch_env.ps1').read_text(encoding='utf-8')
    lines = source.splitlines()
    clones = [i for i, line in enumerate(lines) if line.strip().startswith('git clone ')]
    assert len(clones) == 3
    for index in clones:
        guard = '\n'.join(lines[index + 1:index + 5])
        assert 'if ($LASTEXITCODE -ne 0)' in guard
        assert 'exit 1' in guard


def test_touch_env_checks_the_installed_env_script_after_both_branches():
    source = (REPOSITORY / 'touch_env.ps1').read_text(encoding='utf-8')
    lines = source.splitlines()
    else_index = next(i for i, line in enumerate(lines) if line.strip() == '} else {')
    tail = [line.strip() for line in lines[else_index:] if line.strip()]
    # The entry script check must sit where the recreate and keep branches meet,
    # so neither branch can inherit a stale $LASTEXITCODE as its result.
    assert 'Test-Path -LiteralPath' in '\n'.join(tail)
    assert tail[-1] == 'exit 0'
    assert tail[-2] == '}'
    assert tail[-3] == 'exit 1'


@pytest.mark.parametrize('filename', ('install_windows.ps1', 'touch_env.ps1'))
def test_powershell_installers_use_literal_path_checks(filename):
    source = (REPOSITORY / filename).read_text(encoding='utf-8')
    for line in source.splitlines():
        # The drive probe for the Python installer is the only pre-existing
        # check that keeps -Path; it has no wildcard to misinterpret.
        if 'Test-Path' in line and 'D:\\' not in line:
            assert 'Test-Path -LiteralPath' in line, line


@pytest.mark.parametrize('filename', ('install_windows.ps1', 'touch_env.ps1'))
def test_powershell_installers_do_not_shadow_automatic_variables(filename):
    source = (REPOSITORY / filename).read_text(encoding='utf-8')
    assigned = set(
        name.lower()
        for name in re.findall(r'^\s*\$([A-Za-z_][A-Za-z0-9_]*)\s*=', source, re.MULTILINE)
    )
    assert assigned.isdisjoint(POWERSHELL_AUTOMATIC_VARIABLES)


POWERSHELL = shutil.which('pwsh') or shutil.which('powershell')
requires_powershell = pytest.mark.skipif(POWERSHELL is None, reason='PowerShell is not installed')

# Replace git with a recorder so no repository is ever cloned for real. The
# paths handed to the stub use Windows separators, which PowerShell normalises
# on every platform.
GIT_STUB = '''import json
import os
from pathlib import Path
import sys

arguments = sys.argv[1:]
with open(os.environ['ENV_TEST_GIT_LOG'], 'a', encoding='utf-8') as output:
    output.write(json.dumps({'arguments': arguments}) + '\\n')

if arguments[:1] == ['clone']:
    counter = Path(os.environ['ENV_TEST_GIT_COUNTER'])
    index = int(counter.read_text(encoding='utf-8') or '0') + 1
    counter.write_text(str(index), encoding='utf-8')
    if os.environ.get('ENV_TEST_GIT_FAIL_CLONE') == str(index):
        sys.exit(3)
    destination = Path(arguments[2].replace(chr(92), '/'))
    destination.mkdir(parents=True, exist_ok=True)
    if arguments[1].endswith('env.git'):
        (destination / 'env.ps1').write_text('# env entry\\n', encoding='utf-8')
sys.exit(0)
'''

# Run touch_env.ps1 from a wrapper that can leave a stale $LASTEXITCODE behind,
# which is exactly the state a caller such as install_windows.ps1 is in.
TOUCH_ENV_WRAPPER = '''$ErrorActionPreference = 'Continue'
if ($env:ENV_TEST_STALE_EXIT) {
    & $env:ENV_TEST_PYTHON -c "import sys; sys.exit($env:ENV_TEST_STALE_EXIT)"
}
& $env:ENV_TEST_TOUCH_ENV
$code = $LASTEXITCODE
if ($null -eq $code) {
    Write-Output 'TOUCH_ENV_EXIT=null'
    exit 0
}
Write-Output ("TOUCH_ENV_EXIT={0}" -f $code)
exit $code
'''


def run_touch_env(tmp_path, answer='N', stale_exit=None, fail_clone=None, with_git=True):
    """Run touch_env.ps1 with a stubbed git and return ``(result, home)``."""
    binaries = tmp_path / 'bin'
    binaries.mkdir(exist_ok=True)
    home = tmp_path / 'home'
    home.mkdir(exist_ok=True)
    log = tmp_path / 'git.jsonl'
    counter = tmp_path / 'git-clones.txt'
    counter.write_text('0', encoding='utf-8')
    if with_git:
        stub = binaries / 'git_stub.py'
        stub.write_text(GIT_STUB, encoding='utf-8')
        if os.name == 'nt':
            (binaries / 'git.cmd').write_text(
                '@"%s" "%s" %%*\r\n' % (sys.executable, stub), encoding='utf-8'
            )
        else:
            launcher = binaries / 'git'
            launcher.write_text('#!%s\n%s' % (sys.executable, GIT_STUB), encoding='utf-8')
            launcher.chmod(0o755)

    wrapper = tmp_path / 'wrapper.ps1'
    wrapper.write_text(TOUCH_ENV_WRAPPER, encoding='utf-8')
    environment = dict(os.environ)
    environment.update(
        PATH=str(binaries) + os.pathsep + (os.environ.get('PATH', '') if with_git else ''),
        HOME=str(home),
        USERPROFILE=str(home),
        ENV_TEST_PYTHON=sys.executable,
        ENV_TEST_TOUCH_ENV=str(REPOSITORY / 'touch_env.ps1'),
        ENV_TEST_GIT_LOG=str(log),
        ENV_TEST_GIT_COUNTER=str(counter),
        # Keep the country lookup of the script away from the network.
        HTTP_PROXY='http://127.0.0.1:9',
        HTTPS_PROXY='http://127.0.0.1:9',
        http_proxy='http://127.0.0.1:9',
        https_proxy='http://127.0.0.1:9',
    )
    environment.pop('ENV_TEST_STALE_EXIT', None)
    environment.pop('ENV_TEST_GIT_FAIL_CLONE', None)
    if stale_exit is not None:
        environment['ENV_TEST_STALE_EXIT'] = str(stale_exit)
    if fail_clone is not None:
        environment['ENV_TEST_GIT_FAIL_CLONE'] = str(fail_clone)

    result = subprocess.run(
        [POWERSHELL, '-NoProfile', '-File', str(wrapper)],
        cwd=str(tmp_path),
        env=environment,
        input=answer + '\n',
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        universal_newlines=True,
        timeout=60,
    )
    return result, home


def touch_env_exit_code(result):
    match = re.search(r'TOUCH_ENV_EXIT=(-?\d+|null)', result.stdout)
    assert match, result.stdout + result.stderr
    return None if match.group(1) == 'null' else int(match.group(1))


@requires_powershell
def test_touch_env_installs_the_entry_script_and_exits_zero(tmp_path):
    result, home = run_touch_env(tmp_path)
    assert touch_env_exit_code(result) == 0, result.stdout + result.stderr
    assert result.returncode == 0
    assert (home / '.env' / 'env.ps1').is_file()


@requires_powershell
@pytest.mark.parametrize('fail_clone', (1, 2, 3))
def test_touch_env_reports_a_failing_clone(tmp_path, fail_clone):
    result, home = run_touch_env(tmp_path, fail_clone=fail_clone)
    assert touch_env_exit_code(result) == 1, result.stdout + result.stderr
    assert result.returncode == 1
    assert 'Failed to clone' in result.stderr
    assert not (home / '.env' / 'env.ps1').exists()


@requires_powershell
def test_touch_env_keeps_a_complete_directory_despite_a_stale_exit_code(tmp_path):
    (tmp_path / 'home' / '.env').mkdir(parents=True)
    (tmp_path / 'home' / '.env' / 'env.ps1').write_text('# kept\n', encoding='utf-8')
    result, home = run_touch_env(tmp_path, answer='N', stale_exit=7)
    # Keeping the directory runs no native command, so the stale non-zero
    # $LASTEXITCODE must not be reported as a failure.
    assert touch_env_exit_code(result) == 0, result.stdout + result.stderr
    assert (home / '.env' / 'env.ps1').read_text(encoding='utf-8') == '# kept\n'


@requires_powershell
def test_touch_env_rejects_a_kept_directory_without_the_entry_script(tmp_path):
    (tmp_path / 'home' / '.env').mkdir(parents=True)
    result, home = run_touch_env(tmp_path, answer='N', stale_exit=0)
    # A stale zero $LASTEXITCODE must not turn an incomplete directory into a
    # successful install.
    assert touch_env_exit_code(result) == 1, result.stdout + result.stderr
    assert result.returncode == 1
    assert not (home / '.env' / 'env.ps1').exists()


@requires_powershell
def test_touch_env_fails_when_no_clone_ever_started(tmp_path):
    result, home = run_touch_env(tmp_path, stale_exit=0, with_git=False)
    assert touch_env_exit_code(result) == 1, result.stdout + result.stderr
    assert result.returncode == 1
    assert not (home / '.env' / 'env.ps1').exists()
