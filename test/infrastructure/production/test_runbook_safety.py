"""Keep the documented operator path safe without executing a server command."""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

_ROOT = Path(__file__).parents[3]
_TEXT = (_ROOT / "infrastructure/production/RUNBOOK.md").read_text(encoding="utf-8")


def _section(start: str, end: str) -> str:
    return _TEXT.split(start, 1)[1].split(end, 1)[0]


def _commands(text: str) -> str:
    blocks = re.findall(r"^[ \t]*```bash\n(.*?)^[ \t]*```", text, re.MULTILINE | re.DOTALL)
    # Inline commands are operator instructions too; prose can name forbidden
    # commands to explain a refusal, so only fenced blocks are linted globally.
    return "\n".join(blocks).replace("\\\n", " ")


def _unsafe_commands(text: str) -> list[str]:
    commands = _commands(text)
    patterns = {
        "unloaded Alpine digest": r"docker\s+run\b[^\n]*\balpine(?::[^\s@]+)?@sha256:",
        "whole firewall restore": r"\biptables-restore\b",
        "server registry pull": r"\bdocker\s+compose\b[^\n]*\bpull\b|\bdc\s+pull\b",
        "production project alias": r"\bdocker\s+compose\b[^\n]*(?:\s-p\s|--project-name[ =])(?!(?:rag-assistant)(?:\s|$))\S+",
    }
    return [name for name, pattern in patterns.items() if re.search(pattern, commands)]


def test_runbook_has_no_dangerous_executable_shortcuts() -> None:
    assert not _unsafe_commands(_TEXT)


@pytest.mark.parametrize("command", [
    "docker run --rm alpine@sha256:bad true",
    "docker run --rm \\\n      alpine:3.20@sha256:bad true",
    "iptables-restore < baseline.rules",
    "docker compose -f compose.yml pull",
    "docker compose -p restore -f /opt/rag-assistant/current/infrastructure/production/compose.yml up -d",
])
def test_command_guard_catches_the_audited_regressions(command: str) -> None:
    assert _unsafe_commands(f"```bash\n{command}\n```\n")


def test_the_library_gate_is_defined_before_first_use() -> None:
    setup = _section("### 2.1 ", "### 2.2 ")
    assert "library_gate_ready() {" in setup
    assert "--pull never" in setup
    startup = _section("### 2.7 ", "## 3. ")
    assert startup.index("dc up -d gateway") < startup.index("§3.0–§3.2") < startup.index("library_gate_ready && dc up -d")


def test_one_shots_report_their_real_exit_status() -> None:
    commands = _commands(_TEXT)
    assert not re.search(r"\bdc(?: --profile init)? up[^\n#]*(?:keys-init|originals-init|qdrant-init)", commands)
    for service in ("keys-init", "originals-init"):
        assert f"dc --profile init run --rm {service}" in commands
    assert "dc run --rm qdrant-init" in commands


def test_upgrade_closes_the_backup_to_migration_write_window() -> None:
    upgrade = _section("## 4. ", "## 5. ")
    markers = ["install_release.sh", "dc stop api dispatcher library-worker", "backup.sh --stop-writers --label pre-upgrade",
               'dcr "$R" --profile migrate run --rm migrate', 'install_release.sh" "$R" --activate',
               "unset -f dc; source ~/.bashrc", "library_gate_ready && dc up -d"]
    positions = [upgrade.index(marker) for marker in markers]
    assert positions == sorted(positions)


def test_rollback_restores_both_stores_before_activating_old_code() -> None:
    rollback = _section("## 6. ", "## 7. ")
    markers = ["dc stop api dispatcher library-worker",
               "restore.sh --only mariadb,qdrant --replace-database --replace-collections",
               'install_release.sh" "$O" --activate', "unset -f dc; source ~/.bashrc",
               "المزامنة مع الـLMS", "library_gate_ready && dc up -d"]
    positions = [rollback.index(marker) for marker in markers]
    assert positions == sorted(positions)
    assert "لا migrate" in rollback
    assert not re.search(r"`[^`]*\b(?:alembic|--profile migrate)\b[^`]*`", rollback)


def test_health_and_firewall_checks_never_probe_the_university_database() -> None:
    health = _section("### 1.1 ", "## 2. ")
    firewall = _section("## 3. ", "## 4. ")
    for section in (health, firewall):
        assert not re.search(r"\b(?:mysql|mariadb|mariadb-admin|mysqladmin|nc)\b.*(?:-e\b|--execute|ping|3306)", _commands(section))
    assert "systemctl is-active mariadb" in health
    assert "ActiveEnterTimestamp" in health
    assert "bench show-config" in health  # explicitly prohibited, never executed
    assert "nc/mysql/mariadb-admin" in firewall  # database probes explicitly prohibited


def test_docker_install_requires_simulation_pins_and_no_service_restarts() -> None:
    install = _section("### 2.0 ", "### 2.0.1 ")
    assert install.index("apt-get -s install") < install.index("apt-get install --no-install-recommends")
    assert "$nrconf{restart} = 'l';" in install
    assert "apt-mark hold docker-ce docker-ce-cli containerd.io docker-compose-plugin docker-buildx-plugin" in install
    for setting in ('"log-driver":"local"', '"live-restore":true', '"default-address-pools"', '"ip":"127.0.0.1"'):
        assert setting in install
    assert "100.64.0.0/10" in install and "Docker كان غائبًا" in install
    assert "After=tailscaled.service" in install and "Wants=tailscaled.service" in install


def test_firewall_persistence_uses_our_oneshot_and_never_mutates_ufw() -> None:
    firewall = _section("## 3. ", "## 4. ")
    commands = _commands(firewall)
    assert "--on-active=300" in commands
    assert "Type=oneshot" in commands and "After=docker.service tailscaled.service" in commands
    assert "iptables -C DOCKER-USER" in commands and "iptables -D DOCKER-USER" in commands
    assert not re.search(r"(?:tee|>|cp)\s+/?etc/ufw/(?:before|after)\.rules|\bufw\s+reload", commands)


def test_press_gate_precedes_manual_bench_commands_and_covers_config_transfer() -> None:
    bridge = _section("## 7. ", "## 8. ")
    assert bridge.index("بوابة Press") < bridge.index("bench --site <site> backup")
    assert "bench group/image" in bridge and "هذه الأوامر اليدوية **مقفولة**" in bridge
    keyrings = _section("### 2.4 ", "### 2.5 ")
    assert keyrings.index("بوابة الجامعة") < keyrings.index("scp -p")
    assert "لا تمرر tokens بـ`set-config`" in bridge


def test_disaster_recovery_restores_secrets_and_avoids_current_until_activation() -> None:
    restore = _section("**فرع السيرفر الجديد", "**فرع stack فاضي موجود بالفعل**")
    assert restore.index("قبل §2.3 استرجع أرشيف الأسرار") < restore.index('dc() { dcr "$R" "$@"; }')
    assert restore.index('RAG_COMPOSE_FILE="$R/infrastructure/production/compose.yml"') < restore.index('--activate')
    assert "/opt/rag-assistant/current/tools/production/restore.sh" not in restore
    all_backups = _section("## 5. ", "## 6. ")
    assert "التحقق الدوري على سيرفر الجامعة = `restore.sh --verify-only` فقط" in all_backups
    assert "أسماء containers/volumes/networks مختلفة فعلًا" in all_backups


def test_tls_rotation_restarts_and_tracing_setup_never_auto_instruments() -> None:
    rotation = _section("## 8. ", "## 9. ")
    assert "dc restart gateway api dispatcher library-worker" in rotation
    tracing = _section("### 11.7 ", "## 12. ")
    assert "install -m 0600 /dev/null langsmith.env" in tracing
    assert "openssl rand -hex 32 > optional/trace-pseudonym.key" in tracing
    assert "LANGSMITH_TRACING" in tracing and "LANGCHAIN_TRACING" in tracing
    assert "dc --profile init run --rm keys-init" in tracing


def test_turning_off_sync_adds_a_missing_setting_before_rewriting_it() -> None:
    stop = _section("### 11.5 ", "### 11.6 ")
    assert stop.index("grep -q '^RAG_LMS_SYNC_ENABLED='") < stop.index("sed -i")
    assert "grep -q '^RAG_LMS_SYNC_ENABLED=false$'" in stop


def test_bench_ca_survives_temporary_secret_cleanup() -> None:
    keyrings = _section("### 2.4 ", "### 2.5 ")
    copy = "install -m 0644 /tmp/rag-bench/ca.crt config/rag-api-ca.crt"
    clean = "shred -u /tmp/rag-bench/*"
    bundle = 'cat "$(./env/bin/python -m certifi)" config/rag-api-ca.crt > config/rag-ca-bundle.pem'
    assert keyrings.index(copy) < keyrings.index(clean) < keyrings.index(bundle)
    assert "test -f config/rag-api-ca.crt" in keyrings


def test_supervisor_update_is_scoped_to_the_reviewed_worker_program() -> None:
    bridge = _section("## 7. ", "## 8. ")
    config = (_ROOT / "infrastructure/frappe_raven_chat_bridge/deploy/ai_chat_worker.conf").read_text(encoding="utf-8")
    (program,) = re.findall(r"^\[program:([^]]+)\]$", config, re.MULTILINE)
    update = f"supervisorctl update {program}"
    assert update in bridge
    assert bridge.index("supervisorctl reread") < bridge.index("أي تغيير خارج برنامجنا **توقف**") < bridge.index(update)
    assert "reread && supervisorctl update" not in bridge


def test_firewall_timer_stops_only_our_stack_before_removing_protection() -> None:
    rollback = _section("### 3.1 ", "### 3.2 ")
    stop = rollback.index("docker compose --project-name rag-assistant")
    assert "compose.yml stop; then" in rollback
    verify = rollback.index("docker ps --filter label=com.docker.compose.project=rag-assistant")
    zero = rollback.index("containers still running; firewall rules retained")
    delete = rollback.index("iptables -D DOCKER-USER $API_MATCH")
    assert stop < verify < zero < delete
    assert 'chown root:root "$d/rollback.sh"' in rollback
    assert 'chmod 0700 "$d/rollback.sh"' in rollback
    assert "verification failed; firewall rules retained" in rollback
    assert "stop failed; firewall rules retained" in rollback
    assert "|| true" not in rollback and "; true" not in rollback
    assert not _unsafe_commands("```bash\ndocker compose --project-name rag-assistant -f /opt/rag-assistant/current/infrastructure/production/compose.yml stop\n```")


@pytest.mark.parametrize("fail_at", ["none", "stop", "verify", "running"])
def test_documented_firewall_rollback_fails_closed_with_stub_commands(tmp_path: Path, fail_at: str) -> None:
    """Exercise the actual documented script; Docker and iptables are stubs."""
    section = _section("### 3.1 ", "### 3.2 ")
    script = section.split('sudo tee "$d/rollback.sh" >/dev/null <<EOF\n', 1)[1].split("\nEOF", 1)[0]
    # The unquoted operator heredoc expands only the approved rule arguments;
    # escaped runtime substitutions are preserved in the generated file.
    script = script.replace("\\$", "$")
    for name in ("API_MATCH", "EGRESS_MATCH", "BACKEND_MATCH"):
        script = script.replace(f"${name}", f"-m comment --comment TEST_{name} -j DROP")
    target = tmp_path / "rollback.sh"
    target.write_text(script, encoding="utf-8")
    commands = tmp_path / "bin"
    commands.mkdir()
    stubs = {
        "docker": """#!/bin/sh
case "$1" in
  compose) echo stop >> "$STUB_LOG"; [ "$FAIL_AT" != stop ] ;;
  ps)
    echo verify >> "$STUB_LOG"
    [ "$FAIL_AT" != verify ] || exit 1
    if [ "$FAIL_AT" = running ]; then echo container-still-running; fi
    ;;
  *) exit 99 ;;
esac
""",
        "iptables": '#!/bin/sh\nprintf "iptables %s\\n" "$*" >> "$STUB_LOG"\n',
        "logger": '#!/bin/sh\nprintf "failure logged\\n" >> "$STUB_LOG"\n',
    }
    for name, source in stubs.items():
        stub = commands / name
        stub.write_text(source, encoding="utf-8")
        stub.chmod(0o755)
    log = tmp_path / "calls.log"
    result = subprocess.run(
        ["/bin/sh", str(target)], capture_output=True, text=True, check=False,
        env={"PATH": f"{commands}:/usr/bin:/bin", "STUB_LOG": str(log), "FAIL_AT": fail_at},
    )
    calls = log.read_text(encoding="utf-8").splitlines()
    if fail_at == "none":
        assert result.returncode == 0, result.stderr
        assert calls[:2] == ["stop", "verify"]
        assert calls[2:] == [
            "iptables -D DOCKER-USER -m comment --comment TEST_API_MATCH -j DROP",
            "iptables -D INPUT -m comment --comment TEST_EGRESS_MATCH -j DROP",
            "iptables -D INPUT -m comment --comment TEST_BACKEND_MATCH -j DROP",
        ]
    else:
        assert result.returncode != 0
        assert "firewall rules retained" in result.stderr
        assert not any(call.startswith("iptables") for call in calls)
        assert calls[-1] == "failure logged"
