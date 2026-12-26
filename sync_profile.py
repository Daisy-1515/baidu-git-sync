"""Public defaults. No source is selected and no authorization is loaded on import."""
from pathlib import Path

import baidu_adapter as baidu

ROOTS = ()
CLOUD = ""
TRUSTED_WORKTREE = None
INCLUDE_METADATA = False
STATE = Path.home() / ".baidu-git-sync" / "git-sync.sqlite3"
SUMMARY = STATE.with_name("git-sync-summary.json")
