"""Safety of the current Press path and absence of retired operational recipes.

The previous manual Docker/DB restore/firewall/bench install recipes have been
removed, not silently relaxed. Their security properties are checked below as
refusals/absence, while the current script path is exercised in press_rollout.
"""
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[3]
TEXT = (ROOT / 'infrastructure/production/RUNBOOK.md').read_text()


def commands(text):
    blocks = re.findall(r'^\s*```(?:bash|sh)\n(.*?)^\s*```', text, re.MULTILINE | re.DOTALL)
    return '\n'.join(blocks).replace('\\\n', ' ')


def unsafe(text):
    patterns = (
        r'\bupdate[-_]all(?:[-_]sites)?\b', r'docker\s+system\s+prune\b',
        r'docker\s+volume\s+(?:prune|rm)\b', r'\bdown\s+-v\b',
        r'docker\s+run\b[^\n]*\balpine(?::[^\s@]+)?@sha256:',
        r'\biptables-restore\b', r'\bufw\s+reload\b',
        r'\b(?:docker\s+compose|dc)\b[^\n]*\bpull\b',
        r'\b(?:mariadb|mysql|mariadb-admin|mysqladmin|nc)\b[^\n]*(?:3306|--execute|\s-e\b|ping)',
        r'\bapt(?:-get)?\s+(?:install|upgrade|dist-upgrade)\b',
        r'\b(?:bench\s+(?:get-app|pip|show-config)|supervisorctl\s+(?:update|reread))\b',
        r'\b(?:dc|docker\s+compose)\s+(?:up|exec|stop|restart|run|down)\b',
        r'\b(?:restore\.sh|alembic\s+downgrade|uninstall-app|rm\s+-rf)\b',
        r'\b(?:deliver_job_result|RAVEN_BRIDGE_CALLBACK_URL|LANGSMITH_TRACING=true)\b',
    )
    return [p for p in patterns if re.search(p, commands(text))]


@pytest.mark.parametrize('command', [
    'bench update-all', 'bench update_all_sites', 'docker system prune --volumes',
    'docker volume rm university', 'dc down -v',
    'docker run --rm alpine@sha256:bad true',
    'docker run --rm \\\n      alpine:3.20@sha256:bad true',
    'iptables-restore < baseline.rules', 'ufw reload',
    'docker compose -f compose.yml pull', 'dc pull',
    'mysql -h university --execute SELECT', 'nc university 3306',
    'apt-get install docker-ce', 'apt upgrade', 'bench get-app repo',
    'supervisorctl update all', 'dc restart gateway api dispatcher library-worker',
    'restore.sh --replace-database', 'alembic downgrade base',
    'bench --site university uninstall-app raven_chat_bridge',
])
def test_guard_catches_retired_and_destructive_recipes(command):
    assert unsafe(f'```bash\n{command}\n```\n')


def test_current_runbook_has_no_destructive_or_legacy_shell_recipes():
    assert not unsafe(TEXT)
    # Replaces the old Docker installer, hand-written firewall timer, key copy,
    # one-shot init, LMS-sync/tracing and manual restore shell assertions.
    shell = commands(TEXT)
    assert not re.search(r'\b(?:keys-init|originals-init|qdrant-init|systemctl|scp|shred|sed)\b', shell)
    assert not re.search(r'\b(?:docker\s+compose|dc|dcr)\b', shell)
    assert 'tombstone journal' in TEXT and 'قبل أي reader/writer/index' in TEXT


def test_every_mutating_script_command_has_a_preceding_backup_instruction():
    # Inspect the document prefix at EACH real --yes occurrence, not any backup
    # mention anywhere in the document. Dry-runs are read-only.
    found = 0
    for block in re.finditer(r'^```bash\n(.*?)^```', TEXT, re.MULTILINE | re.DOTALL):
        if '--yes' in block.group(1):
            found += 1
            prefix = TEXT[:block.start()]
            assert 'backup-site' in prefix
            assert 'backup-baseline' in prefix
            assert 'backup' in block.group(1).split('--yes')[0]
    assert found == 2


def test_export_group_build_install_migration_order_and_backup_window():
    markers = ['## 1.', '## 2.', '## 3.', '## 4.', '## 5.', '## 6.', '## 7.', '## 8.']
    assert [TEXT.index(m) for m in markers] == sorted(TEXT.index(m) for m in markers)
    deploy = TEXT.split('## 5.', 1)[1].split('## 6.', 1)[0]
    markers = ['**backup-site ثانية', 'انشر candidate', 'press.api.site.install_app', 'press.api.site.migrate']
    assert [deploy.index(m) for m in markers] == sorted(deploy.index(m) for m in markers)
    assert 'لا تفتح workers بينهما' in deploy
    assert 'لا ترسل طلبًا ثانيًا' in deploy
    assert 'لا يعني ذلك' in TEXT and 'الموقع ثبّت التطبيق' in TEXT


def test_rollback_preserves_current_vault_tombstones_and_schema():
    rollback = TEXT.split('## 7.', 1)[1].split('## 8.', 1)[0]
    markers = ['AI-off', '**backup-site حديثة**', 'schema-compatible', 'أعد نشر **صورة candidate السابقة']
    assert [rollback.index(m) for m in markers] == sorted(rollback.index(m) for m in markers)
    for phrase in ('لا drop لـVault أو tombstones', 'لا uninstall-app', 'أصلح للأمام',
                   'أحدث tombstone journal خارج rollback', 'قبل أي reader/writer/index'):
        assert phrase in rollback
    assert 'restore.sh' not in commands(rollback)


def test_worker_persistence_and_real_limits_are_mandatory():
    for phrase in ('no_of_wokers', 'no_of_workers', 'background_workers', 'gunicorn_workers',
                   'memory_swap=6144', 'NanoCpus=3000000000', 'بعد rebuild ثانية', 'ai_chat', 'assistant_files'):
        assert phrase in TEXT
    for path in ('ai_chat_worker.conf', 'assistant_files_worker.conf'):
        config = (ROOT / 'bridge/deploy' / path).read_text()
        assert config.startswith('; REHEARSAL REFERENCE ONLY')
        assert 'numprocs=1' in config
    assert 'supervisorctl' not in commands(TEXT)


def test_three_hosts_retention_off_flags_and_no_stale_manual_gate():
    for phrase in ('VM ثالثة', 'لا inbound S2S', '30 يومًا', 'Answer Vault',
                   'reference card', 'facade/stream/shared answer cache', 'backup/restore',
                   'used≤75%', '100GiB', '2×measured-build-peak+20GiB'):
        assert phrase in TEXT
    assert 'عزل' in TEXT and 'motc_web_chat' in TEXT and 'no consumers' in TEXT
