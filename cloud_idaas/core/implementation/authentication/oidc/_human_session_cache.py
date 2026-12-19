"""Private, context-bound local sessions for explicit human authentication."""

import hashlib
import json
import logging
import math
import os
import re
import stat
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from cloud_idaas.core.credential import IDaaSTokenResponse
from cloud_idaas.core.exceptions import CredentialException

logger = logging.getLogger(__name__)
_LIMIT = 1024 * 1024
SessionSnapshot = tuple[IDaaSTokenResponse, str]


class HumanSessionCache:
    def __init__(
        self, identity: dict[str, str], path: Optional[str] = None, *, cancelled: Optional[threading.Event] = None
    ) -> None:
        self.identity = dict(identity)
        self._path = path
        self._cancelled = cancelled if cancelled is not None else threading.Event()

    def _location(self) -> Path:
        explicit = self._path or os.environ.get("CLOUD_IDAAS_HUMAN_CREDENTIAL_CACHE_PATH")
        if explicit:
            return Path(explicit).expanduser().absolute()
        digest = hashlib.sha256(json.dumps(self.identity, sort_keys=True).encode()).hexdigest()
        return Path.home() / ".cloud_idaas" / "human-cache" / f"{digest}.json"

    def _directory(self, path: Path, create: bool) -> int:
        if os.name != "posix":
            raise OSError("Private POSIX cache unavailable")
        if create:
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        info = os.fstat(fd)
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            os.close(fd)
            raise OSError("Cache directory is not private")
        return fd

    def read(self) -> Optional[SessionSnapshot]:
        try:
            path = self._location()
            directory = self._directory(path, False)
            try:
                fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
                with os.fdopen(fd, "rb") as stream:
                    info = os.fstat(stream.fileno())
                    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                        return None
                    data = stream.read(_LIMIT + 1)
                if len(data) > _LIMIT:
                    return None
                value = json.loads(data)
                if not isinstance(value, dict) or value.get("identity") != self.identity:
                    return None
                token = self._token(value.get("token"))
                if token is None:
                    return None
                session_id = value.get("sessionId")
                if session_id is None:
                    # Bind pre-upgrade snapshots to their original credential.
                    seed = token.refresh_token or token.access_token
                    if not seed:
                        return None
                    session_id = hashlib.sha256(seed.encode()).hexdigest()
                if not isinstance(session_id, str) or not re.fullmatch(r"[0-9a-f]{32}|[0-9a-f]{64}", session_id):
                    return None
                return token, session_id
            finally:
                os.close(directory)
        except (OSError, ValueError, TypeError, OverflowError, CredentialException):
            return None

    @staticmethod
    def _token(value: object) -> Optional[IDaaSTokenResponse]:
        if not isinstance(value, dict):
            return None
        token = IDaaSTokenResponse.from_dict(value)
        if not isinstance(token.access_token, str) or not token.access_token.strip() or token.token_type != "Bearer":
            return None
        for seconds in (token.expires_at, token.expires_in):
            if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or not math.isfinite(seconds):
                return None
            if seconds <= 0:
                return None
        for value in (token.refresh_token, token.id_token):
            if value is not None and (not isinstance(value, str) or not value.strip()):
                return None
        if token.expires_at is None:
            return None
        # Reject dates outside the range used by the in-memory refresh schedule.
        datetime.fromtimestamp(token.expires_at, timezone.utc)
        datetime.fromtimestamp(token.expires_at - token.expires_in / 3, timezone.utc)
        return token

    def discard(self, expected: SessionSnapshot) -> None:
        """Remove only the rejected generation, never a concurrent rotation or login."""
        try:
            path = self._location()
            directory = self._directory(path, False)
            try:
                self._lock_directory(directory)
                if self.read() == expected:
                    os.unlink(path.name, dir_fd=directory)
            finally:
                os.close(directory)
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError):
            logger.warning("human_cache_invalidation_failed")

    def write(
        self,
        token: IDaaSTokenResponse,
        session_id: Optional[str] = None,
        expected: Optional[SessionSnapshot] = None,
        *,
        only_if_missing: bool = False,
    ) -> bool:
        try:
            return self._write(token, session_id or uuid.uuid4().hex, expected, only_if_missing)
        except (OSError, ValueError, TypeError):
            logger.warning("human_cache_write_failed")
            return False

    def _write(
        self, token: IDaaSTokenResponse, session_id: str, expected: Optional[SessionSnapshot], only_if_missing: bool
    ) -> bool:
        path = self._location()
        directory = self._directory(path, True)
        temporary = ".session-" + uuid.uuid4().hex
        try:
            self._lock_directory(directory)
            try:
                existing = os.stat(path.name, dir_fd=directory, follow_symlinks=False)
            except FileNotFoundError:
                existing = None
            if only_if_missing and existing is not None:
                return False
            if expected is not None and not self._can_replace(expected, session_id, token):
                return False
            if existing is not None and (
                not stat.S_ISREG(existing.st_mode) or existing.st_uid != os.getuid() or existing.st_mode & 0o077
            ):
                raise OSError("Unsafe cache target")
            session_token = token.to_dict()
            # Resume the same session deadline, including its subsecond precision.
            session_token["expires_at"] = token.expires_at
            payload = json.dumps({"identity": self.identity, "sessionId": session_id, "token": session_token}).encode()
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
            with os.fdopen(fd, "wb") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            if not self._cancelled.is_set():
                os.replace(temporary, path.name, src_dir_fd=directory, dst_dir_fd=directory)
                return True
            return False
        finally:
            try:
                os.unlink(temporary, dir_fd=directory)
            except FileNotFoundError:
                pass
            os.close(directory)

    def _can_replace(self, expected: SessionSnapshot, session_id: str, token: IDaaSTokenResponse) -> bool:
        snapshot = self.read()
        if snapshot is None or snapshot[1] != expected[1]:
            return False
        current, previous = snapshot[0], expected[0]
        # A replacement login may only supersede the exact snapshot it observed.
        if session_id != expected[1] or token.refresh_token == previous.refresh_token:
            return current == previous
        return current.refresh_token == previous.refresh_token

    def _lock_directory(self, directory: int) -> None:
        import fcntl

        # The directory inode remains stable across atomic session file replacement.
        for _ in range(10):
            if self._cancelled.is_set():
                break
            try:
                fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return
            except BlockingIOError:
                self._cancelled.wait(0.01)
        raise OSError("Session cache lock unavailable")
