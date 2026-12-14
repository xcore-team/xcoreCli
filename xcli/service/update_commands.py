"""xcli service update check / apply — voir xcli/_updates.py (logique commune
aux plugins et aux extensions de service)."""
from __future__ import annotations

from typer import Typer

from xcli._updates import Catalog, register as _register

from .install_commands import _marketplace_install
from .shared import services_dir

CATALOG = Catalog(
    kind='service',
    label='service extension',
    prefix='/app/xservices/services',
    batch_key='services',
    base_dir=services_dir,
    install=_marketplace_install,
    command='xcli service',
)


def register(app: Typer) -> None:
    _register(app, CATALOG)
