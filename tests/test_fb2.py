import base64
import contextlib
import hashlib
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from lxml import etree

from fikboo.cli import main
from fikboo.errors import FikbooError
from fikboo.fb2 import NAMESPACES as NS, Renderer, schema, tag, to_fb2, validate_fb2, verify_roundtrip
from fikboo.model import Author, Book, Chapter, Note
from fikboo.raw import write_payload

ROOT = Path(__file__).resolve().parents[1]
RAW = ROOT / 'artifacts/Точка росы.raw.json'


def text(value):
    return {'type':'text', 'text':value}


def book(content=None):
    return Book('123', 'https://ficbook.net/readfic/123', 'Книга & <мир>',
                [Author('Автор <один>', 'https://ficbook.net/authors/1'), Author('Автор два', '')],
                [Chapter('42', 'https://ficbook.net/readfic/123/42', 'Глава & <1>', content or [text('Текст')])])


def with_notes():
    b = book([text('Начало'), {'type':'note_ref','id':'r1','note_id':'n1'},text(' и повтор'),
              {'type':'note_ref','id':'r2','note_id':'n1'},text('\n\nКонец')])
    b.chapters[0].notes = [Note('n1','fn_42_0',1,[
        {'type':'paragraph','children':[text('Первый & <абзац>')]},
        {'type':'paragraph','children':[{'type':'strong','children':[text('Жирный')]},
                                      text(' и '),{'type':'link','href':'https://example.com/?a=1&b=2','children':[text('ссылка')]}]}
    ])]
    return b


class ExportTests(unittest.TestCase):
    def test_metadata_and_no_notes_body(self):
        b = book()
        root = validate_fb2(to_fb2(b))
        self.assertEqual(root.xpath('f:description/f:title-info/f:book-title/text()',namespaces=NS),[b.title])
        self.assertEqual(root.xpath('f:description/f:title-info/f:author/f:nickname/text()',namespaces=NS),[a.name for a in b.authors])
        self.assertEqual(len(root.xpath('f:body',namespaces=NS)),1)

    def test_repeated_notes_rich_text_and_links(self):
        root = validate_fb2(to_fb2(with_notes()))
        refs = root.xpath('f:body[1]//f:a[@type="note"]',namespaces=NS)
        self.assertEqual(len(refs),2)
        self.assertEqual([a.get('{'+NS['l']+'}href') for a in refs],['#note_1']*2)
        notes = root.xpath('f:body[@name="notes"]/f:section',namespaces=NS)
        self.assertEqual(len(notes),1)
        self.assertEqual(len(notes[0].findall(tag('p'))),2)
        self.assertEqual(notes[0].xpath('.//f:strong/text()',namespaces=NS),['Жирный'])
        self.assertEqual(notes[0].xpath('.//f:a/@l:href',namespaces=NS),['https://example.com/?a=1&b=2'])

    def test_same_source_note_ids_in_different_chapters(self):
        b = with_notes()
        b.chapters.append(Chapter('99','https://ficbook.net/readfic/123/99','Другая глава',
                                  [text('Вторая'),{'type':'note_ref','id':'r3','note_id':'n2'}],
                                  [Note('n2','fn_42_0',2,[text('Другая сноска')])]))
        root=validate_fb2(to_fb2(b))
        self.assertEqual(root.xpath('f:body[@name="notes"]/f:section/@id',namespaces=NS),['note_1','note_2'])

    def test_newlines_preserve_formatting_and_blank_lines(self):
        b=book([{'type':'emphasis','children':[text('Первая\nВторая\n\nТретья')]},text('\nКонец')])
        root=validate_fb2(to_fb2(b))
        section=root.xpath('f:body[1]/f:section',namespaces=NS)[0]
        self.assertEqual(section.xpath('f:p/f:emphasis/text()',namespaces=NS),['Первая','Вторая','Третья'])
        self.assertEqual(len(section.findall(tag('empty-line'))),1)
        self.assertEqual(section.findall(tag('p'))[-1].text,'Конец')

    def test_all_supported_styles_blocks_and_scene_separator(self):
        nodes = []
        for kind in ['emphasis','strong','underline','strikethrough','superscript','subscript']:
            nodes.append({'type':kind,'children':[text(kind)]})
        nodes.extend([{'type':'scene_break'}, {'type':'heading','level':2,'children':[text('* * *')]},
                      {'type':'blockquote','children':[{'type':'paragraph','children':[text('Цитата')]}]}])
        root=validate_fb2(to_fb2(book(nodes)))
        self.assertEqual(len(root.xpath('//f:style[@name="underline"]',namespaces=NS)),1)
        self.assertEqual(root.xpath('//f:cite/f:p/text()',namespaces=NS),['Цитата'])
        self.assertEqual(len(root.xpath('//f:subtitle',namespaces=NS)),2)

    def test_internal_anchors_even_multiple_inside_same_word(self):
        b=book([{'type':'link','href':'https://ficbook.net/readfic/123/42#x','target_id':'x','children':[text('Переход ')]},
                text('до'),{'type':'anchor','id':'x'},text('се'),{'type':'anchor','id':'y'},text('редины')])
        root=validate_fb2(to_fb2(b))
        self.assertEqual(root.xpath('//f:a/@l:href',namespaces=NS),['#anchor_1'])
        self.assertEqual(root.xpath('//f:body[1]//f:p[@id="anchor_1"]/text()',namespaces=NS),['досередины'])

    def test_cover_bytes_embedded(self):
        b=book(); data=b'\x89PNG\r\n\x1a\nTEST'
        b.assets=[{'id':'source-cover','encoding':'base64','data':base64.b64encode(data).decode(),
                   'sha256':hashlib.sha256(data).hexdigest(),'media_type':'image/png','source_url':'https://example.com/a.png'}]
        b.cover_asset_id='source-cover'
        root=validate_fb2(to_fb2(b))
        self.assertEqual(root.xpath('//f:coverpage/f:image/@l:href',namespaces=NS),['#cover'])
        self.assertEqual(base64.b64decode(root.find(tag('binary')).text),data)

    def test_missing_note_or_damaged_asset_prevents_export(self):
        b=with_notes(); b.chapters[0].notes=[]
        with self.assertRaises(FikbooError):
            to_fb2(b)
        b=book();b.cover_asset_id='missing'
        with self.assertRaises(FikbooError):
            to_fb2(b)

    def test_invalid_xml_character_rejected(self):
        with self.assertRaises(FikbooError):
            to_fb2(book([text('Текст\x00')]))

    def test_nested_links_explicit_error(self):
        with self.assertRaisesRegex(FikbooError,'вложенные ссылки'):
            to_fb2(book([{'type':'link','href':'https://example.com','children':[
                {'type':'link','href':'https://example.org','children':[text('Ссылка')]}]}]))

    def test_validation_checks_internal_href_beyond_xsd(self):
        root=etree.fromstring(to_fb2(with_notes()))
        ref=root.xpath('//f:a[@type="note"]',namespaces=NS)[0]
        ref.set('{'+NS['l']+'}href','#missing')
        with self.assertRaisesRegex(FikbooError,'неразрешённую ссылку'):
            validate_fb2(etree.tostring(root))

    def test_xsd_rejects_wrong_element_and_dtd(self):
        root=etree.fromstring(to_fb2(book()))
        etree.SubElement(root,tag('unsupported'))
        with self.assertRaisesRegex(FikbooError,'XSD'):
            validate_fb2(etree.tostring(root))
        with self.assertRaisesRegex(FikbooError,'DTD'):
            validate_fb2(b'<!DOCTYPE FictionBook [<!ENTITY e SYSTEM "file:///etc/passwd">]>'+to_fb2(book()).split(b'?>',1)[1])

    def test_roundtrip_detects_lost_text_or_repeated_pointer(self):
        b=with_notes();root=validate_fb2(to_fb2(b))
        section=root.xpath('f:body[1]/f:section',namespaces=NS)[0]
        section.find(tag('p')).text='Потеря'
        with self.assertRaisesRegex(FikbooError,'текст главы'):
            verify_roundtrip(b,root,Renderer(b))
        root=validate_fb2(to_fb2(b))
        ref=root.xpath('//f:a[@type="note"]',namespaces=NS)[0]
        ref.getparent().remove(ref)
        with self.assertRaises(FikbooError):
            verify_roundtrip(b,root,Renderer(b))

    def test_real_book_offline(self):
        b=Book.from_json(RAW.read_text())
        with patch('urllib.request.OpenerDirector.open',side_effect=AssertionError('network forbidden')):
            root=validate_fb2(to_fb2(b))
        self.assertEqual(len(root.xpath('f:body[1]/f:section',namespaces=NS)),64)
        self.assertEqual(len(root.xpath('f:body[@name="notes"]/f:section',namespaces=NS)),308)
        self.assertEqual(len(root.xpath('f:body[1]//f:a[@type="note"]',namespaces=NS)),308)
        self.assertEqual(len(root.xpath('f:body[1]//f:emphasis',namespaces=NS)),4)


class CLITests(unittest.TestCase):
    def test_raw_file_to_fb2_no_network_and_no_clobber(self):
        with tempfile.TemporaryDirectory() as tmp:
            target=Path(tmp)/'book.fb2';target.write_text('old')
            out=io.StringIO()
            with patch('fikboo.cli.Client',side_effect=AssertionError('network forbidden')), contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                code=main(['fb2',str(RAW),'--output',str(target)])
            self.assertEqual(code,0)
            self.assertEqual(target.read_text(),'old')
            saved=Path(out.getvalue().strip())
            self.assertEqual(saved.name,'book (1).fb2')
            validate_fb2(saved.read_bytes())

    def test_stdout_xml(self):
        out=io.StringIO()
        with contextlib.redirect_stdout(out),contextlib.redirect_stderr(io.StringIO()):
            code=main(['FB2',str(RAW),'--output','-'])
        self.assertEqual(code,0)
        validate_fb2(out.getvalue().encode())

    def test_from_url_uses_existing_downloader(self):
        b=with_notes()
        out=io.StringIO()
        with patch('fikboo.cli.download',return_value=b) as fetch,contextlib.redirect_stdout(out),contextlib.redirect_stderr(io.StringIO()):
            code=main(['FB2',b.source_url,'--output','-'])
        self.assertEqual(code,0)
        fetch.assert_called_once()
        validate_fb2(out.getvalue().encode())

    def test_invalid_raw_no_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            source=Path(tmp)/'bad.json';source.write_text('{"schema_version":"999"}')
            output=Path(tmp)/'result.fb2'
            with contextlib.redirect_stdout(io.StringIO()),contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(main(['FB2',str(source),'--output',str(output)]),1)
            self.assertFalse(output.exists())


if __name__=='__main__':
    unittest.main()
