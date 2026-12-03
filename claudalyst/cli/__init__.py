"""The `claudalyst` command line.

Used by the hook to start a worker and by the in-session learn skill to review, confirm,
remove, restore and correct learned items. Exit codes: 0 done, 1 refused, 2 bad usage.

Help lists commands by task and gives each command its own usage and parameters. Refusals
carry fixed reason codes, with explanations on a terminal. Scripts receive the reason line
(`claudalyst: <code>`), one line per change, or the requested data.
"""

from .common import (FILE_MAX_BYTES, BUSY_TIMEOUT_S, RETRIES, GIT_TIMEOUT_S, BACKFILL_DAYS,
                     BACKFILL_DAYS_MAX, DAY_S, HINT_MAX, RECENT_RUNS, RECENT_FAILURES, PAUSED_AT,
                     MTIME_SLACK_S, USAGE, _HELP_FLAGS, _STORE_ERRORS, _REPO_CHARS, _REPO_MAX,
                     _SESSION_ID, _CODE, _Usage, _say, _refuse, _parse, _RECEIPT, _PAGE, _ids,
                     _repo, _home, _Context, _Progress, _retrying, _read_fields, _cwd,
                     _hook_context, _Target, _target, _session, _recorded_account, _clean_hint,
                     _ensure_repo, _is_terminal)
from .learned import (_review, _proposal, _confirm, _Act, _Check, _check_each, _move, _decide,
                      _edit, _save)
from .capture import _capture
from .pause import (_pause_rows, _grown, _folders_before_pause, _own_checkout, _queue_before_pause,
                    _paused_at, _skip_paused_period, _end_paused_period, _Found,
                    _unrecorded_sessions, _runs_in, _Scan, _scan_before_resume, _end_unrecorded,
                    _pause)
from .status import _counts, _stamp, _account_view, _run_view, _pending_jobs, _status
from .backfill import (_days, _transcripts, _belongs, effectively_paused, discover_sessions,
                       _backfill, _queue_backfill)
from .setup import _write_settings, _config, _init
from .removal import (_is_store, _checkout_repo, _purge_checkout, _still_kept, _judge_kept,
                      _skills_moved, _removed_if_empty, _skipped_missing, _shown_path, _unlink,
                      _remove_folder, _RootId, _Left, _remove_store, _remove_root, _LEFT_NAME,
                      _TOKEN_ATTR, _NO_ATTR, _set_token, _token_of, _left_path, _root_identity,
                      _write_left, _left_beside, _drop_left_beside, _store_entries_left,
                      _database_left, _PURGE_SKIPPED, _mark_store_again, _skipped_before)
from .purge import (_take_store_locks, _mark_purging, _purge, _finish_purge, _root_is_recorded,
                    _remove_left_root, _LOCK_FILE, _lock_files, _empty_tree, _say_left,
                    _say_root_left, _say_root_unidentified, _purge_held, _checkpointed)
from .commands import (_worker, _upkeep, COMMANDS, _LIFECYCLE, _dispatch,
                       _lifecycle_command, _app_command, _dispatch_held, _stop, _with_config_dir,
                       main)

# The terminal app reaches these through the command line, as it did when it was one module.
from ..accounts import shell_account
from ..gate import skip_reason
from ..transcript import complete_size
