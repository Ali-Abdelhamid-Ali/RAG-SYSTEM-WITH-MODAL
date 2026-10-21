"""Source closure failures surface before an operator builds an image."""
from pathlib import Path

import pytest

from tools.release.image_imports import ENTRYPOINTS, copy_set, image_entrypoint, import_closure, missing_imports

ROOT = Path(__file__).resolve().parents[3]


@pytest.mark.parametrize('role', ENTRYPOINTS)
def test_image_entrypoint_import_closure_is_copied(role):
    assert image_entrypoint(ROOT, role) == ENTRYPOINTS[role]
    assert missing_imports(ROOT, role) == []


def test_transitive_relative_and_function_imports_and_package_initializers(tmp_path):
    package = tmp_path / 'pkg'
    package.mkdir()
    (package / '__init__.py').write_text('from . import startup\n')
    (package / 'startup.py').write_text('')
    (package / 'entry.py').write_text('def later():\n from .missing_at_build import helper\n')
    (package / 'missing_at_build.py').write_text('helper = 1\n')
    assert import_closure(tmp_path, 'pkg.entry') == {'pkg/__init__.py', 'pkg/startup.py', 'pkg/entry.py', 'pkg/missing_at_build.py'}
    (tmp_path / 'Dockerfile').write_text('COPY pkg/entry.py /app/pkg/entry.py\n')
    assert import_closure(tmp_path, 'pkg.entry') - copy_set(tmp_path, 'Dockerfile').keys() == {'pkg/__init__.py', 'pkg/startup.py', 'pkg/missing_at_build.py'}


def test_dockerignore_can_remove_a_transitively_required_module(tmp_path):
    (tmp_path / 'entry.py').write_text('import support\n')
    (tmp_path / 'support.py').write_text('')
    (tmp_path / 'Dockerfile').write_text('COPY *.py /app/\n')
    (tmp_path / 'Dockerfile.dockerignore').write_text('support.py\n')
    assert import_closure(tmp_path, 'entry') - copy_set(tmp_path, 'Dockerfile').keys() == {'support.py'}


def test_signing_pin_matches_vendored_sdk_metadata_and_release_reference():
    import hashlib
    import tomllib
    import zipfile
    from email.parser import BytesParser

    from packaging.requirements import Requirement

    from tools.release.export_app_repo import SDK, SDK_SHA256

    for filename in ('requirements-api.txt', 'requirements-chat.txt', 'requirements-test.txt'):
        assert 'http-message-signatures==2.0.1' in (ROOT / filename).read_text().splitlines()
    for filename in ('bridge/pyproject.toml', 'scr/shared/pyproject.toml'):
        project = tomllib.loads((ROOT / filename).read_text())['project']
        assert 'http-message-signatures==2.0.1' in project['dependencies']
    wheel = ROOT / 'bridge/vendor' / SDK
    assert hashlib.sha256(wheel.read_bytes()).hexdigest() == SDK_SHA256
    with zipfile.ZipFile(wheel) as archive:
        metadata = BytesParser().parsebytes(archive.read(next(n for n in archive.namelist() if n.endswith('/METADATA'))))
        dependency = next(Requirement(value) for value in metadata.get_all('Requires-Dist') if Requirement(value).name == 'http-message-signatures')
        assert str(dependency.specifier) == '==2.0.1'
        assert metadata['Version'] == '0.2.1'


@pytest.mark.parametrize('dockerfile', [
    'infrastructure/images/api.Dockerfile',
    'infrastructure/raven_isolated/api.Dockerfile',
    'scr/gpu_modal/gateway/Dockerfile',
])
def test_canonical_db_package_survives_git_archive_and_dockerignore(tmp_path, dockerfile):
    import io
    import subprocess
    import tarfile

    # Release builds use Git archive, not the host's case-insensitive checkout.
    # Overlay only candidate Dockerfiles/ignore files so this runs pre-commit too.
    archive = subprocess.check_output(['git', 'archive', 'HEAD'], cwd=ROOT)
    with tarfile.open(fileobj=io.BytesIO(archive)) as stream:
        stream.extractall(tmp_path, filter='data')
    for name in (dockerfile, dockerfile + '.dockerignore', '.dockerignore'):
        if (ROOT / name).exists():
            (tmp_path / name).write_bytes((ROOT / name).read_bytes())
    copied = copy_set(tmp_path, dockerfile)
    assert copied['scr/DB/config.py'] == 'scr/DB/config.py'
    assert 'scr/db/config.py' not in copied
    if 'api.' in dockerfile:
        assert copied['alembic/env.py'] == 'alembic/env.py'
    # Root without DAC_OVERRIDE must traverse imported packages. Restrict the
    # permission normalization to already reviewed code COPY destinations.
    recipe = (tmp_path / dockerfile).read_text()
    assert 'RUN chmod -R a+rX /app /opt/rag\nUSER 10001' in recipe
