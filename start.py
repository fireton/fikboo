"""Bootstrap the local project without requiring terminal commands."""
from pathlib import Path
import os
import subprocess
import sys
import venv

ROOT = Path(__file__).resolve().parent


def main():
    if sys.version_info < (3, 12):
        print('Нужен Python 3.12 или новее. На Mac запустите файл «Запустить.command»: он установит Python через Homebrew.')
        return 1
    environment = ROOT / '.fikboo-venv'
    python = environment / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')
    try:
        if not python.exists():
            print('Первый запуск: подготавливаю программу. Это займёт несколько минут…', flush=True)
            venv.EnvBuilder(with_pip=True, symlinks=os.name != 'nt').create(environment)
        pip_ready = subprocess.run([str(python), '-c', 'import pip'],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if pip_ready.returncode:
            subprocess.run([str(python), '-m', 'ensurepip', '--upgrade'], check=True)
        installed = subprocess.run([str(python), '-c', 'import fikboo.easy, lxml.etree'],
                                   cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if installed.returncode:
            print('Устанавливаю зависимости. Требуется интернет…', flush=True)
            subprocess.run([str(python), '-m', 'pip', 'install', '-e', str(ROOT)], check=True, cwd=ROOT)
        return subprocess.run([str(python), '-m', 'fikboo.easy', '--folder', str(ROOT / 'Книги'),
                               *sys.argv[1:]], cwd=ROOT).returncode
    except (OSError, subprocess.CalledProcessError) as exc:
        print(f'Не удалось запустить программу: {exc}\n'
              'Проверьте подключение к интернету и права записи в папку программы.\n'
              'Если ошибка повторяется, передайте текст ошибки тому, кто дал вам программу.')
        return 1
    except KeyboardInterrupt:
        print('\nЗапуск отменён.')
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
