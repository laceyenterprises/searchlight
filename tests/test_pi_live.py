"""Offline Pi protocol, fake runtime and real stdio bridge round trips."""
import errno
import json
import os
from pathlib import Path
import shutil
import subprocess
from dataclasses import replace

import pytest

from sew.arms import prepare_arm_spawn, audit_transcript, contract_for
from sew.harness import HarnessRunConfig, ProviderExposure
from sew.pi_live import PiProtocol, version_status
from sew import live_harness
from sew.mcp_meter import transcript_provider_completed
from sew.cost_model import model_cost, load_price_table
from sew.runner import LiveCellExecutor
from sew.schema import SchemaError

ROOT = Path(__file__).resolve().parents[1]
EXTENSIONS = ROOT / 'lib/python/sew/harnesses/pi_extensions'


@pytest.fixture
def fake_pi(tmp_path):
    path = tmp_path / 'pi'
    path.write_text('#!/bin/sh\nif [ "$1" = "--version" ]; then echo 1.8.0; exit 0; fi\ncat >/dev/null\ncat <<\'JSON\'\n' +
                    (ROOT / 'tests/fixtures/pi-session.jsonl').read_text() + '\nJSON\n')
    path.chmod(0o755)
    return path


def config(arm='exa'):
    return HarnessRunConfig(harness_id='pi', provider_id=arm, task_id='pi-offline-test',
                            mode='live', model_id='litellm/glm-5.2',
                            native_search_available=False, prompt_text='offline prompt',
                            external_provider=ProviderExposure(
                                provider_id=arm, tool_name='web_search_exa',
                                mcp_server_config={'command': 'stub-mcp', 'args': [], 'env': {}})
                            if arm != 'no-search' else None)


def environment(fake_pi):
    return {'PATH': os.environ['PATH'], 'SEW_OSS_ENABLED': '1', 'SEW_MODE': 'standalone',
            'SEW_PI_BIN': str(fake_pi), 'SEW_LITELLM_API_KEY': 'offline-placeholder'}


@pytest.mark.parametrize('arm', ['exa', 'parallel-web', 'firecrawl', 'brave', 'tavily', 'perplexity', 'no-search'])
def test_isolated_surface(fake_pi, tmp_path, arm):
    c = config(arm)
    surface = prepare_arm_spawn(c, tmp_path, environment(fake_pi), harness_auth='litellm')
    cell = json.loads(surface.mcp_config_path.read_text())
    assert cell['server'] == ({'command': 'stub-mcp', 'args': []} if c.external_provider else None)
    assert cell['baseUrl'].endswith('/v1')
    assert cell['contextWindow'] > cell['maxTokens'] > 0
    assert 'offline-placeholder' not in surface.mcp_config_path.read_text()
    assert surface.env['PI_CODING_AGENT_DIR'] == str(tmp_path / 'pi-agent')
    argv = PiProtocol().argv(str(fake_pi), replace(c, harness_args=surface.harness_args), tmp_path / 'unused')
    assert argv[1:8] == ['--provider', 'searchlight-litellm', '--model', 'glm-5.2', '-p', '--mode', 'json']
    assert '--no-builtin-tools' in argv and '--no-extensions' in argv
    child = live_harness.child_environment(replace(c, env=surface.env), {
        'OPENAI_API_KEY': 'account-placeholder', 'ANTHROPIC_AUTH_TOKEN': 'account-placeholder'})
    assert 'OPENAI_API_KEY' not in child and 'ANTHROPIC_AUTH_TOKEN' not in child


def test_version_and_model_refused(fake_pi, tmp_path):
    assert version_status(str(fake_pi), environment(fake_pi)).startswith('ok')
    fake_pi.write_text('#!/bin/sh\necho 1.7.99\n')
    before = set(tmp_path.iterdir())
    with pytest.raises(SchemaError, match=r'Pi requires version >= 1\.8\.0'):
        prepare_arm_spawn(config(), tmp_path, environment(fake_pi), harness_auth='litellm')
    assert set(tmp_path.iterdir()) == before
    with pytest.raises(SchemaError, match='explicit'):
        prepare_arm_spawn(replace(config(), model_id=None), tmp_path, {}, harness_auth='account')


@pytest.mark.parametrize('error', [
    subprocess.TimeoutExpired('pi --version', 10),
    OSError(errno.EAGAIN, 'temporarily unavailable'),
    OSError(errno.EIO, 'I/O error'),
])
def test_version_probe_errors_propagate(fake_pi, tmp_path, monkeypatch, error):
    def fail_probe(*args, **kwargs):
        raise error

    monkeypatch.setattr('sew.pi_live.subprocess.run', fail_probe)
    with pytest.raises(type(error)) as caught:
        prepare_arm_spawn(config(), tmp_path, environment(fake_pi), harness_auth='litellm')
    assert caught.value is error
    assert not (tmp_path / 'pi-agent').exists()


def test_unsuccessful_version_probe_is_not_a_version_refusal(fake_pi, tmp_path):
    fake_pi.write_text('#!/bin/sh\necho 1.7.0\nexit 1\n')
    with pytest.raises(subprocess.CalledProcessError):
        prepare_arm_spawn(config(), tmp_path, environment(fake_pi), harness_auth='litellm')


def test_doctor_reports_version_probe_failure(fake_pi, tmp_path, monkeypatch):
    from sew.doctor import doctor

    def fail_probe(*args):
        raise subprocess.TimeoutExpired('pi --version', 10)

    def unavailable_backend(env):
        raise OSError('unavailable')

    monkeypatch.setattr('sew.pi_live.version_status', fail_probe)
    monkeypatch.setattr('sew.gap.sandbox.select_backend', unavailable_backend)
    output = doctor({**environment(fake_pi), 'SEW_OSS_ENABLED': '0', 'HOME': str(tmp_path)})
    assert 'pi: version probe failed (TimeoutExpired)' in output


def test_setup_can_retry_after_partial_extension_copy(fake_pi, tmp_path, monkeypatch):
    copytree = shutil.copytree

    def partial_copy(source, destination, **kwargs):
        destination.mkdir()
        (destination / 'litellm.mjs').write_text('incomplete')
        raise OSError(errno.EIO, 'copy interrupted')

    monkeypatch.setattr('sew.pi_live.shutil.copytree', partial_copy)
    with pytest.raises(OSError, match='copy interrupted'):
        prepare_arm_spawn(config(), tmp_path, environment(fake_pi), harness_auth='litellm')
    monkeypatch.setattr('sew.pi_live.shutil.copytree', copytree)
    surface = prepare_arm_spawn(config(), tmp_path, environment(fake_pi), harness_auth='litellm')
    extensions = tmp_path / 'pi-agent/extensions'
    for name in ('litellm.mjs', 'mcp-bridge.mjs'):
        assert (extensions / name).read_bytes() == (EXTENSIONS / name).read_bytes()
    repeated = prepare_arm_spawn(config(), tmp_path, environment(fake_pi), harness_auth='litellm')
    assert repeated == surface
    assert surface.mcp_config_path.stat().st_mode & 0o777 == 0o600
    assert (tmp_path / 'pi-agent').stat().st_mode & 0o777 == 0o700


@pytest.mark.parametrize('wrapped', [False, True])
def test_pi_audit_recognizes_calls_without_results(tmp_path, wrapped):
    events = [json.loads(line) for line in (ROOT / 'tests/fixtures/pi-session.jsonl').read_text().splitlines()]
    call = events[2]
    result = events[3]
    def transcript(items):
        return [{'harness_event': item} for item in items] if wrapped else items

    audit = audit_transcript(contract_for(config()), transcript([call]))
    assert audit.observed_tool_calls == ('mcp__exa__search',)
    assert not audit.contaminated
    assert not transcript_provider_completed(tmp_path, 'exa', transcript=transcript([call]))
    assert not transcript_provider_completed(tmp_path, 'exa', transcript=transcript([result]))
    assert transcript_provider_completed(tmp_path, 'exa', transcript=transcript([call, result]))
    mismatched = {**result, 'message': {**result['message'], 'toolCallId': 'other'}}
    assert not transcript_provider_completed(tmp_path, 'exa', transcript=transcript([call, mismatched]))


def test_recorded_session_usage_cost_and_audit():
    events = [json.loads(line) for line in (ROOT / 'tests/fixtures/pi-session.jsonl').read_text().splitlines()]
    protocol = PiProtocol()
    summary = protocol.summarize(events, None)
    assert summary.final_text == 'Recorded answer.'
    assert summary.usage['input'] == 120
    assert summary.usage['cached_input'] == 10
    assert summary.usage['output'] == 30
    seen = {}
    for event in events:
        protocol.running_usage(event, seen)
    assert sum(seen.values()) == 160
    contract = contract_for(config())
    assert not audit_transcript(contract, events).contaminated
    leaked = {'type': 'message_end', 'message': {'content': [{'type': 'toolCall', 'id': 'leak', 'name': 'web_search'}]}}
    assert audit_transcript(contract, events + [leaked]).contaminated
    cost = model_cost('litellm/glm-5.2', {**summary.usage, 'accounting_source': 'measured'}, load_price_table())
    assert cost['amount_usd'] > 0


def test_fake_cell_writes_real_bundle(fake_pi, tmp_path, monkeypatch):
    # Patch the gate only inside this offline test; never set the live env flag.
    monkeypatch.setattr(live_harness, 'live_enabled', lambda env: True)
    result = live_harness.run_live_harness(config(), tmp_path / 'runs', environ=environment(fake_pi))
    assert result.status == 'succeeded'
    run = json.loads((result.bundle_dir / 'run.json').read_text())
    assert run['mode'] == 'live'
    assert 'offline-placeholder' not in ''.join(p.read_text() for p in result.bundle_dir.rglob('*') if p.is_file())


@pytest.mark.parametrize('key_env', ['SEW_LITELLM_API_KEY', 'LITELLM_KEY'])
def test_live_cell_normalizes_key_for_provider_extension(fake_pi, tmp_path, monkeypatch, key_env):
    node = shutil.which('node')
    if not node:
        pytest.skip('Pi provider extension test requires Node.js')
    settings = tmp_path / 'sew.yaml'
    settings.write_text(f'oss:\n  litellm:\n    api_key_env: {key_env}\n')
    env = environment(fake_pi)
    env.pop('SEW_LITELLM_API_KEY')
    env.update({key_env: 'offline-placeholder', 'SEW_CONFIG': str(settings)})
    events = (ROOT / 'tests/fixtures/pi-session.jsonl').read_text()
    fake_pi.write_text(f'#!{node}\n' + '''import assert from 'node:assert/strict';
import {dirname, join} from 'node:path';
import {pathToFileURL} from 'node:url';
if (process.argv.includes('--version')) {
 console.log('1.8.0');
} else {
 const extension = await import(pathToFileURL(join(dirname(process.env.SEW_PI_CELL_CONFIG),
  'extensions/litellm.mjs')).href);
 extension.default({registerProvider:(id, provider)=>{
  assert.equal(id, 'searchlight-litellm');
  assert.equal(provider.apiKey, 'offline-placeholder');
 }});
 process.stdin.resume();
 process.stdout.write(EVENTS);
}
'''.replace('EVENTS', json.dumps(events)))
    monkeypatch.setattr(live_harness, 'live_enabled', lambda env: True)
    result = live_harness.run_live_harness(config(), tmp_path / 'runs', environ=env)
    assert result.status == 'succeeded'
    bundle_text = ''.join(p.read_text() for p in result.bundle_dir.rglob('*') if p.is_file())
    assert 'offline-placeholder' not in bundle_text


def test_mcp_initialization_stderr_reaches_scrubbed_bundle(fake_pi, tmp_path, monkeypatch):
    node = shutil.which('node')
    if not node:
        pytest.skip('Pi bridge test requires Node.js')
    stub = tmp_path / 'failed-mcp.mjs'
    stub.write_text("console.error('stub MCP initialization failed', process.env.EXA_API_KEY);\n"
                    "process.exit(1);\n")
    fake_pi.write_text(f'#!{node}\n' + '''import {dirname, join} from 'node:path';
import {pathToFileURL} from 'node:url';
if (process.argv.includes('--version')) {
 console.log('1.8.0');
} else {
 const bridge = await import(pathToFileURL(join(dirname(process.env.SEW_PI_CELL_CONFIG),
  'extensions/mcp-bridge.mjs')).href);
 const handlers = {};
 bridge.default({on:(name, fn)=>handlers[name]=fn,
  registerTool:()=>{}, setActiveTools:()=>{}});
 try {
  await handlers.session_start();
  throw new Error('expected MCP initialization failure');
 } catch (error) {
  console.error(error.message);
  process.exitCode = 1;
 }
 handlers.session_shutdown();
}
''')
    c = config()
    exposure = replace(c.external_provider, mcp_server_config={
        'command': node, 'args': [str(stub)], 'env': {'EXA_API_KEY': 'provider-placeholder'}})
    monkeypatch.setattr(live_harness, 'live_enabled', lambda env: True)
    result = live_harness.run_live_harness(replace(c, external_provider=exposure), tmp_path / 'runs',
                                         environ=environment(fake_pi))
    assert result.status != 'succeeded'
    stderr = (result.bundle_dir / 'artifacts/harness-stderr.txt').read_text()
    assert 'MCP bridge initialization failed' in stderr
    assert 'stub MCP initialization failed <redacted:broker-token>' in stderr
    bundle_text = ''.join(p.read_text() for p in result.bundle_dir.rglob('*') if p.is_file())
    assert 'provider-placeholder' not in bundle_text
    assert 'offline-placeholder' not in bundle_text


@pytest.mark.parametrize('credential', ['credential-placeholder', 'tiny'])
def test_mcp_env_scrubs_credentials_without_changing_benign_text(fake_pi, tmp_path, monkeypatch, credential):
    server_env = {'DEBUG': 'true', 'PORT': '8080', 'NODE_ENV': 'production',
                  'EXA_API_KEY': credential, 'EMPTY_SECRET': ''}
    benign = 'DEBUG true, PORT 8080, NODE_ENV production.'
    echoed = f'{benign} Credential {credential}. Envelope {json.dumps(server_env)}'
    events = [json.loads(line) for line in (ROOT / 'tests/fixtures/pi-session.jsonl').read_text().splitlines()]
    events[3]['message']['content'][0]['text'] = echoed
    events[4]['message']['content'][0]['text'] = echoed
    fake_pi.write_text('#!/bin/sh\nif [ "$1" = "--version" ]; then echo 1.8.0; exit 0; fi\n'
                       'cat >/dev/null\ncat <<\'JSON\'\n' +
                       '\n'.join(json.dumps(event) for event in events) +
                       '\nJSON\ncat >&2 <<\'TEXT\'\n' + echoed + '\nTEXT\n')
    c = config()
    exposure = replace(c.external_provider, mcp_server_config={'command': 'stub-mcp', 'env': server_env})
    monkeypatch.setattr(live_harness, 'live_enabled', lambda env: True)
    result = live_harness.run_live_harness(replace(c, external_provider=exposure), tmp_path / 'runs',
                                         environ=environment(fake_pi))
    assert result.status == 'succeeded'
    for name in ('transcript.json', 'final-answer.json', 'harness-stderr.txt'):
        text = (result.bundle_dir / 'artifacts' / name).read_text()
        assert benign in text
        assert '<redacted:broker-token>' in text
    bundle_text = ''.join(p.read_text() for p in result.bundle_dir.rglob('*') if p.is_file())
    assert credential not in bundle_text
    assert 'offline-placeholder' not in bundle_text


def test_live_executor_selects_pi(monkeypatch, tmp_path):
    from sew import runner
    from types import SimpleNamespace
    executor = LiveCellExecutor(environ={'SEW_OSS_ENABLED': '1'})
    monkeypatch.setattr(executor, '_task', lambda _: {'budgets': {'wall_clock_seconds': 10, 'max_total_tokens': 1000, 'max_provider_calls': 2}})
    monkeypatch.setattr(executor, '_harness_config', lambda *a, **k: config())
    monkeypatch.setattr(runner, 'adopt_completed_bundle', lambda *a: None)
    monkeypatch.setattr(runner, 'run_live_harness', lambda *a, **k: SimpleNamespace(status='succeeded', run_id='test', bundle_dir=tmp_path, failure_category=None))
    cell = SimpleNamespace(harness_id='pi', model_profile='litellm/glm-5.2', provider_id='exa', run_id='test', task_id='test')
    assert executor.execute(cell, tmp_path, mode='live').status == 'succeeded'


@pytest.mark.parametrize('stdout_noise', ['', '\n \t\r\n', '\n \t\r\nstartup log provider-placeholder\n',
                                               'startup log one\r\nstartup log two\n\t\n'])
@pytest.mark.parametrize('error_content', [
    [{'type': 'text', 'text': 'search query too long'}],
    [{'type': 'text', 'text': 'missing required parameter'},
     {'type': 'text', 'text': 'provide a query'}],
    [{'type': 'resource_link', 'name': 'help', 'uri': 'https://example.invalid/help'}],
    [],
])
def test_extensions_register_provider_and_bridge_round_trip(tmp_path, error_content, stdout_noise):
    node = shutil.which('node')
    if not node:
        pytest.skip('Pi extension round trip requires Node.js')
    stub = tmp_path / 'stub.mjs'
    stub.write_text('''import {createInterface} from 'node:readline';
createInterface({input:process.stdin}).on('line', line => {
 if (process.env.SEW_LITELLM_API_KEY || process.env.PROVIDER_KEY !== 'provider-placeholder') process.exit(3);
 const req = JSON.parse(line); if (!req.id) return;
 const result = req.method === 'initialize' ? {protocolVersion:'2024-11-05',capabilities:{}} :
 req.method === 'tools/list' ? {tools:[{name:req.params.cursor ? 'fetch' : 'search',description:'stub search',inputSchema:{type:'object',properties:{q:{type:'string'}}}}],...(req.params.cursor ? {} : {nextCursor:'page2'})} :
 req.params.arguments.q === 'tool-error' ? {isError:true,content:ERROR_CONTENT} :
 {content:[{type:'text',text:req.params.arguments.q}]};
 process.stdout.write(STDOUT_NOISE);
 process.stdout.write(JSON.stringify({jsonrpc:'2.0',id:req.id,result})+'\\n');
});'''.replace('ERROR_CONTENT', json.dumps(error_content)).replace('STDOUT_NOISE', json.dumps(stdout_noise)))
    cell = tmp_path / 'cell.json'
    cell.write_text(json.dumps({'baseUrl': 'http://unused.invalid/v1', 'route': 'glm-5.2',
                               'contextWindow': 10000, 'maxTokens': 1000, 'serverName': 'exa',
                               'server': {'command': node, 'args': [str(stub)]}}))
    script = tmp_path / 'fake-pi.mjs'
    script.write_text('''import assert from 'node:assert/strict';
const handlers = {}, tools = [], providers = [];
const pi = {on:(name,fn)=>handlers[name]=fn,registerTool:t=>tools.push(t),
 registerProvider:(id,p)=>providers.push({id,...p}),setActiveTools:n=>pi.active=n};
const provider = await import(process.argv[2]);
const bridge = await import(process.argv[3]);
provider.default(pi); bridge.default(pi);
assert.equal(providers[0].api,'openai-completions');
assert.equal(providers[0].models[0].contextWindow,10000);
assert.equal(providers[0].apiKey,'offline-placeholder');
await handlers.session_start();
assert.deepEqual(pi.active,['mcp__exa__search','mcp__exa__fetch']);
assert.equal(tools.length,2);
await assert.rejects(tools[0].execute('error-call',{q:'tool-error'}),
 {message:ERROR_MESSAGE});
const result = await tools[0].execute('call',{q:'round trip'});
assert.equal(result.content[0].text,'round trip');
handlers.session_shutdown();
'''.replace('ERROR_MESSAGE', json.dumps('MCP tool returned an error' +
           (': ' + '\n'.join(block['text'] if block['type'] == 'text' else
                             json.dumps(block, separators=(',', ':')) for block in error_content)
            if error_content else ''))))
    env = {'PATH': os.environ['PATH'], 'SEW_PI_CELL_CONFIG': str(cell), 'SEW_LITELLM_API_KEY': 'offline-placeholder',
           'SEW_PI_MCP_ENV_SECRET': json.dumps({'PROVIDER_KEY': 'provider-placeholder'})}
    result = subprocess.run([node, str(script), (EXTENSIONS / 'litellm.mjs').as_uri(),
                             (EXTENSIONS / 'mcp-bridge.mjs').as_uri()], env=env, capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
    # Five responses cover initialization, both discovery pages and both tool calls.
    warning = 'MCP bridge ignored invalid JSON on server stdout\n'
    assert result.stderr == warning * 5 * stdout_noise.count('startup log')


def test_disabled_and_native_cells(fake_pi, tmp_path, monkeypatch):
    with pytest.raises(live_harness.LiveHarnessRefused, match="disabled"):
        live_harness.run_live_harness(config(), tmp_path, environ={})
    monkeypatch.setattr(live_harness, 'live_enabled', lambda env: True)
    native = replace(config(), provider_id='native', external_provider=None,
                     native_search_available=True)
    result = live_harness.run_live_harness(native, tmp_path, environ=environment(fake_pi))
    assert result.status == 'not_applicable'
    assert result.failure_category == 'native-search-unavailable-on-oss-model'


def test_error_and_unknown_usage():
    summary = PiProtocol().summarize([{'type': 'message_end', 'message': {
        'role': 'assistant', 'content': [], 'stopReason': 'error', 'errorMessage': 'connection refused'}}], None)
    assert summary.reported_error
    assert summary.usage is None
    assert summary.error_messages == ('connection refused',)


def test_extra_args_cannot_widen_tools(fake_pi, tmp_path):
    with pytest.raises(SchemaError, match='arguments'):
        prepare_arm_spawn(replace(config(), harness_args=('unreviewed prompt',)), tmp_path,
                          environment(fake_pi), harness_auth='litellm')


def test_stdio_only_and_provider_key_stays_off_disk(fake_pi, tmp_path):
    c = config()
    exposure = replace(c.external_provider, mcp_server_config={'url': 'http://unused.invalid'})
    with pytest.raises(SchemaError, match='stdio'):
        prepare_arm_spawn(replace(c, external_provider=exposure), tmp_path,
                          environment(fake_pi), harness_auth='litellm')
    exposure = replace(c.external_provider, mcp_server_config={
        'command': 'stub-mcp', 'env': {'PROVIDER_KEY': 'provider-placeholder'}})
    surface = prepare_arm_spawn(replace(c, external_provider=exposure), tmp_path,
                                environment(fake_pi), harness_auth='litellm')
    assert 'provider-placeholder' not in surface.mcp_config_path.read_text()
    assert json.loads(surface.env['SEW_PI_MCP_ENV_SECRET']) == {'PROVIDER_KEY': 'provider-placeholder'}


def test_no_search_extension_exposes_no_tools(tmp_path):
    node = shutil.which('node')
    if not node:
        pytest.skip('Pi extension test requires Node.js')
    cell = tmp_path / 'cell.json'
    cell.write_text('{"server": null}')
    script = """import assert from 'node:assert/strict';
const bridge = await import(process.argv[1]);
const handlers = {};
const pi = {on:(k,v)=>handlers[k]=v,registerTool:()=>assert.fail('unexpected tool'),
 setActiveTools:n=>assert.deepEqual(n,[])};
bridge.default(pi);
await handlers.session_start();
handlers.session_shutdown();
"""
    result = subprocess.run([node, '--input-type=module', '-e', script,
                             (EXTENSIONS / 'mcp-bridge.mjs').as_uri()],
                            env={'SEW_PI_CELL_CONFIG': str(cell)},
                            capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
