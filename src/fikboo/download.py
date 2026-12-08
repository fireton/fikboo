import base64
import hashlib

from .errors import FikbooError
from .model import validate
from .parser import adult_warning, document, normalize_url, parse_chapter, parse_index


def image_type(data):
    if data.startswith(b'\x89PNG\r\n\x1a\n'):
        return 'image/png'
    if data.startswith(b'\xff\xd8\xff'):
        return 'image/jpeg'
    if data.startswith((b'GIF87a', b'GIF89a')):
        return 'image/gif'
    if data.startswith(b'RIFF') and data[8:12] == b'WEBP':
        return 'image/webp'
    raise FikbooError("Обложка не является поддерживаемым изображением")


def download(url, client, confirm_adult, progress=lambda message: None):
    _, url = normalize_url(url)
    index_html = client.fetch(url)
    # Check age before parsing a possible blocking page, even without metadata.
    confirmed = False

    def check_age(source):
        nonlocal confirmed
        if adult_warning(document(source)) and not confirmed:
            if not confirm_adult():
                raise FikbooError("Загрузка отменена: требуется подтверждение возраста 18+")
            confirmed = True

    check_age(index_html)
    index = parse_index(index_html, url)
    book = index.book
    progress(f"{book.title} — {', '.join(a.name for a in book.authors)}; глав: {len(index.parts)}")
    next_number = 1
    for position, part in enumerate(index.parts, 1):
        source = index_html if index.single else client.fetch(part.url)
        check_age(source)
        chapter, next_number = parse_chapter(source, part, book.warnings, next_number, index.single)
        book.chapters.append(chapter)
        progress(f"[{position}/{len(index.parts)}] {part.title}")
    final_html = client.fetch(url)
    check_age(final_html)
    final = parse_index(final_html, url)
    if [(p.id, p.title, p.url) for p in final.parts] != [(p.id, p.title, p.url) for p in index.parts]:
        raise FikbooError("Оглавление изменилось во время загрузки. Повторите запуск")
    if final.book.title != book.title or final.book.authors != book.authors:
        raise FikbooError("Название или авторы изменились во время загрузки. Повторите запуск")
    if index.cover_url:
        try:
            data, _ = client.fetch(index.cover_url, asset=True)
            book.assets.append({'id': 'cover', 'media_type': image_type(data), 'encoding': 'base64',
                                'data': base64.b64encode(data).decode('ascii'),
                                'sha256': hashlib.sha256(data).hexdigest(), 'source_url': index.cover_url})
            book.cover_asset_id = 'cover'
        except FikbooError as exc:
            book.warnings.append(f"Обложка не загружена: {exc}")
    if len(book.chapters) != len(index.parts):
        raise FikbooError("Получены не все главы")
    validate(book)
    progress(f"Проверка сносок: {sum(len(c.notes) for c in book.chapters)}; связи корректны")
    for warning in book.warnings:
        progress(f"Предупреждение: {warning}")
    return book
