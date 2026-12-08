import contextlib
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fikboo.easy import main
from fikboo.errors import FikbooError
from test_fb2 import book


class EasyTests(unittest.TestCase):
    def run_easy(self, args):
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            status = main(args)
        return status, output.getvalue()

    def test_single_download_three_formats_and_no_overwrite(self):
        with tempfile.TemporaryDirectory() as tmp, patch('fikboo.easy.download', return_value=book()) as get:
            folder = Path(tmp) / 'Книги'
            args = ['https://ficbook.net/readfic/123', '--folder', str(folder)]
            status, output = self.run_easy(args)
            self.assertEqual(status, 0, output)
            get.assert_called_once()
            files = list(folder.iterdir())
            self.assertEqual({p.suffix for p in files}, {'.epub', '.fb2', '.odt'})
            original = {p: p.read_bytes() for p in files}
            self.assertEqual(self.run_easy(args)[0], 0)
            self.assertEqual(len(list(folder.iterdir())), 6)
            for path, payload in original.items():
                self.assertEqual(path.read_bytes(), payload)

    def test_raw_without_network(self):
        with tempfile.TemporaryDirectory() as tmp, patch('fikboo.easy.download') as get:
            source = Path(tmp) / 'book.json'
            source.write_text(book().to_json(), encoding='utf-8')
            folder = Path(tmp) / 'output'
            status, output = self.run_easy([str(source), '--folder', str(folder)])
            self.assertEqual(status, 0, output)
            get.assert_not_called()
            self.assertEqual(len(list(folder.iterdir())), 3)

    def test_validation_failure_does_not_publish_files(self):
        with tempfile.TemporaryDirectory() as tmp, patch('fikboo.easy.download', return_value=book()), \
                patch('fikboo.easy.to_odt', side_effect=FikbooError('ошибка проверки')):
            status, output = self.run_easy(['https://ficbook.net/readfic/123', '--folder', tmp])
            self.assertEqual(status, 1)
            self.assertIn('ошибка проверки', output)
            self.assertEqual(list(Path(tmp).iterdir()), [])

    def test_empty_input_and_cancel(self):
        for value in ['', EOFError(), KeyboardInterrupt()]:
            with self.subTest(value=value), patch('builtins.input', side_effect=value if isinstance(value, BaseException) else None,
                                                 return_value=value):
                self.assertEqual(self.run_easy([])[0], 1)

    def test_download_failure(self):
        with tempfile.TemporaryDirectory() as tmp, patch('fikboo.easy.download', side_effect=FikbooError('Капча')):
            status, output = self.run_easy(['https://ficbook.net/readfic/123', '--folder', tmp])
            self.assertEqual(status, 1)
            self.assertIn('Капча', output)
            self.assertEqual(list(Path(tmp).iterdir()), [])


if __name__ == '__main__':
    unittest.main()
