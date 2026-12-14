"""xcli plugin/service update — contre un marketplace simulé."""
from __future__ import annotations

import hashlib
import hmac
import io
import json
import zipfile
from pathlib import Path

import httpx
import pytest
import typer
from typer import Typer
from typer.testing import CliRunner

from xcli import _updates
from xcli._updates import Catalog, do_update, fetch_updates, installed_version, register

API = 'https://market.test'


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv('XCLI_API_KEY', 'xdk_test')
    monkeypatch.setenv('XCLI_SIGNING_KEY', 'secret')
    monkeypatch.setattr(_updates, 'marketplace_api_base', lambda: API)


def _resp(status: int, body=None, method='GET', url=API, headers=None, content=None):
    kw = {'content': content} if content is not None else {'json': body}
    return httpx.Response(status, request=httpx.Request(method, url), headers=headers, **kw)


def _install_dir(tmp_path: Path, name: str, version: str) -> None:
    d = tmp_path / name
    d.mkdir(parents=True)
    (d / 'plugin.yaml').write_text(f'name: {name}\nversion: {version}\n')


def _catalog(tmp_path: Path, installs: list) -> Catalog:
    def install(name, version, expected_merkle=None):
        installs.append((name, version, expected_merkle))
        (tmp_path / name / 'plugin.yaml').write_text(f'name: {name}\nversion: {version}\n')

    return Catalog(kind='plugin', label='plugin', prefix='/app/marketplace/plugins',
                   batch_key='plugins', base_dir=lambda: tmp_path, install=install,
                   command='xcli plugin')


INFO_UPDATE = {
    'slug': 'demo', 'current': '1.0.0', 'current_status': 'installable',
    'latest_version': '2.0.0', 'latest_merkle_root': 'abc123', 'update_available': True,
    'must_update': False, 'downgrade': False, 'newer_versions': [],
}


def test_installed_version_reads_manifest(tmp_path):
    _install_dir(tmp_path, 'demo', '1.2.3')
    nested = tmp_path / 'svc' / 'src'
    nested.mkdir(parents=True)
    (nested / 'service.yaml').write_text('version: 0.4.0\n')
    cat = _catalog(tmp_path, [])
    assert installed_version(cat, 'demo') == '1.2.3'
    assert installed_version(cat, 'svc') == '0.4.0'
    assert installed_version(cat, 'missing') is None


def test_update_passes_expected_merkle(tmp_path, monkeypatch):
    _install_dir(tmp_path, 'demo', '1.0.0')
    seen = {}

    def fake_get(url, params=None, headers=None, **kw):
        seen.update(url=url, params=params, headers=headers)
        return _resp(200, INFO_UPDATE)

    monkeypatch.setattr(_updates.httpx, 'get', fake_get)
    installs: list = []
    assert do_update(_catalog(tmp_path, installs), 'demo', None, dry_run=False) is True
    assert seen['url'] == f'{API}/app/marketplace/plugins/demo/updates'
    assert seen['params'] == {'current': '1.0.0'}
    assert seen['headers'] == {'X-API-Key': 'xdk_test'}
    assert installs == [('demo', '2.0.0', 'abc123')]


def test_up_to_date_installs_nothing(tmp_path, monkeypatch):
    _install_dir(tmp_path, 'demo', '2.0.0')
    monkeypatch.setattr(_updates.httpx, 'get', lambda *a, **k: _resp(200, {
        **INFO_UPDATE, 'current': '2.0.0', 'update_available': False}))
    installs: list = []
    assert do_update(_catalog(tmp_path, installs), 'demo', None, dry_run=False) is False
    assert installs == []


def test_failed_update_restores_previous_version(tmp_path, monkeypatch):
    _install_dir(tmp_path, 'demo', '1.0.0')
    monkeypatch.setattr(_updates.httpx, 'get', lambda *a, **k: _resp(200, INFO_UPDATE))

    def broken_install(name, version, expected_merkle=None):
        (tmp_path / name / 'plugin.yaml').write_text('half-written')
        raise typer.Exit(1)

    cat = _catalog(tmp_path, [])
    cat = Catalog(**{**cat.__dict__, 'install': broken_install})
    with pytest.raises(typer.Exit):
        do_update(cat, 'demo', None, dry_run=False)
    assert installed_version(cat, 'demo') == '1.0.0'


def test_batch_check_and_legacy_fallback(tmp_path, monkeypatch):
    calls = []

    def fake_post(url, json=None, **kw):
        calls.append(json)
        return _resp(200, {'plugins': [{**INFO_UPDATE, 'slug': p['slug']} for p in json['plugins']]})

    monkeypatch.setattr(_updates.httpx, 'post', fake_post)
    cat = _catalog(tmp_path, [])
    items = [(f'p{i}', '1.0.0') for i in range(150)]
    assert len(fetch_updates(cat, items)) == 150
    assert [len(c['plugins']) for c in calls] == [100, 50]

    # Ancien marketplace : pas de route /updates → fiche publique
    monkeypatch.setattr(_updates.httpx, 'post',
                        lambda *a, **k: _resp(404, {'detail': 'Not Found'}, 'POST'))
    monkeypatch.setattr(_updates.httpx, 'get',
                        lambda *a, **k: _resp(200, {'latest_version': '1.1.0'}))
    [info] = fetch_updates(cat, [('demo', '1.0.0')])
    assert info['legacy'] and info['update_available'] and info['latest_version'] == '1.1.0'


def test_check_command_flags_yanked(tmp_path, monkeypatch):
    _install_dir(tmp_path, 'demo', '1.1.0')
    _install_dir(tmp_path, 'local-only', '0.1.0')
    monkeypatch.setattr(_updates.httpx, 'post', lambda *a, **k: _resp(200, {'plugins': [
        {**INFO_UPDATE, 'current': '1.1.0', 'current_status': 'yanked', 'must_update': True},
        {'slug': 'local-only', 'error': 'not_found'},
    ]}, 'POST'))
    app = Typer()
    register(app, _catalog(tmp_path, []))
    result = CliRunner().invoke(app, ['check'], env={'COLUMNS': '200'})
    assert result.exit_code == 0, result.output
    assert 'yanked — update required' in result.output
    assert 'not on marketplace' in result.output
    assert 'were yanked or withdrawn' in result.output


def test_apply_all_updates_only_what_needs_it(tmp_path, monkeypatch):
    _install_dir(tmp_path, 'demo', '1.0.0')
    _install_dir(tmp_path, 'fresh', '3.0.0')
    monkeypatch.setattr(_updates.httpx, 'post', lambda *a, **k: _resp(200, {'plugins': [
        INFO_UPDATE, {**INFO_UPDATE, 'slug': 'fresh', 'update_available': False},
    ]}, 'POST'))
    monkeypatch.setattr(_updates.httpx, 'get', lambda *a, **k: _resp(200, INFO_UPDATE))
    installs: list = []
    app = Typer()
    register(app, _catalog(tmp_path, installs))
    result = CliRunner().invoke(app, ['apply', '--all'])
    assert result.exit_code == 0, result.output
    assert installs == [('demo', '2.0.0', 'abc123')]


# ── Installateur : contrôle de X-Merkle-Root ─────────────────────────────────


def _zip_bytes() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w') as zf:
        zf.writestr('acme-demo-abc/plugin.yaml', 'name: demo\nversion: 2.0.0\n')
    return buf.getvalue()


@pytest.mark.parametrize('header,expected,ok', [
    ('abc123', 'abc123', True),
    ('tampered', 'abc123', False),
    (None, 'abc123', False),      # serveur qui n'annonce pas l'empreinte attendue
    ('abc123', None, True),       # installation simple : rien d'imposé
])
def test_install_checks_merkle_header(tmp_path, monkeypatch, header, expected, ok):
    from xcli.plugin import install_commands as ic

    data = _zip_bytes()
    sig = hmac.new(b'secret', data, hashlib.sha256).hexdigest()
    headers = {'X-Signature': f'hmac_sha256:{sig}', 'X-Plugin': 'demo@2.0.0',
               'X-Repo': 'acme/demo@2.0.0'}
    if header:
        headers['X-Merkle-Root'] = header
    monkeypatch.setattr(ic.httpx, 'get', lambda *a, **k: _resp(200, headers=headers, content=data))
    monkeypatch.setattr(ic, 'plugins_dir', lambda: tmp_path)
    monkeypatch.setattr(ic, 'marketplace_install_url', lambda n, v: f'{API}/x')
    recorded = {}
    monkeypatch.setattr(ic, 'record_install', lambda n, e: recorded.update(e))

    if ok:
        ic._marketplace_install('demo', '2.0.0', expected_merkle=expected)
        assert (tmp_path / 'demo' / 'plugin.yaml').is_file()
        assert recorded['merkle_root'] == header
    else:
        with pytest.raises(typer.Exit):
            ic._marketplace_install('demo', '2.0.0', expected_merkle=expected)
        assert not (tmp_path / 'demo').exists()
        assert recorded == {}
    json.dumps(recorded)
