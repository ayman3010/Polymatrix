"""Check the Git index, including forced additions. Do not log matching values."""
from pathlib import PurePosixPath
import re
import subprocess
import sys

blocked = {".envrc", ".pgpass", ".npmrc", ".netrc", "id_ed25519", "id_rsa",
           "credentials.json", "secrets.yaml", "secrets.yml", "secrets.json"}
extensions = {".key", ".pem", ".p12", ".pfx", ".sqlite", ".sqlite3", ".db",
              ".zip", ".tar", ".gz", ".parquet", ".har", ".log", ".jsonl"}
patterns = {
    "wallet key": rb"""(?im)\b(?:metamask_pk|polymarket_pk|private_?key|wallet_?key)["']?\s*[:=]\s*["']?(?:0x)?[a-f0-9]{64}\b""",
    "private key": rb"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----",
    "provider token": rb"\b(?:AKIA[A-Z0-9]{16}|ASIA[A-Z0-9]{16}|(?:github_pat_|gh[pousr]_|sk-(?:proj-|ant-)?|sk_live_|xox[baprs]-|hf_|AIza|glpat-|npm_)[A-Za-z0-9_-]{18,})",
    "RPC token": rb"(?:rpc\.ankr\.com/[\w-]+/|alchemy\.com/v2/|infura\.io/v3/)[\w-]{12,}",
    "embedded password": rb"(?i)(?:postgres(?:ql)?|mysql|redis|https?|mongodb)://[^\s/:@]+:[^\s/@]{5,}@",
    "credential assignment": rb"""(?im)\b[\w-]*(?:private_?key|_pk|api_?key|passphrase|api_?secret|secret|password|mnemonic|seed_phrase|access_token|auth_token|encryption_key|jwt_secret_key|secret_access_key)["']?[ \t]*[:=][ \t]*(?:["']|(?=[\w+/=-]{15,}[ \t]*$))([A-Za-z0-9._/~+:-]{12,}=*)""",
}
rules = {name: re.compile(pattern) for name, pattern in patterns.items()}

def git(*args):
    return subprocess.check_output(["git", *args])

def main():
    with subprocess.Popen(["git", "cat-file", "--batch"], stdin=subprocess.PIPE, stdout=subprocess.PIPE) as blobs:
        try:
            return inspect_index(blobs)
        finally:
            blobs.stdin.close()

def inspect_index(blobs):
    failed = False
    for entry in git("ls-files", "-sz").split(b"\0"):
        if not entry:
            continue
        meta, raw = entry.split(b"\t", 1)
        mode, oid, stage = meta.split()
        path = PurePosixPath(raw.decode(errors="replace"))
        name = path.name.lower()
        if stage != b"0" or mode not in (b"100644", b"100755"):
            print(f"Unresolved entry, link or submodule: {path}")
            failed = True
            continue
        if ((name.startswith((".env", ".dbenv")) and name != ".env.example")
                or name in blocked or path.suffix.lower() in extensions):
            print(f"Private file or export: {path}")
            failed = True
            continue
        blobs.stdin.write(oid + b"\n")
        blobs.stdin.flush()
        header = blobs.stdout.readline().split()
        if len(header) != 3 or header[0] != oid or header[1] != b"blob":
            raise RuntimeError(f"Cannot read {path}")
        size = int(header[2])
        data = blobs.stdout.read(size)
        if len(data) != size or blobs.stdout.read(1) != b"\n":
            raise RuntimeError(f"Truncated data for {path}")
        for rule, regex in rules.items():
            for match in regex.finditer(data):
                if match.lastindex and match[1] in (b"YourApiKeyToken", b"replace_me_locally"):
                    continue
                line = data.count(b"\n", 0, match.start()) + 1
                print(f"{path}:{line} — possible {rule}")
                failed = True
                break
    return int(failed)

if __name__ == "__main__":
    sys.exit(main())
