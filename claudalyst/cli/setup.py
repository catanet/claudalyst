"""`config` and `init`: show and change settings."""

from typing import Dict, Mapping, Sequence, TextIO

from .. import review, settings
from .common import _Context, _Usage, _say


def _write_settings(ctx: _Context, changes: Mapping[str, str]) -> None:
    """Write the changes and mark the settings offered, in one write; refused on failure."""
    code = settings.write(ctx.paths.config, changes, ctx.paths.locks / settings.LOCK_NAME)
    if code is not None:
        raise review.Refused(code)


def _config(args: Sequence[str], ctx: _Context, stdout: TextIO) -> int:
    """`config` prints the settings; `config set KEY VALUE` changes one."""
    if any(a.startswith("-") for a in args[:2]):
        raise _Usage()
    if not args:
        for line in settings.show(ctx.cfg):
            _say(stdout, line)
        return 0
    if len(args) != 3 or args[0] != "set":
        raise _Usage()
    _write_settings(ctx, {args[1]: args[2]})
    _say(stdout, "set %s %s" % (args[1], args[2]))
    return 0


def _init(args: Sequence[str], ctx: _Context, stdout: TextIO, stdin: TextIO) -> int:
    """Offer the settings: asked one by one on a terminal, otherwise listed with how to set
    them. Either way the settings count as offered afterward."""
    if args:
        raise _Usage()
    from ..app.ui import Canceled, Ui
    ui = Ui.for_streams(stdin, stdout, ctx.env)
    if ui.interactive:
        from ..app.screens import init_flow
        try:
            with ui.workspace(ctx):
                init_flow(ui, ctx)
        except Canceled:
            pass
        return 0
    else:
        chosen = {}  # type: Dict[str, str]
        for line in settings.show(ctx.cfg):
            _say(stdout, line)
        _say(stdout, settings.CHANGE_HINT)
    _write_settings(ctx, chosen)
    return 0
