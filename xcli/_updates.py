"""Mises à jour depuis le marketplace — commun aux plugins et aux extensions.

S'appuie sur les endpoints dédiés du marketplace (clé API, aucun compteur
incrémenté) :

    GET  {prefix}/{slug}/updates?current=X
    POST {prefix}/updates            {"plugins"|"services": [{slug, version}]}

Ils renvoient la dernière version *installable* (jamais une version en revue
ou retirée), l'empreinte attendue (`latest_merkle_root`) et signalent quand la
version installée a été retirée (`must_update`, éventuellement `downgrade`).

Un marketplace plus ancien, sans ces endpoints, est encore géré : repli sur
la fiche publique `GET {prefix}/{slug}` (latest_version seulement).
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

import httpx
import typer
import yaml
from rich.markup import escape
from rich.table import Table

from xcli._credentials import get_api_key
from xcli.plugin.shared import console, marketplace_api_base

_BATCH_SIZE = 100


@dataclass(frozen=True)
class Catalog:
    kind: str                     # "plugin" | "service"
    label: str                    # pour les messages : "plugin" | "service extension"
    prefix: str                   # "/app/marketplace/plugins" | "/app/xservices/services"
    batch_key: str                # "plugins" | "services"
    base_dir: Callable[[], Path]
    install: Callable[..., None]  # install(name, version, expected_merkle=None)
    command: str                  # "xcli plugin" | "xcli service"


# ─── Lecture de l'état local ─────────────────────────────────────────────────


def installed_names(catalog: Catalog) -> list[str]:
    root = catalog.base_dir()
    if not root.is_dir():
        return []
    return sorted(
        p.name for p in root.iterdir()
        if p.is_dir() and not p.name.startswith(('_', '.'))
    )


def installed_version(catalog: Catalog, name: str) -> Optional[str]:
    """Version déclarée par le manifeste installé (plugin.yaml, ou service.yaml
    pour une extension), cherché à la racine puis au plus près de celle-ci."""
    root = catalog.base_dir() / name
    candidates = [root / 'plugin.yaml', root / 'service.yaml']
    if not any(c.is_file() for c in candidates) and root.is_dir():
        found = sorted(
            (p for n in ('plugin.yaml', 'service.yaml') for p in root.rglob(n)),
            key=lambda p: len(p.parts),
        )
        candidates = found[:1]
    for manifest in candidates:
        if manifest.is_file():
            try:
                raw = yaml.safe_load(manifest.read_text(encoding='utf-8')) or {}
            except Exception:
                return None
            version = raw.get('version')
            return str(version) if version is not None else None
    return None


# ─── Appels au marketplace ───────────────────────────────────────────────────


def _api_key() -> str:
    key = get_api_key()
    if not key:
        console.print(
            '[red]API key missing.[/red] Run: [cyan]xcli login[/cyan] or '
            '[cyan]xcli config set api-key xdk_...[/cyan]'
        )
        raise typer.Exit(1)
    return key


def _detail(resp: httpx.Response) -> str:
    try:
        return str(resp.json().get('detail') or resp.text[:200])
    except Exception:
        return resp.text[:200]


def _fail(resp: httpx.Response) -> None:
    if resp.status_code == 401:
        console.print('[red]Invalid or revoked API key.[/red] Run: [cyan]xcli login[/cyan]')
    else:
        console.print(f'[red]HTTP {resp.status_code}:[/red] {escape(_detail(resp))}')
    raise typer.Exit(1)


def _legacy_info(catalog: Catalog, slug: str, current: Optional[str]) -> dict[str, Any]:
    """Marketplace sans endpoint /updates : fiche publique, latest_version seul."""
    url = f'{marketplace_api_base()}{catalog.prefix}/{slug}'
    try:
        resp = httpx.get(url, timeout=15, follow_redirects=True)
    except httpx.RequestError as exc:
        console.print(f'[red]Network error:[/red] {exc}')
        raise typer.Exit(1)
    if resp.status_code == 404:
        return {'slug': slug, 'current': current, 'error': 'not_found'}
    if resp.status_code != 200:
        _fail(resp)
    latest = resp.json().get('latest_version')
    available = bool(latest) and latest != current
    return {
        'slug': slug, 'current': current, 'latest_version': latest,
        'latest_merkle_root': None, 'update_available': available,
        'must_update': False, 'downgrade': False, 'current_status': None,
        'newer_versions': [], 'legacy': True,
    }


def _endpoint_missing(resp: httpx.Response) -> bool:
    # Ancien serveur : la route n'existe pas (404 générique « Not Found » —
    # pas le 404 « introuvable » de l'endpoint lui-même) ou mauvaise méthode.
    return resp.status_code == 405 or (
        resp.status_code == 404 and _detail(resp) == 'Not Found'
    )


def fetch_update(catalog: Catalog, slug: str, current: Optional[str]) -> dict[str, Any]:
    """État de mise à jour d'un seul élément ; `error: not_found` s'il est
    inconnu ou inaccessible."""
    url = f'{marketplace_api_base()}{catalog.prefix}/{slug}/updates'
    params = {'current': current} if current else None
    try:
        resp = httpx.get(url, params=params, headers={'X-API-Key': _api_key()},
                         timeout=15, follow_redirects=True)
    except httpx.RequestError as exc:
        console.print(f'[red]Network error:[/red] {exc}')
        raise typer.Exit(1)
    if resp.status_code == 200:
        return resp.json()
    if _endpoint_missing(resp):
        return _legacy_info(catalog, slug, current)
    if resp.status_code == 404:
        return {'slug': slug, 'current': current, 'error': 'not_found'}
    if resp.status_code == 403:
        return {'slug': slug, 'current': current, 'error': 'forbidden', 'detail': _detail(resp)}
    _fail(resp)
    return {}  # pragma: no cover — _fail lève toujours


def fetch_updates(catalog: Catalog, items: list[tuple[str, Optional[str]]]) -> list[dict[str, Any]]:
    """Vérification groupée (par paquets de 100), dans l'ordre de `items`."""
    url = f'{marketplace_api_base()}{catalog.prefix}/updates'
    key = _api_key()
    results: list[dict[str, Any]] = []
    for start in range(0, len(items), _BATCH_SIZE):
        chunk = items[start:start + _BATCH_SIZE]
        body = {catalog.batch_key: [{'slug': s, 'version': v} for s, v in chunk]}
        try:
            resp = httpx.post(url, json=body, headers={'X-API-Key': key},
                              timeout=30, follow_redirects=True)
        except httpx.RequestError as exc:
            console.print(f'[red]Network error:[/red] {exc}')
            raise typer.Exit(1)
        if _endpoint_missing(resp):
            results.extend(_legacy_info(catalog, s, v) for s, v in chunk)
            continue
        if resp.status_code != 200:
            _fail(resp)
        results.extend(resp.json().get(catalog.batch_key, []))
    return results


# ─── Présentation ────────────────────────────────────────────────────────────


def status_label(info: dict[str, Any]) -> str:
    error = info.get('error')
    if error == 'forbidden':
        return '[red]key not allowed[/red]'
    if error or not info.get('latest_version'):
        return '[dim]not on marketplace[/dim]'
    if info.get('must_update'):
        why = 'yanked' if info.get('current_status') == 'yanked' else 'withdrawn'
        arrow = 'downgrade' if info.get('downgrade') else 'update'
        return f'[bold red]{why} — {arrow} required[/bold red]'
    if info.get('update_available'):
        return '[yellow]update available[/yellow]'
    return '[green]up to date[/green]'


def _explain(info: dict[str, Any]) -> None:
    if info.get('must_update'):
        reason = info.get('yanked_reason')
        what = 'was yanked' if info.get('current_status') == 'yanked' else 'is no longer approved'
        console.print(
            f'  [bold red]![/bold red] installed version [magenta]{escape(str(info.get("current")))}[/magenta] '
            f'{what}{": " + escape(reason) if reason else ""}'
        )
    for v in info.get('newer_versions') or []:
        if v.get('changelog'):
            first = str(v['changelog']).strip().splitlines()[0][:100]
            console.print(f'    [dim]{escape(v["version"])} — {escape(first)}[/dim]')


# ─── Commandes ───────────────────────────────────────────────────────────────


def do_update(catalog: Catalog, name: str, target_version: Optional[str], dry_run: bool) -> bool:
    """Met à jour un élément ; renvoie True si une installation a eu lieu (ou
    aurait lieu en --dry-run). Restaure l'ancienne version en cas d'échec."""
    import shutil
    import tempfile

    current = installed_version(catalog, name)
    expected_merkle: Optional[str] = None

    if target_version and target_version != 'latest':
        # Version imposée : le serveur refuse lui-même une version retirée ou
        # en revue (404) — inutile de la valider ici.
        resolved = target_version
        if current == resolved:
            console.print(f'[green]{name}[/green] already at [magenta]{resolved}[/magenta].')
            return False
    else:
        info = fetch_update(catalog, name, current)
        if info.get('error') == 'forbidden':
            console.print(f'[red]{escape(info.get("detail") or "API key not allowed for " + name)}[/red]')
            raise typer.Exit(1)
        if info.get('error') or not info.get('latest_version'):
            console.print(f'[red]No installable version of [cyan]{name}[/cyan] on the marketplace.[/red]')
            raise typer.Exit(1)
        if not info.get('update_available'):
            console.print(f'[green]{name}[/green] already at [magenta]{info["latest_version"]}[/magenta].')
            return False
        resolved = info['latest_version']
        expected_merkle = info.get('latest_merkle_root')
        _explain(info)

    arrow = '[bold red]⇣[/bold red]' if current and resolved != current and _is_downgrade(current, resolved) else '→'
    console.print(f'  [cyan]{name}[/cyan]: [dim]{current}[/dim] {arrow} [magenta]{resolved}[/magenta]')
    if dry_run:
        return True

    path = catalog.base_dir() / name
    backup_dir: Optional[Path] = None
    if path.exists():
        backup_dir = Path(tempfile.mkdtemp(prefix=f'{name}_backup_'))
        shutil.copytree(path, backup_dir / name)
    try:
        catalog.install(name, resolved, expected_merkle=expected_merkle)
    except (Exception, SystemExit) as exc:
        if backup_dir is not None and (backup_dir / name).exists():
            shutil.rmtree(path, ignore_errors=True)
            shutil.copytree(backup_dir / name, path)
            console.print(f'[yellow]⚠[/yellow] Restored [cyan]{name}[/cyan] from backup.')
        if backup_dir is not None:
            shutil.rmtree(backup_dir, ignore_errors=True)
        # typer.Exit / SystemExit : le message a déjà été affiché par l'installateur.
        detail = '' if isinstance(exc, (typer.Exit, SystemExit)) else f': {escape(str(exc))}'
        console.print(f'[red]✗[/red] Update of [cyan]{name}[/cyan] failed{detail} — previous version kept.')
        raise typer.Exit(1) from exc
    if backup_dir is not None:
        shutil.rmtree(backup_dir, ignore_errors=True)
    console.print(f'[green]✓[/green] Updated [cyan]{name}[/cyan] to [magenta]{resolved}[/magenta].')
    return True


def _is_downgrade(current: str, target: str) -> bool:
    try:
        from packaging.version import Version

        return Version(target.lstrip('vV')) < Version(current.lstrip('vV'))
    except Exception:
        return False


def register(app: typer.Typer, catalog: Catalog) -> None:
    noun = catalog.label

    @app.command('check')
    def check() -> None:
        """Check installed items against the marketplace (one batched request)."""
        names = installed_names(catalog)
        if not names:
            console.print(f'[yellow]No installed {noun}s found.[/yellow]')
            return
        items = [(n, installed_version(catalog, n)) for n in names]
        with console.status('Checking marketplace for updates...'):
            results = fetch_updates(catalog, items)

        table = Table(title=f'{noun.capitalize()} update status')
        table.add_column(noun.capitalize(), style='cyan')
        table.add_column('Installed', style='dim')
        table.add_column('Latest', style='magenta')
        table.add_column('Status', justify='center')

        pending = required = 0
        for (name, current), info in zip(items, results):
            label = status_label(info)
            if info.get('update_available'):
                pending += 1
            if info.get('must_update'):
                required += 1
            table.add_row(name, current or '?', info.get('latest_version') or '—', label)
        console.print(table)

        if required:
            console.print(
                f'\n[bold red]{required} installed version(s) were yanked or withdrawn.[/bold red] '
                f'Run [cyan]{catalog.command} update apply --all[/cyan] now.'
            )
        elif pending:
            console.print(
                f'\n[yellow]{pending} update(s) available.[/yellow] '
                f'Run [cyan]{catalog.command} update apply --all[/cyan] to apply.'
            )
        else:
            console.print(f'\n[green]All {noun}s are up to date.[/green]')
        if any(r.get('legacy') for r in results):
            console.print('[dim]Note: this marketplace has no /updates endpoint — yanked versions '
                          'cannot be detected.[/dim]')

    @app.command('apply')
    def apply(
        name: Optional[str] = typer.Argument(None, help=f'{noun.capitalize()} to update (omit to use --all)'),
        all_items: bool = typer.Option(False, '--all', help=f'Update every installed {noun}'),
        version: Optional[str] = typer.Option(None, '--version', help='Target a specific version'),
        dry_run: bool = typer.Option(False, '--dry-run', help='Show what would be updated without applying'),
    ) -> None:
        """Update one item, or all of them, from the marketplace.

        Only approved, non-yanked versions are ever installed; a yanked or
        withdrawn installed version is replaced (downgraded if needed).
        """
        if not name and not all_items:
            console.print(f'[red]Provide a {noun} name or use --all.[/red]')
            raise typer.Exit(1)
        if all_items and version:
            console.print('[red]--version cannot be combined with --all.[/red]')
            raise typer.Exit(1)
        if dry_run:
            console.print('[dim]Dry run — no changes will be made.[/dim]\n')

        if not all_items:
            do_update(catalog, name, version, dry_run)
            return

        names = installed_names(catalog)
        if not names:
            console.print(f'[yellow]No installed {noun}s found.[/yellow]')
            return
        items = [(n, installed_version(catalog, n)) for n in names]
        with console.status('Checking marketplace for updates...'):
            results = fetch_updates(catalog, items)
        todo = [n for (n, _), info in zip(items, results) if info.get('update_available')]
        if not todo:
            console.print(f'[green]All {noun}s are up to date.[/green]')
            return
        failed: list[str] = []
        for n in todo:
            try:
                do_update(catalog, n, None, dry_run)
            except typer.Exit:
                failed.append(n)
        if failed:
            console.print(f'[red]{len(failed)} update(s) failed:[/red] {", ".join(failed)}')
            raise typer.Exit(1)
