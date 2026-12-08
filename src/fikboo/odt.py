"""Editable OpenDocument 1.3 with native footnotes; no office runtime needed."""
from datetime import datetime, timezone
from functools import lru_cache
from io import BytesIO
from pathlib import Path
import re
from zipfile import ZipFile, ZIP_STORED, ZIP_DEFLATED, BadZipFile

from lxml import etree

from .errors import FikbooError
from .model import validate, walk

NS = {p: f'urn:oasis:names:tc:opendocument:xmlns:{name}:1.0' for p, name in {
    'office':'office', 'text':'text', 'style':'style', 'fo':'xsl-fo-compatible',
    'meta':'meta', 'manifest':'manifest'}.items()}
NS.update({'dc':'http://purl.org/dc/elements/1.1/', 'xlink':'http://www.w3.org/1999/xlink'})
MIMETYPE = b'application/vnd.oasis.opendocument.text'
SCHEMAS = Path(__file__).with_name('schemas')
INLINE = {'emphasis':'Italic', 'strong':'Bold', 'underline':'Underline',
          'strikethrough':'Strike', 'superscript':'Sup', 'subscript':'Sub'}


def q(name):
    prefix, local = name.split(':', 1)
    return f'{{{NS[prefix]}}}{local}'


def sub(parent, name, text=None, **attrs):
    e = etree.SubElement(parent, q(name), {q(k): str(v) for k, v in attrs.items()})
    e.text = text
    return e


def document(kind):
    return etree.Element(q('office:'+kind), {q('office:version'):'1.3'}, nsmap=NS)


def serialize(root):
    return etree.tostring(root, encoding='UTF-8', xml_declaration=True)


@lru_cache(maxsize=2)
def odf_schema(manifest=False):
    filename = 'OpenDocument-v1.3-manifest-schema.rng' if manifest else 'OpenDocument-v1.3-schema.rng'
    try:
        parser = etree.XMLParser(resolve_entities=False, load_dtd=False, no_network=True)
        # These bundled schemas are self-contained and need no external resolver.
        doc = etree.parse(str(SCHEMAS/filename), parser)
        if doc.xpath('//*[local-name()="include" or local-name()="externalRef"]'):
            raise FikbooError('Внешние зависимости схем ODF запрещены')
        return etree.RelaxNG(doc)
    except (OSError, etree.LxmlError) as exc:
        raise FikbooError(f'Не удалось загрузить локальную схему ODF: {exc}') from exc


def parse_xml(data, name):
    try:
        root = etree.fromstring(data, etree.XMLParser(resolve_entities=False, load_dtd=False, no_network=True))
        if root.getroottree().docinfo.doctype:
            raise FikbooError(f'{name}: DTD запрещён')
        validator = odf_schema(name == 'META-INF/manifest.xml')
        if not validator.validate(root):
            raise FikbooError(f'{name}: ошибка схемы ODF: {validator.error_log.last_error}')
        return root
    except (ValueError, etree.XMLSyntaxError) as exc:
        raise FikbooError(f'{name}: ошибка XML: {exc}') from exc


def validate_odt(payload):
    try:
        with ZipFile(BytesIO(payload)) as archive:
            files = archive.infolist()
            names = [f.filename for f in files]
            required = {'mimetype','content.xml','styles.xml','meta.xml','META-INF/manifest.xml'}
            if not files or set(names) != required or len(names) != len(required):
                raise FikbooError('ODT: неправильный состав ZIP-пакета')
            if files[0].filename != 'mimetype' or files[0].compress_type != ZIP_STORED or files[0].extra:
                raise FikbooError('ODT: mimetype должен быть первым, без сжатия и extra-полей')
            if any(f.file_size > 64*1024*1024 or f.flag_bits & 1 for f in files) or sum(f.file_size for f in files) > 128*1024*1024:
                raise FikbooError('ODT: слишком большой или зашифрованный пакет')
            if archive.read('mimetype') != MIMETYPE:
                raise FikbooError('ODT: неверный MIME-тип')
            roots = {name: parse_xml(archive.read(name), name) for name in names if name != 'mimetype'}
        for name, kind in {'content.xml':'office:document-content','styles.xml':'office:document-styles',
                           'meta.xml':'office:document-meta','META-INF/manifest.xml':'manifest:manifest'}.items():
            version = 'manifest:version' if name.startswith('META-INF') else 'office:version'
            if roots[name].tag != q(kind) or roots[name].get(q(version)) != '1.3':
                raise FikbooError(f'ODT: неверный корень или версия {name}')
        manifest = roots['META-INF/manifest.xml']
        entries = {e.get(q('manifest:full-path')):e.get(q('manifest:media-type')) for e in manifest}
        if len(entries) != len(manifest) or entries != {'/':MIMETYPE.decode(), 'content.xml':'text/xml', 'styles.xml':'text/xml','meta.xml':'text/xml'}:
            raise FikbooError('ODT: manifest не соответствует содержимому пакета')
        content = roots['content.xml']
        notes = content.xpath('//text:note', namespaces=NS)
        ids = [n.get(q('text:id')) for n in notes]
        if None in ids or len(ids) != len(set(ids)):
            raise FikbooError('ODT: повторные или отсутствующие ID сносок')
        for note in notes:
            if note.get(q('text:note-class')) != 'footnote' or note.xpath('.//text:note | .//text:note-ref', namespaces=NS):
                raise FikbooError('ODT: неправильный класс или вложенные сноски')
            if not xml_text(note.find(q('text:note-body'))).strip():
                raise FikbooError('ODT: пустой текст сноски')
        citations = {n.get(q('text:id')): n.find(q('text:note-citation')).text for n in notes}
        for ref in content.xpath('//text:note-ref', namespaces=NS):
            if ref.get(q('text:ref-name')) not in ids or ref.get(q('text:note-class')) != 'footnote':
                raise FikbooError('ODT: потерянная ссылка на сноску')
            if ref.text != citations[ref.get(q('text:ref-name'))] or ref.get(q('text:reference-format')) != 'text':
                raise FikbooError('ODT: неверный номер повторного указателя')
        bookmarks = content.xpath('//text:bookmark/@text:name', namespaces=NS)
        if len(bookmarks) != len(set(bookmarks)):
            raise FikbooError('ODT: конфликт закладок')
        for href in content.xpath('//text:a/@xlink:href', namespaces=NS):
            if href.startswith('#') and href[1:] not in bookmarks:
                raise FikbooError(f'ODT: неразрешённая внутренняя ссылка {href}')
        defined = set(roots['styles.xml'].xpath('//style:style/@style:name', namespaces=NS))
        referenced = set(content.xpath('//@text:style-name', namespaces=NS))
        if not referenced <= defined:
            raise FikbooError(f'ODT: отсутствуют стили {referenced-defined}')
        return roots
    except (BadZipFile, KeyError, RuntimeError, OSError) as exc:
        raise FikbooError(f'Повреждённый ODT: {exc}') from exc


def append_text(parent, value):
    if len(parent):
        parent[-1].tail = (parent[-1].tail or '') + value
    else:
        parent.text = (parent.text or '') + value


def put_text(parent, value):
    # XML whitespace alone is not sufficient to preserve repeated/leading spaces
    # in ODF. Store them explicitly, including tabs.
    for part in re.split(r'( +|\t)', value):
        if part.startswith(' '):
            sub(parent, 'text:s', **{'text:c':len(part)})
        elif part == '\t':
            sub(parent, 'text:tab')
        elif part:
            append_text(parent, part)


def events(nodes, marks=()):
    for node in nodes:
        kind = node['type']
        if kind == 'text':
            for part in re.split('(\n)', node['text'].replace('\r\n','\n').replace('\r','\n')):
                if part == '\n':
                    yield ('newline', None, ())
                elif part:
                    yield ('text', part, marks)
        elif kind in INLINE or kind == 'link':
            if kind == 'link' and any(m['type']=='link' for m in marks):
                raise FikbooError('ODT: вложенные ссылки не поддерживаются')
            yield from events(node['children'], marks+(node,))
        elif kind == 'paragraph':
            if marks:
                raise FikbooError('ODT: абзац внутри строчного форматирования не поддерживается')
            yield ('boundary',None,())
            yield from events(node['children'])
            yield ('boundary',None,())
        elif kind in {'note_ref','anchor','line_break','heading','blockquote','scene_break'}:
            if marks and kind in {'heading','blockquote','scene_break'}:
                raise FikbooError(f'ODT: блок {kind} внутри строчного форматирования')
            yield (kind,node,marks)
        else:
            raise FikbooError(f'ODT: неизвестный узел {kind}')


class Renderer:
    def __init__(self, book):
        self.notes = {n.id:n for c in book.chapters for n in c.notes}
        self.ids = {key:f'note_{note.number}' for key,note in self.notes.items()}
        self.emitted = set()
        anchors = [n['id'] for c in book.chapters for nodes in [c.content,*(n.content for n in c.notes)] for n in walk(nodes) if n['type']=='anchor']
        self.anchors = {key:f'anchor_{i}' for i,key in enumerate(anchors,1)}

    def marked(self, parent, marks):
        for node in marks:
            if node['type'] == 'link':
                href = '#'+self.anchors[node['target_id']] if 'target_id' in node else node['href']
                parent = sub(parent,'text:a',**{'xlink:href':href,'xlink:type':'simple'})
            else:
                parent = sub(parent,'text:span',**{'text:style-name':INLINE[node['type']]})
        return parent

    def flow(self, parent, nodes, style='Body', heading_level=None, in_note=False):
        paragraph = None
        newlines = 0

        def ensure():
            nonlocal paragraph
            if paragraph is None:
                attrs = {'text:style-name':style}
                if heading_level is not None:
                    attrs['text:outline-level'] = heading_level
                paragraph = sub(parent,'text:h' if heading_level else 'text:p',**attrs)
            return paragraph

        def flush_lines():
            nonlocal paragraph,newlines
            if newlines == 1:
                sub(ensure(),'text:line-break')
            elif newlines >= 2:
                ensure()
                paragraph = None
                for _ in range(newlines-2):
                    sub(parent,'text:p',**{'text:style-name':style})
            newlines = 0

        for kind,value,marks in events(nodes):
            if kind == 'newline':
                newlines += 1
                continue
            flush_lines()
            if kind == 'text':
                put_text(self.marked(ensure(),marks),value)
            elif kind == 'line_break':
                sub(self.marked(ensure(),marks),'text:line-break')
            elif kind == 'boundary':
                paragraph = None
            elif kind == 'anchor':
                sub(ensure(),'text:bookmark',**{'text:name':self.anchors[value['id']]})
            elif kind == 'scene_break':
                paragraph = None
                sub(parent,'text:p','* * *',**{'text:style-name':'Scene'})
            elif kind in {'heading','blockquote'}:
                paragraph = None
                self.flow(parent,value['children'],
                          'Heading' if kind=='heading' else ('FootnoteQuote' if in_note else 'Quote'),
                          min(10,value['level']+1) if kind=='heading' else None,in_note)
            elif kind == 'note_ref':
                if in_note or any(m['type']=='link' for m in marks):
                    raise FikbooError('ODT: вложенный указатель сноски или сноска внутри ссылки')
                note = self.notes[value['note_id']]
                target = self.ids[note.id]
                container = self.marked(ensure(),marks)
                if note.id in self.emitted:
                    span = sub(container,'text:span',**{'text:style-name':'NoteAnchor'})
                    sub(span,'text:note-ref',str(note.number),**{'text:ref-name':target,
                        'text:note-class':'footnote','text:reference-format':'text'})
                else:
                    self.emitted.add(note.id)
                    native = sub(container,'text:note',**{'text:id':target,'text:note-class':'footnote'})
                    sub(native,'text:note-citation',str(note.number))
                    self.flow(sub(native,'text:note-body'),note.content,'Footnote',in_note=True)
        flush_lines()


def styles_xml():
    root = document('document-styles')
    styles = sub(root,'office:styles')
    default = sub(styles,'style:default-style',**{'style:family':'paragraph'})
    sub(default,'style:paragraph-properties',**{'fo:line-height':'130%'})
    sub(default,'style:text-properties',**{'fo:font-family':'Times New Roman','fo:font-size':'12pt'})

    def style(name, family='paragraph', parent=None, paragraph=None, text=None):
        attrs={'style:name':name,'style:family':family}
        if parent:
            attrs['style:parent-style-name']=parent
        item = sub(styles,'style:style',**attrs)
        if paragraph:
            sub(item,'style:paragraph-properties',**paragraph)
        if text:
            sub(item,'style:text-properties',**text)

    style('Body',paragraph={'fo:margin-top':'0cm','fo:margin-bottom':'0.18cm','fo:text-indent':'0.6cm'})
    style('Title',parent='Body',paragraph={'fo:text-align':'center','fo:text-indent':'0cm','fo:margin-top':'3cm','fo:margin-bottom':'1cm'},text={'fo:font-size':'24pt','fo:font-weight':'bold'})
    style('Authors',parent='Body',paragraph={'fo:text-align':'center','fo:text-indent':'0cm'})
    style('Chapter',parent='Body',paragraph={'fo:break-before':'page','fo:keep-with-next':'always','fo:text-indent':'0cm','fo:margin-bottom':'0.5cm'},text={'fo:font-size':'18pt','fo:font-weight':'bold'})
    style('Heading',parent='Body',paragraph={'fo:keep-with-next':'always','fo:text-indent':'0cm'},text={'fo:font-size':'14pt','fo:font-weight':'bold'})
    style('Quote',parent='Body',paragraph={'fo:margin-left':'1cm','fo:margin-right':'1cm','fo:text-indent':'0cm'})
    style('Footnote',parent='Body',paragraph={'fo:text-indent':'0cm','fo:margin-bottom':'0.08cm','fo:line-height':'110%'},text={'fo:font-size':'10pt'})
    style('FootnoteQuote',parent='Footnote',paragraph={'fo:margin-left':'0.5cm','fo:text-indent':'0cm'})
    style('Scene',parent='Body',paragraph={'fo:text-align':'center','fo:text-indent':'0cm'})
    for name, properties in {
        'Italic':{'fo:font-style':'italic'}, 'Bold':{'fo:font-weight':'bold'},
        'Underline':{'style:text-underline-style':'solid','style:text-underline-width':'auto'},
        'Strike':{'style:text-line-through-style':'solid'}, 'Sup':{'style:text-position':'super 58%'},
        'Sub':{'style:text-position':'sub 58%'}, 'NoteAnchor':{'style:text-position':'super 58%'}
    }.items():
        style(name,'text',text=properties)
    sub(styles,'text:notes-configuration',**{'text:note-class':'footnote','text:default-style-name':'Footnote',
        'text:citation-style-name':'NoteAnchor','text:citation-body-style-name':'NoteAnchor',
        'style:num-format':'1','text:start-value':'0','text:start-numbering-at':'document','text:footnotes-position':'page'})
    layout = sub(sub(root,'office:automatic-styles'),'style:page-layout',**{'style:name':'Page'})
    sub(layout,'style:page-layout-properties',**{'fo:page-width':'21cm','fo:page-height':'29.7cm',
        'style:print-orientation':'portrait','fo:margin-top':'2cm','fo:margin-bottom':'2cm','fo:margin-left':'2cm','fo:margin-right':'2cm'})
    sub(sub(root,'office:master-styles'),'style:master-page',**{'style:name':'Standard','style:page-layout-name':'Page'})
    return serialize(root)


def source_text(nodes):
    parts=[]
    for node in nodes:
        kind=node['type']
        if kind=='text':
            parts.append(node['text'])
        elif kind in {'paragraph','heading','blockquote','line_break','scene_break'}:
            parts.extend((' ',source_text(node.get('children',[])),' '))
        elif kind not in {'note_ref','anchor'}:
            parts.append(source_text(node.get('children',[])))
    return ''.join(parts)


def xml_text(element):
    if element.get(q('text:style-name')) == 'Scene':
        return ''
    result=[element.text or '']
    for child in element:
        name=etree.QName(child).localname
        if child.tag in {q('text:note'),q('text:note-ref')} or child.get(q('text:style-name'))=='Scene':
            pass
        elif child.tag==q('text:s'):
            result.append(' '*int(child.get(q('text:c'),'1')))
        elif child.tag==q('text:tab'):
            result.append('\t')
        elif child.tag==q('text:line-break'):
            result.append('\n')
        else:
            if name in {'p','h'}:
                result.append('\n\n')
            result.append(xml_text(child))
            if name in {'p','h'}:
                result.append('\n\n')
        result.append(child.tail or '')
    return ''.join(result)


def verify_roundtrip(book, roots, renderer):
    content=roots['content.xml']
    sections=content.xpath('/office:document-content/office:body/office:text/text:section',namespaces=NS)
    if len(sections)!=len(book.chapters):
        raise FikbooError('ODT: потеряны главы')
    normalized=lambda s:' '.join(s.split())
    expected=[]
    for chapter,section in zip(book.chapters,sections,strict=True):
        heading=section.find(q('text:h'))
        if heading is None or xml_text(heading)!=chapter.title:
            raise FikbooError(f'ODT: изменён заголовок главы {chapter.id}')
        actual=''.join(xml_text(child)+'\n\n' for child in section if child is not heading)
        if normalized(actual)!=normalized(source_text(chapter.content)):
            raise FikbooError(f'ODT: изменился текст главы {chapter.id}')
        expected.extend(renderer.ids[n['note_id']] for n in walk(chapter.content) if n['type']=='note_ref')
    fields=content.xpath('//text:note | //text:note-ref',namespaces=NS)
    actual=[n.get(q('text:id')) if n.tag==q('text:note') else n.get(q('text:ref-name')) for n in fields]
    if actual!=expected:
        raise FikbooError('ODT: потеряны или перепутаны указатели сносок')
    notes=content.xpath('//text:note',namespaces=NS)
    if len(notes)!=len(renderer.notes):
        raise FikbooError('ODT: потеряны тексты сносок')
    for note,native in zip(renderer.notes.values(),notes,strict=True):
        body=native.find(q('text:note-body'))
        if native.get(q('text:id'))!=renderer.ids[note.id] or native.find(q('text:note-citation')).text!=str(note.number):
            raise FikbooError(f'ODT: перепутана сноска {note.id}')
        if normalized(xml_text(body))!=normalized(source_text(note.content)):
            raise FikbooError(f'ODT: изменился текст сноски {note.id}')


def to_odt(book):
    validate(book)
    try:
        renderer=Renderer(book)
        root=document('document-content')
        body=sub(sub(root,'office:body'),'office:text')
        title=sub(body,'text:p',**{'text:style-name':'Title'});put_text(title,book.title)
        authors=sub(body,'text:p',**{'text:style-name':'Authors'});put_text(authors,', '.join(a.name for a in book.authors))
        for i,chapter in enumerate(book.chapters,1):
            section=sub(body,'text:section',**{'text:name':f'chapter_{i}'})
            h=sub(section,'text:h',**{'text:style-name':'Chapter','text:outline-level':1});put_text(h,chapter.title)
            renderer.flow(section,chapter.content)
        meta=document('document-meta')
        info=sub(meta,'office:meta')
        sub(info,'meta:generator','fikboo 0.3')
        sub(info,'dc:title',book.title)
        sub(info,'dc:creator',', '.join(a.name for a in book.authors))
        sub(info,'meta:initial-creator',', '.join(a.name for a in book.authors))
        sub(info,'meta:creation-date',datetime.now(timezone.utc).isoformat())
        manifest=etree.Element(q('manifest:manifest'),{q('manifest:version'):'1.3'},nsmap={'manifest':NS['manifest']})
        for path,kind in [('/',MIMETYPE.decode()),('content.xml','text/xml'),('styles.xml','text/xml'),('meta.xml','text/xml')]:
            attrs={'manifest:full-path':path,'manifest:media-type':kind}
            if path=='/':
                attrs['manifest:version']='1.3'
            sub(manifest,'manifest:file-entry',**attrs)
        stream=BytesIO()
        with ZipFile(stream,'w',compression=ZIP_DEFLATED) as archive:
            archive.writestr('mimetype',MIMETYPE,compress_type=ZIP_STORED)
            for path,data in {'content.xml':serialize(root),'styles.xml':styles_xml(),'meta.xml':serialize(meta),'META-INF/manifest.xml':serialize(manifest)}.items():
                archive.writestr(path,data)
        payload=stream.getvalue()
        checked=validate_odt(payload)
        verify_roundtrip(book,checked,renderer)
        return payload
    except FikbooError:
        raise
    except (ValueError,TypeError,KeyError,etree.LxmlError) as exc:
        raise FikbooError(f'Не удалось преобразовать книгу в ODT: {exc}') from exc
