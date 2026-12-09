#!/usr/bin/env python3
"""Check prepare's language arguments without compiling engines.

    python3 tests/prepare_language.py
"""
import os
import shutil
import subprocess
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BASH = shutil.which('bash')


class PrepareLanguageTest(unittest.TestCase):
    def cli(self, *args):
        return subprocess.run(
            [BASH, 'bin/axiomcode', *args], cwd=ROOT, capture_output=True,
            encoding='utf-8', env=dict(os.environ, AXIOMCODE_NO_PREPARE='1'), timeout=30,
        )

    def test_requires_value(self):
        for args in (('--language',), ('--language', '--background'), ('--language', '--help'),
                     ('--language', ''), ('--language=',), ('--language=java', '--language')):
            with self.subTest(args=args):
                result = self.cli('prepare', *args)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertEqual(result.stderr, 'axiomcode: prepare: --language requires a value\n')

    def test_background(self):
        for args in ((), ('--language', 'java'), ('--language=java',),
                     ('--language', 'java,python'), ('--language=java,python',),
                     ('--language', 'java,'), ('--language=unknown', '--language', 'java')):
            with self.subTest(args=args):
                result = self.cli('prepare', '--background', *args)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn('engines not prepared (AXIOMCODE_NO_PREPARE', result.stdout)

    def test_unknown_language(self):
        for args, invalid in ((('--language', 'unknown'), 'unknown'),
                              (('--language=java', '--language=unknown'), 'unknown'),
                              (('--language', ',java'), ''), (('--language=java,,python',), ''),
                              (('--language=,',), '')):
            with self.subTest(args=args):
                result = self.cli('prepare', '--background', *args)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertEqual(result.stderr, f'axiomcode: prepare: no engine for --language={invalid}\n')

    def test_help(self):
        for args in (('--help',), ('--background', '--help'), ('--language=java', '-h')):
            with self.subTest(args=args):
                result = self.cli('prepare', *args)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn('prepare [--language L[,…] | --language=L[,…]]', result.stdout)


if __name__ == '__main__':
    unittest.main()
