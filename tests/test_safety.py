"""Extraction must never overwrite or publish partial results."""
import io
import errno
import os
import stat
import sys
import importlib
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import rarfile

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from unzipper import (
    Entry,
    PasswordRequiredError,
    _validate_archive_limits,
    clean_staging,
    default_dest_for,
    extract_archive,
    error_message,
    list_contents,
)


class SafetyTests(unittest.TestCase):
    def test_user_can_understand_storage_and_corruption_errors(self):
        self.assertIn('空き容量', error_message(OSError(errno.ENOSPC, 'No space left')))
        self.assertIn('壊れている', error_message(zipfile.BadZipFile('Bad CRC')))
        self.assertIn('壊れている', error_message(rarfile.RarCRCError('CRC failed')))
        self.assertIn('アクセス', error_message(PermissionError(errno.EACCES, 'Permission denied')))

    def test_error_message_works_without_optional_archivers(self):
        real_import = importlib.import_module

        def fake_import(name, *args, **kwargs):
            if name in ('py7zr', 'rarfile'):
                raise ImportError(name)
            return real_import(name, *args, **kwargs)

        with patch('unzipper.importlib.import_module', side_effect=fake_import):
            self.assertIn('壊れている', error_message(zipfile.BadZipFile('Bad CRC')))
            self.assertEqual(error_message(ValueError('other')), 'other')

    def test_disk_full_after_partial_write_discards_output(self):
        src = self.archive([('a.txt', 'payload')])
        def disk_full(source, target, **kwargs):
            target.write(b'partial')
            raise OSError(errno.ENOSPC, 'No space left')
        with patch('unzipper.shutil.copyfileobj', side_effect=disk_full):
            with self.assertRaises(OSError):
                extract_archive(src, self.base / 'out')
        self.assertFalse((self.base / 'out').exists())
        self.assertFalse(list(self.base.glob('.kantan-*')))

    def test_cleanup_failure_does_not_mask_extraction_error(self):
        src = self.base / 'broken.zip'
        src.write_bytes(b'not a zip')
        with patch('unzipper.shutil.rmtree', side_effect=OSError('locked')):
            with self.assertRaises(zipfile.BadZipFile):
                extract_archive(src, self.base / 'out')

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)

    def archive(self, entries):
        src = self.base / 'sample.zip'
        with zipfile.ZipFile(src, 'w') as z:
            for name, data in entries:
                z.writestr(name, data)
        return src

    def test_existing_destination_is_preserved(self):
        dest = self.base / 'out'
        dest.mkdir()
        (dest / 'a.txt').write_text('original')
        result = extract_archive(self.archive([('a.txt', 'new')]), dest)
        self.assertEqual((dest / 'a.txt').read_text(), 'original')
        self.assertNotEqual(result, dest)
        self.assertEqual((result / 'a.txt').read_text(), 'new')

    def test_zip_entry_limit_is_rejected_before_output(self):
        src = self.archive([('a.txt', 'a'), ('b.txt', 'b')])
        with patch('unzipper.MAX_ARCHIVE_ENTRIES', 1):
            with self.assertRaisesRegex(ValueError, '項目数が上限'):
                extract_archive(src, self.base / 'out')
        self.assertFalse((self.base / 'out').exists())
        self.assertFalse(list(self.base.glob('.kantan-*')))

    def test_tar_entry_limit_stops_metadata_iteration(self):
        src = self.base / 'many.tar'
        with tarfile.open(src, 'w') as tf:
            for name in ('a.txt', 'b.txt'):
                info = tarfile.TarInfo(name)
                info.size = 1
                tf.addfile(info, io.BytesIO(b'x'))
        with patch('unzipper.MAX_ARCHIVE_ENTRIES', 1):
            with self.assertRaisesRegex(ValueError, '項目数が上限'):
                list_contents(src)
        self.assertFalse((self.base / 'out').exists())

    def test_uncompressed_size_limit_preserves_existing_destination(self):
        src = self.archive([('a.txt', 'abc')])
        dest = self.base / 'out'
        dest.mkdir()
        (dest / 'keep.txt').write_text('original', encoding='utf-8')
        with patch('unzipper.MAX_TOTAL_UNCOMPRESSED_BYTES', 2):
            with self.assertRaisesRegex(ValueError, '展開後サイズが上限'):
                extract_archive(src, dest)
        self.assertEqual((dest / 'keep.txt').read_text(encoding='utf-8'), 'original')
        self.assertFalse(list(self.base.glob('.kantan-*')))

    def test_rar_size_limit_is_rejected_from_metadata(self):
        class FakeRar:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return None

            def infolist(self):
                return [
                    SimpleNamespace(
                        filename='large.bin',
                        file_size=3,
                        is_dir=lambda: False,
                    )
                ]

        with patch('unzipper._setup_rar_tool'), patch(
            'rarfile.RarFile', return_value=FakeRar()
        ), patch('unzipper.MAX_TOTAL_UNCOMPRESSED_BYTES', 2):
            with self.assertRaisesRegex(ValueError, '展開後サイズが上限'):
                list_contents(self.base / 'fake.rar')

    def test_7z_unknown_file_size_is_rejected(self):
        import py7zr

        class FakeSevenZip:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return None

            def list(self):
                return [
                    SimpleNamespace(
                        filename='unknown.bin',
                        uncompressed=None,
                        is_directory=False,
                    )
                ]

        with patch('py7zr.SevenZipFile', return_value=FakeSevenZip()):
            with self.assertRaisesRegex(ValueError, 'サイズを安全に確認できない'):
                list_contents(self.base / 'unknown.7z')

    def test_7z_size_limit_is_not_mapped_to_password_error(self):
        import py7zr

        class FakeSevenZip:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return None

            def list(self):
                return [
                    SimpleNamespace(
                        filename='large.bin',
                        uncompressed=3,
                        is_directory=False,
                    )
                ]

        with patch('py7zr.SevenZipFile', return_value=FakeSevenZip()), patch(
            'unzipper.archive_needs_password', return_value=True
        ), patch('unzipper.MAX_TOTAL_UNCOMPRESSED_BYTES', 2):
            with self.assertRaisesRegex(ValueError, '展開後サイズが上限'):
                list_contents(self.base / 'encrypted.7z', password=b'pw')

    def test_unknown_negative_and_boolean_file_sizes_are_rejected(self):
        for size in (None, -1, True):
            with self.subTest(size=size):
                with self.assertRaisesRegex(ValueError, 'サイズを安全に確認できない'):
                    _validate_archive_limits([Entry('a.bin', size, False)])

    def test_streamed_bytes_cannot_exceed_archive_metadata(self):
        src = self.archive([('a.bin', 'three')])
        with patch(
            'unzipper.list_contents',
            return_value=[Entry('a.bin', 1, False)],
        ):
            with self.assertRaisesRegex(ValueError, '事前情報と一致しない'):
                extract_archive(src, self.base / 'out')
        self.assertFalse((self.base / 'out').exists())
        self.assertFalse(list(self.base.glob('.kantan-*')))

    def test_archive_size_at_limit_is_allowed(self):
        src = self.archive([('a.bin', 'abc')])
        with patch('unzipper.MAX_TOTAL_UNCOMPRESSED_BYTES', 3):
            result = extract_archive(src, self.base / 'out')
        self.assertEqual((result / 'a.bin').read_text(encoding='utf-8'), 'abc')

    def test_byte_progress_advances_inside_large_file(self):
        src = self.archive([('a.bin', b'x' * (3 * 1024 * 1024)), ('b', b'abc')])
        seen = []
        extract_archive(src, self.base / 'out', on_bytes=lambda done, total: seen.append((done, total)))
        self.assertTrue(any(0 < done < total for done, total in seen))
        self.assertEqual(seen[-1], (3 * 1024 * 1024 + 3,) * 2)
        self.assertEqual([done for done, _ in seen], sorted(done for done, _ in seen))

    def test_unsafe_names_leave_no_output(self):
        for name in ('../escape', '/absolute', 'C:/escape', 'CON.txt',
                     'file:stream', 'trailing. ', 'sub/../escape'):
            with self.subTest(name=name):
                src = self.archive([('good.txt', 'ok'), (name, 'evil')])
                with self.assertRaises(ValueError):
                    extract_archive(src, self.base / 'out')
                self.assertFalse((self.base / 'out').exists())
                self.assertFalse(list(self.base.glob('.kantan-*')))

    def test_case_collision_and_file_parent_rejected(self):
        for names in (['A.txt', 'a.txt'], ['a', 'a/b.txt'], ['a/b.txt', 'A']):
            with self.subTest(names=names):
                with self.assertRaises(ValueError):
                    extract_archive(self.archive([(n, 'x') for n in names]), self.base / 'out')
                self.assertFalse((self.base / 'out').exists())

    def test_crc_failure_cleans_staging(self):
        src = self.archive([('a', 'unique payload'), ('b', 'other')])
        src.write_bytes(src.read_bytes().replace(b'unique payload', b'broken payload'))
        with self.assertRaises(zipfile.BadZipFile):
            extract_archive(src, self.base / 'out')
        self.assertFalse((self.base / 'out').exists())
        self.assertFalse(list(self.base.glob('.kantan-*')))

    def test_tar_link_rejected(self):
        src = self.base / 'link.tar'
        with tarfile.open(src, 'w') as tf:
            entry = tarfile.TarInfo('good')
            entry.size = 2
            tf.addfile(entry, io.BytesIO(b'ok'))
            link = tarfile.TarInfo('link')
            link.type = tarfile.SYMTYPE
            link.linkname = '../outside'
            tf.addfile(link)
        with self.assertRaises(ValueError):
            extract_archive(src, self.base / 'out')
        self.assertFalse((self.base / 'out').exists())

    def test_zip_link_rejected(self):
        src = self.base / 'link.zip'
        with zipfile.ZipFile(src, 'w') as z:
            info = zipfile.ZipInfo('link')
            info.create_system = 3
            info.external_attr = (stat.S_IFLNK | 0o777) << 16
            z.writestr(info, '../escape')
        with self.assertRaises(ValueError):
            extract_archive(src, self.base / 'out')
        self.assertFalse((self.base / 'out').exists())

    def test_readonly_staging_is_cleaned(self):
        staging = self.base / '.kantan-readonly'
        staging.mkdir()
        file = staging / 'file.txt'
        file.write_text('test')
        os.chmod(file, stat.S_IREAD)
        clean_staging(staging)
        self.assertFalse(staging.exists())

    def test_suffix_only_archive_has_dedicated_destination(self):
        self.assertEqual(default_dest_for(self.base / '.zip').name, '解凍したファイル')

    def test_progress_failure_cleans_partial_result(self):
        def fail(_done, _total):
            raise RuntimeError('injected failure')
        with self.assertRaises(RuntimeError):
            extract_archive(self.archive([('a', 'ok'), ('b', 'ok')]), self.base / 'out', fail)
        self.assertFalse((self.base / 'out').exists())
        self.assertFalse(list(self.base.glob('.kantan-*')))

    def test_zip_password_failure_cleans_staging_and_retries(self):
        src = Path(__file__).parent / 'vendor' / 'pw.zip'
        for password in (None, b'wrong'):
            with self.subTest(password=password):
                with self.assertRaises(PasswordRequiredError):
                    extract_archive(src, self.base / 'out', password=password)
                self.assertFalse((self.base / 'out').exists())
                self.assertFalse(list(self.base.glob('.kantan-*')))
        result = extract_archive(src, self.base / 'out', password=b'testpw')
        self.assertEqual((result / 'hello.txt').read_text(), 'hello pw')


if __name__ == '__main__':
    unittest.main()
