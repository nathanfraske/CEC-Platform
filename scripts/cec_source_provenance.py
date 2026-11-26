"""Read-only exact source signature verification shared by engineering evidence."""
import hashlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def signature_unchanged(signature):
    """Check every declared file, including missing/deleted inputs."""
    return all((ROOT / row['path']).is_file()
               and hashlib.sha256((ROOT / row['path']).read_bytes()).hexdigest() == row['sha256']
               for row in signature['files'])
