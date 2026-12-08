"""Interactive, single-download export to the three reader formats."""
import argparse
from pathlib import Path
import sys

from .cli import confirm_adult
from .client import Client
from .download import download
from .epub import to_epub
from .errors import FikbooError
from .fb2 import to_fb2
from .model import Book
from .odt import to_odt
from .raw import default_filename, write_payload


def main(argv=None):
    parser = argparse.ArgumentParser(description='Получить EPUB, FB2 и ODT по одной ссылке')
    parser.add_argument('source', nargs='?', help='ссылка на Фикбук или сохранённый RAW JSON')
    parser.add_argument('--folder', type=Path, default=Path.cwd() / 'Книги', help='папка для готовых книг')
    args = parser.parse_args(argv)
    try:
        print('Фикбук → EPUB, FB2 и ODT\n')
        source = args.source or input('Вставьте ссылку на книгу и нажмите Enter:\n> ').strip()
        if not source:
            raise FikbooError('Ссылка не введена. Запустите программу снова и вставьте ссылку на книгу.')
        folder = args.folder.expanduser().resolve()
        folder.mkdir(parents=True, exist_ok=True)
        if '://' in source:
            book = download(source, Client(), confirm_adult, lambda message: print(message, file=sys.stderr))
        else:
            book = Book.from_json(Path(source).expanduser().read_text(encoding='utf-8'))
        print('\nГотовлю и проверяю три формата…', flush=True)
        # Validate every format before publishing any output.
        payloads = [('epub', to_epub(book)), ('fb2', to_fb2(book)), ('odt', to_odt(book))]
        for extension, payload in payloads:
            path = write_payload(payload, folder / default_filename(book, extension))
            print(f'Сохранён файл: {path}', flush=True)
        print(f'\nГотово! Три файла находятся в папке:\n{folder}')
        return 0
    except (KeyboardInterrupt, EOFError):
        print('\nОтменено. Для повторной попытки запустите программу снова.', file=sys.stderr)
        return 1
    except (FikbooError, OSError, UnicodeError) as exc:
        print(f'\nНе удалось создать все три файла: {exc}\n'
              'Уже сохранённые файлы, если они есть, остаются в папке.\n'
              'Проверьте ссылку и подключение к интернету и запустите программу снова.\n'
              'Если ошибка повторяется, скопируйте её текст и передайте тому, кто дал вам программу.', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
