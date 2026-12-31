"""Source identity shared by job keys, runners and saved execution manifests."""
from pathlib import Path
from .data import digest


def source_files(root=None):
    root = Path(root) if root is not None else Path(__file__).resolve().parents[3]
    backtesting = root/'server/backtesting'
    files = {p.name:p for p in sorted((backtesting/'infra').glob('*.py'))}
    for p in sorted((backtesting/'strategies').glob('*/*.py')):
        files[str(p.relative_to(backtesting))] = p
    return files


def source_hashes(root=None):
    return {name:digest(path) for name,path in source_files(root).items()}
