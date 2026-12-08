"""Offline EPUB 3 export with chapter navigation and linked footnotes."""
import base64
from datetime import datetime, timezone
from io import BytesIO
import posixpath
from urllib.parse import urlsplit, unquote
from zipfile import ZipFile, ZIP_STORED, ZIP_DEFLATED, BadZipFile

from lxml import etree

from .errors import FikbooError
from .model import validate, walk
from .odt import events, source_text, append_text

XHTML = 'http://www.w3.org/1999/xhtml'
EPUB = 'http://www.idpf.org/2007/ops'
OPF = 'http://www.idpf.org/2007/opf'
DC = 'http://purl.org/dc/elements/1.1/'
CONTAINER = 'urn:oasis:names:tc:opendocument:xmlns:container'
NS = {'h': XHTML, 'epub': EPUB, 'opf': OPF, 'dc': DC, 'c': CONTAINER}
MIMETYPE = b'application/epub+zip'
INLINE = {'emphasis':'em', 'strong':'strong', 'underline':'u',
          'strikethrough':'s', 'superscript':'sup', 'subscript':'sub'}
CSS = b'body { line-height: 1.4; } p { white-space: pre-wrap; margin: 0.5em 0; } h1 { page-break-before: always; } blockquote { margin: 1em 2em; } .scene { text-align: center; } .noteref { vertical-align: super; font-size: smaller; } .cover { max-width: 100%; max-height: 95vh; }'


def sub(parent, name, text=None, **attrs):
    element = etree.SubElement(parent, f'{{{XHTML}}}{name}', attrs)
    element.text = text
    return element


def serialize(root):
    return etree.tostring(root, encoding='UTF-8', xml_declaration=True)


def document(title):
    root = etree.Element(f'{{{XHTML}}}html', nsmap={None:XHTML, 'epub':EPUB},
                         attrib={'lang':'ru', '{http://www.w3.org/XML/1998/namespace}lang':'ru'})
    head = sub(root, 'head')
    sub(head, 'title', title)
    sub(head, 'link', rel='stylesheet', href='style.css', type='text/css')
    return root, sub(root, 'body')


class Renderer:
    def __init__(self, book):
        self.notes = {n.id:n for c in book.chapters for n in c.notes}
        self.note_ids = {n.id:f'note_{n.number}' for n in self.notes.values()}
        self.refs = {}
        self.anchors = {}
        for i, chapter in enumerate(book.chapters, 1):
            path = f'chapter_{i}.xhtml'
            for nodes in [chapter.content, *(n.content for n in chapter.notes)]:
                for node in walk(nodes):
                    if node['type'] == 'anchor':
                        self.anchors[node['id']] = (path, f'anchor_{len(self.anchors)+1}')
            for node in walk(chapter.content):
                if node['type'] == 'note_ref':
                    self.refs[node['id']] = (path, f'ref_{len(self.refs)+1}')

    def marked(self, parent, marks):
        for node in marks:
            if node['type'] == 'link':
                href = '#'.join(self.anchors[node['target_id']]) if 'target_id' in node else node['href']
                scheme = urlsplit(href).scheme.lower()
                if scheme not in {'', 'https', 'http', 'mailto'}:
                    raise FikbooError(f'EPUB: неподдерживаемая схема ссылки {scheme}')
                parent = sub(parent, 'a', href=href)
            else:
                parent = sub(parent, INLINE[node['type']])
        return parent

    def flow(self, parent, nodes, in_note=False):
        paragraph = None
        newlines = 0

        def ensure():
            nonlocal paragraph
            if paragraph is None:
                paragraph = sub(parent, 'p')
            return paragraph

        def flush():
            nonlocal paragraph, newlines
            if newlines == 1:
                sub(ensure(), 'br')
            elif newlines >= 2:
                ensure()
                paragraph = None
                for _ in range(newlines-2):
                    sub(sub(parent, 'p'), 'br')
            newlines = 0

        for kind, value, marks in events(nodes):
            if kind == 'newline':
                newlines += 1
                continue
            flush()
            if kind == 'text':
                append_text(self.marked(ensure(), marks), value)
            elif kind == 'line_break':
                sub(self.marked(ensure(), marks), 'br')
            elif kind == 'boundary':
                paragraph = None
            elif kind == 'anchor':
                sub(ensure(), 'span', id=self.anchors[value['id']][1])
            elif kind == 'scene_break':
                paragraph = None
                sub(parent, 'p', '* * *', **{'class':'scene'})
            elif kind in {'heading', 'blockquote'}:
                paragraph = None
                if kind == 'heading':
                    level = value['level']
                    if not isinstance(level, int) or not 1 <= level <= 6:
                        raise FikbooError('EPUB: неверный уровень заголовка')
                    # Flow into a temporary block, then use phrasing content in headings.
                    temporary = etree.Element('temporary')
                    self.flow(temporary, value['children'], in_note)
                    for p in temporary:
                        if etree.QName(p).localname != 'p':
                            raise FikbooError('EPUB: вложенный блок в заголовке')
                        p.tag = f'{{{XHTML}}}h{min(6, level+1)}'
                        parent.append(p)
                else:
                    self.flow(sub(parent, 'blockquote'), value['children'], in_note)
            elif kind == 'note_ref':
                if in_note or any(m['type'] == 'link' for m in marks):
                    raise FikbooError('EPUB: вложенный указатель сноски или сноска внутри ссылки')
                note = self.notes[value['note_id']]
                sub(self.marked(ensure(), marks), 'a', str(note.number),
                          href='#'+self.note_ids[note.id], id=self.refs[value['id']][1],
                          **{'class':'noteref', f'{{{EPUB}}}type':'noteref'})
        flush()


def xml_text(element):
    if element.get('class') in {'noteref', 'scene', 'backlinks'}:
        return ''
    result = [element.text or '']
    for child in element:
        block = etree.QName(child).localname in {'p','blockquote','br','h1','h2','h3','h4','h5','h6'}
        result.extend((' ' if block else '', xml_text(child), ' ' if block else '', child.tail or ''))
    return ''.join(result)


def validate_epub(payload):
    """Check our generated package and all local links; not a full EPUBCheck replacement."""
    try:
        with ZipFile(BytesIO(payload)) as archive:
            infos = archive.infolist()
            names = [i.filename for i in infos]
            if not infos or len(names) != len(set(names)):
                raise FikbooError('EPUB: пустой пакет или повтор имён')
            first = infos[0]
            if first.filename != 'mimetype' or first.compress_type != ZIP_STORED or first.extra or archive.read('mimetype') != MIMETYPE:
                raise FikbooError('EPUB: неправильный mimetype')
            if any(i.file_size > 64*1024*1024 or i.flag_bits & 1 for i in infos) or sum(i.file_size for i in infos) > 128*1024*1024:
                raise FikbooError('EPUB: слишком большой или зашифрованный пакет')
            roots = {}
            for name in names:
                if name.endswith(('.xml', '.opf', '.xhtml')):
                    root = etree.fromstring(archive.read(name), etree.XMLParser(resolve_entities=False, load_dtd=False, no_network=True))
                    if root.getroottree().docinfo.doctype:
                        raise FikbooError('EPUB: DTD запрещён')
                    roots[name] = root
            container = roots['META-INF/container.xml']
            if container.xpath('c:rootfiles/c:rootfile/@full-path', namespaces=NS) != ['EPUB/package.opf']:
                raise FikbooError('EPUB: неверный container')
            package = roots['EPUB/package.opf']
            if package.tag != f'{{{OPF}}}package' or package.get('version') != '3.0':
                raise FikbooError('EPUB: неверная версия package')
            items = package.xpath('opf:manifest/opf:item', namespaces=NS)
            ids = [item.get('id') for item in items]
            paths = ['EPUB/'+item.get('href', '') for item in items]
            if len(ids) != len(set(ids)) or len(paths) != len(set(paths)) or set(paths) != set(names)-{'mimetype','META-INF/container.xml','EPUB/package.opf'}:
                raise FikbooError('EPUB: manifest не соответствует пакету')
            nav = [p for p, item in zip(paths, items) if 'nav' in item.get('properties', '').split()]
            if len(nav) != 1 or nav[0] not in roots:
                raise FikbooError('EPUB: отсутствует оглавление')
            spine = package.xpath('opf:spine/opf:itemref/@idref', namespaces=NS)
            if not spine or any(ref not in ids for ref in spine) or len(spine) != len(set(spine)):
                raise FikbooError('EPUB: неверный порядок чтения')
            targets = {}
            for name, root in roots.items():
                found = root.xpath('//@id')
                if len(found) != len(set(found)):
                    raise FikbooError(f'EPUB: повтор ID в {name}')
                targets[name] = set(found)
            for name, root in roots.items():
                if not name.endswith('.xhtml'):
                    continue
                if root.tag != f'{{{XHTML}}}html':
                    raise FikbooError('EPUB: неверный XHTML')
                for href in root.xpath('//@href | //@src'):
                    parsed = urlsplit(href)
                    if parsed.scheme or parsed.netloc:
                        continue
                    target = posixpath.normpath(posixpath.join(posixpath.dirname(name), unquote(parsed.path))) if parsed.path else name
                    if target not in names or (parsed.fragment and unquote(parsed.fragment) not in targets.get(target, set())):
                        raise FikbooError(f'EPUB: потерянная внутренняя ссылка {href}')
            return roots
    except (BadZipFile, KeyError, ValueError, etree.LxmlError, OSError, RuntimeError) as exc:
        raise FikbooError(f'Повреждённый EPUB: {exc}') from exc


def verify_roundtrip(book, roots, renderer):
    normalize = lambda text: ' '.join(text.split())
    paths = [f'EPUB/chapter_{i}.xhtml' for i in range(1, len(book.chapters)+1)]
    if {p for p in roots if p.startswith('EPUB/chapter_')} != set(paths):
        raise FikbooError('EPUB: потеряны или добавлены главы')
    navigation = roots['EPUB/nav.xhtml'].xpath('//h:nav[@epub:type="toc"]/h:ol/h:li/h:a', namespaces=NS)
    if [(a.get('href'), a.text) for a in navigation] != [(f'chapter_{i}.xhtml', c.title) for i, c in enumerate(book.chapters, 1)]:
        raise FikbooError('EPUB: изменилось оглавление')
    expected_spine = (['cover'] if book.cover_asset_id else []) + ['nav'] + [f'chapter_{i}' for i in range(1, len(book.chapters)+1)]
    if roots['EPUB/package.opf'].xpath('//opf:spine/opf:itemref/@idref', namespaces=NS) != expected_spine:
        raise FikbooError('EPUB: изменился порядок чтения')
    for i, chapter in enumerate(book.chapters, 1):
        root = roots[f'EPUB/chapter_{i}.xhtml']
        content = root.xpath('//h:section[@id="content"]', namespaces=NS)[0]
        if root.xpath('/h:html/h:body/h:h1/text()', namespaces=NS) != [chapter.title]:
            raise FikbooError('EPUB: изменён заголовок главы')
        if normalize(xml_text(content)) != normalize(source_text(chapter.content)):
            raise FikbooError(f'EPUB: изменился текст главы {chapter.id}')
        refs = root.xpath('//h:a[@epub:type="noteref"]', namespaces=NS)
        expected = [n for n in walk(chapter.content) if n['type'] == 'note_ref']
        actual = [(r.get('id'), r.get('href'), r.text) for r in refs]
        wanted = [(renderer.refs[n['id']][1], '#'+renderer.note_ids[n['note_id']], str(renderer.notes[n['note_id']].number)) for n in expected]
        if actual != wanted:
            raise FikbooError('EPUB: потеряны или перепутаны указатели сносок')
        notes = root.xpath('//h:aside[@epub:type="footnote"]', namespaces=NS)
        if [n.get('id') for n in notes] != [renderer.note_ids[n.id] for n in chapter.notes]:
            raise FikbooError('EPUB: потеряны тексты сносок')
        for note, native in zip(chapter.notes, notes, strict=True):
            backlinks = native.xpath('h:p[@class="backlinks"]/h:a/@href', namespaces=NS)
            expected_backlinks = ['#'+renderer.refs[n['id']][1] for n in expected if n['note_id'] == note.id]
            if backlinks != expected_backlinks:
                raise FikbooError(f'EPUB: потеряны обратные ссылки сноски {note.id}')
            if normalize(xml_text(native)) != normalize(source_text(note.content)):
                raise FikbooError(f'EPUB: изменился текст сноски {note.id}')


def to_epub(book):
    validate(book)
    try:
        renderer = Renderer(book)
        files = {'EPUB/style.css':CSS}
        container = etree.Element(f'{{{CONTAINER}}}container', version='1.0', nsmap={None:CONTAINER})
        rootfiles = etree.SubElement(container, f'{{{CONTAINER}}}rootfiles')
        etree.SubElement(rootfiles, f'{{{CONTAINER}}}rootfile', {'full-path':'EPUB/package.opf', 'media-type':'application/oebps-package+xml'})
        files['META-INF/container.xml'] = serialize(container)
        package = etree.Element(f'{{{OPF}}}package', {'version':'3.0', 'unique-identifier':'book-id'}, nsmap={None:OPF, 'dc':DC})
        metadata = etree.SubElement(package, f'{{{OPF}}}metadata')
        for tag, value, attrs in [('identifier',book.source_url,{'id':'book-id'}), ('title',book.title,{}), ('language','ru',{}), *[('creator',a.name,{}) for a in book.authors]]:
            etree.SubElement(metadata, f'{{{DC}}}{tag}', attrs).text = value
        etree.SubElement(metadata, f'{{{OPF}}}meta', property='dcterms:modified').text = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        manifest = etree.SubElement(package, f'{{{OPF}}}manifest')
        spine = etree.SubElement(package, f'{{{OPF}}}spine')

        def item(id, path, mime, properties=None, reading=False):
            attrs = {'id':id, 'href':path, 'media-type':mime}
            if properties:
                attrs['properties'] = properties
            etree.SubElement(manifest, f'{{{OPF}}}item', attrs)
            if reading:
                etree.SubElement(spine, f'{{{OPF}}}itemref', idref=id)

        item('css', 'style.css', 'text/css')
        if book.cover_asset_id:
            cover = next(a for a in book.assets if a['id'] == book.cover_asset_id)
            extensions = {'image/jpeg':'jpg', 'image/png':'png', 'image/gif':'gif'}
            if cover['media_type'] not in extensions:
                raise FikbooError('EPUB: неподдерживаемый формат обложки')
            path = 'cover.'+extensions[cover['media_type']]
            files['EPUB/'+path] = base64.b64decode(cover['data'])
            item('cover-image', path, cover['media_type'], 'cover-image')
            root, body = document('Обложка')
            sub(body, 'img', src=path, alt=book.title, **{'class':'cover'})
            files['EPUB/cover.xhtml'] = serialize(root)
            item('cover', 'cover.xhtml', 'application/xhtml+xml', reading=True)
        root, body = document(book.title)
        sub(body, 'h1', book.title)
        sub(body, 'p', ', '.join(a.name for a in book.authors))
        nav = sub(body, 'nav', **{f'{{{EPUB}}}type':'toc', 'id':'toc'})
        sub(nav, 'h2', 'Оглавление')
        listing = sub(nav, 'ol')
        for i, chapter in enumerate(book.chapters, 1):
            sub(sub(listing, 'li'), 'a', chapter.title, href=f'chapter_{i}.xhtml')
        files['EPUB/nav.xhtml'] = serialize(root)
        item('nav', 'nav.xhtml', 'application/xhtml+xml', 'nav', reading=True)
        for i, chapter in enumerate(book.chapters, 1):
            root, body = document(chapter.title)
            sub(body, 'h1', chapter.title)
            renderer.flow(sub(body, 'section', id='content'), chapter.content)
            for note in chapter.notes:
                aside = sub(body, 'aside', id=renderer.note_ids[note.id], **{f'{{{EPUB}}}type':'footnote'})
                renderer.flow(aside, note.content, in_note=True)
                backlinks = sub(aside, 'p', **{'class':'backlinks'})
                for j, node in enumerate((n for n in walk(chapter.content) if n['type']=='note_ref' and n['note_id']==note.id), 1):
                    sub(backlinks, 'a', f'↩ {note.number}.{j} ', href='#'+renderer.refs[node['id']][1])
            files[f'EPUB/chapter_{i}.xhtml'] = serialize(root)
            item(f'chapter_{i}', f'chapter_{i}.xhtml', 'application/xhtml+xml', reading=True)
        files['EPUB/package.opf'] = serialize(package)
        stream = BytesIO()
        with ZipFile(stream, 'w', compression=ZIP_DEFLATED) as archive:
            archive.writestr('mimetype', MIMETYPE, compress_type=ZIP_STORED)
            for path, data in files.items():
                archive.writestr(path, data)
        payload = stream.getvalue()
        verify_roundtrip(book, validate_epub(payload), renderer)
        return payload
    except FikbooError as exc:
        if str(exc).startswith('ODT:'):
            raise FikbooError('EPUB:'+str(exc)[4:]) from exc
        raise
    except (ValueError, TypeError, KeyError, etree.LxmlError) as exc:
        raise FikbooError(f'Не удалось преобразовать книгу в EPUB: {exc}') from exc
