"""Test package for Claudalyst."""

import importlib
import sys
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

_ABSENT = object()


class _OneModule(types.ModuleType):
    """A package split from one module, which tests patch as that module.

    Assigning one of its names, as `mock.patch.object(worker, ...)` does, assigns it in every part
    of the package that holds the same object, so the patch reaches each call it reached before
    the split. A name the package does not hold (one its parts import from elsewhere) is refused
    by `mock.patch.object` as missing; `tests.helpers.patch_shared` replaces those.
    """

    def __setattr__(self, name: str, value: object) -> None:
        held = self.__dict__.get(name, _ABSENT)
        if held is not _ABSENT and not isinstance(held, types.ModuleType):
            prefix = self.__name__ + "."
            for module_name, part in list(sys.modules.items()):
                if module_name.startswith(prefix) and part is not None \
                        and vars(part).get(name, _ABSENT) is held:
                    vars(part)[name] = value
        super().__setattr__(name, value)


for _package in ("claudalyst.cli", "claudalyst.worker"):
    importlib.import_module(_package).__class__ = _OneModule
