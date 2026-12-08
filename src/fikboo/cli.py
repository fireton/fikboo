import argparse
from pathlib import Path
import sys

from .client import Client
from .download import download
from .errors import FikbooError
from .epub import to_epub
from .fb2 import to_fb2
from .model import Book
from .odt import to_odt
from .parser import normalize_url
from .raw import default_filename, write_payload


def confirm_adult():
    if not sys.stdin.isatty():
        raise FikbooError("Произведение 18+: требуется интерактивное подтверждение возраста. Запустите команду в терминале")
    print('Подтвердите, что вам исполнилось 18 лет [да/нет]: ', end='', file=sys.stderr, flush=True)
    return sys.stdin.readline().strip().lower() in {'да', 'yes', 'y'}


def main(argv=None):
    parser = argparse.ArgumentParser(prog='fikboo', description='Скачать книгу или конвертировать RAW JSON в FB2/ODT/EPUB')
    parser.add_argument('format', type=str.upper, choices=['RAW', 'FB2', 'ODT', 'EPUB'], help='формат результата (RAW, FB2, ODT или EPUB)')
    parser.add_argument('source', help='HTTPS-ссылка на книгу/главу или путь к RAW JSON')
    parser.add_argument('--output', metavar='PATH', help='путь результата; «-» — вывести содержимое в stdout')
    args = parser.parse_args(argv)
    online = '://' in args.source
    if online:
        try:
            normalize_url(args.source)
        except FikbooError as exc:
            parser.error(str(exc))
    try:
        if online:
            book = download(args.source, Client(), confirm_adult, lambda text: print(text, file=sys.stderr))
        else:
            book = Book.from_json(Path(args.source).expanduser().read_text(encoding='utf-8'))
            print(f'{book.title}; глав: {len(book.chapters)}; сносок: {sum(len(c.notes) for c in book.chapters)}', file=sys.stderr)
            for warning in book.warnings:
                print(f'Предупреждение: {warning}', file=sys.stderr)
        if args.format == 'EPUB':
            payload = to_epub(book)
        elif args.format == 'ODT':
            payload = to_odt(book)
        elif args.format == 'FB2':
            payload = to_fb2(book)
        else:
            payload = book.to_json().encode('utf-8')
        if args.format == 'EPUB':
            print('EPUB: пакет, ссылки, текст и сноски проверены', file=sys.stderr)
        elif args.format == 'FB2':
            print('FB2: XSD, текст и связи сносок проверены', file=sys.stderr)
        elif args.format == 'ODT':
            print('ODT: схемы ODF 1.3, пакет, текст и связи сносок проверены', file=sys.stderr)
        if args.output == '-':
            if args.format in {'ODT', 'EPUB'}:
                sys.stdout.buffer.write(payload)
            else:
                sys.stdout.write(payload.decode('utf-8'))
        else:
            extension = args.format.lower() if args.format != 'RAW' else 'json'
            path = write_payload(payload, args.output or Path.cwd() / default_filename(book, extension))
            print(path)
        return 0
    except KeyboardInterrupt:
        print('\nЗагрузка отменена', file=sys.stderr)
        return 1
    except (FikbooError, OSError, UnicodeError) as exc:
        print(f'Ошибка: {exc}', file=sys.stderr)
        return 1
