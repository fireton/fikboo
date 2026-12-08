import base64
import contextlib
import hashlib
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile, ZIP_STORED

from lxml import etree

from fikboo.cli import main
from fikboo.epub import MIMETYPE, NS, Renderer, to_epub, validate_epub, verify_roundtrip, xml_text
from fikboo.errors import FikbooError
from fikboo.model import Book, Chapter, Note
from test_fb2 import book, text, with_notes, RAW
from test_odt import BinaryStdout, rewrite


class ExportTests(unittest.TestCase):
    def test_package_metadata_and_reading_order(self):
        b = book()
        payload = to_epub(b)
        roots = validate_epub(payload)
        with ZipFile(io.BytesIO(payload)) as archive:
            first = archive.infolist()[0]
            self.assertEqual((first.filename, first.compress_type, first.extra), ('mimetype', ZIP_STORED, b''))
            self.assertEqual(archive.read('mimetype'), MIMETYPE)
        package = roots['EPUB/package.opf']
        self.assertEqual(package.xpath('//dc:title/text()', namespaces=NS), [b.title])
        self.assertEqual(package.xpath('//dc:creator/text()', namespaces=NS), [a.name for a in b.authors])
        self.assertEqual(package.xpath('//dc:identifier/text()', namespaces=NS), [b.source_url])
        self.assertEqual(package.xpath('//opf:spine/opf:itemref/@idref', namespaces=NS), ['nav','chapter_1'])
        self.assertEqual(roots['EPUB/nav.xhtml'].xpath('//h:nav/h:ol/h:li/h:a/text()', namespaces=NS), [b.chapters[0].title])

    def test_notes_repeats_rich_text_and_backlinks(self):
        root = validate_epub(to_epub(with_notes()))['EPUB/chapter_1.xhtml']
        self.assertEqual(root.xpath('//h:a[@epub:type="noteref"]/@href', namespaces=NS), ['#note_1']*2)
        notes = root.xpath('//h:aside[@epub:type="footnote"]', namespaces=NS)
        self.assertEqual(len(notes), 1)
        self.assertEqual(notes[0].xpath('h:p/h:strong/text()', namespaces=NS), ['Жирный'])
        self.assertEqual(notes[0].xpath('h:p[@class="backlinks"]/h:a/@href', namespaces=NS), ['#ref_1','#ref_2'])
        self.assertEqual(notes[0].xpath('h:p/h:a[not(starts-with(@href,"#"))]/@href', namespaces=NS), ['https://example.com/?a=1&b=2'])

    def test_cross_chapter_and_note_anchors(self):
        b = with_notes()
        b.chapters[0].notes[0].content.extend([{'type':'anchor','id':'in-note'}, text('Цель')])
        b.chapters[0].content.extend([{'type':'link','target_id':'later','children':[text('Вперёд')]}])
        b.chapters.append(Chapter('99','https://ficbook.net/readfic/123/99','Вторая',[
            {'type':'anchor','id':'later'}, text('Текст'),
            {'type':'link','target_id':'in-note','children':[text('Назад')]},
            {'type':'note_ref','id':'r3','note_id':'n2'}],
            [Note('n2','fn_42_0',2,[text('Вторая сноска')])]))
        roots = validate_epub(to_epub(b))
        self.assertIn('chapter_2.xhtml#anchor_2', roots['EPUB/chapter_1.xhtml'].xpath('//h:a/@href', namespaces=NS))
        self.assertIn('chapter_1.xhtml#anchor_1', roots['EPUB/chapter_2.xhtml'].xpath('//h:a/@href', namespaces=NS))
        self.assertEqual(roots['EPUB/chapter_2.xhtml'].xpath('//h:aside/@id', namespaces=NS), ['note_2'])

    def test_formatting_and_paragraphs(self):
        nodes = [{'type':kind,'children':[text(kind)]} for kind in ['strong','emphasis','underline','strikethrough','superscript','subscript']]
        nodes.extend([text('  А\tБ  '), {'type':'line_break'}, text('В'),
            {'type':'emphasis','children':[text('Один\nДва\n\nТри')]},
            {'type':'heading','level':2,'children':[text('Заголовок')]},
            {'type':'blockquote','children':[{'type':'paragraph','children':[text('Цитата')]}]},
            {'type':'scene_break'}])
        root = validate_epub(to_epub(book(nodes)))['EPUB/chapter_1.xhtml']
        for tag in ['strong','em','u','s','sup','sub','h3','blockquote']:
            self.assertTrue(root.xpath('//h:'+tag, namespaces=NS))
        self.assertEqual(len(root.xpath('//h:br', namespaces=NS)), 2)
        self.assertIn('  А\tБ  ', xml_text(root))

    def test_cover_embedded_and_in_spine(self):
        b = book()
        data = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aD1sAAAAASUVORK5CYII=')
        b.assets = [{'id':'cover','encoding':'base64','data':base64.b64encode(data).decode(),
            'sha256':hashlib.sha256(data).hexdigest(),'media_type':'image/png'}]
        b.cover_asset_id = 'cover'
        payload = to_epub(b)
        with ZipFile(io.BytesIO(payload)) as archive:
            self.assertEqual(archive.read('EPUB/cover.png'), data)
        roots = validate_epub(payload)
        self.assertEqual(roots['EPUB/package.opf'].xpath('//opf:item[@properties="cover-image"]/@href', namespaces=NS), ['cover.png'])
        self.assertEqual(roots['EPUB/package.opf'].xpath('//opf:itemref/@idref', namespaces=NS)[0], 'cover')
        self.assertEqual(roots['EPUB/cover.xhtml'].xpath('//h:img/@src', namespaces=NS), ['cover.png'])
        b.assets[0]['media_type'] = 'image/unknown'
        with self.assertRaisesRegex(FikbooError, 'обложки'):
            to_epub(b)

    def test_corruption_is_rejected(self):
        payload = to_epub(with_notes())
        for name, old, new in [
            ('mimetype', MIMETYPE, b'bad'),
            ('EPUB/package.opf', b'chapter_1.xhtml', b'missing.xhtml'),
            ('EPUB/chapter_1.xhtml', b'href="#note_1"', b'href="#missing"'),
            ('EPUB/chapter_1.xhtml', b'id="ref_2"', b'id="ref_1"'),
            ('META-INF/container.xml', b'EPUB/package.opf', b'absent.opf'),
        ]:
            with self.subTest(name=name, old=old), self.assertRaises(FikbooError):
                validate_epub(rewrite(payload, name, lambda data: data.replace(old, new)))
        with self.assertRaisesRegex(FikbooError, 'DTD'):
            validate_epub(rewrite(payload, 'EPUB/nav.xhtml', lambda data: data.replace(b'?>', b'?><!DOCTYPE html>', 1)))
        with self.assertRaises(FikbooError):
            to_epub(book([text('Ноль\x00')] ))

    def test_roundtrip_detects_text_and_note_order_changes(self):
        b = with_notes()
        roots = validate_epub(to_epub(b))
        roots['EPUB/chapter_1.xhtml'].xpath('//h:aside/h:p', namespaces=NS)[0].text = 'Потеря'
        with self.assertRaisesRegex(FikbooError, 'текст сноски'):
            verify_roundtrip(b, roots, Renderer(b))
        roots = validate_epub(to_epub(b))
        roots['EPUB/chapter_1.xhtml'].xpath('//h:a[@epub:type="noteref"]', namespaces=NS)[0].text = '99'
        with self.assertRaisesRegex(FikbooError, 'указатели'):
            verify_roundtrip(b, roots, Renderer(b))

    def test_nested_notes_links_and_scripts_rejected(self):
        b = with_notes()
        b.chapters[0].notes[0].content.append({'type':'note_ref','id':'nested','note_id':'n1'})
        with self.assertRaises(FikbooError):
            to_epub(b)
        with self.assertRaises(FikbooError):
            to_epub(book([{'type':'link','href':'https://example.com','children':[
                {'type':'link','href':'https://example.org','children':[text('Ссылка')]}]}]))
        with self.assertRaisesRegex(FikbooError, 'схема'):
            to_epub(book([{'type':'link','href':'javascript:alert(1)','children':[text('Ссылка')]}]))

    def test_real_book_offline(self):
        with patch('urllib.request.OpenerDirector.open', side_effect=AssertionError('network forbidden')):
            roots = validate_epub(to_epub(Book.from_json(RAW.read_text())))
        chapters = [root for path, root in roots.items() if path.startswith('EPUB/chapter_')]
        self.assertEqual(len(chapters), 64)
        self.assertEqual(sum(len(root.xpath('//h:aside', namespaces=NS)) for root in chapters), 308)
        self.assertEqual(sum(len(root.xpath('//h:a[@epub:type="noteref"]', namespaces=NS)) for root in chapters), 308)


class CLITests(unittest.TestCase):
    def test_raw_file_no_clobber(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp)/'book.epub'
            target.write_text('old')
            stdout = io.StringIO()
            with patch('fikboo.cli.Client', side_effect=AssertionError('network forbidden')), contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(main(['epub',str(RAW),'--output',str(target)]), 0)
            self.assertEqual(target.read_text(), 'old')
            result = Path(stdout.getvalue().strip())
            self.assertEqual(result.name, 'book (1).epub')
            validate_epub(result.read_bytes())

    def test_stdout_and_url(self):
        for source in [str(RAW), with_notes().source_url]:
            stdout = BinaryStdout()
            with patch('fikboo.cli.download', return_value=with_notes()) as download, contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(main(['EPUB',source,'--output','-']), 0)
            self.assertEqual(download.call_count, int('://' in source))
            self.assertEqual(stdout.getvalue(), '')
            validate_epub(stdout.buffer.getvalue())

    def test_invalid_book_leaves_no_output(self):
        b = with_notes()
        b.chapters[0].notes = []
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp)/'bad.epub'
            with patch('fikboo.cli.download', return_value=b), contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(main(['EPUB',b.source_url,'--output',str(target)]), 1)
            self.assertFalse(target.exists())


if __name__ == '__main__':
    unittest.main()
