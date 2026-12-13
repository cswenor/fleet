import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


RECIPE = Path('.omp/skills/fleet/references/review-and-publication.md')
FLEET_ROOT = Path(__file__).resolve().parents[1]


class ReviewOriginTests(unittest.TestCase):
    def test_origin_guard_in_bash_and_zsh(self):
        cases = {
            'https://github.com/Owner/Project.git': True,
            'git@github.com:Owner/Project': True,
            'ssh://git@github.com/Owner/Project.git': True,
            'ssh://git@ssh.github.com:443/Owner/Project.git': True,
            'https://github.com/Fork/Project.git': False,
            'https://other.example/Owner/Project.git': False,
            'https://github.com/Owner/Project/extra.git': False,
        }
        with tempfile.TemporaryDirectory() as directory:
            consumer = Path(directory)
            shutil.copytree(FLEET_ROOT / '.omp/skills/fleet', consumer / '.omp/skills/fleet')
            recipe = (consumer / RECIPE).read_text()
            block = recipe.split('```sh\n', 1)[1].split('\n```', 1)[0]
            guard = block.split('\nREVIEW_PR=', 1)[0] + '\n:'
            env = {**os.environ, 'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': os.devnull,
                   'REVIEW_REPO': 'owner/project'}

            def git(*args):
                subprocess.run(['git', *args], cwd=consumer, env=env, check=True,
                               capture_output=True)

            git('init', '-q')
            git('remote', 'add', 'origin', next(iter(cases)))
            for shell in ('bash', 'zsh'):
                with self.subTest(shell=shell):
                    if shell == 'zsh' and sys.platform != 'darwin' and not shutil.which(shell):
                        self.skipTest('zsh is required on macOS CI, optional off macOS')
                    for origin, match in cases.items():
                        with self.subTest(origin=origin):
                            git('remote', 'set-url', 'origin', origin)
                            result = subprocess.run([shell, '-c', guard], cwd=consumer, env=env,
                                                    capture_output=True, text=True)
                            self.assertEqual(result.returncode, 0 if match else 1, result.stderr)
                            if not match:
                                self.assertIn('Review origin does not match', result.stderr)
