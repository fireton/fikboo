"""Build a small source distribution for double-click launch on macOS."""
from pathlib import Path
from zipfile import ZipFile, ZIP_DEFLATED

ROOT = Path(__file__).resolve().parents[1]
FILES = ['start.py', 'Запустить.command', 'НАЧНИТЕ ЗДЕСЬ.txt', 'pyproject.toml', 'README.md']


def main():
    destination = ROOT / 'dist' / 'fikboo-mac.zip'
    destination.parent.mkdir(exist_ok=True)
    sources = [ROOT / name for name in FILES]
    sources.extend(path for path in sorted((ROOT / 'src' / 'fikboo').rglob('*'))
                   if path.is_file() and '__pycache__' not in path.parts and path.suffix != '.pyc')
    with ZipFile(destination, 'w', compression=ZIP_DEFLATED) as archive:
        for path in sources:
            archive.write(path, Path('fikboo-mac') / path.relative_to(ROOT))
    print(destination)


if __name__ == '__main__':
    main()
