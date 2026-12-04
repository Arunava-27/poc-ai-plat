"""Saved conversations, kept in the user's home folder, one directory per project."""
import hashlib
import json
import os
import tempfile
import time
import uuid
from pathlib import Path

KEEP = 30  # sessions kept per project


def project_key(project):
    """A short, stable file name for a project folder."""
    return hashlib.sha256(os.path.normcase(str(project)).encode()).hexdigest()[:16]


class SessionStore:
    def __init__(self, base, project):
        self.folder = Path(base) / project_key(project)

    def new_id(self):
        return time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:4]

    def path(self, session_id):
        return self.folder / f"{session_id}.json"

    def save(self, session_id, data):
        self.folder.mkdir(parents=True, exist_ok=True)
        # written to a temporary file first, so a crash cannot leave half a session behind
        handle, temporary = tempfile.mkstemp(dir=self.folder, suffix=".tmp")
        with os.fdopen(handle, "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.replace(temporary, self.path(session_id))
        for old in self._files()[KEEP:]:
            old.unlink()

    def load(self, session_id):
        try:
            data = json.loads(self.path(session_id).read_text(encoding="utf-8"))
            if not all(isinstance(data[k], list) for k in ("prompts", "messages", "turns")):
                raise ValueError("wrong shape")
        except (ValueError, KeyError, TypeError) as e:
            raise OSError(f"That saved session is damaged: {e}") from e
        return data

    def _files(self):
        """Newest first."""
        return sorted(self.folder.glob("*.json"), key=lambda p: (p.stat().st_mtime_ns, p.name), reverse=True)

    def list(self):
        found = []
        for file in self._files():
            try:
                data = self.load(file.stem)
            except OSError:
                continue
            found.append({"id": file.stem, "prompts": data["prompts"],
                          "when": time.strftime("%Y-%m-%d %H:%M", time.localtime(file.stat().st_mtime))})
        return found
