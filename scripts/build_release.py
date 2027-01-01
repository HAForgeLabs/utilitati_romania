"""Generate the root-layout HACS release asset, excluding local tests and backups."""
from pathlib import Path
import sys
import zipfile

ROOT = Path(__file__).resolve().parents[1]
COMPONENT = ROOT / "custom_components" / "utilitati_romania"


def included(path: Path) -> bool:
    return (
        path.is_file()
        and "__pycache__" not in path.relative_to(COMPONENT).parts
        and not path.name.startswith(("test_", "LOCAL_"))
        and path.suffix not in {".bak", ".pyc", ".pyo"}
    )


if __name__ == "__main__":
    destination = Path(sys.argv[1] if len(sys.argv) > 1 else "utilitati_romania.zip").resolve()
    with zipfile.ZipFile(destination, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(COMPONENT.rglob("*")):
            if included(path):
                archive.write(path, path.relative_to(COMPONENT))
        for name in ("LICENSE", "NOTICE"):
            if not (COMPONENT / name).exists():
                archive.write(ROOT / name, name)
    with zipfile.ZipFile(destination) as archive:
        assert archive.testzip() is None
        assert "manifest.json" in archive.namelist()
    print(destination)
