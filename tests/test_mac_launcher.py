"""Exercise installer decisions without changing the host's Homebrew or Python."""
from pathlib import Path
import shlex
import subprocess
import tempfile
import unittest

LAUNCHER = Path(__file__).resolve().parents[1] / 'Запустить.command'


class MacLauncherTests(unittest.TestCase):
    def shell(self, script):
        return subprocess.run(['/bin/bash', '-c', f'source {shlex.quote(str(LAUNCHER))}\n{script}'],
                              capture_output=True, text=True)

    def test_existing_python_skips_all_installation(self):
        result = self.shell('''
find_python() { PYTHON=existing; return 0; }
find_brew() { echo UNEXPECTED; return 1; }
install_homebrew() { echo UNEXPECTED; return 1; }
ensure_python
''')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn('UNEXPECTED', result.stdout)
        self.assertNotIn('Установлю', result.stdout)

    def test_existing_or_missing_brew_installs_python_and_uses_prefix(self):
        for has_brew in [True, False]:
            with self.subTest(has_brew=has_brew), tempfile.TemporaryDirectory(prefix='fikboo test ') as tmp:
                binary = Path(tmp) / 'bin' / 'python3.13'
                binary.parent.mkdir()
                binary.write_text('#!/bin/bash\nexit 0\n')
                binary.chmod(0o755)
                result = self.shell(f'''
find_python() {{ return 1; }}
ready={1 if has_brew else 0}
find_brew() {{ BREW=fake_brew; [ "$ready" = 1 ]; }}
install_homebrew() {{ echo INSTALL_HOMEBREW; ready=1; }}
fake_brew() {{
    case "$1" in
        install) echo "INSTALL_PYTHON:$2" ;;
        --prefix) printf '%s\\n' {shlex.quote(tmp)} ;;
        *) return 99 ;;
    esac
}}
ensure_python
status=$?
printf 'PYTHON=%s\\n' "$PYTHON"
exit "$status"
''')
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn('INSTALL_PYTHON:python@3.13', result.stdout)
                self.assertEqual('INSTALL_HOMEBREW' in result.stdout, not has_brew)
                self.assertIn(f'PYTHON={binary}', result.stdout)

    def test_homebrew_install_failure_stops(self):
        result = self.shell('''
find_python() { return 1; }
find_brew() { return 1; }
install_homebrew() { return 1; }
ensure_python
''')
        self.assertEqual(result.returncode, 1)
        self.assertIn('Установка Homebrew не завершена', result.stdout)

    def test_python_install_failure_stops(self):
        result = self.shell('''
find_python() { return 1; }
find_brew() { BREW=false; return 0; }
ensure_python
''')
        self.assertEqual(result.returncode, 1)
        self.assertIn('Не удалось установить Python', result.stdout)
