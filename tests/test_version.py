import json
import re
import unittest
from pathlib import Path

import build_exe_32bits
from src.services.local_runtime import APP_RUNTIME_VERSION
from src.version import APP_VERSION

ROOT = Path(__file__).resolve().parents[1]


class VersionConsistencyTests(unittest.TestCase):
    def test_code_uses_the_single_version(self):
        self.assertEqual(APP_VERSION, build_exe_32bits.BUILD_VERSION)
        self.assertEqual(APP_VERSION, APP_RUNTIME_VERSION)

    def test_static_files_match(self):
        package = json.loads((ROOT / 'package.json').read_text(encoding='utf-8'))
        self.assertEqual(APP_VERSION, package['version'])
        lock = json.loads((ROOT / 'package-lock.json').read_text(encoding='utf-8'))
        self.assertEqual(APP_VERSION, lock['version'])
        self.assertIn(f'version="{APP_VERSION}"', (ROOT / 'setup.py').read_text(encoding='utf-8'))
        for name in ('Iniciar_Sistema_Rede.bat', 'Iniciar_Sistema_Copia_Manual.bat',
                     'run_local.bat', 'run_network.bat'):
            found = set(re.findall(r'v(\d+\.\d+\.\d+)', (ROOT / name).read_text(encoding='utf-8', errors='replace')))
            self.assertEqual({APP_VERSION}, found, name)
        for name in (f'RELEASE_NOTES_{APP_VERSION}.md', f'docs/ATUALIZACAO_V{APP_VERSION}.md'):
            self.assertTrue((ROOT / name).is_file(), name)


if __name__ == '__main__':
    unittest.main()
