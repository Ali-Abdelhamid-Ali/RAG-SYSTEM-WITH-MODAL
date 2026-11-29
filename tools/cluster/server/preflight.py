#!/usr/bin/env python3
"""Read-only Linux server preflight; output contains resource/network metadata only."""
from __future__ import annotations

import argparse
import ipaddress
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

NETWORKS = (ipaddress.ip_network('10.42.0.0/16'), ipaddress.ip_network('10.43.0.0/16'))


def command(*args):
    result = subprocess.run(args,text=True,capture_output=True)
    if result.returncode:
        raise ValueError('required read-only probe failed: ' + args[0])
    return result.stdout


def conflicts(networks):
    return [str(value) for network in networks if (value := ipaddress.ip_network(network,strict=False))
            and any(value.overlaps(candidate) for candidate in NETWORKS)]


def snapshot(project):
    networks=[]
    for route in json.loads(command('ip','-j','route','show','table','all')):
        destination=route.get('dst','default')
        if destination!='default' and ':' not in destination:
            networks.append(destination)
    ids=command('docker','network','ls','-q').split()
    if ids:
        for network in json.loads(command('docker','network','inspect',*ids)):
            networks.extend(config['Subnet'] for config in network.get('IPAM',{}).get('Config',[]) if config.get('Subnet') and ':' not in config['Subnet'])
    sockets=command('ss','-H','-lntu')
    if any(line.split()[4].rsplit(':',1)[-1] in {'6443','10250','8472'} for line in sockets.splitlines() if len(line.split())>4):
        raise ValueError('k3s API/kubelet/flannel port already occupied')
    status=json.loads(command('tailscale','status','--json'))
    for peer in status.get('Peer',{}).values():
        networks.extend(peer.get('PrimaryRoutes') or [])
        networks.extend(peer.get('AllowedIPs') or [])
    tailscale=command('tailscale','ip','-4').strip()
    if ipaddress.ip_address(tailscale) not in ipaddress.ip_network('100.64.0.0/10'):
        raise ValueError('Tailscale IPv4 required')
    overlap=conflicts(networks)
    if overlap:
        raise ValueError('10.42/10.43 overlaps Docker, host or tailnet routes; use a separate VM')
    containers=command('docker','ps','-q','--filter','label=com.docker.compose.project='+project).split()
    if not containers:
        raise ValueError('Compose project not found')
    services=[]
    for container in containers:
        # Go template limits inspection to state and labels; never reads container env.
        state=json.loads(command('docker','inspect','--format','{{json .State}}',container))
        if not state['Running'] or state.get('Health',{}).get('Status','healthy')!='healthy':
            raise ValueError('Compose is not healthy before installation')
        services.append(container)
    memory={line.split(':')[0]:int(line.split()[1])*1024 for line in Path('/proc/meminfo').read_text().splitlines()}
    load=os.getloadavg()[0];cpus=os.cpu_count() or 1
    if memory['MemAvailable'] < 14*1024**3 or shutil.disk_usage('/var/lib').free < 16*1024**3 or load > cpus*0.7:
        raise ValueError('shared server lacks 14 GiB spare RAM, 16 GiB disk or CPU headroom; use a separate VM')
    if command('systemctl','is-active','rag-firewall.service').strip()!='active':
        raise ValueError('rag-firewall.service must be active')
    return {'compose_project':project,'container_ids':sorted(services),'docker_user':command('iptables','-S','DOCKER-USER'),
            'firewall_active':True,'tailnet_ip':tailscale,'mem_available_bytes':memory['MemAvailable'],
            'cpu_count':cpus,'load1':load,'free_disk_bytes':shutil.disk_usage('/var/lib').free}


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--compose-project',required=True)
    parser.add_argument('--out',type=Path,required=True)
    args=parser.parse_args(argv)
    try:
        for binary in ('ip','docker','iptables','tailscale','systemctl','socat','ss'):
            if not shutil.which(binary):raise ValueError('missing required host tool: '+binary)
        if args.out.exists():raise ValueError('refusing to overwrite baseline; choose a fresh preflight receipt')
        value=snapshot(args.compose_project)
        fd=os.open(args.out,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
        with os.fdopen(fd,'w') as output:json.dump(value,output)
    except (ValueError,OSError):
        print('SERVER PREFLIGHT: FAIL (resource/network/firewall/Compose gate; use isolated VM if constrained)',file=sys.stderr)
        return 1
    print('SERVER PREFLIGHT: PASS (private receipt written; installation not performed)')
    return 0


if __name__=='__main__':
    raise SystemExit(main())
