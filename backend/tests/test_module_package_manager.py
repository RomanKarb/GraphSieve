from pathlib import Path
from unittest.mock import patch
import subprocess

from app.services import modules



def test_adaface_module_fails_closed_when_ci_weights_are_missing():
    with patch.dict("os.environ", {"CI": "true"}):
        with patch("app.services.face_adaface.model_status", return_value={"installed": False}):
            with patch.object(modules, "_run_python_package_manager") as package_manager:
                try:
                    modules.module_registry._install_impl("adaface_ir101")
                except RuntimeError as exc:
                    assert "CI/offline" in str(exc)
                else:
                    raise AssertionError("AdaFace installer must not download weights in CI")
                package_manager.assert_not_called()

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


import tempfile
import unittest


class PytorchCudaStackTests(unittest.TestCase):
    def test_pinned_stack_adds_faster_whisper_when_whisperx_is_installed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            backend = root / 'backend'
            backend.mkdir()
            (backend / 'requirements.txt').write_text('whisperx==3.8.6\n', encoding='utf-8')
            with (
                patch.object(modules, '_project_root', return_value=root),
                patch.object(modules.subprocess, 'run', return_value=subprocess.CompletedProcess(
                     args=['python'], returncode=0, stdout='1\n', stderr=''
                 )),
            ):
                packages = modules._pytorch_install_packages('python')
        self.assertEqual(packages, [
            'torch==2.8.0',
            'torchvision==0.23.0',
            'torchaudio==2.8.0',
            'faster-whisper>=1.2.0',
        ])

    def test_pinned_stack_without_whisperx_still_installs_all_three_packages(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'backend').mkdir()
            with (
                patch.object(modules, '_project_root', return_value=root),
                patch.object(modules.subprocess, 'run', return_value=subprocess.CompletedProcess(
                     args=['python'], returncode=0, stdout='0\n', stderr=''
                 )),
            ):
                packages = modules._pytorch_install_packages('python')
        self.assertEqual(packages, [
            'torch==2.8.0', 'torchvision==0.23.0', 'torchaudio==2.8.0'
        ])


    def test_pinned_torch_stack_uses_pip_with_extra_pypi_index(self):
        fake = subprocess.CompletedProcess(args=['pip'], returncode=0, stdout='ok', stderr='')
        with (
            patch.object(modules.subprocess, 'run', return_value=fake) as run,
            patch.object(modules, '_stream_process', return_value=fake) as stream,
        ):
            result = modules._run_python_package_manager(
                'install',
                ['torch==2.8.0', 'torchvision==0.23.0', 'torchaudio==2.8.0'],
                60,
                log=lambda _line: None,
                index_url='https://download.pytorch.org/whl/cu126',
                python_executable='python',
            )
        self.assertEqual(result.returncode, 0)
        command = stream.call_args.args[0]
        self.assertIn('--index-url', command)
        self.assertIn('https://download.pytorch.org/whl/cu126', command)
        self.assertIn('--extra-index-url', command)
        self.assertIn('https://pypi.org/simple', command)
        self.assertIn('torchaudio==2.8.0', command)

    def test_pytorch_gpu_install_also_has_a_managed_onnxruntime_cuda_package(self):
        self.assertIn('onnxruntime-gpu==1.20.0', modules.PIP_ALLOWLIST)
        self.assertEqual(
            modules.MODULES['rapidocr_cuda']['packages'],
            ['onnxruntime-gpu==1.20.0'],
        )

    def test_existing_cuda_execution_provider_is_not_reinstalled(self):
        with (
            patch.object(modules, '_onnxruntime_providers',
                         return_value=(['CUDAExecutionProvider', 'CPUExecutionProvider'], '1.20.1')),
            patch.object(modules, '_run_python_package_manager') as run,
        ):
            providers = modules._ensure_onnxruntime_cuda('python')
        self.assertEqual(providers[0], 'CUDAExecutionProvider')
        run.assert_not_called()

    def test_cpu_onnxruntime_is_replaced_by_the_pinned_gpu_wheel(self):
        with (
            patch.object(modules, '_onnxruntime_providers', side_effect=[
                (['CPUExecutionProvider'], '1.20.1'),
                (['CUDAExecutionProvider', 'CPUExecutionProvider'], '1.20.0'),
            ]),
            patch.object(modules, '_run_python_package_manager',
                         return_value=subprocess.CompletedProcess(args=['pip'], returncode=0, stdout='ok', stderr='')) as run,
        ):
            providers = modules._ensure_onnxruntime_cuda('python')
        self.assertEqual(providers[0], 'CUDAExecutionProvider')
        self.assertEqual(run.call_args_list[0].args[:2], ('uninstall', ['onnxruntime']))
        self.assertEqual(run.call_args_list[1].args[:2], ('install', ['onnxruntime-gpu==1.20.0']))

    def test_post_install_probe_imports_and_logs_all_three_packages(self):
        source = Path(modules.__file__).read_text(encoding='utf-8')
        self.assertIn('import json, torch, torchvision, torchaudio', source)
        self.assertIn('torchaudio.__version__', source)






class AdaFaceModuleRegistryTests(unittest.TestCase):
    def test_adaface_is_registered_as_managed_non_removable_model(self):
        meta = modules.MODULES["adaface_ir101"]
        self.assertEqual(meta["kind"], "model")
        self.assertIn("AdaFace IR-101 WebFace12M", meta["title"])
        self.assertIn("safetensors", meta["imports"])
        self.assertIn("safetensors>=0.4,<1", meta["packages"])
        self.assertIn("safetensors>=0.4,<1", modules.PIP_ALLOWLIST)
        self.assertTrue(meta["project_managed"])
        self.assertFalse(meta["removable"])
        self.assertIn("261 MB", meta["install"])
        self.assertIn("SHA-256", meta["install"])


class SigLIPModuleDependencyTests(unittest.TestCase):
    def test_module_declares_and_installs_sentencepiece_and_protobuf(self):
        meta = modules.MODULES['siglip']
        self.assertIn('sentencepiece', meta['imports'])
        self.assertIn('google.protobuf', meta['imports'])
        self.assertIn('sentencepiece>=0.2.0,<1', meta['packages'])
        self.assertIn('protobuf>=4.25.3,<7', meta['packages'])
        self.assertIn('sentencepiece>=0.2.0,<1', modules.PIP_ALLOWLIST)
        self.assertIn('protobuf>=4.25.3,<7', modules.PIP_ALLOWLIST)


if __name__ == '__main__':
    unittest.main()
