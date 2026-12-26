import json
import socket
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from uuid import uuid4

import pytest

from sew.cli import main
from sew.providers import CredentialResolver, HttpResponse
from sew.rod import cli
from sew.rod import credentials as rod_credentials
from sew.rod.budget import NO_BUDGET, BudgetContext
from sew.rod.deployment import Attestation, Deployment, ZdrRule
from sew.rod.drafts import ExpansionNotSent, ExpansionReply, expand, freeze
from sew.rod.options import ExpansionOptions
from sew.rod.planner import plan
from sew.rod.request import RodError, validate_request
from sew.topic.catalog import Topic, TopicError, parse_topic


@pytest.fixture(scope="module")
def deployment():
    return Deployment()


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def unexpected_socket(*args, **kwargs):
        pytest.fail("Unexpected real network socket")

    monkeypatch.setattr(socket, "socket", unexpected_socket)
    monkeypatch.setattr(socket, "create_connection", unexpected_socket)
    monkeypatch.setenv("SEW_MODE", "standalone")


@pytest.fixture(autouse=True)
def no_host_keys(monkeypatch, tmp_path):
    """Host-key routes find no key, as on an offline runner; patch one to supply it."""
    absent = tmp_path / "no-host-keys"
    empty = {
        "SEW_CONFIG": str(absent / "sew.yaml"),
        "SEW_ENV_FILE": str(absent / ".env"),
    }

    class NoHostKeys(CredentialResolver):
        def __init__(self, *, environ=None, **kwargs):
            super().__init__(environ=empty if environ is None else environ, **kwargs)

    monkeypatch.setattr(rod_credentials, "CredentialResolver", NoHostKeys)


TOPIC = Topic(
    "market",
    "Public standards",
    "Research public interoperability standards.",
    keywords=("standards governance",),
)
QUESTION = "How are interoperability standards adopted?"
ACKS = {"acknowledged_no_retention": True, "acknowledged_non_reproducible": True}


class Hooks:
    def __init__(self, admit=True):
        self.events = []
        self.accept = admit

    def admit(self, amount):
        self.events.append(("admit", amount))
        return self.accept

    def call_started(self, call_id):
        self.events.append(("started", call_id))

    def call_finished(self, call_id, cost):
        self.events.append(("finished", call_id, cost))

    def settle(self):
        pytest.fail("Only the job store settles an expansion")


def fake_model(call):
    assert call.max_output_tokens == 2048
    assert "standards governance" in call.payload["cluster"]["terms"]
    return ExpansionReply({"questions": [QUESTION]}, {"input": 500, "output": 100})


def no_call(*args, **kwargs):
    pytest.fail("Refused expansion called the model")


def draft_request(draft):
    return validate_request(
        {
            "schema": "rod-request/v1",
            "kit": "general",
            "input": {"topic_draft": draft.id},
            "routes": ["endpoint"],
            "setups": ["parallel.research.pro"],
            "diligence": "quick",
            "retention": draft.retention,
            "keys": draft.keys,
            "budget": {"max_usd": 1},
        }
    )


def test_default_hooks_call_once_and_freeze(deployment, monkeypatch, tmp_path):
    calls = []
    admissions = []
    monkeypatch.setattr(
        type(NO_BUDGET), "admit", lambda self, amount: admissions.append(amount) or True
    )

    def model(call):
        calls.append(call)
        return fake_model(call)

    draft = expand(TOPIC, deployment, model=model)
    assert draft.state == "awaiting_review"
    assert len(calls) == 1 and admissions == [0.25]
    assert draft.receipt["cost_usd"] == pytest.approx(0.002)
    assert QUESTION not in json.dumps(draft.receipt)
    request = draft_request(draft)
    with pytest.raises(RodError, match="frozen topic draft"):
        plan(request, deployment, get_draft=lambda _: draft)
    frozen = freeze(draft)
    assert frozen.state == "frozen"
    assert frozen.frozen_set["expansion_digest"].startswith("sha256:")
    result = plan(request, deployment, get_draft=lambda _: frozen)
    assert result["frozen_set"]["questions"][0]["text"] == QUESTION
    assert result["frozen_set"]["questions"][0]["generated"] is True
    edited = freeze(draft, questions=["Which body publishes the standards?"])
    assert (
        edited.frozen_set["questions"][0]["text"]
        == "Which body publishes the standards?"
    )
    assert not list(tmp_path.iterdir())


def test_injected_admit_refusal_makes_no_call(deployment):
    hooks = Hooks(admit=False)
    with pytest.raises(RodError, match="did not admit"):
        expand(TOPIC, deployment, model=no_call, hooks=hooks)
    assert hooks.events == [("admit", 0.25)]


@pytest.mark.parametrize(
    "outcome, cost",
    [
        ("success", 0.002),
        ("error", "unknown"),
        ("timeout", "unknown"),
        ("no_usage", "unknown"),
        ("bad_reply", 0.002),
    ],
)
def test_hooks_wrap_each_call_even_when_it_fails(deployment, outcome, cost):
    hooks = Hooks()
    receipts = []

    def model(call):
        hooks.events.append(("model",))
        if outcome == "error":
            raise RuntimeError("sensitive provider message")
        if outcome == "timeout":
            raise TimeoutError("sensitive timeout message")
        if outcome == "no_usage":
            return ExpansionReply({"questions": [QUESTION]})
        if outcome == "bad_reply":
            return ExpansionReply(
                {"wrong_field": "sensitive reply"}, {"input": 500, "output": 100}
            )
        return fake_model(call)

    def operation():
        return expand(
            TOPIC, deployment, model=model, hooks=hooks, record_receipt=receipts.append
        )

    if outcome in {"error", "timeout", "bad_reply"}:
        with pytest.raises(
            (RodError, TopicError),
            match="expansion model call failed|Unusable expansion reply",
        ) as failure:
            operation()
        assert "sensitive" not in str(failure.value)
    else:
        operation()
    admit, start, called, finish = hooks.events
    assert admit == ("admit", 0.25) and called == ("model",)
    assert (start[0], finish[0]) == ("started", "finished")
    assert start[1] == finish[1] == receipts[0]["call_id"]
    assert finish[2] == (pytest.approx(cost) if cost != "unknown" else cost)
    assert "sensitive" not in json.dumps(receipts)


def test_expansion_applies_guard_estimate_and_context_before_admit(deployment):
    hooks = Hooks()
    with pytest.raises(TopicError, match="blocked by never_send term at index 0"):
        expand(
            replace(TOPIC, never_send=("standards governance",)),
            deployment,
            model=no_call,
            hooks=hooks,
        )
    with pytest.raises(RodError, match="estimated cost"):
        expand(
            TOPIC,
            deployment,
            model=no_call,
            hooks=hooks,
            options=ExpansionOptions(max_usd=0.001),
        )
    with pytest.raises(RodError, match="remaining monthly budget"):
        expand(
            TOPIC,
            deployment,
            model=no_call,
            hooks=hooks,
            budget_context=BudgetContext(2, 0.20),
        )
    assert not hooks.events


def test_zdr_refuses_missing_basis_before_model_or_admission(deployment):
    hooks = Hooks()
    with pytest.raises(RodError, match="no ZDR basis"):
        expand(
            TOPIC,
            replace(deployment, zdr={}),
            model=no_call,
            hooks=hooks,
            options=ExpansionOptions(retention="zdr"),
            **ACKS,
        )
    assert not hooks.events


@pytest.mark.parametrize("retention", ["no_capture", "zdr"])
@pytest.mark.parametrize("sole_ack", list(ACKS))
def test_nonstandard_expansion_requires_both_acknowledgements(
    deployment, retention, sole_ack
):
    deployment = replace(
        deployment,
        zdr={("openai", "model"): ZdrRule("account_attested", {"store": False})},
    )
    options = ExpansionOptions(
        retention=retention, keys="byok", zdr_self_attested=("openai",)
    )
    hooks = Hooks()
    with pytest.raises(RodError, match="Both acknowledgements"):
        expand(
            TOPIC,
            deployment,
            model=no_call,
            hooks=hooks,
            options=options,
            **{sole_ack: True},
        )
    assert not hooks.events


def test_zdr_expansion_delivers_controls_and_only_records_content_free_receipt(
    deployment, tmp_path
):
    deployment = replace(
        deployment,
        zdr={
            ("openai", "model"): ZdrRule(
                "account_attested", {"store": False}, ("background",)
            )
        },
    )
    options = ExpansionOptions(
        retention="zdr", keys="byok", zdr_self_attested=("openai",)
    )
    receipts = []

    def model(call):
        assert call.zdr["controls"] == {"store": False}
        assert call.zdr["disabled_features"] == ["background"]
        return fake_model(call)

    draft = expand(
        TOPIC,
        deployment,
        model=model,
        options=options,
        record_receipt=receipts.append,
        **ACKS,
    )
    assert draft.expires_at > datetime.now(UTC)
    assert receipts[0]["zdr_basis"] == "self-attested by the user"
    assert all(
        text not in json.dumps(receipts)
        for text in (TOPIC.context, QUESTION, "openai_api_key")
    )
    assert not list(tmp_path.iterdir())
    with pytest.raises(RodError, match="expired"):
        freeze(replace(draft, expires_at=datetime.now(UTC) - timedelta(seconds=1)))


@pytest.mark.parametrize("retention", ["zdr", "no_capture"])
def test_direct_expansion_controls_caps_and_credential_handling(
    deployment, monkeypatch, retention
):
    deployment = replace(
        deployment, zdr={("openai", "model"): ZdrRule("account_attested")}
    )
    fake_key = "credential-for-test"
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt: fake_key)
    requests = []

    class FakeTransport:
        def __init__(self, *, follow_redirects, return_http_errors):
            assert follow_redirects is False and return_http_errors is True

        def request(self, method, url, *, headers, json_body, timeout_seconds):
            assert method == "POST" and url.endswith("/chat/completions")
            assert headers["Authorization"].endswith(fake_key)
            assert timeout_seconds == 60
            requests.append(json_body)
            return HttpResponse(
                200,
                {
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps({"questions": [QUESTION]})
                            },
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 500, "completion_tokens": 100},
                },
                {},
            )

    monkeypatch.setattr(cli, "UrllibTransport", FakeTransport)
    options = ExpansionOptions(
        retention=retention,
        keys="byok",
        zdr_self_attested=("openai",) if retention == "zdr" else (),
    )
    draft = expand(
        TOPIC, deployment, model=cli._direct_expansion, options=options, **ACKS
    )
    assert len(requests) == 1
    request = requests[0]
    assert request["store"] is False and request["max_completion_tokens"] == 2048
    assert "tools" not in request and fake_key not in json.dumps(request)
    assert fake_key not in json.dumps(draft.receipt)


def test_cli_expands_and_freezes_standard_draft_and_keeps_no_capture_in_memory(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.setenv("SEW_STATE_ROOT", str(tmp_path / "state"))
    monkeypatch.setenv("SEW_CONFIG", str(tmp_path / "desk.yaml"))
    monkeypatch.setattr(cli, "_direct_expansion", fake_model)
    path = tmp_path / "topic.yaml"
    path.write_text(
        f"topic: {TOPIC.topic}\ntitle: {TOPIC.title}\ncontext: {TOPIC.context}\nkeywords: [standards governance]\n"
    )
    assert main(["rod", "expand", "--topic", str(path)]) == 0
    draft = json.loads(capsys.readouterr().out)
    questions = tmp_path / "review.json"
    questions.write_text(json.dumps(["Which body publishes the standards?"]))
    assert (
        main(["rod", "freeze", "--draft", draft["id"], "--questions", str(questions)])
        == 0
    )
    frozen = json.loads(capsys.readouterr().out)
    assert frozen["set_id"] == draft["id"]
    assert frozen["questions"][0]["text"] == "Which body publishes the standards?"
    assert cli._read_draft(draft["id"]).state == "frozen"
    request = tmp_path / "request.json"
    request.write_text(
        json.dumps(draft_request(cli._read_draft(draft["id"])).to_dict())
    )
    assert main(["rod", "plan", "--request", str(request), "--json"]) == 0
    assert (
        json.loads(capsys.readouterr().out)["frozen_set"]["questions"][0]["text"]
        == "Which body publishes the standards?"
    )
    before = set((tmp_path / "state" / "rod" / "drafts").iterdir())
    assert (
        main(
            [
                "rod",
                "expand",
                "--topic",
                str(path),
                "--retention",
                "no_capture",
                "--ack-no-retention",
                "--ack-non-reproducible",
            ]
        )
        == 0
    )
    ephemeral = json.loads(capsys.readouterr().out)
    assert ephemeral["state"] == "awaiting_review"
    assert set((tmp_path / "state" / "rod" / "drafts").iterdir()) == before
    receipt = tmp_path / "state" / "rod" / "receipts" / f"{ephemeral['id']}.json"
    assert (
        QUESTION not in receipt.read_text() and TOPIC.context not in receipt.read_text()
    )


def test_cli_preserves_supplementary_characters_in_saved_drafts(
    deployment, tmp_path, monkeypatch, capsys
):
    monkeypatch.setenv("SEW_STATE_ROOT", str(tmp_path / "state"))
    monkeypatch.setenv("SEW_CONFIG", str(tmp_path / "desk.yaml"))
    term = "𠮷野家"
    draft = expand(replace(TOPIC, never_send=(term,)), deployment, model=fake_model)
    cli._persist(draft)
    questions = tmp_path / "review.json"
    freeze_args = ["rod", "freeze", "--draft", draft.id, "--questions", str(questions)]
    blocked = "request blocked by never_send term at index 0"
    questions.write_text(json.dumps([f"What about {term} today?"]))
    assert main(freeze_args) == 2
    assert blocked in capsys.readouterr().err

    safe_question = "Which standards apply to 🛰 networks?"
    questions.write_text(json.dumps([safe_question]))
    assert main(freeze_args) == 0
    capsys.readouterr()

    request_path = tmp_path / "request.json"
    request = draft_request(draft).to_dict()
    plan_args = ["rod", "plan", "--request", str(request_path), "--json"]
    request_path.write_text(json.dumps(request))
    assert main(plan_args) == 0
    planned = json.loads(capsys.readouterr().out)
    assert planned["frozen_set"]["questions"][0]["text"] == safe_question
    topic = parse_topic(planned["topic_yaml"])
    assert topic.questions[0].text == safe_question
    assert topic.never_send == (term,)

    request["kit"] = "gtm"
    request["input"]["kit_fields"] = {"company_market": term}
    request_path.write_text(json.dumps(request))
    assert main(plan_args) == 2
    assert blocked in capsys.readouterr().err


@pytest.mark.parametrize(
    "status, finish, content, message, cost",
    [
        (200, "length", "{}", "Incomplete expansion response", 0.002),
        (200, "stop", "{", "Unusable expansion response", 0.002),
        (429, None, None, "rate limited", 0),
        (401, None, None, "rejected the API credential", 0),
        (403, None, None, "rejected the API credential", 0),
        (503, None, None, "HTTP 503", "unknown"),
        ("refused", None, None, "request was not sent", 0),
        (None, None, None, "local OpenAI API key", 0),
    ],
)
def test_failed_direct_expansion_settles_reported_usage(
    deployment, monkeypatch, status, finish, content, message, cost
):
    monkeypatch.setattr(
        cli.getpass, "getpass", lambda _: "test-expansion-key" if status else ""
    )
    requests, transports = [], []

    class Transport:
        def __init__(self, **kwargs):
            transports.append(kwargs)

        def request(self, *args, **kwargs):
            requests.append(kwargs)
            if status == "refused":
                raise ConnectionRefusedError
            return HttpResponse(
                status,
                {
                    "choices": [
                        {"finish_reason": finish, "message": {"content": content}}
                    ],
                    "usage": {"prompt_tokens": 500, "completion_tokens": 100},
                },
            )

    monkeypatch.setattr(cli, "UrllibTransport", Transport)
    receipts, hooks = [], Hooks()
    with pytest.raises(RodError, match=message):
        expand(
            TOPIC,
            deployment,
            model=cli._direct_expansion,
            options=ExpansionOptions(keys="byok"),
            hooks=hooks,
            record_receipt=receipts.append,
        )
    assert len(requests) == (status is not None)
    # Real HTTP errors must come back as responses, or every refusal is unknown.
    assert all(kwargs["return_http_errors"] for kwargs in transports)
    expected = cost if cost == "unknown" else pytest.approx(cost)
    assert receipts[0]["cost_usd"] == hooks.events[-1][2] == expected


@pytest.mark.parametrize("failure", ["preflight", "receipt", "draft", "both"])
def test_expansion_storage_failure_keeps_paid_questions(
    tmp_path, monkeypatch, capsys, failure
):
    state = tmp_path / "state"
    monkeypatch.setenv("SEW_STATE_ROOT", str(state))
    monkeypatch.setenv("SEW_CONFIG", str(tmp_path / "desk.yaml"))
    path = tmp_path / "topic.yaml"
    path.write_text(
        f"topic: {TOPIC.topic}\ntitle: {TOPIC.title}\ncontext: {TOPIC.context}\nkeywords: [standards governance]\n"
    )

    def broken(*args):
        raise OSError("fixture storage failure")

    def incomplete(call):
        return replace(fake_model(call), error="Incomplete expansion response.")

    model = {"preflight": no_call, "both": incomplete}.get(failure, fake_model)
    monkeypatch.setattr(
        cli, "_direct_expansion", model
    )
    if failure == "preflight":
        (state / "rod").mkdir(parents=True)
        (state / "rod" / "receipts").touch()
    else:
        monkeypatch.setattr(
            cli, "_persist" if failure == "draft" else "_record_receipt", broken
        )
    assert main(["rod", "expand", "--topic", str(path)]) == 2
    captured = capsys.readouterr()
    if failure == "preflight":
        assert not captured.out
        assert "Cannot write expansion receipts" in captured.err
    elif failure == "both":
        assert not captured.out
        assert "Incomplete expansion response." in captured.err
        assert "Could not save expansion receipt (cost $0.002)." in captured.err
    else:
        assert json.loads(captured.out)["questions"][0]["text"] == QUESTION
        assert f"Could not save expansion {failure}" in captured.err


def test_rotated_host_key_refuses_zdr_expansion_at_zero_cost(deployment, monkeypatch):
    attested, rotated = uuid4().hex, uuid4().hex
    deployment = replace(
        deployment,
        zdr={("openai", "model"): ZdrRule("account_attested", {"store": False})},
        host_accounts={"openai": "fixture-account"},
        host_account_keys={"openai": sha256(attested.encode()).hexdigest()},
        attestations=(Attestation("openai", "fixture-account", "fixture-admin"),),
    )

    class Resolver:
        def resolve(self, _name):
            return rotated, "fixture"

    class Transport:
        def __init__(self, **_kwargs):
            pass

        def request(self, *_args, **_kwargs):
            pytest.fail("A rotated host key reached the provider")

    monkeypatch.setattr(rod_credentials, "CredentialResolver", Resolver)
    monkeypatch.setattr(cli, "UrllibTransport", Transport)
    hooks, receipts = Hooks(), []
    with pytest.raises(ExpansionNotSent, match="enable provider ZDR"):
        expand(
            TOPIC,
            deployment,
            model=cli._direct_expansion,
            options=ExpansionOptions(retention="zdr", keys="host"),
            hooks=hooks,
            record_receipt=receipts.append,
            **ACKS,
        )
    assert hooks.events[-1][0] == "finished" and hooks.events[-1][2] == 0.0
    assert receipts[0]["cost_usd"] == 0.0
