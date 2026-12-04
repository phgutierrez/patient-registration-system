import hashlib
import unittest
from pathlib import Path

import build_exe_32bits


ROOT = Path(__file__).resolve().parents[1]


class Build32BitsConfigurationTests(unittest.TestCase):
    def test_vendored_greenlet_wheel_matches_declared_hash(self):
        wheel = build_exe_32bits.GREENLET_WHEEL
        self.assertTrue(wheel.is_file())
        self.assertEqual(
            build_exe_32bits.GREENLET_WHEEL_SHA256,
            hashlib.sha256(wheel.read_bytes()).hexdigest(),
        )
        checksum = wheel.with_suffix(wheel.suffix + '.sha256').read_text(encoding='utf-8')
        self.assertIn(build_exe_32bits.GREENLET_WHEEL_SHA256, checksum.lower())

    def test_vendored_crypto_wheel_matches_declared_hash(self):
        wheel = build_exe_32bits.CRYPTO_WHEEL
        self.assertTrue(wheel.is_file())
        self.assertEqual(
            build_exe_32bits.CRYPTO_WHEEL_SHA256,
            hashlib.sha256(wheel.read_bytes()).hexdigest(),
        )
        checksum = wheel.with_suffix(wheel.suffix + '.sha256').read_text(
            encoding='utf-8'
        )
        self.assertIn(build_exe_32bits.CRYPTO_WHEEL_SHA256, checksum.lower())

    def test_batch_requires_python_311_win32_and_binary_packages(self):
        source = (ROOT / 'build_exe_32bits.bat').read_text(encoding='utf-8')
        self.assertIn('py -3.11-32', source)
        self.assertNotIn('py -3.10-32', source)
        self.assertNotIn('py -3.12-32', source)
        self.assertIn('--only-binary=:all:', source)
        self.assertIn('--no-deps --force-reinstall "%GREENLET_WHEEL%"', source)
        self.assertIn('--no-deps --force-reinstall "%CRYPTO_WHEEL%"', source)
        self.assertNotIn('--upgrade pip setuptools wheel', source)
        self.assertIn('GREENLET_SHA256=', source)

    def test_build_excludes_greenlet_test_modules(self):
        self.assertIn('greenlet.tests', build_exe_32bits.EXCLUDES)
        self.assertIn('greenlet._greenlet', build_exe_32bits.HIDDEN_IMPORTS)

    def test_frontend_bundles_are_packaged_and_complete(self):
        destinations = {destination for _, destination in build_exe_32bits.DATA_FILES}
        self.assertIn('src/static/dist', destinations)
        self.assertIn('src/static/icons', destinations)
        self.assertFalse(any('fontawesome' in str(source) for source, _ in build_exe_32bits.DATA_FILES))
        sources = {source for source, _ in build_exe_32bits.DATA_FILES}
        self.assertIn(ROOT / 'src' / 'static' / 'icon-map.json', sources)
        files = build_exe_32bits.frontend_bundle_files()
        names = {path.as_posix() for path in files}
        self.assertIn('dist/.vite/manifest.json', names)
        self.assertTrue(any(name.startswith('icons/icons-') and name.endswith('.svg') for name in names))
        self.assertTrue(any(name.startswith('dist/js/shell-') for name in names))
        # Caminhos relativos: funcionam em /static/dist e dentro do _internal do PyInstaller.
        self.assertFalse(any(name.startswith('/') or ':' in name for name in names))

    def test_script_markers_resolve_without_node(self):
        # Fallback sem Node.js: app-shell.js fica em js/, páginas em js/pages/.
        build_exe_32bits.validate_script_markers()
        js_root = ROOT / 'src' / 'static' / 'js'
        for relative in build_exe_32bits.SCRIPT_MARKERS:
            self.assertTrue((js_root / relative).is_file(), relative)

    def test_script_markers_report_missing_file(self):
        import tempfile
        with tempfile.TemporaryDirectory() as empty:
            with self.assertRaisesRegex(FileNotFoundError, 'app-shell.js'):
                build_exe_32bits.validate_script_markers(Path(empty))

    def test_missing_bundles_fail_with_clear_instruction(self):
        import tempfile
        with tempfile.TemporaryDirectory() as empty:
            with self.assertRaisesRegex(FileNotFoundError, 'npm run build'):
                build_exe_32bits.frontend_bundle_files(Path(empty), Path(empty))

    def test_output_with_user_data_is_preserved(self):
        import tempfile
        for entry in ('.env', 'instance', 'logs', '_shared_data', 'prontuario.db'):
            with self.subTest(entry=entry), tempfile.TemporaryDirectory() as root:
                dist, fallback = Path(root) / 'dist', Path(root) / 'novo'
                output = dist / build_exe_32bits.APP_NAME
                output.mkdir(parents=True)
                if entry in ('.env', 'prontuario.db'):
                    (output / entry).write_text('dado', encoding='utf-8')
                else:
                    (output / entry).mkdir()
                self.assertEqual(fallback, build_exe_32bits.prepare_output(dist, fallback))
                self.assertTrue((output / entry).exists())

    def test_clean_output_is_replaced_in_place(self):
        import tempfile
        with tempfile.TemporaryDirectory() as root:
            dist, fallback = Path(root) / 'dist', Path(root) / 'novo'
            output = dist / build_exe_32bits.APP_NAME
            (output / '_internal').mkdir(parents=True)
            (output / 'build_manifest.json').write_text('{}', encoding='utf-8')
            self.assertEqual(dist, build_exe_32bits.prepare_output(dist, fallback))
            self.assertFalse(output.exists())

    def test_version_file_is_generated_and_passed_to_pyinstaller(self):
        import tempfile
        with tempfile.TemporaryDirectory() as root:
            path = build_exe_32bits.write_version_file(Path(root), '3.4.5')
            text = path.read_text(encoding='utf-8')
            compile(text, str(path), 'eval')
            self.assertIn('filevers=(3, 4, 5, 0)', text)
            args = build_exe_32bits.build_arguments(Path(root) / 'dist', Path(root))
            self.assertIn(f'--version-file={path}', args)

    def test_only_old_build_runs_are_pruned(self):
        import tempfile
        with tempfile.TemporaryDirectory() as root:
            runs = Path(root)
            stamps = [f'2026010{day}_120000_000000' for day in range(1, 6)]
            for name in (*stamps, 'anotacoes'):
                (runs / name).mkdir()
            build_exe_32bits.prune_old_runs(runs, keep=2)
            self.assertEqual(sorted([*stamps[-2:], 'anotacoes']),
                             sorted(path.name for path in runs.iterdir()))


if __name__ == '__main__':
    unittest.main()
