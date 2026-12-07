"""Offline Hermes configuration and replay of its 0.16.0 session schema."""
from dataclasses import replace

import pytest
import yaml

from sew.arms import prepare_arm_spawn, audit_transcript, PROVIDER_SERVER_NAMES
from sew.harness import HarnessRunConfig, ProviderExposure
from sew.harnesses.hermes_protocol import HermesProtocol
from sew.live_harness import child_environment, spawn_and_capture, LiveLimits
from sew.oss import require_enabled
from sew.host import HostUnavailable
from sew.cost_model import load_price_table


def config(arm):
    exposure = ProviderExposure(provider_id=arm, tool_name='search', mcp_server_name=PROVIDER_SERVER_NAMES[arm],
                                mcp_server_config={'command': 'fake-mcp', 'args': ['--stdio']}) if arm in PROVIDER_SERVER_NAMES else None
    return HarnessRunConfig(harness_id='hermes', provider_id=arm, task_id='fake', model_id='litellm/glm-5.2',
                            native_search_available=False, external_provider=exposure, prompt_text='single prompt')


@pytest.mark.parametrize('arm', [*PROVIDER_SERVER_NAMES, 'no-search'])
def test_isolated_config_and_argv(tmp_path, arm):
    c = config(arm)
    surface = prepare_arm_spawn(c, tmp_path, {'SEW_OSS_ENABLED': '1'}, harness_auth='litellm')
    doc = yaml.safe_load(surface.mcp_config_path.read_text())
    assert doc['custom_providers'][0]['key_env'] == 'SEW_LITELLM_API_KEY'
    assert doc['custom_providers'][0]['base_url'] == 'http://127.0.0.1:4000/v1'
    assert doc['model']['default'] == 'glm-5.2'
    assert {'web', 'terminal', 'browser', 'code_execution', 'delegation'} <= set(doc['agent']['disabled_toolsets'])
    assert 'api_key' not in doc['custom_providers'][0]
    assert doc['platform_toolsets']['cli'] == ([f'mcp-{PROVIDER_SERVER_NAMES[arm]}'] if arm != 'no-search' else [])
    assert set(doc['mcp_servers']) == set(surface.contract.allowed_mcp_servers)
    c = replace(c, harness_args=surface.harness_args, env={**surface.env, 'SEW_LITELLM_API_KEY': 'test-proxy-key'})
    argv = HermesProtocol().argv('hermes', c, tmp_path / 'last')
    assert argv == ['hermes', '-z', 'single prompt', '-m', 'glm-5.2', '--provider', 'custom:searchlight', '--ignore-rules'] + (['-t', PROVIDER_SERVER_NAMES[arm]] if arm != 'no-search' else [])
    env = child_environment(c, {'OPENAI_API_KEY': 'account', 'ANTHROPIC_AUTH_TOKEN': 'account'})
    assert env['SEW_LITELLM_API_KEY'] == 'test-proxy-key'
    assert 'OPENAI_API_KEY' not in env and 'ANTHROPIC_AUTH_TOKEN' not in env


def test_refused_and_override(tmp_path):
    with pytest.raises(HostUnavailable, match='disabled'):
        require_enabled('hermes', 'litellm/glm-5.2', {})
    from sew.schema import SchemaError
    with pytest.raises(SchemaError):
        prepare_arm_spawn(replace(config('exa'), harness_args=('-t', 'all')), tmp_path, {'SEW_OSS_ENABLED': '1'})
    with pytest.raises(SchemaError, match='explicit'):
        prepare_arm_spawn(replace(config('exa'), model_id='glm-5.2'), tmp_path, {'SEW_OSS_ENABLED': '1'})


def test_fake_binary_session_capture(tmp_path, monkeypatch):
    surface = prepare_arm_spawn(config('exa'), tmp_path, {'SEW_OSS_ENABLED': '1'})
    binary = tmp_path / 'hermes'
    binary.write_text('''#!/usr/bin/env python3
import os, sqlite3, json, sys
from pathlib import Path
if sys.argv[1:] == ['--version']:
    print('Hermes Agent v0.16.0 (2026.6.5)')
    sys.exit()
assert '-z' in sys.argv
p = Path(os.environ['HERMES_HOME']) / 'state.db'
with sqlite3.connect(p) as db:
 db.execute('CREATE TABLE sessions(id TEXT, input_tokens INTEGER, output_tokens INTEGER, cache_read_tokens INTEGER, reasoning_tokens INTEGER)')
 db.execute("INSERT INTO sessions VALUES ('session',100,20,10,0)")
 db.execute('CREATE TABLE messages(id INTEGER, role TEXT, content TEXT, tool_calls TEXT, tool_call_id TEXT)')
 db.execute('INSERT INTO messages VALUES (1,?,?,?,NULL)', ('assistant',None,json.dumps([{'id':'call','function':{'name':'mcp_exa_web_search_exa','arguments':'{}'}}])))
 db.execute('INSERT INTO messages VALUES (3,?,?,?,NULL)', ('assistant','answer',None))
 db.execute('INSERT INTO messages VALUES (2,?,?,?,?)', ('tool','search result',None,'call'))
print('answer')
''')
    binary.chmod(0o755)
    protocol = HermesProtocol()
    c = replace(config('exa'), env=dict(surface.env), harness_args=surface.harness_args)
    import os
    outcome = spawn_and_capture(protocol.argv(str(binary), c, tmp_path/'last'), prompt='single prompt', cwd=tmp_path,
                                env={**os.environ, **surface.env}, limits=LiveLimits(5, 5, None, None), protocol=protocol,
                                contract=surface.contract)
    assert outcome.exit_code == 0 and outcome.ready
    events = [e['event'] for e in outcome.events]
    summary = protocol.summarize(events, None)
    assert summary.final_text == 'answer'
    assert summary.usage == {'input':100, 'output':20, 'cached_input':10, 'reasoning':0}
    audit = audit_transcript(surface.contract, events)
    assert not audit.contaminated and 'mcp_exa_web_search_exa' in audit.observed_tool_calls
    assert audit_transcript(surface.contract, events + [{'type':'tool_call','name':'web_search'}]).contaminated
    assert any(e.get('message', {}).get('content', [{}])[0].get('tool_use_id') == 'call' for e in events)
    assert protocol.poll_events(surface.env, set())
    from sew import live_harness
    monkeypatch.setattr(live_harness, 'live_enabled', lambda env: True)
    # The replay binary does not connect to an MCP server.
    monkeypatch.setattr(live_harness, '_metered', lambda config, **kwargs: config)
    result = live_harness.run_live_harness(
        replace(config('exa'), mode='live', binary=str(binary)), tmp_path / 'runs',
        environ={'PATH': os.environ['PATH'], 'SEW_HOST': 'standalone',
                 'SEW_OSS_ENABLED': '1', 'SEW_LITELLM_API_KEY': 'test-proxy-key'})
    assert result.status == 'succeeded'


def test_usage_catalog_cost():
    from sew.cost_model import model_cost
    usage = {'input': 100, 'output': 20, 'cached_input': 10, 'accounting_source': 'harness'}
    cost = model_cost('litellm/glm-5.2', usage, load_price_table())
    assert cost['amount_usd'] == pytest.approx(0.0002306)


@pytest.mark.parametrize('budget', ['tokens', 'provider_calls'])
@pytest.mark.parametrize('stdout', ['silent', 'partial_line'])
def test_ledger_budgets_stop_child_before_final_stdout(tmp_path, budget, stdout):
    """Ledger polling must progress while the stdout reader waits for a line."""
    import os
    import time

    surface = prepare_arm_spawn(config('exa'), tmp_path, {'SEW_OSS_ENABLED': '1'})
    binary = tmp_path / 'hermes'
    binary.write_text('''#!/usr/bin/env python3
import json, os, sqlite3, sys, time
from pathlib import Path
home = Path(os.environ['HERMES_HOME'])
with sqlite3.connect(home / 'state.db') as db:
 db.execute('CREATE TABLE sessions(id TEXT, input_tokens INTEGER, output_tokens INTEGER, cache_read_tokens INTEGER, reasoning_tokens INTEGER)')
 db.execute("INSERT INTO sessions VALUES ('session',0,0,0,0)")
 db.execute('CREATE TABLE messages(id INTEGER, role TEXT, content TEXT, tool_calls TEXT, tool_call_id TEXT)')
if sys.argv[1] == 'partial_line':
 sys.stdout.write('unfinished stdout')
 sys.stdout.flush()
time.sleep(0.2)
with sqlite3.connect(home / 'state.db') as db:
 db.execute('UPDATE sessions SET input_tokens = 100, output_tokens = 20')
 for number in (1, 2):
  calls = [{'id': str(number), 'function': {'name': 'mcp_exa_web_search_exa', 'arguments': '{}'}}]
  db.execute('INSERT INTO messages VALUES (?,?,?,?,NULL)', (number, 'assistant', None, json.dumps(calls)))
time.sleep(5)
(home / 'finished').touch()
print('final answer')
''')
    binary.chmod(0o755)
    started = time.monotonic()
    outcome = spawn_and_capture(
        [str(binary), stdout], prompt='single prompt', cwd=tmp_path,
        env={**os.environ, **surface.env},
        limits=LiveLimits(4, 2, 50 if budget == 'tokens' else None,
                          1 if budget == 'provider_calls' else None),
        protocol=HermesProtocol(), contract=surface.contract)

    assert outcome.ready
    assert outcome.running_tokens == 120
    assert outcome.provider_calls == 2
    assert outcome.budget_killed == (budget == 'tokens')
    assert outcome.provider_budget_killed == (budget == 'provider_calls')
    assert not outcome.timed_out and not outcome.boot_timed_out
    assert time.monotonic() - started < 3
    assert not (tmp_path / 'hermes-home' / 'finished').exists()
    assert not any(e['event'].get('text') == 'final answer' for e in outcome.events)


@pytest.mark.parametrize(('version', 'status'), [
    ('0.16.0 (2026.6.5)', 'ok (Hermes Agent 0.16.0)'),
    ('0.23.6', 'unsupported version 0.23.6; Hermes Agent 0.16.0 required'),
    ('0.16.0+canary', 'unsupported version 0.16.0+canary; Hermes Agent 0.16.0 required'),
    ('0.16.0\033[31m', 'version unverified; Hermes Agent 0.16.0 required'),
])
def test_doctor_qualified_version(tmp_path, monkeypatch, version, status):
    from sew.doctor import doctor
    monkeypatch.chdir(tmp_path)
    (tmp_path / 'bin').mkdir()
    binary = tmp_path / 'bin' / 'custom-hermes'
    binary.write_text(f'#!/bin/sh\necho "Hermes Agent v{version}"\n')
    binary.chmod(0o755)
    text = doctor({'PATH': 'bin', 'SEW_HERMES_BIN': binary.name,
                   'SEW_HOST': 'standalone', 'SEW_STATE_ROOT': str(tmp_path / 'state')})
    assert f'hermes: {status}' in text


def test_version_probe_timeout_diagnostic(monkeypatch):
    from sew.harnesses import hermes

    def timeout(argv, **kwargs):
        raise hermes.subprocess.TimeoutExpired(argv, kwargs['timeout'])

    monkeypatch.setattr(hermes.subprocess, 'run', timeout)
    assert hermes.version_refusal(['hermes'], {}).startswith('version check failed (timed out);')


@pytest.mark.parametrize(('command', 'error'), [('hermes', TypeError), (b'hermes', TypeError), ([], ValueError)])
def test_version_probe_requires_argv(command, error):
    from sew.harnesses import hermes

    with pytest.raises(error):
        hermes.version_refusal(command, {})


def test_version_probe_distinguishes_home_setup_and_launch_errors(tmp_path):
    from sew.harnesses import hermes

    command = [str(tmp_path / 'missing-executable')]
    assert hermes.version_refusal(command, {}, scratch=tmp_path / 'missing-scratch').startswith(
        'version check failed (could not set up or clean up probe home);'
    )
    assert hermes.version_refusal(command, {}, scratch=tmp_path).startswith(
        'version check failed (could not start probe);'
    )


@pytest.mark.parametrize('model, status', [(None, 'unsupported'), ('litellm/glm-5.2', 'not_applicable')])
def test_native_arm_is_unavailable(tmp_path, monkeypatch, model, status):
    from sew import harnesses
    assert harnesses.get('hermes').native_search is False
    from sew import live_harness
    monkeypatch.setattr(live_harness, 'live_enabled', lambda env: True)
    monkeypatch.setattr(live_harness, 'spawn_and_capture', lambda *a, **kw: pytest.fail('native must not spawn'))
    result = live_harness.run_live_harness(
        replace(config('no-search'), provider_id='native', native_search_available=True, mode='live', model_id=model),
        tmp_path / 'native', environ={'SEW_OSS_ENABLED': '1'})
    assert result.status == status


def test_session_usage_snapshots_replace_prior_counts():
    protocol = HermesProtocol()
    seen = {}
    for count in (10, 20, 20):
        protocol.running_usage({'type': 'hermes.usage', 'usage': {
            'id': 'one', 'input_tokens': count, 'output_tokens': 5, 'cache_read_tokens': 2}}, seen)
    assert seen == {'one': 27}
    assert protocol.summarize([{'type': 'hermes.error', 'message': 'Invalid Hermes session ledger'},
                               {'type': 'hermes.assistant', 'text': 'answer'}], None).reported_error
