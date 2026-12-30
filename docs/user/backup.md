# Back up and restore a Callboard store

Callboard stores its database at `$XDG_DATA_HOME/callboard/callboard.sqlite`. If `XDG_DATA_HOME`
is unset or empty, it uses `$HOME/.local/share/callboard/callboard.sqlite`; an `XDG_DATA_HOME`
override must be absolute. There is no separate database-path override. Run the following in the
same environment used by the Callboard launcher to resolve the data directory:

```sh
cb_data=$(python3 - <<'PY'
import os
from pathlib import Path

xdg = os.environ.get("XDG_DATA_HOME", "")
base = Path(xdg) if xdg else Path(os.environ.get("HOME") or Path.home()) / ".local" / "share"
if not base.is_absolute():
    raise SystemExit("XDG_DATA_HOME must be absolute")
print(base / "callboard")
PY
) && printf '%s\n' "$cb_data/callboard.sqlite"
```

Before upgrading, stop all Callboard clients and federation receivers using this store, and keep
them and all peer exchanges stopped through upgrade verification and the rollback decision. This
also keeps attachment files in step with the database. Choose
a private backup directory outside the data directory. This example creates a new directory in
`$HOME`; preserve its printed path for a possible rollback:

```sh
cb_backup="$HOME/callboard-backup-$(date +%Y%m%d-%H%M%S)"
(
  set -eu
  umask 077
  : "${cb_data:?Resolve the data directory first}"
  mkdir -m 700 "$cb_backup"
  python3 - "$cb_data" "$cb_backup" <<'PY'
import os
import sqlite3
import sys
from pathlib import Path

source = Path(sys.argv[1]) / "callboard.sqlite"
target = Path(sys.argv[2]) / "callboard.sqlite"
if not source.is_file():
    raise SystemExit(f"store not found: {source}")
fd = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
os.close(fd)
with sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True) as src:
    with sqlite3.connect(target) as dst:
        src.backup(dst)
        if dst.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise SystemExit("backup integrity check failed")
PY
  if [ -d "$cb_data/attachments" ]; then
    cp -pR "$cb_data/attachments" "$cb_backup/attachments"
  fi
  printf 'Backup: %s\n' "$cb_backup"
)
```

SQLite's backup API includes committed changes still in the WAL. Copying `callboard.sqlite` alone
with `cp` can omit them. If any step fails, do not upgrade: inspect the error and create a fresh
backup directory. This copy includes the database and attachments; config is separate under
`$XDG_CONFIG_HOME/callboard` (default `~/.config/callboard`). Keep a copy of that config too,
and retain any data-directory trace logs separately if needed.

## Restore for rollback

Schema 23 cannot be read by any Callboard released before it, including 0.3.0, 0.4.0, 0.5.0 and 0.6.0, and
the upgrade is one-way. Upgrade every executable that opens the store together. Restoring the pre-upgrade copy
loses database and attachment changes made after that copy. A backup from before redaction can
restore the original message body. So can one from before `callboard delete <id>`, and it drops the record of
that deletion. Neither operation creates an automatic copy of the original. Stop
every Callboard client and federation receiver using the store before restoring. If peer exchanges have resumed since the
backup, do not restore one side alone: coordinate peer reconciliation because group positions and
membership revisions may have diverged. Set `cb_data` as above and `cb_backup` to
the printed backup directory. Verify the backup and preserve the entire current data directory,
including any WAL and shared-memory files, before placing the copy:

```sh
(
  set -eu
  umask 077
  : "${cb_data:?Resolve the data directory first}"
  : "${cb_backup:?Set the backup directory first}"
  test -d "$cb_data"
  test ! -e "$cb_data.before-restore"
  python3 - "$cb_backup/callboard.sqlite" <<'PY'
import sqlite3
import sys
from pathlib import Path

source = Path(sys.argv[1])
if not source.is_file():
    raise SystemExit(f"backup not found: {source}")
with sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True) as conn:
    if conn.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
        raise SystemExit("backup integrity check failed")
PY
  mv "$cb_data" "$cb_data.before-restore"
  mkdir -m 700 "$cb_data"
  cp -p "$cb_backup/callboard.sqlite" "$cb_data/callboard.sqlite"
  if [ -d "$cb_backup/attachments" ]; then
    cp -pR "$cb_backup/attachments" "$cb_data/attachments"
  fi
)
```

Do not put old `-wal` or `-shm` files beside the restored database. The moved
`.before-restore` directory is retained for recovery if restore is interrupted or later data is
needed. Restore the matching config. Before starting an older binary, remove every key it does not
know, for example `[autojoin]` and its `[[autojoin.skip]]` rules before 0.7.0 and
`auto_reclaim_handles` before 0.5.0. Check the binary's version with
`callboard --version`, which does not read the config, and check the config with
`callboard doctor`; only then restart the appropriate Callboard processes.
