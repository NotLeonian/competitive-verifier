from importlib import import_module as _import_module
from types import ModuleType as _ModuleType
from typing import TYPE_CHECKING as _TYPE_CHECKING

__all__ = ["oj"]


def __dir__() -> list[str]:
    return sorted(globals().keys() | __all__)


if _TYPE_CHECKING:
    from . import oj
else:

    def __getattr__(name: str) -> _ModuleType:
        # oj also imports the verification models. Load it on first use.
        if name == "oj":
            return _import_module(".oj", __name__)
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
