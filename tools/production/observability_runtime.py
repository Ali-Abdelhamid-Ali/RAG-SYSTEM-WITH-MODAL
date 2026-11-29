#!/usr/bin/env python3
"""Prepare bounded monitoring storage and opt in using the LAST Compose overlay.

Requires Linux/root for loop mounts and log ACLs. No remote calls, package
installation, registry pulls, secret output, or removal of persistent data.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import stat
import subprocess
import sys
import time

APPS = ('api', 'dispatcher', 'raven-inbox', 'library-worker', 'gateway')
MONITORS = ('prometheus', 'grafana', 'loki', 'tempo', 'otel-collector', 'alloy',
            'mysqld-exporter', 'redis-exporter', 'replay-exporter')
UID = 10001


def validate_metrics_workers(services: dict) -> None:
    """Validate the effective overlay, without limiting application capacity."""
    for name, service in services.items():
        command = service.get('command') or []
        if isinstance(command, str):
            command = shlex.split(command)
        workers = 1
        for index, argument in enumerate(command):
            if argument == '--workers':
                workers = int(command[index + 1])
            elif argument.startswith('--workers='):
                workers = int(argument.partition('=')[2])
        if workers <= 1:
            continue
        environment = service.get('environment') or {}
        directory = environment.get('RAG_METRICS_MULTIPROC_DIR')
        standard = environment.get('PROMETHEUS_MULTIPROC_DIR')
        if not directory or not Path(directory).is_absolute() or directory != standard:
            raise RuntimeError(f'{name}: multiple workers require matching RAG_METRICS_MULTIPROC_DIR and PROMETHEUS_MULTIPROC_DIR before Python starts; otherwise exporters contend on port 9108')


def run(args: list[str], *, data: str | None = None) -> str:
    """Capture all diagnostics: Docker config and database errors may hold secrets."""
    result = subprocess.run(args, input=data, text=True, capture_output=True, check=False)
    if result.returncode:
        raise RuntimeError(f'command failed: {Path(args[0]).name} (exit {result.returncode}); diagnostics withheld')
    return result.stdout


def private_file(path: Path, value: str | None = None) -> str:
    """Exclusive creation, stable value on rerun; never follow a symlink."""
    if not path.exists() and not path.is_symlink():
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, 'w') as stream:
            stream.write(value if value is not None else secrets.token_hex(32))
        os.chown(path, UID, UID)
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600 or info.st_uid != UID:
        raise RuntimeError('secret must be a regular 0600 file owned by UID 10001')
    saved = path.read_text().strip()
    if value is not None and saved != value.strip():
        raise RuntimeError('credential changed; restore matching monitoring secret or rotate explicitly')
    return saved


def bounded_filesystem(root: Path, name: str, mib: int) -> None:
    """Never format an existing image. Keep underlying mountpoints inaccessible."""
    image = root / 'disks' / f'{name}.ext4'
    target = root / 'data' / name
    if image.is_symlink() or target.is_symlink():
        raise RuntimeError('storage symlink refused')
    if not image.exists():
        # Reserve capacity now so a later log burst cannot consume the host disk.
        if shutil.disk_usage(root).free < (mib + 5120) * 1024 * 1024:
            raise RuntimeError('need storage budget plus 5 GiB free host reserve')
        fd = os.open(image, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.close(fd)
        run(['fallocate', '-l', f'{mib}M', str(image)])
        run(['mkfs.ext4', '-q', '-m', '0', str(image)])
    if image.stat().st_size != mib * 1024 * 1024:
        raise RuntimeError('storage image size differs from storage.json')
    target.mkdir(exist_ok=True, mode=0o000)
    mounted = subprocess.run(['mountpoint', '-q', str(target)], check=False).returncode == 0
    if not mounted:
        target.chmod(0o000)
        run(['mount', '-o', 'loop,nodev,nosuid,noexec', str(image), str(target)])
    source = run(['findmnt', '-n', '-o', 'SOURCE', '--mountpoint', str(target)]).strip()
    backing = run(['losetup', '-j', str(image)])
    if not any(line.startswith(source + ':') for line in backing.splitlines()):
        raise RuntimeError('mount does not belong to the expected storage image')
    os.chown(target, UID, UID)
    target.chmod(0o700)


def log_acl(logs: Path) -> None:
    """Only Docker's log tree; no socket, Docker configuration or host-wide ACL."""
    if logs != Path('/var/lib/docker/containers') or logs.is_symlink() or not logs.is_dir():
        raise RuntimeError('expected /var/lib/docker/containers with json-file logging')
    # Default ACLs allow rotated logs to inherit read access. Reapply after up
    # because Docker may restrict inherited masks when it creates a container.
    for directory, _, files in os.walk(logs, followlinks=False):
        path = Path(directory)
        if path.is_symlink():
            raise RuntimeError('log directory symlink refused')
        run(['setfacl', '-m', f'u:{UID}:rx,d:u:{UID}:rx', str(path)])
        for name in files:
            if name.endswith('-json.log'):
                file = path / name
                if file.is_symlink():
                    raise RuntimeError('log file symlink refused')
                run(['setfacl', '-m', f'u:{UID}:r', str(file)])


def require_backup(path: Path) -> None:
    """The coordinator takes this with the existing backup.sh before up/rollback."""
    manifest = path / 'manifest.json'
    if manifest.is_symlink() or not manifest.is_file() or time.time() - manifest.stat().st_mtime > 86400:
        raise RuntimeError('set RAG_OBSERVABILITY_BACKUP to a completed backup younger than 24h')
    if path.name.endswith('.partial') or not (path / 'SHA256SUMS').is_file():
        raise RuntimeError('completed backup and SHA256SUMS required')
    # Checksums contain relative paths, so verification must run inside backup.
    result = subprocess.run(['sha256sum', '--check', '--status', 'SHA256SUMS'], cwd=path,
                            capture_output=True, check=False)
    if result.returncode:
        raise RuntimeError('backup checksum verification failed')


def env_file_value(path: Path, name: str) -> str:
    """One non-secret value from a KEY=VALUE env file; the file is never printed."""
    for line in path.read_text().splitlines():
        if line.startswith(name + '='):
            return line[len(name) + 1:].strip().strip('"').strip("'")
    return ''


class Runtime:
    def __init__(self) -> None:
        self.repo = Path(__file__).resolve().parents[2]
        self.base = Path(os.getenv('RAG_COMPOSE_FILE', str(self.repo / 'infrastructure/production/compose.yml'))).resolve()
        self.config_dir = self.base.parent / 'observability'
        self.root = Path(os.getenv('RAG_OBSERVABILITY_DIR', '/opt/rag-assistant/observability'))
        if not self.root.is_absolute() or self.root.is_symlink() or self.root.resolve().is_relative_to(self.repo):
            raise RuntimeError('monitoring data/secrets must be an absolute directory outside the checkout')
        self.prefix = ['docker', 'compose', '--project-name', 'rag-assistant',
                       '--project-directory', str(self.base.parent)]
        env = os.getenv('RAG_ENV_FILE', '/opt/rag-assistant/config/.env.production')
        if env:
            self.prefix += ['--env-file', env]
        release = Path(os.getenv('RAG_RELEASE_ENV', str(self.base.parent / 'release.env')))
        if release.is_file():
            self.prefix += ['--env-file', str(release)]
        self.prefix += ['-f', str(self.base)]
        self.overlay = ['-f', str(self.config_dir / 'compose.observability.yml')]
        os.environ['RAG_OBSERVABILITY_DIR'] = str(self.root)

    def compose(self, *args: str, overlay: bool = True, data: str | None = None) -> str:
        return run(self.prefix + (self.overlay if overlay else []) + list(args), data=data)

    def prepare(self) -> None:
        require_backup(Path(os.getenv('RAG_OBSERVABILITY_BACKUP', '/nonexistent')))
        config = json.loads(self.compose('config', '--format', 'json', overlay=False))
        effective = json.loads(self.compose('config', '--format', 'json'))
        validate_metrics_workers(effective['services'])
        if any(config['services'][s].get('logging', {}).get('driver') != 'json-file' for s in APPS):
            raise RuntimeError('application services must use json-file logging')
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.root.chmod(0o700)
        for name in ('secrets', 'disks', 'data'):
            directory = self.root / name
            if directory.is_symlink():
                raise RuntimeError('runtime directory symlink refused')
            directory.mkdir(exist_ok=True, mode=0o700)
        storage = json.loads((self.config_dir / 'storage.json').read_text())
        for name, mib in storage['filesystems_mib'].items():
            bounded_filesystem(self.root, name, mib)
        private_file(self.root / 'secrets/metrics.token')
        private_file(self.root / 'secrets/grafana.password')
        password = private_file(self.root / 'secrets/mysqld.password')
        if not re.fullmatch('[0-9a-f]{64}', password):
            raise RuntimeError('invalid exporter password')
        private_file(self.root / 'secrets/mysqld.cnf', f'[client]\nuser=rag_observer\npassword={password}\n')
        qdrant = config['services']['qdrant']['environment'].get('QDRANT__SERVICE__API_KEY', '')
        if not qdrant or '\n' in qdrant:
            raise RuntimeError('Qdrant API key required')
        private_file(self.root / 'secrets/qdrant.token', qdrant)
        ca = self.internal_ca_path(config).read_text()
        private_file(self.root / 'secrets/internal-ca.crt', ca)
        log_acl(Path('/var/lib/docker/containers'))
        self.compose('config', '--quiet')
        print('observability prepare: PASS')

    def internal_ca_path(self, config: dict) -> Path:
        # Top-level secrets appear only when a selected service uses them; internal_ca belongs to the
        # init-profile keys service, so the default config render can omit it (2026-11-29, production).
        secret = (config.get('secrets') or {}).get('internal_ca')
        if secret and secret.get('file'):
            return Path(secret['file'])
        secrets_dir = env_file_value(Path(os.getenv('RAG_ENV_FILE', '/opt/rag-assistant/config/.env.production')), 'RAG_SECRETS_DIR')
        if not secrets_dir or not Path(secrets_dir).is_absolute():
            raise RuntimeError('RAG_SECRETS_DIR must be an absolute path in the env file')
        return Path(secrets_dir) / 'files' / 'internal-ca.crt'

    def provision_mysql(self) -> None:
        password = private_file(self.root / 'secrets/mysqld.password')
        if not re.fullmatch('[0-9a-f]{64}', password):
            raise RuntimeError('invalid exporter password')
        sql = (f"CREATE USER IF NOT EXISTS 'rag_observer'@'%' IDENTIFIED BY '{password}' WITH MAX_USER_CONNECTIONS 3;\n"
               f"ALTER USER 'rag_observer'@'%' IDENTIFIED BY '{password}';\n"
               "GRANT PROCESS, REPLICATION CLIENT, SELECT ON *.* TO 'rag_observer'@'%';\n")
        self.compose('exec', '-T', '--user', '0', 'mariadb-rag', 'sh', '-ec',
                     'export MYSQL_PWD="$(cat /run/secrets/mariadb_root_password)"; exec mariadb --user=root',
                     overlay=False, data=sql)

    def check(self) -> None:
        # No output from the probe except fixed PASS/FAIL labels.
        result = self.compose('exec', '-T', 'api', 'python', '/run/observability/probe.py')
        print(result, end='')
        print('observability health: PASS')

    def up(self) -> None:
        require_backup(Path(os.getenv('RAG_OBSERVABILITY_BACKUP', '/nonexistent')))
        self.prepare()
        self.provision_mysql()
        self.compose('up', '-d', '--no-deps', '--pull', 'never', *MONITORS)
        self.compose('up', '-d', '--no-deps', '--pull', 'never', *APPS)
        log_acl(Path('/var/lib/docker/containers'))
        for attempt in range(30):
            try:
                self.check()
                break
            except RuntimeError:
                if attempt == 29:
                    raise
                time.sleep(2)
        port = json.loads(self.compose('config', '--format', 'json'))['services']['grafana']['ports'][0]['published']
        print(f'Human step (not executed): tailscale serve --bg --https=3000 http://127.0.0.1:{port}')

    def rollback(self) -> None:
        require_backup(Path(os.getenv('RAG_OBSERVABILITY_BACKUP', '/nonexistent')))
        # Explicit environment wins over app.env; rollback always restores opt-out.
        os.environ.update(RAG_METRICS_ENABLED='false', RAG_OTEL_EXPORT='off')
        self.compose('up', '-d', '--no-deps', '--pull', 'never', *APPS, overlay=False)
        self.compose('stop', *MONITORS)
        self.compose('rm', '-f', *MONITORS)
        print('observability rollback: PASS (volumes, disks, credentials retained)')
        print('Human step: tailscale serve --https=3000 off')


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('prepare', 'up', 'check', 'rollback'))
    args = parser.parse_args()
    if sys.platform != 'linux' or os.geteuid() != 0:
        print('observability: FAIL (run on Linux as root; see RUNBOOK Observability)', file=sys.stderr)
        return 1
    try:
        runtime = Runtime()
        getattr(runtime, args.action)()
    except RuntimeError as error:
        print(f'observability: FAIL ({error})', file=sys.stderr)
        return 1
    except (OSError, ValueError, KeyError):
        # Exceptions can contain secret file contents; print no exception text.
        print('observability: FAIL (preflight/operation refused; see RUNBOOK Observability)', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
