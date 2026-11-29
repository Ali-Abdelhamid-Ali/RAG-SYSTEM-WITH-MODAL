#!/usr/bin/env bash
set -euo pipefail
: "${LOAD_TLS_DIR:?Set a new private local directory outside git}"
[[ ! -e "$LOAD_TLS_DIR" ]] || { echo 'TLS directory must be new' >&2; exit 2; }
umask 077
mkdir -p "$LOAD_TLS_DIR"
openssl req -x509 -newkey rsa:2048 -nodes -days 2 -subj '/CN=fake-modal' -addext 'subjectAltName=DNS:fake-modal,DNS:localhost,IP:127.0.0.1' -keyout "$LOAD_TLS_DIR/key.pem" -out "$LOAD_TLS_DIR/cert.pem" >/dev/null 2>&1
printf '%s\n' 'Created isolated TLS files (values suppressed)'
