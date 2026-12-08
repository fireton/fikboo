"""Offline FictionBook 2 export, validation, and semantic round-trip checks."""
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
import re
from uuid import NAMESPACE_URL, uuid5

from lxml import etree

from .errors import FikbooError
from .model import validate, walk

NS = 'http://www.gribuser.ru/xml/fictionbook/2.0'
XLINK = 'http://www.w3.org/1999/xlink'
NAMESPACES = {'f': NS, 'l': XLINK}
SCHEMAS = Path(__file__).with_name('schemas')


def tag(name):
    return f'{{{NS}}}{name}'


def sub(parent, element_name, text=None, **attrs):
    node = etree.SubElement(parent, tag(element_name), attrs)
    node.text = text
    return node


class LocalSchemas(etree.Resolver):
    def resolve(self, url, public_id, context):
        # Only bundled files may be loaded, regardless of the requested path/URL.
        name = url.rsplit('/', 1)[-1]
        if name not in {'FictionBook.xsd', 'FictionBookLinks.xsd', 'FictionBookGenres.xsd', 'FictionBookLang.xsd'}:
            raise OSError(f'Запрещён внешний ресурс XML: {url}')
        return self.resolve_filename(str(SCHEMAS / name), context)


@lru_cache(maxsize=1)
def schema():
    parser = etree.XMLParser(resolve_entities=False, load_dtd=False, no_network=True)
    parser.resolvers.add(LocalSchemas())
    try:
        return etree.XMLSchema(etree.parse(str(SCHEMAS / 'FictionBook.xsd'), parser))
    except (OSError, etree.XMLSchemaParseError, etree.XMLSyntaxError) as exc:
        raise FikbooError(f'Не удалось загрузить локальные схемы FB2: {exc}') from exc


def validate_fb2(payload):
    try:
        root = etree.fromstring(payload, etree.XMLParser(resolve_entities=False, load_dtd=False, no_network=True))
        if root.getroottree().docinfo.doctype:
            raise FikbooError('DTD в FB2 запрещён')
        validator = schema()
        if not validator.validate(root):
            raise FikbooError(f'FB2 не соответствует XSD: {validator.error_log.last_error}')
        ids = root.xpath('//@id')
        if len(ids) != len(set(ids)):
            raise FikbooError('FB2 содержит конфликтующие ID')
        targets = set(ids)
        for href in root.xpath('//@l:href', namespaces=NAMESPACES):
            if href.startswith('#') and href[1:] not in targets:
                raise FikbooError(f'FB2 содержит неразрешённую ссылку {href}')
        return root
    except (ValueError, etree.XMLSyntaxError) as exc:
        raise FikbooError(f'Некорректный XML FB2: {exc}') from exc


INLINE = {'emphasis': 'emphasis', 'strong': 'strong', 'underline': 'style',
          'strikethrough': 'strikethrough', 'superscript': 'sup', 'subscript': 'sub', 'link': 'a'}


def events(nodes, marks=()):
    """Linearize mixed content; formatting remains attached across line breaks."""
    for node in nodes:
        kind = node['type']
        if kind == 'text':
            for item in re.split('(\n)', node['text'].replace('\r\n', '\n').replace('\r', '\n')):
                if item == '\n':
                    yield ('newline', None, ())
                elif item:
                    yield ('text', item, marks)
        elif kind in INLINE:
            if kind == 'link' and any(m['type'] == 'link' for m in marks):
                raise FikbooError('FB2 не поддерживает вложенные ссылки')
            yield from events(node['children'], marks + (node,))
        elif kind in {'note_ref', 'anchor'}:
            yield (kind, node, marks)
        elif kind == 'line_break':
            yield ('newline', None, ())
        elif kind == 'paragraph':
            if marks:
                raise FikbooError('Блочный абзац внутри форматирования не поддерживается в FB2')
            yield ('boundary', None, ())
            yield from events(node['children'])
            yield ('boundary', None, ())
        elif kind in {'heading', 'blockquote', 'scene_break'}:
            if marks:
                raise FikbooError(f'Блок {kind} внутри форматирования не поддерживается в FB2')
            yield (kind, node, ())
        else:
            raise FikbooError(f'Неподдерживаемый узел FB2: {kind}')


def append_text(parent, text):
    if len(parent):
        parent[-1].tail = (parent[-1].tail or '') + text
    else:
        parent.text = (parent.text or '') + text


class Renderer:
    def __init__(self, book):
        notes = [n for c in book.chapters for n in c.notes]
        self.notes = {n.id: n for n in notes}
        self.note_ids = {n.id: f'note_{n.number}' for n in notes}
        anchor_ids = [n['id'] for c in book.chapters for nodes in [c.content, *(n.content for n in c.notes)]
                      for n in walk(nodes) if n['type'] == 'anchor']
        self.anchors = {key: f'anchor_{i}' for i, key in enumerate(anchor_ids, 1)}

    def marked(self, parent, marks):
        for mark in marks:
            kind = mark['type']
            attrs = {}
            if kind == 'underline':
                attrs['name'] = 'underline'
            if kind == 'link':
                attrs[f'{{{XLINK}}}href'] = ('#' + self.anchors[mark['target_id']]
                                                 if 'target_id' in mark else mark['href'])
            parent = sub(parent, INLINE[kind], **attrs)
        return parent

    def content(self, parent, nodes):
        paragraph = None
        pending_anchor = None

        def ensure():
            nonlocal paragraph, pending_anchor
            if paragraph is None:
                paragraph = sub(parent, 'p')
                if pending_anchor:
                    paragraph.set('id', pending_anchor)
                    pending_anchor = None
            return paragraph

        def boundary():
            nonlocal paragraph, pending_anchor
            if pending_anchor:
                ensure()
            paragraph = None

        for kind, value, marks in events(nodes):
            if kind == 'text':
                append_text(self.marked(ensure(), marks), value)
            elif kind == 'note_ref':
                if any(m['type'] == 'link' for m in marks):
                    raise FikbooError('Указатель сноски внутри ссылки не поддерживается в FB2')
                container = self.marked(ensure(), marks)
                a = sub(container, 'a', f'[{self.notes[value["note_id"]].number}]', type='note')
                a.set(f'{{{XLINK}}}href', '#' + self.note_ids[value['note_id']])
            elif kind == 'newline':
                if paragraph is None and pending_anchor is None:
                    sub(parent, 'empty-line')
                boundary()
            elif kind == 'boundary':
                boundary()
            elif kind == 'anchor':
                # Inline FB2 elements have no ID attribute. Anchor the containing
                # paragraph without breaking a word at the source position.
                anchor = self.anchors[value['id']]
                if paragraph is not None:
                    if paragraph.get('id') is None:
                        paragraph.set('id', anchor)
                    else:
                        marker = etree.Element(tag('p'), id=anchor)
                        parent.insert(parent.index(paragraph), marker)
                else:
                    if pending_anchor:
                        sub(parent, 'p', id=pending_anchor)
                    pending_anchor = anchor
            elif kind == 'scene_break':
                boundary()
                sub(parent, 'subtitle', '* * *', style='fikboo-scene-break')
            elif kind == 'heading':
                boundary()
                heading = sub(parent, 'subtitle')
                for event, item, styles in events(value['children']):
                    if event == 'text':
                        append_text(self.marked(heading, styles), item)
                    elif event == 'newline':
                        append_text(heading, ' ')
                    else:
                        raise FikbooError('Неподдерживаемое содержимое заголовка FB2')
            elif kind == 'blockquote':
                boundary()
                self.content(sub(parent, 'cite'), value['children'])
        boundary()


def normalized_text(text):
    return ' '.join(text.split())


def raw_visible(nodes):
    result = []
    for node in nodes:
        kind = node['type']
        if kind == 'text':
            result.append(node['text'])
        elif kind in {'line_break', 'paragraph', 'heading', 'blockquote', 'scene_break'}:
            result.extend((' ', raw_visible(node.get('children', [])), ' '))
        elif kind not in {'note_ref', 'anchor', 'scene_break'}:
            result.append(raw_visible(node.get('children', [])))
    return ''.join(result)


def xml_visible(element):
    """Read generated content back, excluding titles, note labels and separators."""
    result = [element.text or '']
    for child in element:
        name = etree.QName(child).localname
        if name != 'title' and not (name == 'a' and child.get('type') == 'note'):
            if name == 'subtitle' and child.get('style') == 'fikboo-scene-break':
                pass
            else:
                if name in {'p', 'cite', 'subtitle', 'empty-line'}:
                    result.append(' ')
                result.append(xml_visible(child))
                if name in {'p', 'cite', 'subtitle', 'empty-line'}:
                    result.append(' ')
        result.append(child.tail or '')
    return ''.join(result)


def verify_roundtrip(book, root, renderer):
    sections = root.xpath('/f:FictionBook/f:body[1]/f:section', namespaces=NAMESPACES)
    if len(sections) != len(book.chapters):
        raise FikbooError('FB2: потеряны главы')
    expected_refs, actual_refs = [], []
    for chapter, section in zip(book.chapters, sections, strict=True):
        title = section.find(tag('title'))
        if ''.join(title.itertext()) != chapter.title:
            raise FikbooError(f'FB2: изменён заголовок главы {chapter.id}')
        if normalized_text(raw_visible(chapter.content)) != normalized_text(xml_visible(section)):
            raise FikbooError(f'FB2: текст главы {chapter.id} изменился при конвертации')
        expected_refs.extend('#' + renderer.note_ids[n['note_id']] for n in walk(chapter.content) if n['type'] == 'note_ref')
        actual_refs.extend(section.xpath('.//f:a[@type="note"]/@l:href', namespaces=NAMESPACES))
    if expected_refs != actual_refs:
        raise FikbooError('FB2: потеряны или перепутаны указатели сносок')
    note_sections = root.xpath('/f:FictionBook/f:body[@name="notes"]/f:section', namespaces=NAMESPACES)
    if len(note_sections) != len(renderer.notes):
        raise FikbooError('FB2: потеряны тексты примечаний')
    for note, section in zip(renderer.notes.values(), note_sections, strict=True):
        if section.get('id') != renderer.note_ids[note.id] or normalized_text(raw_visible(note.content)) != normalized_text(xml_visible(section)):
            raise FikbooError(f'FB2: текст примечания {note.id} изменился при конвертации')


def to_fb2(book):
    validate(book)
    try:
        root = etree.Element(tag('FictionBook'), nsmap={None: NS, 'l': XLINK})
        if any(n['type'] == 'underline' for c in book.chapters for nodes in [c.content, *(n.content for n in c.notes)] for n in walk(nodes)):
            sub(root, 'stylesheet', '.underline { text-decoration: underline; }', type='text/css')
        description = sub(root, 'description')
        info = sub(description, 'title-info')
        sub(info, 'genre', 'unrecognised')
        for author in book.authors:
            a = sub(info, 'author')
            sub(a, 'nickname', author.name)
            if author.source_url:
                sub(a, 'home-page', author.source_url)
        sub(info, 'book-title', book.title)
        if book.cover_asset_id:
            image = sub(sub(info, 'coverpage'), 'image')
            image.set(f'{{{XLINK}}}href', '#cover')
        sub(info, 'lang', 'und')  # RAW 1.0 has no declared language; do not invent one.
        document = sub(description, 'document-info')
        sub(sub(document, 'author'), 'nickname', 'fikboo')
        sub(document, 'program-used', 'fikboo 0.2')
        today = datetime.now(timezone.utc).date().isoformat()
        sub(document, 'date', today, value=today)
        sub(document, 'src-url', book.source_url)
        sub(document, 'id', str(uuid5(NAMESPACE_URL, book.source_url)))
        sub(document, 'version', '1.0')
        renderer = Renderer(book)
        body = sub(root, 'body')
        for position, chapter in enumerate(book.chapters, 1):
            section = sub(body, 'section', id=f'chapter_{position}')
            sub(sub(section, 'title'), 'p', chapter.title)
            renderer.content(section, chapter.content)
        if renderer.notes:
            notes_body = sub(root, 'body', name='notes')
            sub(sub(notes_body, 'title'), 'p', 'Примечания')
            for note in renderer.notes.values():
                section = sub(notes_body, 'section', id=renderer.note_ids[note.id])
                sub(sub(section, 'title'), 'p', str(note.number))
                renderer.content(section, note.content)
        if book.cover_asset_id:
            asset = next(a for a in book.assets if a['id'] == book.cover_asset_id)
            sub(root, 'binary', asset['data'], id='cover', **{'content-type': asset['media_type']})
        payload = etree.tostring(root, encoding='UTF-8', xml_declaration=True, pretty_print=False)
        checked = validate_fb2(payload)
        verify_roundtrip(book, checked, renderer)
        return payload
    except FikbooError:
        raise
    except (ValueError, KeyError, TypeError, etree.LxmlError) as exc:
        raise FikbooError(f'Не удалось преобразовать книгу в FB2: {exc}') from exc
