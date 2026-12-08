import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from email.message import Message

from fikboo.cli import main
from fikboo.client import Client
from fikboo.download import download
from fikboo.errors import FikbooError
from fikboo.model import Book, Author, plain_text, validate, walk
from fikboo.parser import Part, normalize_url, parse_chapter, parse_index
from fikboo.raw import write_raw

ROOT = Path(__file__).resolve().parents[1]
RESEARCH = ROOT / 'research/ficbook-019f9810'
URL = 'https://ficbook.net/readfic/123'


def index(parts=('1',), adult=False, cover=False):
    links = ''.join(f'<li><a class="part-link" href="/readfic/123/{p}#part_content">Глава {p}</a></li>' for p in parts)
    warning = '<age-verification-modal :show-warning="true"></age-verification-modal>' if adult else ''
    image = '<img class="fic-cover" src="https://cdn.example/cover.png">' if cover else ''
    return f'''<html><head><title>Книга</title></head><body>{warning}
    <section class="chapter-info"><h1 itemprop="name">Книга &amp; мир</h1>
    <section class="fanfic-hat"><a itemprop="author" href="/authors/7">Автор</a>{image}
    <a href="/authors/8">Бета</a></section></section>
    <ul class="list-of-fanfic-parts">{links}</ul></body></html>'''


def chapter(body='Текст', notes=None, part='1', title=None):
    payload = json.dumps(notes if notes is not None else [], ensure_ascii=False)
    return f'''<html><head><link rel="canonical" href="{URL}/{part}"></head><body>
    <article id="part_content"><h2 itemprop="headline">{title or 'Глава '+part}</h2>
    <div id="content" itemprop="articleBody">{body}</div></article>
    <script>const textFootnotes = {payload}; ficbookApp.fanficRead.text(textFootnotes);</script>
    </body></html>'''


def parse(body, notes=None, part='1', start=1):
    return parse_chapter(chapter(body, notes, part), Part(part, 'Глава '+part, URL+'/'+part), [], start)


class FakeClient:
    def __init__(self, initial=None, final=None, chapters=None, cover=None):
        self.initial = initial or index()
        self.final = final or self.initial
        self.chapters = chapters or {'1': chapter()}
        self.cover = cover
        self.requests = []
        self.index_reads = 0

    def fetch(self, url, asset=False):
        self.requests.append(url)
        if asset:
            if isinstance(self.cover, Exception):
                raise self.cover
            return self.cover
        if url == URL:
            self.index_reads += 1
            return self.initial if self.index_reads == 1 else self.final
        value = self.chapters[url.rsplit('/', 1)[-1]]
        if isinstance(value, Exception):
            raise value
        return value


class ParsingTests(unittest.TestCase):
    def test_url(self):
        self.assertEqual(normalize_url(URL+'/42#part_content'), ('123', URL))
        for bad in ['http://ficbook.net/readfic/123', 'https://ficbook.net.evil/readfic/123', URL+'/download', URL+'?x=1', 'file:///x']:
            with self.subTest(bad=bad), self.assertRaises(FikbooError):
                normalize_url(bad)

    def test_authors_and_order(self):
        info = parse_index(index(('2','1')), URL)
        self.assertEqual([a.name for a in info.book.authors], ['Автор'])
        self.assertEqual([p.id for p in info.parts], ['2','1'])
        self.assertEqual(info.book.title, 'Книга & мир')

    def test_duplicate_chapter(self):
        with self.assertRaises(FikbooError):
            parse_index(index(('1','1')), URL)

    def test_mixed_content_is_lossless(self):
        body = 'А &amp; Б\r\n\r\n<i>Курсив <strong>жирный</strong></i> после<br>строка<hr><p>Абзац</p>'
        c, _ = parse(body)
        self.assertEqual(plain_text(c.content), 'А & Б\n\nКурсив жирный после\nстрока\nАбзац')
        kinds = {n['type'] for n in walk(c.content)}
        self.assertTrue({'emphasis','strong','paragraph','scene_break','line_break'} <= kinds)

    def test_repeated_notes_multiline_links_and_entities(self):
        body = 'До<span class="footnote" id="n1"></span>после<span class="footnote" id="n1"></span>'
        notes = {'n1': '<p>Один &quot;раз&quot; &amp; &lt;два&gt;</p><p><i>Три</i><br><a href="/help">Ссылка</a></p>'}
        c, n = parse(body, notes)
        b = Book('123', URL, 'Книга', [Author('Автор', URL)], [c])
        validate(b)
        self.assertEqual(n, 2)
        refs = [x for x in walk(c.content) if x['type'] == 'note_ref']
        self.assertEqual(refs[0]['note_id'], refs[1]['note_id'])
        self.assertNotEqual(refs[0]['id'], refs[1]['id'])
        self.assertEqual(plain_text(c.content), 'Допосле')
        self.assertIn('Один "раз" & <два>', plain_text(c.notes[0].content))
        self.assertIn('https://ficbook.net/help', json.dumps(c.notes[0].content))

    def test_same_note_ids_across_chapters(self):
        body = 'Текст<span class="footnote" id="n"></span>'
        c1, n = parse(body, {'n':'Один'}, '1')
        c2, n = parse(body, {'n':'Два'}, '2', n)
        b = Book('123', URL, 'Книга', [Author('Автор', URL)], [c1,c2])
        validate(b)
        self.assertNotEqual(c1.notes[0].id, c2.notes[0].id)
        self.assertEqual([c1.notes[0].number,c2.notes[0].number], [1,2])

    def test_broken_notes_fail(self):
        cases = [('Текст<span class="footnote" id="n"></span>', {}), ('Текст', {'n':'Лишняя'}),
                 ('Текст<span class="footnote" id="n"></span>', {'n':''})]
        for body, notes in cases:
            with self.subTest(notes=notes), self.assertRaises(FikbooError):
                parse(body, notes)

    def test_json_semicolon_and_script_not_executed(self):
        c, _ = parse('Текст<span class="footnote" id="n"></span>', {'n':'Строка; ещё; <b>конец</b>'})
        self.assertIn('Строка; ещё; конец', plain_text(c.notes[0].content))
        bad = chapter('Текст').replace('const textFootnotes = [];', 'const textFootnotes = evil();')
        with self.assertRaises(FikbooError):
            parse_chapter(bad, Part('1','Глава 1',URL+'/1'), [])

    def test_duplicate_json_keys(self):
        bad = chapter('Текст').replace('const textFootnotes = [];', 'const textFootnotes = {"n":"a","n":"b"};')
        with self.assertRaises(FikbooError):
            parse_chapter(bad, Part('1','Глава 1',URL+'/1'), [])

    def test_internal_links(self):
        c, _ = parse('<a href="#target">Переход</a><span id="target">Текст</span>')
        b = Book('123',URL,'Книга',[Author('Автор',URL)],[c])
        validate(b)
        c, _ = parse('<a href="#missing">Переход</a>')
        b.chapters = [c]
        with self.assertRaisesRegex(FikbooError, 'внутренняя ссылка'):
            validate(b)

    def test_unsupported_content_fails_and_image_warns(self):
        for body in ['До<table><tr><td>Текст</td></tr></table>после', '<span class="unknown">Текст</span>', '<script>evil()</script>Текст']:
            with self.subTest(body=body), self.assertRaises(FikbooError):
                parse(body)
        warnings = []
        c, _ = parse_chapter(chapter('До<img src="/x" alt="рисунок">после'), Part('1','Глава 1',URL+'/1'), warnings)
        self.assertEqual(plain_text(c.content), 'Допосле')
        self.assertEqual(len(warnings), 1)

    def test_wrong_chapter(self):
        with self.assertRaisesRegex(FikbooError, 'другую главу'):
            parse_chapter(chapter(part='2'), Part('1','Глава 1',URL+'/1'), [])

    def test_single_chapter(self):
        source = index().replace('<ul class="list-of-fanfic-parts">', '<div>').replace('</ul>', '</div>')
        source = source.replace('</body>', '<article id="part_content"><div id="content" itemprop="articleBody">Единственный текст</div></article></body>')
        i = parse_index(source, URL)
        self.assertTrue(i.single)
        c, _ = parse_chapter(source, i.parts[0], [], single=True)
        self.assertEqual(plain_text(c.content), 'Единственный текст')

    def test_full_real_book_matches_research(self):
        inventory = json.loads((RESEARCH/'inventory.json').read_text())
        i = parse_index((RESEARCH/'index.html').read_text(), 'https://ficbook.net/readfic/019f9810-ea8c-7e78-a9df-b0983ae82edd')
        number = 1
        for part, expected in zip(i.parts, inventory, strict=True):
            c, number = parse_chapter((RESEARCH/'chapters'/f'{part.id}.html').read_text(), part, i.book.warnings, number)
            self.assertEqual(len(plain_text(c.content)), expected['text_chars'])
            self.assertEqual(len(c.notes), len(expected['footnotes']))
            for note in c.notes:
                self.assertEqual(plain_text(note.content), __import__('html').unescape(expected['footnotes'][note.source_id]))
            i.book.chapters.append(c)
        validate(i.book)
        self.assertEqual(number-1, 308)
        self.assertEqual(len(i.book.chapters), 64)
        self.assertEqual(len(json.loads(i.book.to_json())['chapters']), 64)


class PipelineTests(unittest.TestCase):
    def test_download_and_recheck(self):
        c = FakeClient()
        b = download(URL,c,lambda: self.fail('unexpected age prompt'))
        self.assertEqual(c.requests,[URL,URL+'/1',URL])
        self.assertEqual(len(b.chapters),1)

    def test_adult_consent_once(self):
        calls = []
        download(URL, FakeClient(index(adult=True)), lambda: calls.append(1) or True)
        self.assertEqual(calls,[1])

    def test_adult_refusal_stops_before_chapters(self):
        c = FakeClient(index(adult=True))
        with self.assertRaises(FikbooError):
            download(URL,c,lambda:False)
        self.assertEqual(c.requests,[URL])

    def test_blocking_age_page_not_treated_as_book(self):
        c = FakeClient('<age-verification-modal :show-warning="true"></age-verification-modal>')
        with self.assertRaisesRegex(FikbooError,'заглушка 18'):
            download(URL,c,lambda:True)

    def test_changed_toc_and_failed_chapter(self):
        for c in [FakeClient(final=index(('1','2'))), FakeClient(chapters={'1':FikbooError('HTTP 404')})]:
            with self.subTest(c=c), self.assertRaises(FikbooError):
                download(URL,c,lambda:True)

    def test_embedded_cover_and_cover_failure(self):
        data = b'\x89PNG\r\n\x1a\n' + b'test'
        b = download(URL, FakeClient(index(cover=True), cover=(data,'image/png')), lambda:True)
        self.assertEqual(b.cover_asset_id, 'cover')
        self.assertEqual(b.assets[0]['data'], 'iVBORw0KGgp0ZXN0')
        b = download(URL, FakeClient(index(cover=True), cover=FikbooError('HTTP 404')), lambda:True)
        self.assertIsNone(b.cover_asset_id)
        self.assertEqual(len(b.warnings),1)

    def test_captcha(self):
        with self.assertRaisesRegex(FikbooError,'капчу'):
            download(URL,FakeClient('<html><title>Just a moment...</title></html>'),lambda:True)


class OutputTests(unittest.TestCase):
    def setUp(self):
        self.book = download(URL,FakeClient(),lambda:True)

    def test_standalone_roundtrip(self):
        source = (ROOT/'artifacts/Точка росы.raw.json').read_text()
        with patch('urllib.request.OpenerDirector.open', side_effect=AssertionError('network forbidden')):
            restored = Book.from_json(source)
            self.assertEqual(json.loads(restored.to_json()), json.loads(source))
            self.assertEqual(len(restored.chapters),64)
            self.assertEqual(sum(len(c.notes) for c in restored.chapters),308)

    def test_raw_rejects_unknown_version_and_broken_reference(self):
        data = json.loads(self.book.to_json())
        data['schema_version']='999'
        with self.assertRaises(FikbooError):
            Book.from_json(json.dumps(data))
        data['schema_version']='1.0'
        data['chapters'][0]['content'].append({'type':'note_ref','id':'x','note_id':'missing'})
        with self.assertRaises(FikbooError):
            Book.from_json(json.dumps(data))

    def test_atomic_no_clobber(self):
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp)/'book.json'
            target.write_text('original')
            created = write_raw(self.book,target)
            self.assertEqual(target.read_text(),'original')
            self.assertEqual(created.name,'book (1).json')
            self.assertEqual(json.loads(created.read_text())['format'],'fikboo.raw')
            self.assertEqual(sorted(p.name for p in Path(temp).iterdir()),['book (1).json','book.json'])

    def test_invalid_book_leaves_no_output(self):
        self.book.chapters = []
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaises(FikbooError):
                write_raw(self.book,Path(temp)/'x.json')
            self.assertEqual(list(Path(temp).iterdir()),[])

    def test_interrupted_write_cleans_temp(self):
        with tempfile.TemporaryDirectory() as temp:
            with patch('fikboo.raw.os.link',side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
                write_raw(self.book,Path(temp)/'x.json')
            self.assertEqual(list(Path(temp).iterdir()),[])

    def test_cli_raw_stdout_is_json(self):
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch('fikboo.cli.Client', return_value=FakeClient()), contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            self.assertEqual(main(['RAW',URL,'--output','-']),0)
        self.assertEqual(json.loads(stdout.getvalue())['title'], 'Книга & мир')
        self.assertIn('глав: 1',stderr.getvalue())

    def test_cli_path_output(self):
        with tempfile.TemporaryDirectory() as temp:
            stdout = io.StringIO()
            target=Path(temp)/'book.json'
            with patch('fikboo.cli.Client', return_value=FakeClient()), contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(main(['raw',URL,'--output',str(target)]),0)
            self.assertEqual(stdout.getvalue().strip(),str(target))
            self.assertEqual(json.loads(target.read_text())['id'],'123')

    def test_cli_supported_formats_and_invalid_url(self):
        for args in [['PDF',URL], ['RAW','https://evil.example/readfic/123']]:
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as error:
                main(args)
            self.assertEqual(error.exception.code,2)

    def test_cli_age_noninteractive_no_output(self):
        stdout = io.StringIO()
        with patch('fikboo.cli.Client',return_value=FakeClient(index(adult=True))), patch('sys.stdin', io.StringIO('да')), contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(main(['RAW',URL,'--output','-']),1)
        self.assertEqual(stdout.getvalue(),'')

    def test_failed_download_does_not_create_file(self):
        with tempfile.TemporaryDirectory() as temp:
            with patch('fikboo.cli.Client', return_value=FakeClient(chapters={'1':FikbooError('404')})), contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(main(['RAW',URL,'--output',str(Path(temp)/'bad.json')]),1)
            self.assertEqual(list(Path(temp).iterdir()),[])


class NetworkTests(unittest.TestCase):
    class Opener:
        def __init__(self, errors):
            self.errors=list(errors)
            self.calls=0
        def open(self,*args,**kwargs):
            self.calls+=1
            raise self.errors.pop(0)

    def test_bounded_network_retries(self):
        opener=self.Opener([URLError('test')]*3)
        delays=[]
        client=Client(retries=2,opener=opener,sleep=delays.append)
        with self.assertRaises(FikbooError):
            client.fetch(URL)
        self.assertEqual(opener.calls,3)
        self.assertIn(2,delays)

    def test_permanent_http_error_not_retried(self):
        opener=self.Opener([HTTPError(URL,404,'Not found',{},None)])
        with self.assertRaisesRegex(FikbooError,'HTTP 404'):
            Client(opener=opener,sleep=lambda _:None).fetch(URL)
        self.assertEqual(opener.calls,1)

    def test_retry_after_seconds_and_date(self):
        c=Client(now=lambda:0)
        self.assertEqual(c.retry_delay('7',0),7)
        self.assertEqual(c.retry_delay('Thu, 01 Jan 1970 00:00:30 GMT',0),30)
        with self.assertRaises(FikbooError):
            c.retry_delay('1000',0)

    def test_http_429_uses_retry_after(self):
        headers=Message();headers['Retry-After']='7'
        opener=self.Opener([HTTPError(URL,429,'slow',headers,None),HTTPError(URL,404,'no',{},None)])
        waits=[]
        with self.assertRaises(FikbooError):
            Client(opener=opener,sleep=waits.append).fetch(URL)
        self.assertIn(7,waits)
        self.assertEqual(opener.calls,2)


if __name__=='__main__':
    unittest.main()
