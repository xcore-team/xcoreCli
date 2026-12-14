"""xcli plugin update check / apply — voir xcli/_updates.py (logique commune
aux plugins et aux extensions de service)."""
from __future__ import annotations

from typer import Typer

from xcli._updates import Catalog, register as _register

from .install_commands import _marketplace_install
from .shared import plugins_dir

CATALOG = Catalog(
    kind='plugin',
    label='plugin',
    prefix='/app/marketplace/plugins',
    batch_key='plugins',
    base_dir=plugins_dir,
    install=_marketplace_install,
    command='xcli plugin',
)


def register(app: Typer) -> None:
    _register(app, CATALOG)
