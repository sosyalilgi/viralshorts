"""Run a command on the Ubuntu VM over SSH (paramiko).

VM IP'si Hyper-V Default Switch yüzünden her reboot'ta değişir. Bu araç IP'yi
şu sırayla bulur: VM_HOST env > yerel önbellek > Hyper-V komşu tablosu.
Windows'ta yönetici izni GEREKMEZ.

Usage:
  python scripts/vm_ssh.py "uptime"
  python scripts/vm_ssh.py --ip
  python scripts/vm_ssh.py --upload <local_file> <remote_path>
  python scripts/vm_ssh.py --write <remote_path> <content>
"""
import argparse
import os
import re
import subprocess
import sys

import paramiko

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CACHE_FILE = os.path.join(PROJECT_ROOT, ".mp", "vm_ip.txt")
HOST = os.getenv("VM_HOST", "172.17.75.200")  # son çare (eski varsayılan)
USER = os.getenv("VM_USER", "ubuntu")
PASSWORD = os.getenv("VM_PASSWORD", "")
KEY_PATH = os.getenv(
    "VIRAL_SSH_KEY",
    os.getenv("VM_SSH_KEY")
    or os.path.join(os.environ.get("TEMP", ""), "shortstube_vm_key"),
)  # VM ile aynı Ed25519 key; istersen VIRAL_SSH_KEY ile ayrı anahtar ver


def _cache_read():
    try:
        with open(CACHE_FILE, "r", encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def _cache_write(ip):
    try:
        os.makedirs(os.path.dirname(CACHE_FILE), exist_ok=True)
        with open(CACHE_FILE, "w", encoding="utf-8") as f:
            f.write(ip)
    except OSError:
        pass


def _hyperv_neighbors():
    """Default Switch üzerindeki Hyper-V MAC'li (00:15:5D) VM IP'lerini bulur."""
    if os.name != "nt":
        return []
    ps = r"""
$iface = Get-NetIPConfiguration |
  Where-Object { $_.InterfaceAlias -like 'vEthernet (Default Switch)*' } |
  Select-Object -First 1
if ($iface) {
  Get-NetNeighbor -InterfaceIndex $iface.InterfaceIndex -ErrorAction SilentlyContinue |
    Where-Object { $_.IPAddress -match '^\d+\.\d+\.\d+\.\d+$' -and
                   $_.LinkLayerAddress -like '00-15-5D-*' } |
    Select-Object -ExpandProperty IPAddress
}
"""
    try:
        result = subprocess.run(
            ["powershell.exe", "-NoProfile", "-Command", ps],
            capture_output=True, text=True, timeout=25,
        )
        return [line.strip() for line in result.stdout.splitlines()
                if re.fullmatch(r"\d+\.\d+\.\d+\.\d+", line.strip())]
    except Exception:
        return []


def candidates():
    found = []
    for value in (os.getenv("VM_HOST"), _cache_read(), *_hyperv_neighbors(), HOST):
        value = (value or "").strip()
        if value and value not in found:
            found.append(value)
    return found


def _connect(host):
    c = paramiko.SSHClient()
    c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    if KEY_PATH and os.path.isfile(KEY_PATH):
        key = paramiko.Ed25519Key.from_private_key_file(KEY_PATH)
        c.connect(host, username=USER, pkey=key, timeout=10,
                  look_for_keys=False, allow_agent=False)
    else:
        c.connect(host, username=USER, password=PASSWORD, timeout=10,
                  look_for_keys=False, allow_agent=False)
    return c


def client():
    last_error = None
    for host in candidates():
        try:
            c = _connect(host)
            _cache_write(host)
            return c
        except Exception as e:
            last_error = e
    raise last_error or RuntimeError("VM IP'si bulunamadı")


def current_ip():
    c = client()
    try:
        return c.get_transport().getpeername()[0]
    finally:
        c.close()


def run(command, timeout=1800):
    c = client()
    try:
        stdin, stdout, stderr = c.exec_command(command, timeout=timeout, get_pty=True)
        out = stdout.read().decode("utf-8", errors="replace")
        err = stderr.read().decode("utf-8", errors="replace")
        code = stdout.channel.recv_exit_status()
        return code, out, err
    finally:
        c.close()


def upload(local, remote):
    c = client()
    try:
        sftp = c.open_sftp()
        sftp.put(local, remote)
        sftp.close()
        return True, f"uploaded {local} -> {remote}"
    finally:
        c.close()


def write(remote, content):
    c = client()
    try:
        sftp = c.open_sftp()
        parent = os.path.dirname(remote)
        if parent:
            try:
                sftp.stat(parent)
            except IOError:
                parts = parent.strip("/").split("/")
                cur = ""
                for part in parts:
                    cur = cur + "/" + part
                    try:
                        sftp.stat(cur)
                    except IOError:
                        sftp.mkdir(cur)
        with sftp.file(remote, "w") as f:
            f.write(content)
        sftp.close()
        return True, f"wrote {remote}"
    finally:
        c.close()


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("command", nargs="?", help="shell command to run")
    p.add_argument("--ip", action="store_true", help="geçerli VM IP'sini yazdır")
    p.add_argument("--upload", nargs=2, metavar=("LOCAL", "REMOTE"))
    p.add_argument("--write", nargs=2, metavar=("REMOTE", "CONTENT"))
    args = p.parse_args()

    try:
        if args.ip:
            print(current_ip())
            raise SystemExit(0)
        if args.upload:
            ok, msg = upload(args.upload[0], args.upload[1])
            print(msg)
            raise SystemExit(0 if ok else 1)
        if args.write:
            ok, msg = write(args.write[0], args.write[1])
            print(msg)
            raise SystemExit(0 if ok else 1)
        if not args.command:
            p.error("provide a command, --ip, --upload or --write")

        code, out, err = run(args.command)
        if out:
            print(out, end="" if out.endswith("\n") else "\n")
        if err:
            print("STDERR:", err[:2000])
        print(f"EXIT={code}")
        raise SystemExit(code)
    except Exception as exc:
        print(f"VM_BAGLANTI_HATASI: {exc}", file=sys.stderr)
        raise SystemExit(1)
