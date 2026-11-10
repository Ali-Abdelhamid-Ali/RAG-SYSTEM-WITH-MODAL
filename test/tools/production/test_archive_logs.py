"""tools/production/archive_logs.sh (2026-11-10; RUNBOOK.md §13).

A container recreate deleted its json-file log; the 2026-11-10 server burst
lost its dispatcher logs that way.  The script archives ``dc logs`` hourly,
never below the disk floor, and deletes only its own old archives.
"""
from __future__ import annotations

import gzip
import os
import subprocess
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[3]
_SCRIPT = _ROOT / "tools/production/archive_logs.sh"


def _env(tmp_path: Path, *, df_free: str = "200G") -> dict[str, str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    # A fake ``docker compose ... logs`` and a fake ``df``.
    (bin_dir / "docker").write_text('#!/bin/sh\necho "dispatcher-1  | {\\"event\\": \\"stage_end\\"}"\n')
    (bin_dir / "df").write_text(
        "#!/bin/sh\necho 'Filesystem 1G-blocks Used Available Use% Mounted'\n"
        f"echo '/dev/sda1 387G 148G {df_free} 39% /'\n"
    )
    for tool in ("docker", "df"):
        (bin_dir / tool).chmod(0o755)
    compose = tmp_path / "release/infrastructure/production/compose.yml"
    compose.parent.mkdir(parents=True, exist_ok=True)
    compose.write_text("services: {}\n")
    return {
        **os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "RAG_ROOT": str(tmp_path),
        "RAG_COMPOSE_FILE": str(compose), "RAG_ENV_FILE": "", "RAG_LOG_DIR": str(tmp_path / "logs"),
    }


def test_it_writes_a_private_gzip_archive_of_the_logs(tmp_path: Path) -> None:
    done = subprocess.run(["bash", str(_SCRIPT)], env=_env(tmp_path), capture_output=True, text=True, check=True)
    archive = Path(done.stdout.strip())
    assert archive.parent == tmp_path / "logs" and archive.name.endswith(".log.gz")
    assert (archive.stat().st_mode & 0o777) == 0o600
    assert "stage_end" in gzip.open(archive, "rt").read()


def test_it_refuses_under_the_disk_floor_and_writes_nothing(tmp_path: Path) -> None:
    done = subprocess.run(["bash", str(_SCRIPT), "--min-free-gib", "50"], env=_env(tmp_path, df_free="40G"),
                          capture_output=True, text=True)
    assert done.returncode == 1 and "floor" in done.stderr
    assert not list((tmp_path / "logs").glob("*.log.gz"))


def test_retention_deletes_only_its_own_old_archives(tmp_path: Path) -> None:
    logs = tmp_path / "logs"
    logs.mkdir()
    old, other = logs / "20260101T000000Z.log.gz", logs / "keep-me.txt"
    for path in (old, other):
        path.write_bytes(b"x")
        os.utime(path, (1_600_000_000, 1_600_000_000))
    subprocess.run(["bash", str(_SCRIPT), "--keep-days", "30"], env=_env(tmp_path), check=True, capture_output=True)
    assert not old.exists() and other.exists()


def test_usage_errors_exit_2(tmp_path: Path) -> None:
    env = _env(tmp_path)
    for args in (["--since", "forever"], ["--keep-days", "0"], ["--bogus"]):
        assert subprocess.run(["bash", str(_SCRIPT), *args], env=env, capture_output=True).returncode == 2
