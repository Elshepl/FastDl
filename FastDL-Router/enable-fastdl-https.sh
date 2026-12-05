#!/bin/sh
set -eu
umask 077
cd "$(dirname "$0")"

if [ "$#" -ne 1 ]; then
    printf 'Usage: sh enable-fastdl-https.sh ROUTER_LAN_IP\n' >&2
    exit 1
fi
host="$1"
script=fastdl.py
[ -r "$script" ] || script=FastDL.py
if [ ! -r "$script" ] || [ ! -r fastdl_sync.js ] || [ ! -r fastdl_files.css ] ||
   [ ! -r fastdl_files.js ] || [ ! -r fastdl_files.py ] ||
   ! grep -q 'def _fastdl_tls_context' "$script" ||
   ! grep -q 'def open_stream' fastdl_files.py ||
   ! grep -q 'sync-folder' fastdl_files.js; then
    printf 'Upload the updated FastDL and File Manager files to this directory first.\n' >&2
    exit 1
fi

url_host="$(python3 -B - "$host" <<'PY'
import socket
import sys

host = sys.argv[1]
for family in (socket.AF_INET, socket.AF_INET6):
    try:
        socket.inet_pton(family, host)
    except OSError:
        continue
    print(f"[{host}]" if family == socket.AF_INET6 else host)
    break
else:
    raise SystemExit("Enter the router's LAN IP address.")
PY
)"

if [ -d fastdl-tls ]; then
    if [ "$(cat fastdl-tls/address 2>/dev/null || true)" != "$host" ]; then
        printf 'FastDL HTTPS is already configured for another address. Keep a backup of fastdl-tls before replacing it.\n' >&2
        exit 1
    fi
else
    if ! command -v openssl >/dev/null; then
        printf 'Install openssl-util on the router, then rerun this command.\n' >&2
        exit 1
    fi
    stage="$(mktemp -d .fastdl-tls.XXXXXX)"
    trap 'rm -rf "$stage"' EXIT
    mkdir "$stage/live"
    cat > "$stage/ca.cnf" <<'EOF'
[req]
prompt = no
distinguished_name = name
x509_extensions = extensions
[name]
CN = FastDL Local HTTPS CA
[extensions]
basicConstraints = critical, CA:true, pathlen:0
keyUsage = critical, keyCertSign, cRLSign
subjectKeyIdentifier = hash
EOF
    cat > "$stage/server.cnf" <<EOF
[req]
prompt = no
distinguished_name = name
[name]
CN = FastDL
[extensions]
basicConstraints = critical, CA:false
keyUsage = critical, digitalSignature
extendedKeyUsage = serverAuth
subjectKeyIdentifier = hash
authorityKeyIdentifier = keyid:always
subjectAltName = IP:$host, IP:127.0.0.1
EOF
    openssl ecparam -name prime256v1 -genkey -noout -out "$stage/ca.key"
    openssl req -new -x509 -sha256 -days 3650 -key "$stage/ca.key" \
        -config "$stage/ca.cnf" -out "$stage/live/ca.crt"
    openssl ecparam -name prime256v1 -genkey -noout -out "$stage/live/server.key"
    openssl req -new -key "$stage/live/server.key" -config "$stage/server.cnf" -out "$stage/server.csr"
    openssl x509 -req -sha256 -days 1825 -in "$stage/server.csr" \
        -CA "$stage/live/ca.crt" -CAkey "$stage/ca.key" -CAcreateserial \
        -extfile "$stage/server.cnf" -extensions extensions -out "$stage/live/server.pem"
    rm -f "$stage/live/ca.srl"
    python3 -B - "$stage/live" <<'PY'
import os
import ssl
import sys

directory = sys.argv[1]
context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
context.load_cert_chain(os.path.join(directory, "server.pem"), os.path.join(directory, "server.key"))
PY
    printf '%s\n' "$host" > "$stage/live/address"
    mv "$stage/live" fastdl-tls
fi

printf 'FastDL URL after restart: https://%s:6880\n' "$url_host"
printf 'Copy only this public certificate to Windows: %s/fastdl-tls/ca.crt\n' "$(pwd)"
