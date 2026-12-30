from pathlib import Path
from unittest.mock import patch
import subprocess

from app.services import modules


def test_uv_is_used_for_install_without_pip():
    fake = subprocess.CompletedProcess(args=['uv'], returncode=0, stdout='ok', stderr='')
    with patch.object(modules, '_uv_executable', return_value=r'D:\\project\\.runtime\\tools\\uv.exe'), \
         patch.object(modules.subprocess, 'run', return_value=fake) as run:
        result = modules._run_python_package_manager('install', ['scenedetect'], 60)
    assert result.returncode == 0
    args = run.call_args.args[0]
    assert args[:3] == [r'D:\\project\\.runtime\\tools\\uv.exe', 'pip', 'install']
    assert '--python' in args
    assert modules.sys.executable in args
    assert 'scenedetect' in args


def test_uv_is_used_for_uninstall_without_pip():
    fake = subprocess.CompletedProcess(args=['uv'], returncode=0, stdout='ok', stderr='')
    with patch.object(modules, '_uv_executable', return_value='uv.exe'), \
         patch.object(modules.subprocess, 'run', return_value=fake) as run:
        modules._run_python_package_manager('uninstall', ['vosk'], 60)
    args = run.call_args.args[0]
    assert args[:3] == ['uv.exe', 'pip', 'uninstall']
    assert '-y' in args
    assert '--python' in args


def test_unknown_package_is_rejected_before_subprocess():
    with patch.object(modules.subprocess, 'run') as run:
        try:
            modules._run_python_package_manager('install', ['untrusted-package'], 60)
        except ValueError as exc:
            assert 'разрешённом списке' in str(exc)
        else:
            raise AssertionError('Expected package allowlist rejection')
    run.assert_not_called()

def test_pyscenedetect_does_not_pull_a_conflicting_opencv_wheel():
    assert modules.MODULES['pyscenedetect']['package'] == 'scenedetect'
    assert 'scenedetect[opencv]' not in modules.PIP_ALLOWLIST
