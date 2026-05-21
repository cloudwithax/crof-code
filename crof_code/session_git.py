"""Per-session git snapshots for revert.

Each session gets a private ``git`` directory at
``~/.crof/sessions/<id>/git/`` configured as a bare repo whose
work-tree is the user's ``cwd``. The user's pre-existing repo (if any)
is untouched — we only point at ``cwd`` as a work-tree for `git add`,
`commit`, `reset`.

Snapshots are taken just before each user turn so a click-to-revert can
restore files to the state right before that prompt was sent. The
project's own ``.gitignore`` is honoured; a built-in exclude list in
``info/exclude`` covers common heavy paths (node_modules, .venv, etc.).

If ``git`` isn't installed or init fails, the module degrades silently:
``SessionGit.available`` stays False and ``snapshot()`` / ``revert()`` are
no-ops. Callers should branch on ``available``.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Optional

from crof_code.config import SESSIONS_DIR

# Layered on top of the project's own .gitignore so the shadow repo
# doesn't try to track dependency trees, build artefacts, or caches.
_DEFAULT_EXCLUDES = """\
.venv/
venv/
env/
node_modules/
__pycache__/
*.pyc
.pytest_cache/
.mypy_cache/
.ruff_cache/
.tox/
.cache/
dist/
build/
target/
out/
*.egg-info/
.next/
.nuxt/
.parcel-cache/
.gradle/
.idea/
.vscode/
.DS_Store
.coverage
htmlcov/
*.log
"""


def _git_available() -> bool:
    try:
        subprocess.run(
            ["git", "--version"], check=True,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        return True
    except (FileNotFoundError, subprocess.CalledProcessError):
        return False


class SessionGit:
    """Shadow git for a single session.

    The git dir lives at ``SESSIONS_DIR/<id>/git`` (a bare-style repo);
    operations pass ``--work-tree=<cwd>`` so commits/reset target cwd.
    """

    def __init__(self, session_id: str, cwd: Path):
        self.session_id = session_id
        self.cwd = Path(cwd)
        self.git_dir = SESSIONS_DIR / session_id / "git"
        self.available: bool = False
        self.error: Optional[str] = None

    # ---- lifecycle ----

    def init(self) -> bool:
        """Initialise the shadow repo. Returns True on success, False (and
        sets ``error``) on failure. Safe to call on a pre-existing dir."""
        if not _git_available():
            self.error = "git binary not found"
            return False
        try:
            self.git_dir.parent.mkdir(parents=True, exist_ok=True)
            if not (self.git_dir / "HEAD").exists():
                r = subprocess.run(
                    ["git", "init", "--bare", "--initial-branch=session",
                     str(self.git_dir)],
                    capture_output=True, text=True,
                )
                if r.returncode != 0:
                    self.error = (r.stderr or r.stdout)[:200]
                    return False
                (self.git_dir / "info").mkdir(parents=True, exist_ok=True)
                (self.git_dir / "info" / "exclude").write_text(_DEFAULT_EXCLUDES)
                self._run(["config", "user.email", "crof-code@localhost"])
                self._run(["config", "user.name", "crof code"])
                self._run(["config", "commit.gpgsign", "false"])
                self._run(["config", "advice.detachedHead", "false"])
            self.available = True
            return True
        except (subprocess.CalledProcessError, OSError) as e:
            self.error = str(e)[:200]
            return False

    # ---- ops ----

    def snapshot(self, label: str) -> Optional[str]:
        """Stage everything in cwd and commit (allowing empty). Returns the
        new HEAD sha, or None on failure."""
        if not self.available:
            return None
        try:
            self._run(["add", "-A"], check=False)
            r = self._run(
                ["commit", "-m", label, "--allow-empty", "--quiet"],
                check=False,
            )
            if r.returncode != 0:
                # Couldn't commit — fall back to HEAD if one exists so the
                # caller still has a sha to revert to.
                head = self._run(["rev-parse", "HEAD"], check=False)
                if head.returncode == 0:
                    return head.stdout.decode().strip() or None
                return None
            head = self._run(["rev-parse", "HEAD"], check=False)
            if head.returncode != 0:
                return None
            return head.stdout.decode().strip() or None
        except (subprocess.CalledProcessError, OSError):
            return None

    def revert(self, sha: str) -> bool:
        """Reset the work-tree to *sha* and remove any untracked files."""
        if not self.available or not sha:
            return False
        try:
            r = self._run(["reset", "--hard", sha, "--quiet"], check=False)
            if r.returncode != 0:
                return False
            # Remove untracked files that appeared after the snapshot.
            self._run(["clean", "-fd", "--quiet"], check=False)
            return True
        except (subprocess.CalledProcessError, OSError):
            return False

    # ---- helpers ----

    def _run(self, args: list[str], *, check: bool = True) -> subprocess.CompletedProcess:
        env = os.environ.copy()
        cmd = [
            "git",
            "--git-dir", str(self.git_dir),
            "--work-tree", str(self.cwd),
        ] + args
        return subprocess.run(cmd, check=check, capture_output=True, env=env)
