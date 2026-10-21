"""Operator-only Linux conntrack window sensor. Never runs inside the API.

Subscribes before reading the initial table. Both families must be observed.
Overflow, early exit, missing privileges or incomplete coverage fail closed.
Only connection counts leave memory, signed by the independent network key.
"""
from __future__ import annotations

import argparse
import base64
import ipaddress
import json
import re
import socket
import struct
import subprocess

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from contracts.assistant_v2.rules import canonical_json
from scr.gpu_modal.gateway.acceptance import now_ms, private_bytes, require
from tools.acceptance_v2.deploy.controllers import Approval, guarded_main

DOMAIN = b'acceptance-flow-window-v1\0'


def native_connections(lines, *, backend_networks, native_addresses):
    networks = [ipaddress.ip_network(n) for n in backend_networks]
    native = {ipaddress.ip_address(n) for n in native_addresses}
    connections = set()
    for line in lines:
        # conntrack includes original and reply tuples; take only the first.
        src = re.search(r'\bsrc=([^\s]+)', line)
        dst = re.search(r'\bdst=([^\s]+)', line)
        require(src is not None and dst is not None)
        source, destination = ipaddress.ip_address(src[1]), ipaddress.ip_address(dst[1])
        if destination in native and any(source in network for network in networks):
            connections.add((src[1], dst[1], re.search(r'\bsport=(\d+)', line)[1], re.search(r'\bdport=(\d+)', line)[1]))
    return len(connections)


def verify_window(item, public_key, *, run_id, start, end):
    require(set(item) == {'window', 'signature'})
    value = item['window']
    Ed25519PublicKey.from_public_bytes(public_key).verify(base64.b64decode(item['signature'], validate=True), DOMAIN + canonical_json(value))
    require(set(value) == {'run_id', 'started_at_ms', 'finished_at_ms', 'complete', 'backend_to_frappe_connections'})
    require(value['run_id'] == run_id and value['complete'] is True and value['started_at_ms'] <= start <= end <= value['finished_at_ms'])
    return value


def receive(sensor):
    raw, _ancillary, flags, _peer = sensor.recvmsg(262144)
    require(not flags & socket.MSG_TRUNC)
    return raw


def attributes(raw):
    result = {}
    while raw:
        require(len(raw) >= 4)
        size, kind = struct.unpack_from('HH', raw)
        require(4 <= size <= len(raw))
        result[kind & 0x3fff] = raw[4:size]
        raw = raw[(size + 3) & ~3:]
    return result


def conntrack_lines(raw):
    """Decode original IP/port tuples only; ignore packet payload entirely."""
    lines = []
    while raw:
        require(len(raw) >= 16)
        size, kind = struct.unpack_from('IH', raw)
        require(20 <= size <= len(raw) and kind not in (2, 4))  # ERROR/OVERRUN
        attrs = attributes(raw[20:size])
        if 1 in attrs:  # CTA_TUPLE_ORIG
            original = attributes(attrs[1])
            addresses, protocol = attributes(original[1]), attributes(original[2])
            if protocol.get(1) == b'\x06':  # TCP
                ipv6 = 3 in addresses
                src = ipaddress.ip_address(addresses[3 if ipv6 else 1])
                dst = ipaddress.ip_address(addresses[4 if ipv6 else 2])
                sport, dport = struct.unpack('!H', protocol[2])[0], struct.unpack('!H', protocol[3])[0]
                lines.append(f'src={src} dst={dst} sport={sport} dport={dport}')
        raw = raw[(size + 3) & ~3:]
    return lines


def observe(configuration, approval, *, finish_at_ms):
    action = approval.check()
    require(action['parameters'] == {} and action['starts_at_ms'] <= now_ms() < finish_at_ms < action['expires_at_ms'])
    # Bind multicast groups BEFORE the initial table read. Unlike launching
    # conntrack -E, successful bind is a real subscription-ready boundary.
    # Linux NETLINK_NETFILTER=12; NEW/UPDATE/DESTROY groups mask=7.
    with socket.socket(socket.AF_NETLINK, socket.SOCK_RAW, 12) as sensor:
        sensor.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 16777216)
        sensor.bind((0, 7))
        sensor.settimeout(0.25)
        start = now_ms()
        lines = []
        for family in ('ipv4', 'ipv6'):
            initial = subprocess.run([configuration['conntrack'], '-L', '-f', family, '-p', 'tcp'],
                stdin=subprocess.DEVNULL, capture_output=True, check=False, timeout=10)
            require(initial.returncode == 0 and len(initial.stdout) <= 4 * 1024 * 1024)
            lines.extend(initial.stdout.decode().splitlines())
        while now_ms() < finish_at_ms:
            approval.check()
            try:
                # ENOBUFS is deliberately propagated: a dropped event makes a
                # complete/zero-connection statement impossible.
                payload = receive(sensor)
            except TimeoutError:
                continue
            lines.extend(conntrack_lines(payload))
            require(len(lines) <= 100000)
        sensor.setblocking(False)
        for _ in range(10000):
            try:
                lines.extend(conntrack_lines(receive(sensor)))
            except BlockingIOError:
                break
        else:
            require(False)
        count = native_connections(lines, backend_networks=configuration['backend_networks'], native_addresses=configuration['native_addresses'])
        return {'run_id': action['run_id'], 'started_at_ms': start, 'finished_at_ms': finish_at_ms, 'complete': True,
            'backend_to_frappe_connections': count}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--config', required=True)
    parser.add_argument('--action', required=True)
    parser.add_argument('--finish-at-ms', required=True, type=int)
    args = parser.parse_args()
    config = json.loads(private_bytes(args.config))
    approval = Approval(args.action, config['public_key_file'], operation='hygiene', run_id=config['run_id'], binding=config['binding'])
    value = observe(config, approval, finish_at_ms=args.finish_at_ms)
    key = Ed25519PrivateKey.from_private_bytes(base64.b64decode(private_bytes(config['network_private_key_file']), validate=True))
    print(json.dumps({'window': value, 'signature': base64.b64encode(key.sign(DOMAIN + canonical_json(value))).decode()}))


if __name__ == '__main__':
    raise SystemExit(guarded_main(main))
