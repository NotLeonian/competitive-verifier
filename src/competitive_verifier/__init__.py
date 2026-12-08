from importlib import import_module
from types import ModuleType
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from . import oj as oj
else:

    def __getattr__(name: str) -> ModuleType:
        # oj also imports the verification models. Load it on first use.
        if name == "oj":
            return import_module(".oj", __name__)
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
