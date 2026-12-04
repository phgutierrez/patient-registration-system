"""Build portátil Windows 32-bit, onedir e com pós-validação obrigatória."""
from __future__ import annotations

import shutil
import hashlib
import json
import os
import re
import struct
import subprocess
import sys
import sysconfig
import tempfile
from datetime import datetime
from pathlib import Path

import PyInstaller.__main__

from src.version import APP_VERSION


ROOT = Path(__file__).resolve().parent
ENTRYPOINT = ROOT / 'server.py'
BUILD_ROOT = ROOT / 'build' / 'pyinstaller32'
DIST_ROOT = ROOT / 'dist' / 'Sistema32bits'
APP_NAME = 'PatientRegistration'
BASELINE_FILES = 920
BASELINE_BYTES = 81_126_589
GREENLET_WHEEL = ROOT / 'build_support' / 'greenlet-2.0.2-cp311-cp311-win32.whl'
GREENLET_WHEEL_SHA256 = 'e3c43e42f4bdf29cc18e569b4097f948c0547b0a81c78a291e29169315a3b941'
CRYPTO_WHEEL = ROOT / 'build_support' / 'pycryptodome-3.23.0-cp37-abi3-win32.whl'
CRYPTO_WHEEL_SHA256 = '507dbead45474b62b2bbe318eb1c4c8ee641077532067fec9c1aa82c31f84886'
BUILD_VERSION = APP_VERSION
LAST_BUILD_FILE = BUILD_ROOT.parent / 'last_build_32bits.txt'
VERSION_FILE_NAME = 'version_info.txt'
KEEP_BUILD_RUNS = 3
RUN_STAMP_PATTERN = re.compile(r'\d{8}_\d{6}_\d{6}')
NETWORK_LAUNCHER_FILES = (
    (ROOT / 'Iniciar_Sistema_Rede.bat', 'Iniciar_Sistema_Rede.bat'),
    (ROOT / 'Iniciar_Sistema_Copia_Manual.bat', 'Iniciar_Sistema_Copia_Manual.bat'),
    (ROOT / 'launcher_network.ps1', 'launcher_network.ps1'),
    (ROOT / 'docs' / 'ACESSO_REDE_COPIA_LOCAL.md', 'LEIA-ME_ACESSO_REDE.txt'),
)

# O programa grava estes itens ao lado do EXE quando é executado direto da saída.
USER_DATA_ENTRIES = (
    '.env', 'instance', 'logs', '_shared_data', 'protected_pdfs', 'backup',
    'migration_backup',
)
USER_DATA_SUFFIXES = ('.db', '.sqlite', '.sqlite3', '.accdb', '.mdb')

DATA_FILES = (
    (ROOT / 'src' / 'templates', 'src/templates'),
    (ROOT / 'src' / 'static' / 'css', 'src/static/css'),
    (ROOT / 'src' / 'static' / 'js', 'src/static/js'),
    (ROOT / 'src' / 'static' / 'vendor', 'src/static/vendor'),
    # Bundles Vite (HTMX, Alpine, CSS/JS minificados) e sprite de ícones Lucide.
    (ROOT / 'src' / 'static' / 'dist', 'src/static/dist'),
    (ROOT / 'src' / 'static' / 'icons', 'src/static/icons'),
    (ROOT / 'src' / 'static' / 'icon-map.json', 'src/static'),
    (ROOT / 'src' / 'static' / 'icon.ico', 'src/static'),
    (ROOT / 'src' / 'static' / 'logo ortoped.png', 'src/static'),
    (ROOT / 'src' / 'static' / 'Internacao.pdf', 'src/static'),
    (ROOT / 'src' / 'static' / 'REQUISIÇÃO HEMOCOMPONENTE.pdf', 'src/static'),
)

HIDDEN_IMPORTS = (
    'sqlalchemy.sql.default_comparator',
    'greenlet._greenlet',
    'pymupdf',
    'pyodbc',
    'Crypto',
    'Crypto.Cipher.AES',
    'Crypto.Cipher._mode_gcm',
    'Crypto.Hash.BLAKE2s',
)

EXCLUDES = (
    'matplotlib', 'numpy', 'pandas', 'pytest', 'IPython', 'jupyter',
    'notebook', 'sphinx', 'tkinter', 'sqlalchemy.testing', 'mypy',
    'test', 'doctest', 'pydoc', 'lib2to3', 'greenlet.tests',
)


FRONTEND_DIST = ROOT / 'src' / 'static' / 'dist'
FRONTEND_MANIFEST = Path('.vite') / 'manifest.json'
FRONTEND_ICONS_DIR = ROOT / 'src' / 'static' / 'icons'
FRONTEND_ICONS_MANIFEST = Path('icons-manifest.json')


def frontend_bundle_files(
    dist_dir: Path = FRONTEND_DIST, icons_dir: Path = FRONTEND_ICONS_DIR,
) -> list[Path]:
    """Arquivos (relativos a src/static/) exigidos pelos manifestos do Vite e dos ícones.

    Falha com instrução clara quando os bundles não foram gerados.
    """
    manifest_path = dist_dir / FRONTEND_MANIFEST
    icons_path = icons_dir / FRONTEND_ICONS_MANIFEST
    if not manifest_path.is_file() or not icons_path.is_file():
        raise FileNotFoundError(
            'Bundles do frontend ausentes (src/static/dist ou src/static/icons). '
            'Execute "npm ci" e "npm run build" (Node.js 20+) antes do build.'
        )
    manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
    icons = json.loads(icons_path.read_text(encoding='utf-8'))
    dist, icons_rel = Path('dist'), Path('icons')
    files = {dist / FRONTEND_MANIFEST, icons_rel / FRONTEND_ICONS_MANIFEST, icons_rel / icons['file']}
    for chunk in manifest.values():
        files.add(dist / chunk['file'])
        files.update(dist / css for css in chunk.get('css', ()))
    entries = {key for key, chunk in manifest.items() if chunk.get('isEntry')}
    expected = {f'frontend/entries/{path.stem}.js' for path in (ROOT / 'frontend' / 'entries').glob('*.js')}
    if expected and not expected <= entries:
        raise RuntimeError(
            'Bundles do frontend desatualizados (entradas ausentes: '
            + ', '.join(sorted(expected - entries)) + '). Execute "npm run build".'
        )
    static_root = {dist: dist_dir, icons_rel: icons_dir}
    missing = [
        str(path) for path in sorted(files)
        if not (static_root[Path(path.parts[0])] / Path(*path.parts[1:])).is_file()
    ]
    if missing:
        raise FileNotFoundError('Arquivos do frontend ausentes:\n- ' + '\n- '.join(missing))
    return sorted(files)


# Validação estrutural usada quando o Node.js não está disponível na máquina de
# build. Caminhos relativos a src/static/js (app-shell.js fica na raiz, as
# páginas em pages/).
SCRIPT_MARKERS = {
    'app-shell.js': 'sidebarPinned',
    'pages/agenda.js': 'eventStatusForm',
    'pages/patient-new.js': 'searchAccess',
    'pages/surgery-request.js': 'cirurgiaModelos',
    'pages/patients.js': 'data-delete-patient',
    'confirm-delete.js': 'data-delete-surgery',
}


def validate_script_markers(js_root: Path | None = None) -> None:
    js_root = js_root or (ROOT / 'src' / 'static' / 'js')
    for relative, marker in SCRIPT_MARKERS.items():
        script = js_root / relative
        if not script.is_file():
            raise FileNotFoundError(f'Script obrigatório ausente: {script}')
        if marker not in script.read_text(encoding='utf-8'):
            raise RuntimeError(f'{relative} falhou na validação estrutural.')


def assert_within_project(path: Path) -> Path:
    resolved = path.resolve()
    root = ROOT.resolve()
    if resolved == root or root not in resolved.parents:
        raise RuntimeError(f'Caminho de build fora do projeto: {resolved}')
    return resolved


def assert_prerequisites() -> None:
    if sys.version_info[:2] != (3, 11) or struct.calcsize('P') * 8 != 32 or sysconfig.get_platform() != 'win32':
        raise RuntimeError('O build exige exatamente CPython 3.11 para Windows 32-bit (win32).')
    required = [
        ENTRYPOINT, ROOT / 'requirements.txt', GREENLET_WHEEL, CRYPTO_WHEEL,
        *(source for source, _ in DATA_FILES),
        *(source for source, _ in NETWORK_LAUNCHER_FILES),
    ]
    missing = [str(path) for path in required if not path.exists()]
    if missing:
        raise FileNotFoundError('Arquivos obrigatórios ausentes:\n- ' + '\n- '.join(missing))
    wheels = ((GREENLET_WHEEL, GREENLET_WHEEL_SHA256, 'greenlet'),
              (CRYPTO_WHEEL, CRYPTO_WHEEL_SHA256, 'PyCryptodome'))
    for wheel, expected_hash, label in wheels:
        wheel_hash = hashlib.sha256(wheel.read_bytes()).hexdigest()
        if wheel_hash != expected_hash:
            raise RuntimeError(f'O wheel local do {label} falhou na verificação SHA-256.')
    from Crypto.Cipher import AES
    import Crypto
    import greenlet
    import pyodbc
    import sqlalchemy
    import pymupdf
    if Crypto.__version__ != '3.23.0' or AES.MODE_GCM != 11:
        raise RuntimeError('PyCryptodome/AES-GCM incompatível com o build.')
    if greenlet.__version__ != '2.0.2':
        raise RuntimeError(f'greenlet incompatível: esperado 2.0.2, encontrado {greenlet.__version__}.')
    if not str(greenlet._greenlet.__file__).lower().endswith('.pyd'):
        raise RuntimeError('A extensão binária win32 do greenlet não está carregada.')
    if not str(pyodbc.__file__).lower().endswith('.pyd'):
        raise RuntimeError('A extensão binária win32 do pyodbc não está carregada.')
    if not sqlalchemy.__version__.startswith('1.4.'):
        raise RuntimeError(f'SQLAlchemy incompatível com o build: {sqlalchemy.__version__}.')
    if not hasattr(pymupdf.Document, 'bake'):
        raise RuntimeError('A versão instalada do PyMuPDF não oferece Document.bake().')
    frontend_bundle_files()
    lifecycle_js = ROOT / 'src' / 'static' / 'js' / 'lifecycle.js'
    source = lifecycle_js.read_text(encoding='utf-8')
    if 'window.shutdownServer' not in source:
        raise RuntimeError('lifecycle.js não exporta window.shutdownServer.')
    node = shutil.which('node')
    if node:
        scripts = [
            *(ROOT / 'src' / 'static' / 'js').rglob('*.js'),
            *(FRONTEND_DIST / 'js').rglob('*.js'),
        ]
        for script in sorted(scripts):
            checked = subprocess.run([node, '--check', str(script)], check=False)
            if checked.returncode != 0:
                raise RuntimeError(f'{script.name} contém erro de sintaxe.')
    else:
        validate_script_markers()

    powershell = shutil.which('powershell') or shutil.which('powershell.exe')
    if powershell:
        launcher = ROOT / 'launcher_network.ps1'
        launcher_arg = str(launcher).replace("'", "''")
        syntax_command = (
            '$errors=$null; '
            '[System.Management.Automation.Language.Parser]::ParseFile('
            f"'{launcher_arg}', [ref]$null, [ref]$errors) | Out-Null; "
            'if($errors.Count){'
            '$errors | ForEach-Object { Write-Error $_ }; exit 1}'
        )
        syntax_check = subprocess.run(
            [
                powershell, '-NoLogo', '-NoProfile', '-NonInteractive',
                '-Command', syntax_command,
            ],
            check=False,
        )
        if syntax_check.returncode != 0:
            raise RuntimeError('launcher_network.ps1 contém erro de sintaxe.')


def build_arguments(dist_root: Path, run_root: Path) -> list[str]:
    args = [
        str(ENTRYPOINT), '--onedir', '--noconsole', '--clean', '--noconfirm', '--noupx',
        '--python-option=O', f'--name={APP_NAME}', f'--distpath={dist_root}',
        f'--workpath={run_root / "work"}', f'--specpath={run_root / "spec"}',
        f'--icon={ROOT / "src" / "static" / "icon.ico"}',
        f'--version-file={run_root / VERSION_FILE_NAME}',
        '--copy-metadata=flask', '--copy-metadata=flask-sqlalchemy',
        '--copy-metadata=flask-login', '--copy-metadata=flask-wtf',
        '--copy-metadata=waitress',
    ]
    for source, destination in DATA_FILES:
        args.append(f'--add-data={source};{destination}')
    for module in HIDDEN_IMPORTS:
        args.append(f'--hidden-import={module}')
    for module in EXCLUDES:
        args.append(f'--exclude-module={module}')
    return args


def validate_distribution(app_dir: Path) -> tuple[int, int]:
    executable = app_dir / f'{APP_NAME}.exe'
    required = (
        executable,
        app_dir / 'build_manifest.json',
        app_dir / 'Iniciar_Sistema_Rede.bat',
        app_dir / 'Iniciar_Sistema_Copia_Manual.bat',
        app_dir / 'launcher_network.ps1',
        app_dir / 'LEIA-ME_ACESSO_REDE.txt',
        app_dir / '_internal' / 'src' / 'templates',
        app_dir / '_internal' / 'src' / 'static' / 'js' / 'lifecycle.js',
        app_dir / '_internal' / 'src' / 'static' / 'js' / 'app-shell.js',
        app_dir / '_internal' / 'src' / 'static' / 'css' / 'app-shell.css',
        app_dir / '_internal' / 'src' / 'static' / 'js' / 'sync-status.js',
        app_dir / '_internal' / 'src' / 'static' / 'css' / 'sync-status.css',
        app_dir / '_internal' / 'src' / 'static' / 'vendor' / 'bootstrap' / 'bootstrap.min.css',
        app_dir / '_internal' / 'src' / 'static' / 'vendor' / 'bootstrap' / 'bootstrap.bundle.min.js',
        app_dir / '_internal' / 'src' / 'static' / 'js' / 'pages' / 'agenda.js',
        app_dir / '_internal' / 'src' / 'static' / 'js' / 'pages' / 'patient-new.js',
        app_dir / '_internal' / 'src' / 'static' / 'css' / 'pages' / 'patient-new.css',
        app_dir / '_internal' / 'src' / 'static' / 'css' / 'pages' / 'patient-view.css',
        app_dir / '_internal' / 'src' / 'static' / 'js' / 'pages' / 'patient-view.js',
        app_dir / '_internal' / 'src' / 'static' / 'css' / 'pages' / 'procedures.css',
        app_dir / '_internal' / 'src' / 'static' / 'js' / 'pages' / 'procedures.js',
        app_dir / '_internal' / 'src' / 'static' / 'Internacao.pdf',
        app_dir / '_internal' / 'src' / 'static' / 'REQUISIÇÃO HEMOCOMPONENTE.pdf',
        app_dir / '_internal' / 'src' / 'static' / 'icon-map.json',
        *(app_dir / '_internal' / 'src' / 'static' / path for path in frontend_bundle_files()),
    )
    missing = [str(path) for path in required if not path.exists()]
    if missing:
        raise RuntimeError('Distribuição incompleta:\n- ' + '\n- '.join(missing))

    forbidden = ('pandas', 'numpy', 'sqlalchemy/testing', 'static/pdfs/gerados')
    normalized_paths = [str(path.relative_to(app_dir)).replace('\\', '/').lower()
                        for path in app_dir.rglob('*')]
    found = [name for name in forbidden if any(name in path for path in normalized_paths)]
    if found:
        raise RuntimeError('Módulos/dados proibidos no build: ' + ', '.join(found))

    with tempfile.TemporaryDirectory(prefix='patient-registration-self-check-') as data_dir:
        environment = os.environ.copy()
        environment['PATIENT_REGISTRATION_NO_DIALOG'] = '1'
        try:
            completed = subprocess.run(
                [str(executable), '--self-check', '--no-browser', '--data-dir', data_dir],
                timeout=90, check=False, env=environment,
            )
        except subprocess.TimeoutExpired as exc:
            log_path = Path(data_dir) / 'logs' / 'patient-registration.log'
            detail = log_path.read_text(encoding='utf-8', errors='replace') if log_path.exists() else 'sem log'
            raise RuntimeError(f'Autoverificação excedeu o tempo limite:\n{detail[-4000:]}') from exc
        if completed.returncode != 0:
            log_path = Path(data_dir) / 'logs' / 'patient-registration.log'
            detail = log_path.read_text(encoding='utf-8', errors='replace') if log_path.exists() else 'sem log'
            raise RuntimeError(f'Autoverificação do executável falhou ({completed.returncode}):\n{detail[-4000:]}')
        log_path = Path(data_dir) / 'logs' / 'patient-registration.log'
        if log_path.exists():
            for line in log_path.read_text(encoding='utf-8', errors='replace').splitlines():
                if 'otimização do Python' in line:
                    print(f'[INFO] EXE: {line.rsplit(" - ", 1)[-1]}')

    powershell = shutil.which('powershell') or shutil.which('powershell.exe')
    if powershell:
        with tempfile.TemporaryDirectory(prefix='patient-registration-launcher-') as launcher_dir:
            launcher_root = Path(launcher_dir)
            completed = subprocess.run(
                [
                    powershell, '-NoLogo', '-NoProfile', '-NonInteractive',
                    '-ExecutionPolicy', 'Bypass', '-File',
                    str(app_dir / 'launcher_network.ps1'),
                    '-SourceRoot', str(app_dir),
                    '-LocalProductRoot', str(launcher_root / 'local'),
                    '-SharedDataRoot', str(launcher_root / 'shared'),
                    '-PrepareOnly',
                ],
                timeout=90,
                check=False,
            )
            if completed.returncode != 0:
                raise RuntimeError(
                    'Autoverificação do launcher de rede falhou '
                    f'({completed.returncode}).'
                )

    files = [path for path in app_dir.rglob('*') if path.is_file()]
    return len(files), sum(path.stat().st_size for path in files)


def write_build_manifest(app_dir: Path) -> Path:
    executable = app_dir / f'{APP_NAME}.exe'
    payload = {
        'application': APP_NAME,
        'version': BUILD_VERSION,
        'architecture': 'win32',
        'python': '.'.join(map(str, sys.version_info[:3])),
        'executable_sha256': hashlib.sha256(executable.read_bytes()).hexdigest(),
        'generated_at': datetime.utcnow().isoformat() + 'Z',
    }
    path = app_dir / 'build_manifest.json'
    path.write_text(
        json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2) + '\n',
        encoding='utf-8',
    )
    return path


def copy_network_launcher_files(app_dir: Path) -> None:
    for source, destination in NETWORK_LAUNCHER_FILES:
        shutil.copy2(source, app_dir / destination)

def write_version_file(run_root: Path, version: str = BUILD_VERSION) -> Path:
    """Recurso de versão do Windows (aba Detalhes das propriedades do EXE)."""
    numbers = tuple(int(part) for part in version.split('.')) + (0,)
    strings = {
        'FileDescription': 'Sistema de Solicitação de Cirurgia',
        'FileVersion': version,
        'InternalName': APP_NAME,
        'OriginalFilename': f'{APP_NAME}.exe',
        'ProductName': 'Sistema de Solicitação de Cirurgia',
        'ProductVersion': version,
    }
    entries = ', '.join(f'StringStruct({key!r}, {value!r})' for key, value in strings.items())
    path = run_root / VERSION_FILE_NAME
    path.write_text(
        f'VSVersionInfo(ffi=FixedFileInfo(filevers={numbers}, prodvers={numbers}, '
        'mask=0x3f, flags=0x0, OS=0x40004, fileType=0x1, subtype=0x0, date=(0, 0)), '
        f"kids=[StringFileInfo([StringTable('041604B0', [{entries}])]), "
        "VarFileInfo([VarStruct('Translation', [1046, 1200])])])\n",
        encoding='utf-8',
    )
    return path


def prune_old_runs(runs_root: Path, keep: int = KEEP_BUILD_RUNS) -> None:
    """Remove pastas de trabalho de builds antigos (apenas as criadas por este script)."""
    if not runs_root.is_dir():
        return
    runs = sorted(
        path for path in runs_root.iterdir()
        if path.is_dir() and not path.is_symlink() and RUN_STAMP_PATTERN.fullmatch(path.name)
    )
    for old in runs[:max(len(runs) - keep, 0)]:
        shutil.rmtree(old, ignore_errors=True)


def find_user_data(output: Path) -> list[str]:
    """Itens na raiz da distribuição que podem conter dados de pacientes ou configuração."""
    if not output.is_dir():
        return []
    return sorted(
        child.name for child in output.iterdir()
        if child.name.lower() in USER_DATA_ENTRIES
        or (child.is_file() and child.suffix.lower() in USER_DATA_SUFFIXES)
    )


def prepare_output(dist_root: Path, fallback_root: Path) -> Path:
    """Escolhe a pasta de saída sem apagar uma distribuição que contenha dados."""
    output = dist_root / APP_NAME
    if not output.exists():
        return dist_root
    user_data = find_user_data(output)
    if user_data:
        print(f'[AVISO] A distribuição anterior contém dados e NÃO será apagada: {output}')
        print(f'[AVISO] Itens preservados: {", ".join(user_data)}')
    else:
        try:
            shutil.rmtree(output)
            return dist_root
        except OSError as exc:
            print(f'[AVISO] Distribuição anterior está em uso ({exc}).')
    print(f'[AVISO] O novo build será criado em: {fallback_root}')
    return fallback_root


def main() -> int:
    assert_prerequisites()
    run_stamp = datetime.now().strftime('%Y%m%d_%H%M%S_%f')
    run_root = assert_within_project(BUILD_ROOT / 'runs' / run_stamp)
    run_root.mkdir(parents=True, exist_ok=True)
    prune_old_runs(run_root.parent)
    write_version_file(run_root)
    dist_root = assert_within_project(prepare_output(
        assert_within_project(DIST_ROOT),
        assert_within_project(ROOT / 'dist' / f'Sistema32bits_novo_{run_stamp}'),
    ))
    output = assert_within_project(dist_root / APP_NAME)

    print(f'Build {APP_NAME}: Python {sys.version.split()[0]} ({struct.calcsize("P") * 8}-bit)')
    PyInstaller.__main__.run(build_arguments(dist_root, run_root))
    write_build_manifest(output)
    copy_network_launcher_files(output)
    files, size = validate_distribution(output)
    LAST_BUILD_FILE.parent.mkdir(parents=True, exist_ok=True)
    LAST_BUILD_FILE.write_text(str(output / (APP_NAME + '.exe')) + '\n', encoding='utf-8')
    print(f'[OK] Build validado: {files} arquivos, {size / 1024 / 1024:.2f} MiB')
    print(f'Baseline: {BASELINE_FILES} arquivos, {BASELINE_BYTES / 1024 / 1024:.2f} MiB')
    print(f'Redução: {BASELINE_FILES - files} arquivos, {(BASELINE_BYTES - size) / 1024 / 1024:.2f} MiB')
    print(f'Executável: {output / (APP_NAME + ".exe")}')
    return 0


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f'[ERRO] Build não concluído: {exc}')
        raise SystemExit(1)
