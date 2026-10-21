"""Local 30-day metadata sweep; never touch native Raven messages or keys."""
import argparse
import json

from scr.gpu_modal.gateway.acceptance import now_ms, private_bytes, private_directory
from tools.acceptance_v2.deploy.controllers import guarded_main


def sweep(directory):
    removed = 0
    for path in list(private_directory(directory).iterdir())[:10000]:
        if path.suffix not in {'.json', '.used', '.claimed'}:
            continue
        value = json.loads(private_bytes(path))
        stamp = value.get('at_ms', value.get('started_at_ms', value.get('completed_at_ms', value.get('expires_at_ms'))))
        if stamp is None and 'action' in value:
            stamp = value['action']['starts_at_ms']
        if type(stamp) is int and stamp + 30 * 86400000 <= now_ms():
            path.unlink(); removed += 1
    return removed


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('directory')
    print(sweep(parser.parse_args().directory))


if __name__ == '__main__':
    raise SystemExit(guarded_main(main))
