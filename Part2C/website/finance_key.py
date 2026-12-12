"""Provision the local tuition encryption key separately from the application."""
import os
from pathlib import Path

from cryptography.hazmat.primitives.ciphers.aead import AESGCM


def key_path():
    configured = os.environ.get("SIS_FINANCE_KEY_FILE")
    if configured:
        path = Path(configured).expanduser()
        if not path.is_absolute():
            raise ValueError("SIS_FINANCE_KEY_FILE must be an absolute path.")
    else:
        config_dir = Path(os.environ.get("LOCALAPPDATA") or Path.home() / ".config")
        path = config_dir / "CS370-SIS" / "finance-v1.key"
    path = path.resolve()
    if path.is_relative_to(Path(__file__).resolve().parents[1]):
        raise ValueError("Choose a key location outside the project directory.")
    return path


def create_key():
    path = key_path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(AESGCM.generate_key(bit_length=256))


if __name__ == "__main__":
    try:
        create_key()
    except FileExistsError:
        raise SystemExit("An existing key was preserved. Reuse it for its database.")
    except (OSError, ValueError) as exc:
        raise SystemExit("Could not create the key. Check the external key path and permissions.") from None
    print("Created the external 256-bit tuition key.")
