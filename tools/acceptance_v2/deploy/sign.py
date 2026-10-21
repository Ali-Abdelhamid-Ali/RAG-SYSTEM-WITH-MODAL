"""Sign one reviewed action with a pre-provisioned operator key; no key creation."""
import argparse
import base64
import json

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from contracts.assistant_v2.rules import canonical_json
from scr.gpu_modal.gateway.acceptance import DOMAIN, exclusive_json, private_bytes, verify_action
from tools.acceptance_v2.deploy.controllers import guarded_main


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--unsigned', required=True)
    parser.add_argument('--operator-key-file', required=True)
    parser.add_argument('--output', required=True)
    args = parser.parse_args()
    value = json.loads(private_bytes(args.unsigned))
    key = Ed25519PrivateKey.from_private_bytes(base64.b64decode(private_bytes(args.operator_key_file), validate=True))
    item = {'action': value, 'signature': base64.b64encode(key.sign(DOMAIN + canonical_json(value))).decode()}
    verify_action(item, key.public_key().public_bytes_raw(), operation=value['operation'], binding=value['binding'])
    exclusive_json(args.output, item)


if __name__ == '__main__':
    raise SystemExit(guarded_main(main))
