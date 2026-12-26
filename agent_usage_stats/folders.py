"""Projects for the sessions that T3 Code does not know: the git repository of the folder a session worked in.

attribute.py finds a project by folder in `t3_projects` and `t3_project_paths`. This module adds a row there for every
working folder outside T3 Code's own projects and worktrees, so sessions started in a terminal get a project too. A
folder of the same repository as a T3 Code project has the same key, so both are one project."""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path

from .attribute import normal_path
from .common import ENV
from .t3db import _folder, project_key

PREFIX = "folder:"  # of the project ids made here
HOME = "(home folder)"  # its own name is the user's name


def repository(folder: Path) -> Path | None:
    """The main folder of the git repository around a folder; for a linked worktree, that of its repository."""
    for place in (folder, *folder.parents):
        marker = place / ".git"
        try:
            if marker.is_dir():
                return place
            if marker.is_file():
                target = marker.read_text(encoding="utf-8", errors="replace").partition("gitdir:")[2].strip()
                main = re.match(r"(.+)[\\/]\.git[\\/]worktrees[\\/][^\\/]+$", target)
                return Path(main[1]) if main else place
        except OSError:
            return None
    return None


def _inside(path: str, folders: set[str]) -> bool:
    while path:
        if path in folders:
            return True
        path = path.rpartition("/")[0]
    return False


def add_folders(connection: sqlite3.Connection, home: Path, again: bool) -> int:
    """Add the folders that are new; `again` looks at the known ones too, whose git remote may have changed. Returns
    how many were looked at."""
    at_home = normal_path(str(home))
    known, own = set(), set()
    for path, project_id in connection.execute("SELECT path, project_id FROM t3_project_paths WHERE env = ?", (ENV,)):
        (own if project_id.startswith(PREFIX) else known).add(normal_path(path))
    known.discard(at_home)  # a T3 Code project of the whole home folder does not own every folder in it
    rows = {}
    for (cwd,) in connection.execute(
        "SELECT DISTINCT cwd FROM token_events WHERE env = ? AND cwd IS NOT NULL AND cwd != ''", (ENV,)
    ):
        path = normal_path(cwd)
        if _inside(path, known) or (path in own and not again):
            continue
        folder = Path(cwd)
        root = None if path == at_home else repository(folder)
        if path == at_home or root == home:
            key, source = HOME, "folder"
        else:
            found = project_key(str(root or folder))
            if found is None and path in own:
                continue  # the folder is gone: keep what was known
            key, source = found or (_folder(cwd), "folder")
        rows[cwd] = (key, source)
    with connection:
        for cwd, (key, source) in rows.items():
            project = PREFIX + normal_path(cwd)
            connection.execute(
                "INSERT INTO t3_projects (env, project_id, project_key, key_source, title, workspace_root, created_at,"
                " updated_at) VALUES (?, ?, ?, ?, ?, ?, '', '') ON CONFLICT (env, project_id) DO UPDATE SET"
                " project_key = excluded.project_key, key_source = excluded.key_source, title = excluded.title",
                (ENV, project, key, source, key.rpartition("/")[2], cwd),
            )
            # Never "in use" at any moment, so a T3 Code project that later gets this folder goes first.
            connection.execute(
                "INSERT OR IGNORE INTO t3_project_paths VALUES (?, ?, ?, 'workspace', '9', '')", (ENV, cwd, project)
            )
    return len(rows)
