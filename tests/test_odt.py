import base64
import contextlib
import hashlib
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile, ZIP_STORED, ZIP_DEFLATED

from lxml import etree

from fikboo.cli import main
from fikboo.errors import FikbooError
from fikboo.model import Book, Chapter, Note
from fikboo.odt import MIMETYPE, NS, Renderer, q, to_odt, validate_odt, verify_roundtrip, xml_text
from test_fb2 import book, text, with_notes, RAW


def rewrite(payload, name, transform):
    stream=io.BytesIO()
    with ZipFile(io.BytesIO(payload)) as source,ZipFile(stream,'w') as dest:
        for item in source.infolist():
            data=source.read(item.filename)
            dest.writestr(item, transform(data) if item.filename==name else data)
    return stream.getvalue()


class BinaryStdout(io.StringIO):
    def __init__(self):
        super().__init__()
        self.buffer=io.BytesIO()


class ExportTests(unittest.TestCase):
    def test_package_layout_and_metadata(self):
        b=book();payload=to_odt(b);roots=validate_odt(payload)
        with ZipFile(io.BytesIO(payload)) as archive:
            first=archive.infolist()[0]
            self.assertEqual(first.filename,'mimetype')
            self.assertEqual(first.compress_type,ZIP_STORED)
            self.assertEqual(first.extra,b'')
            self.assertEqual(archive.read('mimetype'),MIMETYPE)
        meta=roots['meta.xml']
        self.assertEqual(meta.xpath('//dc:title/text()',namespaces=NS),[b.title])
        self.assertEqual(meta.xpath('//dc:creator/text()',namespaces=NS),[', '.join(a.name for a in b.authors)])
        self.assertEqual(len(roots['content.xml'].xpath('//text:note',namespaces=NS)),0)

    def test_native_note_repeat_field_and_rich_body(self):
        roots=validate_odt(to_odt(with_notes()));content=roots['content.xml']
        notes=content.xpath('//text:note',namespaces=NS)
        refs=content.xpath('//text:note-ref',namespaces=NS)
        self.assertEqual(len(notes),1)
        self.assertEqual(len(refs),1)
        self.assertEqual(notes[0].get(q('text:note-class')),'footnote')
        self.assertEqual(refs[0].get(q('text:ref-name')),notes[0].get(q('text:id')))
        self.assertEqual(refs[0].get(q('text:reference-format')),'text')
        self.assertEqual(notes[0].find(q('text:note-citation')).text,'1')
        self.assertEqual(len(notes[0].xpath('text:note-body/text:p',namespaces=NS)),2)
        self.assertEqual(notes[0].xpath('.//text:span[@text:style-name="Bold"]/text()',namespaces=NS),['Жирный'])
        self.assertEqual(notes[0].xpath('.//text:a/@xlink:href',namespaces=NS),['https://example.com/?a=1&b=2'])

    def test_numbering_across_chapters_and_equal_original_ids(self):
        b=with_notes()
        b.chapters.append(Chapter('99','https://ficbook.net/readfic/123/99','Вторая',
            [text('Текст'),{'type':'note_ref','id':'r3','note_id':'n2'}],
            [Note('n2','fn_42_0',2,[text('Сноска второй главы')])]))
        roots=validate_odt(to_odt(b))
        self.assertEqual(roots['content.xml'].xpath('//text:note/@text:id',namespaces=NS),['note_1','note_2'])
        self.assertEqual(roots['content.xml'].xpath('//text:note-citation/text()',namespaces=NS),['1','2'])
        config=roots['styles.xml'].xpath('//text:notes-configuration',namespaces=NS)[0]
        self.assertEqual(config.get(q('text:start-numbering-at')),'document')
        self.assertEqual(config.get(q('text:footnotes-position')),'page')

    def test_newlines_and_formatting_across_paragraph_boundary(self):
        roots=validate_odt(to_odt(book([{'type':'emphasis','children':[text('Первая\nВторая\n\nТретья')]}])))
        section=roots['content.xml'].xpath('//text:section',namespaces=NS)[0]
        self.assertEqual(len(section.findall(q('text:p'))),2)
        self.assertEqual(len(section.xpath('.//text:line-break',namespaces=NS)),1)
        self.assertEqual(section.xpath('.//text:span[@text:style-name="Italic"]/text()',namespaces=NS),['Первая','Вторая','Третья'])

    def test_explicit_linebreak_spaces_and_tabs(self):
        value='  до\tпосле   конец '
        roots=validate_odt(to_odt(book([text(value),{'type':'line_break'},text('строка')])))
        paragraph=roots['content.xml'].xpath('//text:section/text:p',namespaces=NS)[0]
        self.assertEqual(xml_text(paragraph),value+'\nстрока')
        self.assertEqual(len(paragraph.xpath('.//text:tab',namespaces=NS)),1)
        self.assertEqual(len(paragraph.xpath('.//text:line-break',namespaces=NS)),1)

    def test_all_styles_heading_quote_scene_anchor(self):
        nodes=[]
        for kind in ['strong','emphasis','underline','strikethrough','superscript','subscript']:
            nodes.append({'type':kind,'children':[text(kind)]})
        nodes.extend([{'type':'heading','level':2,'children':[text('Внутренний заголовок')]},
            {'type':'blockquote','children':[{'type':'paragraph','children':[text('Цитата')]}]},
            {'type':'scene_break'}, {'type':'link','href':'#target','target_id':'target','children':[text('Переход')]},
            {'type':'anchor','id':'target'},text('Продолжение')])
        roots=validate_odt(to_odt(book(nodes)));content=roots['content.xml']
        h=content.xpath('//text:h[@text:outline-level="3"]',namespaces=NS)[0]
        self.assertEqual(xml_text(h),'Внутренний заголовок')
        self.assertEqual(content.xpath('//text:a/@xlink:href',namespaces=NS),['#anchor_1'])
        self.assertEqual(content.xpath('//text:bookmark/@text:name',namespaces=NS),['anchor_1'])
        self.assertTrue(content.xpath('//text:p[@text:style-name="Quote"]',namespaces=NS))
        self.assertTrue(content.xpath('//text:p[@text:style-name="Scene"]',namespaces=NS))

    def test_cover_is_excluded(self):
        b=book();data=b'png'
        b.assets=[{'id':'cover','encoding':'base64','data':base64.b64encode(data).decode(),
            'sha256':hashlib.sha256(data).hexdigest(),'media_type':'image/png','source_url':'https://example.com/a'}]
        b.cover_asset_id='cover'
        with ZipFile(io.BytesIO(to_odt(b))) as archive:
            self.assertFalse(any(x.startswith('Pictures/') for x in archive.namelist()))

    def test_corrupted_manifest_and_schema_error(self):
        payload=to_odt(book())
        bad=rewrite(payload,'META-INF/manifest.xml',lambda data:data.replace(b'content.xml',b'missing.xml'))
        with self.assertRaisesRegex(FikbooError,'manifest'):
            validate_odt(bad)
        bad=rewrite(payload,'content.xml',lambda data:data.replace(b'<office:body>',b'<office:body><office:unknown/>'))
        with self.assertRaisesRegex(FikbooError,'схемы ODF'):
            validate_odt(bad)

    def test_broken_note_reference(self):
        bad=rewrite(to_odt(with_notes()),'content.xml',lambda data:data.replace(b'text:ref-name="note_1"',b'text:ref-name="missing"'))
        with self.assertRaisesRegex(FikbooError,'ссылка на сноску'):
            validate_odt(bad)

    def test_incorrect_repeated_reference_number(self):
        def damage(data):
            root=etree.fromstring(data)
            root.xpath('//text:note-ref',namespaces=NS)[0].text='999'
            return etree.tostring(root)
        bad=rewrite(to_odt(with_notes()),'content.xml',damage)
        with self.assertRaisesRegex(FikbooError,'номер повторного указателя'):
            validate_odt(bad)

    def test_wrong_mimetype_order_or_compression(self):
        source=to_odt(book())
        for change in ['order','compression','type']:
            stream=io.BytesIO()
            with ZipFile(io.BytesIO(source)) as zin,ZipFile(stream,'w',compression=ZIP_DEFLATED) as zout:
                names=zin.namelist()
                if change=='order':
                    names=names[1:]+names[:1]
                for name in names:
                    data=zin.read(name)
                    if name=='mimetype' and change=='type':
                        data=b'wrong'
                    zout.writestr(name,data,compress_type=ZIP_DEFLATED if name!='mimetype' or change=='compression' else ZIP_STORED)
            with self.subTest(change=change),self.assertRaises(FikbooError):
                validate_odt(stream.getvalue())

    def test_roundtrip_detects_missing_note_text_and_wrong_order(self):
        b=with_notes();roots=validate_odt(to_odt(b));renderer=Renderer(b)
        roots['content.xml'].xpath('//text:note-body/text:p',namespaces=NS)[0].text='Потеря'
        with self.assertRaisesRegex(FikbooError,'текст сноски'):
            verify_roundtrip(b,roots,renderer)
        roots=validate_odt(to_odt(b))
        ref=roots['content.xml'].xpath('//text:note-ref',namespaces=NS)[0]
        ref.getparent().remove(ref)
        with self.assertRaisesRegex(FikbooError,'указатели'):
            verify_roundtrip(b,roots,renderer)

    def test_dtd_and_null_rejected(self):
        payload=to_odt(book())
        bad=rewrite(payload,'content.xml',lambda data:data.replace(b'?>',b'?><!DOCTYPE test [<!ENTITY x SYSTEM "file:///etc/passwd">]>',1))
        with self.assertRaisesRegex(FikbooError,'DTD'):
            validate_odt(bad)
        with self.assertRaises(FikbooError):
            to_odt(book([text('Текст\x00')]))

    def test_nested_notes_and_links_fail(self):
        b=with_notes()
        b.chapters[0].notes[0].content.append({'type':'note_ref','id':'nested','note_id':'n1'})
        with self.assertRaisesRegex(FikbooError,'вложенный'):
            to_odt(b)
        with self.assertRaisesRegex(FikbooError,'вложенные ссылки'):
            to_odt(book([{'type':'link','href':'https://example.com','children':[
                {'type':'link','href':'https://example.org','children':[text('Ссылка')]}]}]))

    def test_real_book_offline(self):
        with patch('urllib.request.OpenerDirector.open',side_effect=AssertionError('network forbidden')):
            roots=validate_odt(to_odt(Book.from_json(RAW.read_text())))
        c=roots['content.xml']
        self.assertEqual(len(c.xpath('//text:section',namespaces=NS)),64)
        self.assertEqual(len(c.xpath('//text:note',namespaces=NS)),308)
        self.assertEqual(len(c.xpath('//text:note-ref',namespaces=NS)),0)
        self.assertEqual(len(c.xpath('//text:span[@text:style-name="Italic"]',namespaces=NS)),4)


class CLITests(unittest.TestCase):
    def test_from_raw_file_and_no_clobber(self):
        with tempfile.TemporaryDirectory() as tmp:
            target=Path(tmp)/'book.odt';target.write_text('old')
            stdout=io.StringIO()
            with patch('fikboo.cli.Client',side_effect=AssertionError('network forbidden')),contextlib.redirect_stdout(stdout),contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(main(['odt',str(RAW),'--output',str(target)]),0)
            self.assertEqual(target.read_text(),'old')
            result=Path(stdout.getvalue().strip())
            self.assertEqual(result.name,'book (1).odt')
            validate_odt(result.read_bytes())

    def test_stdout_binary(self):
        stdout=BinaryStdout()
        with contextlib.redirect_stdout(stdout),contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(main(['ODT',str(RAW),'--output','-']),0)
        self.assertEqual(stdout.getvalue(),'')
        validate_odt(stdout.buffer.getvalue())

    def test_from_url(self):
        stdout=BinaryStdout();b=with_notes()
        with patch('fikboo.cli.download',return_value=b) as fetch,contextlib.redirect_stdout(stdout),contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(main(['ODT',b.source_url,'--output','-']),0)
        fetch.assert_called_once()
        validate_odt(stdout.buffer.getvalue())

    def test_missing_note_no_output(self):
        b=with_notes();b.chapters[0].notes=[]
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'bad.odt'
            with patch('fikboo.cli.download',return_value=b),contextlib.redirect_stdout(io.StringIO()),contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(main(['ODT',b.source_url,'--output',str(path)]),1)
            self.assertFalse(path.exists())


if __name__=='__main__':
    unittest.main()
