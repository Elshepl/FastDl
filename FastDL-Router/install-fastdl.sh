#!/bin/sh
set -u
export LC_ALL=C
export PATH=/usr/sbin:/usr/bin:/sbin:/bin:/usr/local/bin

fail() {
    printf 'ERROR: %s\n' "$*" >&2
    exit 1
}

case "${1-}" in
    '') archive_mode=rar ;;
    --full-archives) archive_mode=full ;;
    --core-only) archive_mode=core ;;
    *) fail 'Usage: sh install-fastdl.sh [--full-archives | --core-only]' ;;
esac

[ "$(id -u)" -eq 0 ] || fail 'Log in to the router as root over SSH, then rerun this installer.'
[ -r /etc/rc.common ] && command -v ubus >/dev/null ||
    fail 'OpenWrt procd is unavailable. Run this installer on the ImmortalWrt router.'

script="$(find /root -type f -iname fastdl.py -print)" ||
    fail 'Could not search /root. Check access to /root and rerun the installer.'
case "$script" in
    '') fail 'FastDL.py was not found. Upload it to /root/fastdl/FastDL.py and rerun.' ;;
    *'
'*) printf 'Matching files:\n%s\n' "$script" >&2
        fail 'Multiple FastDL.py files were found. Move unused copies out of /root or rename them, then rerun.' ;;
esac
[ -s "$script" ] && [ -r "$script" ] ||
    fail "Cannot read a non-empty Python script at $script. Upload the complete file and check its permissions."
printf 'Using script: %s\n' "$script"

updated=0
update_indexes() {
    [ "$updated" -eq 0 ] || return 0
    command -v opkg >/dev/null ||
        fail 'opkg is unavailable. Run this installer on the ImmortalWrt 24.10 router.'
    opkg update ||
        fail 'opkg update failed. Check WAN access, DNS and the router clock (date). For a 404 or signature error, check /etc/opkg/distfeeds.conf against your installed ImmortalWrt release, then rerun.'
    updated=1
}

install_packages() {
    [ "$#" -gt 0 ] || return 0
    update_indexes
    printf 'Installing required packages: %s\n' "$*"
    opkg install "$@" ||
        fail "Could not install $*. Check the opkg error above. For insufficient space run 'df -h /overlay'; for unknown packages or dependency errors check 'opkg print-architecture' and /etc/opkg/distfeeds.conf."
}

python_probe() {
    command -v python3 >/dev/null && python3 -B -c "$1" >/dev/null 2>&1
}

set --
python_probe 'import zlib, resource, subprocess, zipfile' || set -- "$@" python3-light
python_probe 'import ssl; ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)' || set -- "$@" python3-openssl
python_probe 'import urllib.parse, email.message' || set -- "$@" python3-urllib
python_probe 'import uuid; uuid.uuid4()' || set -- "$@" python3-uuid
python_probe 'import lzma' || set -- "$@" python3-lzma
# Python uses IDNA for HTTPS hostnames outside ASCII.
python_probe '"\u0645\u062b\u0627\u0644.test".encode("idna")' || set -- "$@" python3-codecs
install_packages "$@"
python="$(command -v python3)" ||
    fail 'python3 is still unavailable. Check python3-base and python3-light with opkg, then rerun.'

ca_check() {
    "$python" -B - <<'PY'
import os
import re
import ssl

bundle = "/etc/ssl/certs/ca-certificates.crt"
explicit = os.path.exists(bundle)
ctx = ssl.create_default_context(cafile=bundle if explicit else None)
directory = ssl.get_default_verify_paths().capath
if ctx.cert_store_stats()["x509_ca"]:
    raise SystemExit(0)
if not explicit and directory:
    for name in os.listdir(directory):
        cert = os.path.join(directory, name)
        if not re.fullmatch(r"[0-9a-f]{8}\.\d+", name) or not os.path.isfile(cert):
            continue
        try:
            ctx.load_verify_locations(cafile=cert)
        except (OSError, ssl.SSLError):
            continue
        if ctx.cert_store_stats()["x509_ca"]:
            raise SystemExit(0)
raise SystemExit("No usable HTTPS CA certificates were found.")
PY
}

if ! ca_check >/dev/null 2>&1; then
    if [ ! -e /etc/ssl/certs/ca-certificates.crt ]; then
        install_packages ca-bundle
    fi
    ca_check ||
        fail 'Python could not load its HTTPS trust store. Check /etc/ssl/certs/ca-certificates.crt and repair the ca-bundle or Python SSL package from the configured feed, then rerun.'
fi

unrar_check() {
    command -v unrar >/dev/null && unrar '-?' >/dev/null 2>&1
}

full_archive_check() {
    for tool in 7z 7zz; do
        command -v "$tool" >/dev/null || continue
        "$tool" i 2>/dev/null | grep -qiE '[[:space:]]rar5?[[:space:]]' && return 0
    done
    return 1
}

package_available() {
    opkg list "$1" | awk -v name="$1" '$1 == name { found = 1 } END { exit !found }'
}

if [ "$archive_mode" = rar ] && ! unrar_check && ! full_archive_check; then
    update_indexes
    package_available unrar ||
        fail 'The configured feeds do not offer unrar. Check the package feeds for your ImmortalWrt release, or rerun with --core-only to skip the RAR tool.'
    install_packages unrar
    unrar_check ||
        fail "unrar was installed but could not run. Try 'unrar -?' to see the error, then check that the package matches your firmware and architecture."
fi

if [ "$archive_mode" = full ] && ! full_archive_check; then
    update_indexes
    for package in 7zip p7zip p7zip-full; do
        if package_available "$package"; then
            install_packages "$package"
            full_archive_check && break
            fail "$package did not provide a working 7z/7zz with RAR support. Use a compatible full build, or rerun without --full-archives for ordinary ZIP and RAR checks."
        fi
    done
    full_archive_check ||
        fail 'The configured feeds do not offer a supported full 7-Zip package. Rerun without --full-archives for ordinary ZIP and RAR checks.'
fi
if full_archive_check; then
    printf '%s\n' 'Archive tools: full 7-Zip support is available.'
elif unrar_check; then
    printf '%s\n' 'Archive tools: Python handles ordinary ZIP files and UnRAR handles RAR volumes such as part1.rar. Full verification of 7z and numeric split volumes requires 7-Zip.'
else
    printf '%s\n' 'Archive tools: Python handles ordinary ZIP files. Full verification of RAR, 7z and split archives requires a compatible archive tool.'
fi
if ! command -v ionice >/dev/null; then
    printf '%s\n' 'INFO: ionice is absent. Heavy checks still use low CPU priority.'
fi

service=/etc/init.d/fastdl
managed=0
if [ -x "$service" ] && "$service" running >/dev/null 2>&1; then
    managed=1
fi
if ! "$python" -B - "$script" "$managed" <<'PY'
import lzma
import os
import resource
import runpy
import socket
import sys
import zipfile

app = runpy.run_path(sys.argv[1], run_name="fastdl_install_check")
if not callable(app.get("main")) or app.get("APP_PORT") != 6880:
    raise SystemExit("Unexpected FastDL version or port. This installer expects the FastDL.py that listens on port 6880.")
if not hasattr(os, "setpriority") or not hasattr(resource, "RLIMIT_AS"):
    raise SystemExit("This Python build lacks the priority or memory controls required by the archive verifier.")
if sys.argv[2] == "0":
    with socket.socket() as sock:
        sock.settimeout(1)
        if sock.connect_ex(("127.0.0.1", app["APP_PORT"])) == 0:
            raise SystemExit("Port 6880 is already in use. Stop the manual FastDL instance or identify the listener with 'netstat -lntp | grep :6880', then rerun.")
PY
then
    fail 'FastDL preflight failed. Follow the message above. For syntax errors re-upload FastDL.py; for import errors repair the named module from the configured feed.'
fi

if ! "$python" -B - "$script" <<'PY'
import os
import sys

directory = os.path.dirname(sys.argv[1])
if all(os.path.isfile(os.path.join(directory, "fastdl_files" + extension)) for extension in (".py", ".js", ".css")):
    key_path = os.path.join(directory, "fastdl_files.key")
    try:
        fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        pass
    else:
        with os.fdopen(fd, "wb") as key:
            key.write(os.urandom(24).hex().encode("ascii") + b"\n")
    print("File Manager access key is stored on the router at " + key_path)
PY
then
    printf '%s\n' 'WARNING: Could not create the optional File Manager access key.' >&2
fi

tmp="$(mktemp /etc/init.d/.fastdl.XXXXXX)" ||
    fail 'Cannot write /etc/init.d. Check free space with df -h /overlay and confirm the overlay is writable.'
trap 'rm -f "$tmp"' EXIT

if ! {
    cat <<'INIT_HEAD'
#!/bin/sh /etc/rc.common

START=99
STOP=10
USE_PROCD=1

start_service() {
    local script python
    export PATH=/usr/sbin:/usr/bin:/sbin:/bin:/usr/local/bin
    IFS= read -r script <<'FASTDL_PATH'
INIT_HEAD
    printf '%s\n' "$script"
    cat <<'INIT_TAIL'
FASTDL_PATH
    python="$(command -v python3)" || {
        logger -t fastdl 'ERROR: python3 is missing. Rerun the FastDL installer.'
        return 1
    }
    [ -r "$script" ] || {
        logger -t fastdl "ERROR: Cannot read $script. Restore the file or rerun the FastDL installer."
        return 1
    }
    procd_open_instance
    procd_set_param command "$python" -B -u "$script"
    procd_set_param respawn 3600 5 5
    procd_set_param term_timeout 30
    procd_set_param stdout 1
    procd_set_param stderr 1
    procd_close_instance
}
INIT_TAIL
} > "$tmp"; then
    fail 'Could not write the init script. Check free space with df -h /overlay.'
fi
sh -n "$tmp" || fail 'The generated init script is invalid. Copy the original installer again and rerun.'
chmod 755 "$tmp" || fail 'Could not make the init script executable. Check that /etc/init.d is writable.'

action=start
if [ -e "$service" ] || [ -L "$service" ]; then
    backup="$(mktemp /etc/fastdl.init.backup.XXXXXX)" && cp -p "$service" "$backup" ||
        fail 'Could not back up the existing init script. Check free space and fix any broken /etc/init.d/fastdl symlink before rerunning.'
    printf 'Previous service backed up to %s\n' "$backup"
    action=restart
fi
mv -f "$tmp" "$service" ||
    fail 'Could not install /etc/init.d/fastdl. Check that the router overlay is writable.'
"$service" "$action" ||
    fail "procd could not $action FastDL. Inspect 'logread -e fastdl' and '/etc/init.d/fastdl status'."

ready=0
for i in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15; do
    if "$service" running >/dev/null 2>&1 && "$python" -B - "$script" <<'PY'
import http.client
import json
import os
import ssl
import sys
from contextlib import closing

try:
    tls_dir = os.path.join(os.path.dirname(sys.argv[1]), "fastdl-tls")
    if os.path.isdir(tls_dir):
        context = ssl.create_default_context(cafile=os.path.join(tls_dir, "ca.crt"))
        connection = http.client.HTTPSConnection("127.0.0.1", 6880, timeout=2, context=context)
    else:
        connection = http.client.HTTPConnection("127.0.0.1", 6880, timeout=1)
    with closing(connection) as conn:
        conn.request("GET", "/api/state")
        resp = conn.getresponse()
        state = json.load(resp) if resp.status == 200 else {}
        if not {"settings", "tasks", "storage_ready"} <= state.keys():
            raise SystemExit(1)
        if not state["storage_ready"]:
            print("WARNING: USB storage is not ready. Run 'block info' and 'mount' to check that the EXT4 drive is mounted read-write.")
            if state.get("storage_error"):
                print(state["storage_error"])
except (OSError, ValueError, http.client.HTTPException):
    raise SystemExit(1)
PY
    then
        ready=1
        break
    fi
    sleep 1
done
if [ "$ready" -ne 1 ]; then
    logread -e fastdl | tail -n 20 >&2
    "$service" stop >/dev/null 2>&1
    fail "FastDL did not answer on port 6880. If the log says 'Address already in use', stop the program using port 6880 (check 'netstat -lntp | grep :6880'). Otherwise fix the logged Python error, then rerun."
fi
"$service" enable ||
    fail "FastDL is running, but boot startup could not be enabled. Check /etc/rc.d permissions, then run '/etc/init.d/fastdl enable'."
printf '%s\n' 'FastDL is running on port 6880 and is enabled at boot.'
