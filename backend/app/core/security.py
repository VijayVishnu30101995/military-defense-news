from pwdlib import PasswordHash
from pwdlib.exceptions import UnknownHashError
from pwdlib.hashers.argon2 import Argon2Hasher

# OWASP's recommended Argon2id settings (19 MiB, 2 passes, 1 lane). pwdlib's default
# (64 MiB, 3 passes, 4 lanes) takes 1-2 seconds per login on a small shared-CPU host.
# Hashes made with the old settings still verify; verify_and_update rehashes them.
password_hash = PasswordHash((Argon2Hasher(time_cost=2, memory_cost=19456, parallelism=1),))


def hash_password(password: str) -> str:
    return password_hash.hash(password)


def verify_password(password: str, hashed_password: str) -> bool:
    try:
        return password_hash.verify(password, hashed_password)
    except UnknownHashError:
        return False


def verify_and_update_password(password: str, hashed_password: str) -> tuple[bool, str | None]:
    """Check a password; also return a new hash when the stored one uses outdated settings."""
    try:
        return password_hash.verify_and_update(password, hashed_password)
    except UnknownHashError:
        return False, None
