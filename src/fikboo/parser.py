"""Parse observed Ficbook HTML without executing scripts."""
from dataclasses import dataclass
import json
import re
from urllib.parse import urljoin, urlsplit, unquote

from lxml import etree, html

from .errors import FikbooError
from .model import Author, Book, Chapter, Note, plain_text, walk

ORIGIN = "https://ficbook.net"
BOOK_ID = r"(?:[0-9]+|[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12})"


def normalize_url(url):
    p = urlsplit(url)
    if p.scheme != "https" or p.netloc.lower() not in {"ficbook.net", "www.ficbook.net"}:
        raise FikbooError("Ожидается HTTPS-ссылка на ficbook.net/readfic/BOOK_ID")
    m = re.fullmatch(rf"/readfic/({BOOK_ID})(?:/([0-9]+))?/?", p.path)
    if not m or p.query:
        raise FikbooError("Некорректная ссылка на произведение Фикбука")
    return m[1].lower(), f"{ORIGIN}/readfic/{m[1].lower()}"


def document(source):
    try:
        return html.document_fromstring(source, parser=html.HTMLParser(no_network=True))
    except (etree.ParserError, ValueError) as exc:
        raise FikbooError("Не удалось разобрать HTML") from exc


def has_class(node, name):
    return name in node.get("class", "").split()


def adult_warning(root):
    return bool(root.xpath('//*[@data-is-adult="1"] | //age-verification-modal[@*[name()=":show-warning"]="true"]')) or bool(root.xpath('//*[contains(@class,"ds-label-rating-NC-")]'))


def unavailable(root):
    title = " ".join(root.xpath('//title/text()')).lower()
    if any(s in title for s in ("just a moment", "attention required", "captcha", "капча")) or root.xpath('//*[@id="challenge-form"]'):
        return "Сайт вернул капчу; автоматическое решение не поддерживается"
    if adult_warning(root):
        return "Вместо текста получена заглушка 18+; серверное подтверждение этой страницы не поддерживается"
    return "Нет ожидаемого содержимого: возможны ошибка сайта, требование входа или изменённая разметка"


@dataclass
class Part:
    id: str
    title: str
    url: str


@dataclass
class Index:
    book: Book
    parts: list[Part]
    adult: bool
    single: bool
    cover_url: str | None


def parse_index(source, url):
    book_id, base = normalize_url(url)
    root = document(source)
    titles = root.xpath('//section[contains(concat(" ",normalize-space(@class)," ")," chapter-info ")]//h1[@itemprop="name"]')
    authors = root.xpath('//section[contains(concat(" ",normalize-space(@class)," ")," fanfic-hat ")]//a[@itemprop="author"]')
    if len(titles) != 1 or not authors:
        raise FikbooError(unavailable(root))
    book = Book(book_id, base, " ".join(titles[0].text_content().split()), [])
    seen_authors = set()
    for a in authors:
        author = Author(" ".join(a.text_content().split()), urljoin(base, a.get("href", "")))
        if not author.name:
            raise FikbooError("Пустое имя автора")
        if (author.name, author.source_url) not in seen_authors:
            seen_authors.add((author.name, author.source_url))
            book.authors.append(author)
    lists = root.find_class('list-of-fanfic-parts')
    if len(lists) > 1:
        raise FikbooError("Найдено несколько оглавлений")
    parts = []
    for ul in lists:
        for a in ul.xpath('.//a'):
            if not has_class(a, 'part-link'):
                continue
            target = urljoin(base, a.get('href', ''))
            target_id, canonical = normalize_url(target)
            path = urlsplit(target).path.rstrip('/')
            chapter_id = path.rsplit('/', 1)[-1]
            if target_id != book_id or canonical == target.split('#')[0].rstrip('/'):
                raise FikbooError("Оглавление содержит некорректную ссылку на главу")
            title = " ".join(a.text_content().split())
            if not title:
                raise FikbooError(f"Глава {chapter_id}: нет названия")
            parts.append(Part(chapter_id, title, f"{base}/{chapter_id}"))
    single = not lists
    if single:
        if len(root.xpath('//*[@id="content"]')) != 1:
            raise FikbooError(unavailable(root))
        parts = [Part(book_id, book.title, base)]
    if not parts or len({p.id for p in parts}) != len(parts):
        raise FikbooError("Оглавление пусто или содержит повторные главы")
    # Restrict to the book's own hat; never use promo images or generic og:image.
    covers = root.xpath('//section[contains(concat(" ",normalize-space(@class)," ")," fanfic-hat ")]//img[contains(concat(" ",normalize-space(@class)," ")," fic-cover ")]/@src')
    if len(set(covers)) > 1:
        raise FikbooError("В шапке несколько разных обложек")
    return Index(book, parts, adult_warning(root), single, urljoin(base, covers[0]) if covers else None)


def note_payload(root):
    matches = []
    decoder = json.JSONDecoder(object_pairs_hook=unique_pairs)
    for script in root.xpath('//script[not(@src)]'):
        text = script.text or ''
        for match in re.finditer(r'\bconst\s+textFootnotes\s*=\s*', text):
            try:
                value, end = decoder.raw_decode(text, match.end())
            except (ValueError, json.JSONDecodeError) as exc:
                raise FikbooError("Некорректный JSON textFootnotes") from exc
            if not text[end:].lstrip().startswith(';'):
                raise FikbooError("Неожиданное выражение после textFootnotes")
            matches.append(value)
    if not matches:
        return {}
    if len(matches) != 1:
        raise FikbooError("Несколько объявлений textFootnotes")
    value = matches[0]
    if value == []:
        return {}
    if not isinstance(value, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in value.items()):
        raise FikbooError("textFootnotes должен быть объектом строк или пустым массивом")
    return value


def unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Повторный ключ JSON: {key}")
        result[key] = value
    return result


class ContentParser:
    def __init__(self, chapter_id, url, warnings):
        self.chapter_id, self.url, self.warnings = chapter_id, url, warnings
        self.references = 0

    def qualified(self, source_id):
        return f"chapter:{self.chapter_id}:anchor:{source_id}"

    def children(self, element, in_note=False):
        result = self.text(element.text)
        for child in element:
            result.extend(self.element(child, in_note))
            result.extend(self.text(child.tail))
        return result

    @staticmethod
    def text(value):
        # Preserve every newline, including blank lines, without guessing paragraph
        # boundaries across inline emphasis. Explicit HTML paragraphs remain nodes.
        if not value:
            return []
        return [{"type": "text", "text": value.replace('\r\n', '\n').replace('\r', '\n')}]

    def element(self, element, in_note=False):
        if not isinstance(element.tag, str):  # HTML comments have no visible text.
            return []
        tag = element.tag.lower()
        if has_class(element, 'footnote'):
            source_id = element.get('id')
            if in_note or not source_id:
                raise FikbooError("Некорректный или вложенный указатель сноски")
            if element.text_content().strip():
                raise FikbooError("Указатель сноски содержит неожиданный текст")
            self.references += 1
            return [{"type": "note_ref", "id": f"chapter:{self.chapter_id}:ref:{self.references}",
                     "note_id": f"chapter:{self.chapter_id}:note:{source_id}"}]
        if tag == 'img':
            self.warnings.append(f"Глава {self.chapter_id}: иллюстрация не перенесена (alt={element.get('alt', '')!r})")
            return []
        if tag in {'script', 'style', 'iframe', 'object', 'svg', 'video', 'audio'}:
            raise FikbooError(f"Неподдерживаемый содержательный элемент <{tag}>")
        if element.get('style'):
            raise FikbooError(f"Неподдерживаемое оформление style у <{tag}>")
        children = self.children(element, in_note)
        mapping = {'p': 'paragraph', 'div': 'paragraph', 'i': 'emphasis', 'em': 'emphasis',
                   'b': 'strong', 'strong': 'strong', 'blockquote': 'blockquote',
                   'u': 'underline', 's': 'strikethrough', 'del': 'strikethrough',
                   'sup': 'superscript', 'sub': 'subscript'}
        if tag in mapping:
            result = [{"type": mapping[tag], "children": children}]
        elif tag == 'br':
            result = [{"type": "line_break"}]
        elif tag == 'hr':
            result = [{"type": "scene_break"}]
        elif re.fullmatch(r'h[1-6]', tag):
            result = [{"type": "heading", "level": int(tag[1]), "children": children}]
        elif tag == 'a':
            href = element.get('href')
            if href:
                absolute = urljoin(self.url, href)
                p = urlsplit(absolute)
                if p.scheme not in {'https', 'http', 'mailto'}:
                    raise FikbooError(f"Неподдерживаемая ссылка {href!r}")
                node = {"type": "link", "href": absolute, "children": children}
                current = urlsplit(self.url)
                if p.netloc == current.netloc and p.path == current.path and p.fragment:
                    node['target_id'] = self.qualified(unquote(p.fragment))
                result = [node]
            else:
                result = children
        elif tag == 'span':
            if element.get('class'):
                raise FikbooError(f"Неподдерживаемый span class={element.get('class')!r}")
            result = children
        else:
            raise FikbooError(f"Неподдерживаемый содержательный элемент <{tag}>")
        if element.get('id'):
            result.insert(0, {"type": "anchor", "id": self.qualified(element.get('id'))})
        return result


def parse_chapter(source, part, warnings, next_number=1, single=False):
    try:
        root = document(source)
        article = root.xpath('//*[@id="part_content"]')
        content = root.xpath('//*[@id="content"][@itemprop="articleBody"]')
        if len(article) != 1 or len(content) != 1 or article[0] not in content[0].iterancestors():
            raise FikbooError(unavailable(root))
        # Match the requested chapter against canonical metadata if provided.
        canonical = root.xpath('//link[@rel="canonical"]/@href')
        if canonical and canonical[0].split('#')[0].rstrip('/') != part.url.rstrip('/'):
            raise FikbooError("Сервер вернул другую главу")
        headings = article[0].xpath('.//h2[@itemprop="headline"]')
        if not single and (len(headings) != 1 or " ".join(headings[0].text_content().split()) != part.title):
            raise FikbooError("Заголовок главы не соответствует оглавлению")
        parser = ContentParser(part.id, part.url, warnings)
        nodes = parser.children(content[0])
        if not plain_text(nodes).strip():
            raise FikbooError("Пустой текст главы")
        payload = note_payload(root)
        refs = [n for n in walk(nodes) if n['type'] == 'note_ref']
        targets = {f"chapter:{part.id}:note:{k}": k for k in payload}
        referenced = {n['note_id'] for n in refs}
        if referenced != set(targets):
            raise FikbooError(f"Несвязанные сноски: указатели без текста {sorted(referenced-set(targets))}; тексты без указателей {sorted(set(targets)-referenced)}")
        notes, seen = [], set()
        for ref in refs:
            target = ref['note_id']
            if target in seen:
                continue
            seen.add(target)
            key = targets[target]
            fragment = html.fragment_fromstring(payload[key], create_parent='div', parser=html.HTMLParser(no_network=True))
            note_nodes = parser.children(fragment, in_note=True)
            if not plain_text(note_nodes).strip():
                raise FikbooError(f"Пустая сноска {key}")
            notes.append(Note(target, key, next_number, note_nodes))
            next_number += 1
        return Chapter(part.id, part.url, part.title, nodes, notes), next_number
    except FikbooError as exc:
        raise FikbooError(f"Глава {part.id} ({part.title}): {exc}") from exc
    except (etree.ParserError, ValueError) as exc:
        raise FikbooError(f"Глава {part.id}: ошибка HTML примечания: {exc}") from exc
