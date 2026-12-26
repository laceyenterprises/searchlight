"""Page capture, judge calls and backpressure under host load: typed outcomes, deadlines, retries."""

import errno
import io
import json
import os
import signal
import socket
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import sew
from conftest import PAGES, FakeModel, _run
from sew import cli, judge_transport, load_gate, page_capture
from sew.gap import calibrate
from sew.insight import capture, grade
from sew.insight.catalog import InsightError
from sew.insight.run import read_json, write_json
from sew.judge_transport import HarnessJudgeTransport, JudgeTransportError
from sew.live_harness import ProcessOutcome
from sew.persona import public_page
from sew.persona.billing import HarnessModel

LIB = str(Path(sew.__file__).resolve().parents[1])
URL = "https://reliability.example/page"


class Clock:
    """A fake clock whose sleep advances it; ``spend`` is time an attempt takes."""

    def __init__(self):
        self.now, self.sleeps = 0.0, []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


@pytest.fixture
def clock(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(page_capture, "monotonic", clock.monotonic)
    monkeypatch.setattr(page_capture, "sleep", clock.sleep)
    monkeypatch.setattr(page_capture, "jitter", lambda seconds: seconds)
    return clock


def child_command(body, argv=()):
    """A capture child whose fetch is replaced by ``body``, run with the real protocol."""
    code = (
        "import sys; sys.path.insert(0, sys.argv[1]); sys.argv[1:] = list(%r)\n"
        "import sew.insight.capture as c, sew.persona.public_page as p\n%s"
        % (list(argv), body)
    )
    return [sys.executable, "-c", code, LIB]


def insight_child(monkeypatch, fetch_source):
    body = f"{fetch_source}\nc.capture_direct = fetch\nc.child_main()\n"
    command = child_command(body)
    monkeypatch.setattr(capture, "_child_command", lambda: command)
    return command


# --- typed failures -------------------------------------------------------------


@pytest.mark.parametrize(
    ("raises", "reason"),
    [
        ("ssl.SSLCertVerificationError('certificate verify failed')", "tls_error"),
        ("urllib.error.URLError(ssl.SSLError('handshake failure'))", "tls_error"),
        ("ConnectionResetError(54, 'Connection reset by peer')", "connection_failed"),
        (
            "urllib.error.URLError(ConnectionRefusedError(61, 'refused'))",
            "connection_failed",
        ),
        ("socket.gaierror(8, 'nodename nor servname provided')", "connection_failed"),
        (
            "ValueError('source must resolve only to public addresses')",
            "blocked_address",
        ),
        ("SourceAddressRefused('x', unresolved=True)", "connection_failed"),
        ("SourceAddressRefused('x')", "blocked_address"),
        ("SourceTooLarge(head=b'x')", "source_too_large"),
        ("socket.timeout('timed out')", "fetch_timeout"),
    ],
)
def test_expected_network_failure_is_a_typed_result_and_exit_zero(
    raises, reason, monkeypatch
):
    source = (
        "import socket, ssl, urllib.error\n"
        "from sew.gap.calibrate import SourceAddressRefused, SourceTooLarge\n"
        f"def fetch(url):\n    raise {raises}"
    )
    command = insight_child(monkeypatch, source)
    done = subprocess.run(command, input=URL.encode(), capture_output=True, timeout=60)
    assert done.returncode == 0
    page = capture.capture_page(URL)
    assert page == {"status": "capture_failed", "reason": reason, "text": None}


def test_unexpected_exception_exits_nonzero_and_records_a_scrubbed_line(monkeypatch):
    source = (
        "def fetch(url):\n"
        "    raise RuntimeError('boom at https://user:hunter2@site.example/a/b?token=SECRET#frag now')"
    )
    command = insight_child(monkeypatch, source)
    assert (
        subprocess.run(
            command, input=URL.encode(), capture_output=True, timeout=60
        ).returncode
        == 1
    )
    page = capture.capture_page(URL)
    assert page["status"] == "capture_failed"
    assert page["reason"] == "capture_worker_failed"
    assert page["error"] == "RuntimeError"
    assert page["detail"] == "RuntimeError: boom at https://site.example/a/b now"
    assert not {"hunter2", "SECRET", "token", "user:"} & {
        w for w in page["detail"].split()
    }
    assert "SECRET" not in json.dumps(page) and "hunter2" not in json.dumps(page)


def test_scrub_line_strips_query_and_userinfo_and_caps_the_line():
    line = scrub = page_capture.scrub_line
    assert (
        line("ok\nfetch https://a:b@h.example/p?q=1&k=2 failed\n")
        == "fetch https://h.example/p failed"
    )
    assert (
        line("see //not-a-url and http://h.example:8080/x#frag")
        == "see //not-a-url and http://h.example:8080/x"
    )
    assert len(scrub("x" * 500)) == page_capture.DETAIL_CHARS
    assert scrub("\n \n") is None and scrub(None) is None


def test_spawn_failure_names_the_errno_and_is_retried(monkeypatch, clock):
    real_popen = subprocess.Popen
    spawns = []

    def popen(*args, **kwargs):
        spawns.append(1)
        if len(spawns) == 1:
            raise OSError(errno.EAGAIN, "Resource temporarily unavailable")
        return real_popen(*args, **kwargs)

    insight_child(
        monkeypatch,
        "def fetch(url):\n    return {'status': 'captured', 'text': 'x' * 600}",
    )
    monkeypatch.setattr(page_capture.subprocess, "Popen", popen)
    first = capture.capture_page(URL)
    assert first == {
        "status": "capture_failed",
        "reason": "capture_worker_failed",
        "text": None,
        "error": "OSError",
        "detail": "EAGAIN",
    }
    spawns.clear()
    page = capture.capture_with_retries(capture.capture_page, URL)
    assert page["status"] == "captured" and page["attempts"] == 2
    assert page["attempt_reasons"] == ["capture_worker_failed"]
    assert len(spawns) == 2 and clock.sleeps == [2.0]


# --- deadlines ------------------------------------------------------------------


def timed_child(monkeypatch, tmp_path, startup, fetch):
    pid_file = tmp_path / "pid"
    code = (
        "import os, sys, time; sys.path.insert(0, sys.argv[1])\n"
        f"open({str(pid_file)!r}, 'w').write(str(os.getpid()))\n"
        f"time.sleep({startup})\n"
        "from sew import page_capture\n"
        "def work(url):\n"
        f"    time.sleep({fetch})\n"
        "    return {'status': 'captured', 'text': 'x' * 600}\n"
        "page_capture.serve(work, lambda reason: {'status': 'capture_failed', 'reason': reason})\n"
    )
    command = [sys.executable, "-c", code, LIB]
    monkeypatch.setattr(capture, "_child_command", lambda: command)
    return pid_file


def gone(pid_file):
    pid = int(pid_file.read_text())
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False  # Still running, or a zombie nobody reaped.


def test_slow_start_up_is_not_counted_against_the_fetch_deadline(monkeypatch, tmp_path):
    # Scaled to a tenth: a 20 s start-up and a 15 s fetch under 30 s and 30 s bounds.
    timed_child(monkeypatch, tmp_path, startup=1.2, fetch=1.2)
    page = capture.capture_page(URL, startup_seconds=2.0, fetch_seconds=2.0)
    assert page["status"] == "captured"


def test_start_up_past_its_bound_is_a_transient_worker_timeout_and_the_child_is_reaped(
    monkeypatch, tmp_path
):
    pid_file = timed_child(monkeypatch, tmp_path, startup=6, fetch=0)
    page = capture.capture_page(URL, startup_seconds=1.0, fetch_seconds=30.0)
    assert (page["status"], page["reason"]) == (
        "capture_failed",
        "capture_worker_timeout",
    )
    assert page_capture.is_transient(page["reason"])
    assert gone(pid_file)


def test_a_fetch_past_its_bound_is_fetch_timeout_and_the_child_is_reaped(
    monkeypatch, tmp_path
):
    pid_file = timed_child(monkeypatch, tmp_path, startup=0, fetch=8)
    page = capture.capture_page(URL, startup_seconds=30.0, fetch_seconds=1.0)
    assert (page["status"], page["reason"]) == ("capture_failed", "fetch_timeout")
    assert gone(pid_file)


# --- retries --------------------------------------------------------------------


def failing(*reasons, then=None, spend=0.0, clock=None):
    calls = []

    def run(url):
        calls.append(url)
        if clock:
            clock.now += spend
        index = len(calls) - 1
        if index < len(reasons):
            return capture.capture_failed(reasons[index])
        return then if then is not None else capture.capture_failed(reasons[-1])

    return run, calls


GOOD = {"status": "captured", "text": "A page. " * 100}


def test_transient_twice_then_captured_records_three_attempts(clock):
    run, calls = failing("connection_failed", "http_503", then=GOOD)
    page = capture.capture_with_retries(run, URL)
    assert page["status"] == "captured" and page["text"] == GOOD["text"]
    assert page["attempts"] == 3 and len(calls) == 3
    assert page["attempt_reasons"] == ["connection_failed", "http_503"]
    assert clock.sleeps == [2.0, 8.0]


def test_transient_three_times_stops_with_the_transient_reason_and_bounded_time(clock):
    run, calls = failing("fetch_timeout", spend=30.0, clock=clock)
    page = capture.capture_with_retries(run, URL)
    assert (page["reason"], page["attempts"], len(calls)) == ("fetch_timeout", 3, 3)
    assert page["attempt_reasons"] == ["fetch_timeout"] * 3
    assert clock.now <= 3 * 30 + 2 + 8


def test_page_budget_caps_an_in_flight_child(monkeypatch, tmp_path):
    pid_file = timed_child(monkeypatch, tmp_path, startup=0, fetch=8)
    started = page_capture.monotonic()
    page, attempts, reasons = page_capture.with_retries(
        lambda: capture.capture_page(URL), capture.failed_reason, budget=2.0
    )
    assert page_capture.monotonic() - started < 4.0
    assert page["reason"] == "fetch_timeout"
    assert attempts == 1 and reasons == ["fetch_timeout"]
    assert gone(pid_file)


@pytest.mark.parametrize(
    "reason",
    [
        "tls_error",
        "blocked_address",
        "source_too_large",
        "http_404",
        "http_403",
        "bot_challenge",
        "near_empty",
        "pdf_too_large",
        "pdf_unreadable",
        "pdf_reader_missing",
    ],
)
def test_permanent_outcomes_get_one_attempt(reason, clock):
    run, calls = failing(reason)
    page = capture.capture_with_retries(run, URL)
    assert (page["reason"], page["attempts"], len(calls), clock.sleeps) == (
        reason,
        1,
        1,
        [],
    )


@pytest.mark.parametrize(
    "reason",
    [
        "capture_worker_failed",
        "capture_worker_timeout",
        "connection_failed",
        "fetch_timeout",
        "http_429",
        "http_500",
        "http_503",
    ],
)
def test_every_transient_reason_is_retried(reason, clock):
    run, calls = failing(reason, then=GOOD)
    assert capture.capture_with_retries(run, URL)["attempts"] == 2


def test_a_capture_that_raises_is_a_transient_worker_failure_naming_its_class(clock):
    def run(url):
        raise KeyError("x")

    page = capture.capture_with_retries(run, URL)
    assert (page["reason"], page["error"], page["attempts"]) == (
        "capture_worker_failed",
        "KeyError",
        3,
    )


# --- reuse and the sweep, through grading ---------------------------------------


def grade_with(tmp_path, capture_fn, *, judge=None, resume_from=None, **options):
    if resume_from is None:
        plan, _ = _run(tmp_path)
        run = Path(plan["run_dir"])
    else:
        run = resume_from
    seen = []
    result = grade.grade_run(
        run,
        extractor=lambda: FakeModel(seen),
        judge=judge or (lambda: FakeModel(seen)),
        capture=capture_fn,
        seed=7,
        workers=1,
        set_root=tmp_path,
        progress=None,
        **options,
    )
    return run, result


def page_record(run, url):
    key = grade.hashlib.sha256(url.encode()).hexdigest()[:20]
    return read_json(run / "grading/pages" / f"{key}.json")


def counting(responses):
    """A capture that answers per URL from ``responses[url]`` (a list, then its last item)."""
    calls = {}

    def run(url):
        calls[url] = calls.get(url, 0) + 1
        answer = responses.get(url, PAGES[url])
        if isinstance(answer, list):
            answer = answer[min(calls[url], len(answer)) - 1]
        return answer

    return run, calls


def test_permanent_failures_are_reused_on_resume_and_legacy_records_are_fetched_again(
    tmp_path, clock
):
    permanent, legacy = "https://a.example/1", "https://b.example/2"
    first, calls = counting({permanent: capture.capture_failed("tls_error")})
    run, result = grade_with(tmp_path, first)
    assert not result["errors"] and calls[permanent] == 1
    record = page_record(run, permanent)
    assert (record["reason"], record["attempts"]) == ("tls_error", 1)
    assert result["capture"]["permanent"] == {"tls_error": 1}

    # A record that predates typed failures stays fetched again, as before.
    key = grade.hashlib.sha256(legacy.encode()).hexdigest()[:20]
    path = run / "grading/pages" / f"{key}.json"
    write_json(
        path,
        {
            **read_json(path),
            **capture.capture_failed("fetch_failed"),
            "error": "ValueError",
        },
    )

    second, calls = counting({permanent: capture.capture_failed("tls_error")})
    run, _ = grade_with(tmp_path, second, resume_from=run)
    assert permanent not in calls
    assert calls[legacy] == 1
    assert page_record(run, legacy)["status"] == "captured"


@pytest.mark.parametrize(
    "reason", ["connection_failed", "http_503", "capture_worker_timeout"]
)
def test_transient_records_are_not_reused_on_resume(tmp_path, reason, clock):
    url = "https://a.example/1"
    first, _ = counting({url: capture.capture_failed(reason)})
    run, _ = grade_with(tmp_path, first)
    second, calls = counting({})
    run, _ = grade_with(tmp_path, second, resume_from=run)
    assert calls[url] == 1 and page_record(run, url)["status"] == "captured"


def test_sweep_tries_a_transient_page_once_more_and_leaves_permanent_failures_alone(
    tmp_path, clock
):
    transient, permanent = "https://a.example/1", "https://b.example/2"
    capture_fn, calls = counting(
        {
            # Three attempts in the run fail; the sweep's one attempt succeeds.
            transient: [capture.capture_failed("connection_failed")] * 3
            + [PAGES[transient]],
            permanent: capture.capture_failed("blocked_address"),
        }
    )
    run, result = grade_with(tmp_path, capture_fn)
    assert calls[transient] == 4 and calls[permanent] == 1
    record = page_record(run, transient)
    assert record["status"] == "captured" and record["attempts"] == 4
    assert record["attempt_reasons"] == ["connection_failed"] * 3
    assert result["capture"]["swept_pages"] == 1
    assert result["capture"]["transient"] == {}
    assert result["capture"]["permanent"] == {"blocked_address": 1}


def test_sweep_is_one_attempt_and_the_summary_keeps_what_stayed_transient(
    tmp_path, clock
):
    url = "https://a.example/1"
    capture_fn, calls = counting({url: capture.capture_failed("fetch_timeout")})
    run, result = grade_with(tmp_path, capture_fn)
    assert calls[url] == 4
    assert page_record(run, url)["attempts"] == 4
    assert result["capture"]["transient"] == {"fetch_timeout": 1}


def test_sweep_can_be_turned_off(tmp_path, clock):
    url = "https://a.example/1"
    capture_fn, calls = counting({url: capture.capture_failed("fetch_timeout")})
    grade_with(tmp_path, capture_fn, sweep=False)
    assert calls[url] == 3


def test_sweep_retries_a_question_that_ended_on_a_transient_judge_failure(
    tmp_path, clock
):
    failures = []

    class Flaky(FakeModel):
        def __call__(self, payload):
            if payload["instructions"] == grade.VERIFY and len(failures) < 2:
                failures.append(1)
                raise JudgeTransportError("timed_out")
            return super().__call__(payload)

    seen = []
    run, result = grade_with(tmp_path, PAGES.__getitem__, judge=lambda: Flaky(seen))
    # The first verify call and its one harness retry time out; the sweep succeeds.
    assert len(failures) == 2
    assert result["errors"] == []
    verdicts = [
        read_json(p)["verdicts"] for p in (run / "grading/verify").glob("*.json")
    ]
    assert verdicts and all(verdicts)


def test_a_permanent_judge_failure_is_not_swept(tmp_path, clock):
    calls = []

    class Broken(FakeModel):
        def __call__(self, payload):
            if payload["instructions"] == grade.VERIFY:
                calls.append(1)
                raise JudgeTransportError("budget_killed")
            return super().__call__(payload)

    seen = []
    _, result = grade_with(tmp_path, PAGES.__getitem__, judge=lambda: Broken(seen))
    assert result["errors"] and all("budget_killed" in e for e in result["errors"])
    assert len(calls) == len(
        result["errors"]
    )  # One attempt each, neither retried nor swept.


# --- unchanged text and digests -------------------------------------------------


def serve_in_process(monkeypatch, work, failure=capture.capture_failed):
    stdout = SimpleNamespace(buffer=io.BytesIO())
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(URL.encode())))
    monkeypatch.setattr(sys, "stdout", stdout)
    page_capture.serve(work, failure)
    ready, _, payload = stdout.buffer.getvalue().partition(b"\n")
    assert ready == page_capture.READY
    return payload


def test_a_page_has_the_same_text_and_digest_before_and_after(monkeypatch):
    body = "<html><body><p>" + "A page about ring buffers. " * 40 + "</p></body></html>"
    stream = io.BytesIO(body.encode())
    response = SimpleNamespace(headers=_headers("text/html"), read=stream.read)
    before = capture._read_page(response, URL)
    stream.seek(0)
    payload = serve_in_process(monkeypatch, lambda url: capture._read_page(response, url))
    after = json.loads(payload)
    assert after == {
        "status": "captured",
        "text": " ".join(["A page about ring buffers."] * 40),
        "resolved_url": URL,
    }

    swept = {
        **after,
        "attempts": 3,
        "attempt_reasons": ["connection_failed", "fetch_timeout"],
    }
    texts = ["A claim."]
    assert grade._sha(
        [grade.VERIFY_VERSION, texts, grade._digest_page(swept)]
    ) == grade._sha([grade.VERIFY_VERSION, texts, grade._digest_page(before)])


def _headers(content_type):
    from email.message import Message

    headers = Message()
    headers["Content-Type"] = content_type
    return headers


def test_gap_capture_with_default_arguments_is_unchanged(monkeypatch):
    seen = {}

    def run(command, **kwargs):
        seen.update(command=command, **kwargs)
        return subprocess.CompletedProcess(
            command, 0, stdout="text".encode(), stderr=b""
        )

    monkeypatch.setattr(calibrate.subprocess, "run", run)
    assert calibrate._capture_source(URL) == "text"
    assert seen["input"] == URL.encode()
    assert (
        seen["timeout"] == 30
        and seen["check"] is True
        and seen["capture_output"] is True
    )
    assert "_capture_source_direct" in seen["command"][2]
    assert (
        "ready" not in seen["command"][2] and "page_capture" not in seen["command"][2]
    )

    def fail(command, **kwargs):
        raise subprocess.CalledProcessError(1, command, stderr=b"boom\n")

    monkeypatch.setattr(calibrate.subprocess, "run", fail)
    with pytest.raises(ValueError, match="^source capture failed: boom$"):
        calibrate._capture_source(URL)


def test_blocked_address_is_still_a_value_error_with_the_same_message(monkeypatch):
    monkeypatch.setattr(
        calibrate,
        "_resolve_public_address",
        lambda parsed: (_ for _ in ()).throw(ValueError("unsafe")),
    )
    with pytest.raises(
        ValueError, match="^source must resolve only to public addresses$"
    ) as blocked:
        calibrate._open_source(URL, user_agent="x")
    assert page_capture.classify_failure(blocked.value) == "blocked_address"
    lookups = []

    def recovering_dns(parsed):
        lookups.append(parsed.hostname)
        if len(lookups) == 1:
            raise socket.gaierror(socket.EAI_AGAIN, "temporary resolver failure")
        pytest.fail("looked up the same host again while classifying the failure")

    monkeypatch.setattr(calibrate, "_resolve_public_address", recovering_dns)
    with pytest.raises(ValueError) as unresolved:
        calibrate._open_source(URL, user_agent="x")
    assert page_capture.classify_failure(unresolved.value) == "connection_failed"
    assert lookups == ["reliability.example"]


# --- persona page reads ---------------------------------------------------------


def persona_child(monkeypatch, fetch_source, *argv):
    body = f"{fetch_source}\np._read_page = fetch\np._main()\n"
    command = child_command(body, argv)
    real = page_capture.run_child
    monkeypatch.setattr(
        public_page.page_capture,
        "run_child",
        lambda _command, url, **kw: real(command, url, **kw),
    )


def test_persona_read_returns_a_typed_failure_for_a_connection_reset(monkeypatch):
    persona_child(
        monkeypatch, "def fetch(url):\n    raise ConnectionResetError(54, 'reset')"
    )
    result = public_page._capture("https://example-voice.example/about")
    assert result == public_page.PageFailure("connection_failed")
    assert result.transient
    persona_child(
        monkeypatch,
        "def fetch(url):\n    raise ConnectionResetError(54, 'reset')",
        "text",
    )
    assert (
        public_page.capture_page_text("https://example-voice.example/about").reason
        == "connection_failed"
    )


def test_persona_read_with_nothing_to_read_is_still_none(monkeypatch):
    persona_child(
        monkeypatch,
        "import io, urllib.error\n"
        "def fetch(url):\n"
        "    raise urllib.error.HTTPError(url, 404, 'gone', {}, io.BytesIO())",
    )
    assert public_page._capture("https://example-voice.example/about") is None


def test_persona_unexpected_child_exception_is_a_worker_failure(monkeypatch):
    persona_child(monkeypatch, "def fetch(url):\n    raise RuntimeError('odd')")
    result = public_page._capture("https://example-voice.example/about")
    assert (result.reason, result.error) == ("capture_worker_failed", "RuntimeError")
    assert result.detail == "RuntimeError: odd"


def test_persona_retries_stop_when_the_observation_day_ends(clock):
    day = {"open": True}
    calls = []

    def read(url):
        calls.append(url)
        if len(calls) == 2:
            day["open"] = False
        return public_page.PageFailure("connection_failed")

    result = public_page.read_with_retries(read, URL, keep_going=lambda: day["open"])
    assert len(calls) == 2
    assert result.attempts == 2 and result.attempt_reasons == ("connection_failed",) * 2
    assert clock.sleeps == [2.0]

    calls.clear()
    day["open"] = False
    result = public_page.read_with_retries(read, URL, keep_going=lambda: day["open"])
    assert result.reason == "observation_day_ended"
    assert result.attempts == 0 and calls == []


def test_persona_does_not_spawn_when_the_load_wait_crosses_midnight(monkeypatch):
    day = {"open": True}

    def wait(stop, *, max_wait_seconds):
        day["open"] = False
        assert stop()
        return max_wait_seconds

    monkeypatch.setattr(load_gate, "wait", wait)
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("late spawn"))
    result = public_page.read_with_retries(
        public_page.capture_page_text, URL, keep_going=lambda: day["open"]
    )
    assert result.reason == "observation_day_ended"


def test_persona_read_succeeds_after_a_transient_failure(clock):
    answers = [public_page.PageFailure("http_503"), "profile text"]
    assert (
        public_page.read_with_retries(lambda url: answers.pop(0), URL) == "profile text"
    )


def test_persona_sweep_cannot_redispatch_an_ambiguous_paid_step(tmp_path):
    from sew.persona.billing import CallBlocked, JsonModel, today
    from sew.persona.grade import Grading
    from sew.persona.policy import PersonaError
    from sew.persona.spend import StudyLedger

    dispatched = []

    class MissingReply(JsonModel):
        def ask(self, payload, meter):
            meter.reserve("model", 1)
            meter.start_paid_request()
            dispatched.append(payload)
            raise PersonaError("paid response timed out")

    model = MissingReply("test", None, None)
    ledger = StudyLedger(tmp_path, max_usd=10)
    grader = Grading(tmp_path, today(), ledger, None, model, model, None, (), (), None, 1)

    def ask():
        return grader.ask("arm", "discovery", "cell", {"instructions": "score"}, dict)

    with pytest.raises(PersonaError, match="paid response timed out"):
        ask()
    grader.sweeping = True
    with pytest.raises(CallBlocked, match="paid_grading_reply_unavailable"):
        ask()
    assert len(dispatched) == 1


# --- judge transport ------------------------------------------------------------


REPLY = {"answer": 1}


def success_outcome():
    return ProcessOutcome(
        events=[
            {
                "received_at": "2026-12-14T00:00:00.000Z",
                "event": {
                    "type": "result",
                    "subtype": "success",
                    "is_error": False,
                    "result": json.dumps(REPLY),
                    "usage": {"input_tokens": 10, "output_tokens": 5},
                },
            }
        ],
        exit_code=0,
        ready=True,
    )


def scripted_spawn(monkeypatch, *outcomes):
    calls = []
    queue = list(outcomes)

    def spawn(*args, **kwargs):
        calls.append(kwargs["limits"])
        return queue.pop(0)

    monkeypatch.setattr(judge_transport, "spawn_and_capture", spawn)
    return calls


def harness(**options):
    return HarnessJudgeTransport(
        "claude-code",
        harness_auth="account",
        contract="json",
        retry_non_json=False,
        **options,
    )


def test_a_boot_timeout_with_no_events_is_retried_within_the_deadline(monkeypatch):
    calls = scripted_spawn(
        monkeypatch,
        ProcessOutcome(boot_timed_out=True, exit_code=-9),
        success_outcome(),
    )
    relaunched = []
    transport = harness(timeout_seconds=60)
    assert (
        transport({"instructions": "x"}, before_retry=lambda: relaunched.append(1))
        == REPLY
    )
    assert len(calls) == 2 and transport.attempts == 2 and relaunched == [1]
    assert all(limits.timeout_seconds <= 60 for limits in calls)


def test_a_boot_timeout_is_retried_at_most_twice_then_fails_as_before(monkeypatch):
    stuck = ProcessOutcome(boot_timed_out=True, exit_code=-9)
    calls = scripted_spawn(monkeypatch, stuck, stuck, stuck)
    with pytest.raises(JudgeTransportError, match="process_failed"):
        harness(timeout_seconds=60)({"instructions": "x"})
    assert len(calls) == 3


def test_a_boot_timeout_after_model_events_is_not_retried(monkeypatch):
    event = {"received_at": "2026-12-14T00:00:00.000Z", "event": {"type": "system"}}
    calls = scripted_spawn(
        monkeypatch, ProcessOutcome(events=[event], boot_timed_out=True, exit_code=-9)
    )
    with pytest.raises(JudgeTransportError, match="process_failed"):
        harness(timeout_seconds=60)({"instructions": "x"})
    assert len(calls) == 1


def test_enomem_on_spawn_is_retried_without_counting_an_attempt(monkeypatch):
    calls = scripted_spawn(
        monkeypatch,
        ProcessOutcome(
            spawn_error="OSError: Cannot allocate memory", spawn_errno=errno.ENOMEM
        ),
        success_outcome(),
    )
    transport = harness(timeout_seconds=60)
    assert transport({"instructions": "x"}) == REPLY
    assert len(calls) == 2 and transport.attempts == 1


def test_a_post_launch_failure_is_not_retried_by_the_transport(monkeypatch):
    calls = scripted_spawn(
        monkeypatch, ProcessOutcome(exit_code=1, stderr_tail="fixture CLI error")
    )
    with pytest.raises(JudgeTransportError, match="process_failed") as caught:
        harness()({"instructions": "x"})
    assert len(calls) == 1
    assert caught.value.exit_code is None
    assert caught.value.detail is None


@pytest.mark.usefixtures("agent_os_host")
def test_work_unit_process_failure_detail_redacts_credentials(monkeypatch):
    broker_token = "fixture-broker-token"
    monkeypatch.setattr(
        judge_transport.broker_auth,
        "claude_code_env",
        lambda *args, **kwargs: {"ANTHROPIC_AUTH_TOKEN": broker_token},
    )
    scripted_spawn(
        monkeypatch,
        ProcessOutcome(
            events=[
                {
                    "event": {
                        "type": "result",
                        "subtype": "error",
                        "is_error": True,
                        "result": "fixture CLI error",
                    }
                }
            ],
            exit_code=0,
            stderr_tail=(
                "Bearer synthetic-credential-value\n"
                "Authorization: Basic fixture-header-value\n"
                f"broker diagnostic {broker_token}\n"
            ),
        ),
    )
    transport = HarnessJudgeTransport(
        "claude-code", harness_auth="broker", work_unit=True
    )
    with pytest.raises(JudgeTransportError) as caught:
        transport({"instructions": "x"})

    assert str(caught.value) == transport.last_error == "process_failed"
    assert str(caught.value) in judge_transport.HARNESS_RETRY_REASONS
    assert caught.value.exit_code == 0
    assert caught.value.detail == (
        "fixture CLI error Bearer <redacted:Bearer-opaque>"
        " Authorization: <redacted:Authorization-header>"
        " broker diagnostic <redacted:broker-token>"
    )


@pytest.mark.usefixtures("agent_os_host")
def test_codex_broker_work_unit_detail_redacts_all_auth_values(monkeypatch):
    tokens = {
        "access_token": "fixture-access",
        "id_token": "fixture-identity",
        "refresh_token": "fixture-refresh",
    }
    api_key = "fixture-key"

    def write_auth(home, *args, **kwargs):
        (home / "auth.json").write_text(
            json.dumps({"tokens": tokens, "OPENAI_API_KEY": api_key}),
            encoding="utf-8",
        )
        return {}

    monkeypatch.setattr(judge_transport.broker_auth, "codex_home_auth", write_auth)
    scripted_spawn(
        monkeypatch,
        ProcessOutcome(
            exit_code=1,
            stderr_tail="CLI diagnostic " + " ".join((*tokens.values(), api_key)),
        ),
    )
    transport = HarnessJudgeTransport("codex", harness_auth="broker", work_unit=True)

    with pytest.raises(JudgeTransportError, match="^process_failed$") as caught:
        transport({"instructions": "x"})

    assert caught.value.detail == "CLI diagnostic" + " <redacted:broker-token>" * 4


def test_work_unit_process_failure_detail_keeps_the_printable_tail(monkeypatch):
    scripted_spawn(
        monkeypatch,
        ProcessOutcome(
            exit_code=1,
            stderr_tail="early line\n\n"
            + "x" * 300
            + "\t last\x00 \u202eerror\u0085text\n\n",
        ),
    )
    with pytest.raises(JudgeTransportError) as caught:
        harness(work_unit=True)({"instructions": "x"})

    ending = " last error text"
    assert caught.value.detail == "x" * (300 - len(ending)) + ending


@pytest.mark.parametrize(
    ("stderr", "timed_out", "reason"),
    [
        ("fixture CLI error", True, "timed_out"),
        ("invalid api key", False, "harness_auth_failed"),
        ("service unavailable", False, "provider_unavailable"),
        ("insufficient_quota", False, "usage_limit"),
    ],
)
def test_classified_work_unit_failures_have_no_detail(
    monkeypatch, stderr, timed_out, reason
):
    scripted_spawn(
        monkeypatch,
        ProcessOutcome(exit_code=1, timed_out=timed_out, stderr_tail=stderr),
    )
    with pytest.raises(JudgeTransportError) as caught:
        harness(work_unit=True)({"instructions": "x"})

    assert str(caught.value) == reason
    assert caught.value.detail is None


@pytest.mark.usefixtures("agent_os_host")
def test_a_transient_broker_token_failure_is_retried_within_the_deadline(monkeypatch):
    from sew import broker_auth

    attempts = []

    def token(log_dir, **selectors):
        attempts.append(1)
        if len(attempts) == 1:
            failure = broker_auth.BrokerAuthError("broker unreachable")
            failure.transient = True
            raise failure
        return {"ANTHROPIC_AUTH_TOKEN": "fixture-token"}

    monkeypatch.setattr(broker_auth, "claude_code_env", token)
    monkeypatch.setattr(judge_transport.time, "sleep", lambda seconds: None)
    scripted_spawn(monkeypatch, success_outcome())
    transport = HarnessJudgeTransport(
        "claude-code",
        harness_auth="broker",
        contract="json",
        retry_non_json=False,
        claude_broker_provider="fixture-provider",
    )
    assert transport({"instructions": "x"}) == REPLY
    assert len(attempts) == 2


@pytest.mark.usefixtures("agent_os_host")
def test_a_permanent_broker_failure_is_not_retried(monkeypatch):
    from sew import broker_auth

    attempts = []

    def token(log_dir, **selectors):
        attempts.append(1)
        log_dir.mkdir(exist_ok=True)
        raise broker_auth.BrokerAuthError("receipt refused")

    monkeypatch.setattr(broker_auth, "claude_code_env", token)
    scripted_spawn(monkeypatch)
    transport = HarnessJudgeTransport(
        "claude-code",
        harness_auth="broker",
        contract="json",
        retry_non_json=False,
        claude_broker_provider="fixture-provider",
    )
    with pytest.raises(JudgeTransportError, match="harness_auth_failed"):
        transport({"instructions": "x"})
    assert len(attempts) == 1


@pytest.mark.usefixtures("agent_os_host")
def test_broker_auth_follows_each_load_wait_and_respects_remaining_time(monkeypatch):
    from sew import broker_auth

    clock = Clock()
    steps = []

    def wait():
        steps.append("wait")
        clock.now += 180
        return 180

    def token(log_dir, *, timeout_seconds, **selectors):
        steps.append("token")
        assert 0 < timeout_seconds <= 5
        return {"ANTHROPIC_AUTH_TOKEN": "fixture-token"}

    monkeypatch.setattr(load_gate, "wait", wait)
    monkeypatch.setattr(judge_transport, "time", clock)
    monkeypatch.setattr(broker_auth, "claude_code_env", token)
    scripted_spawn(
        monkeypatch, ProcessOutcome(boot_timed_out=True, exit_code=-9), success_outcome()
    )
    transport = HarnessJudgeTransport(
        "claude-code",
        harness_auth="broker",
        contract="json",
        retry_non_json=False,
        timeout_seconds=5,
        claude_broker_provider="fixture-provider",
    )
    assert transport({"instructions": "x"}) == REPLY
    assert steps == ["wait", "token", "wait", "token"]


def test_broker_deadline_stops_the_credential_worker(monkeypatch, tmp_path):
    from sew import broker_auth

    popen = subprocess.Popen
    workers = []

    def launch(_command, **kwargs):
        worker = popen([sys.executable, "-c", "import time; time.sleep(10)"], **kwargs)
        workers.append(worker)
        return worker

    monkeypatch.setattr(subprocess, "Popen", launch)
    with pytest.raises(broker_auth.BrokerAuthError) as failure:
        broker_auth.claude_code_env(tmp_path, timeout_seconds=0.5)
    assert failure.value.transient
    assert len(workers) == 1 and workers[0].returncode == -signal.SIGKILL
    assert list(tmp_path.glob("broker-request-*")) == []


def test_broker_auth_failure_is_marked_transient_only_for_a_passing_cause(tmp_path):
    from sew import broker_auth

    unreachable = subprocess.CalledProcessError(
        1, "broker", stderr=b"adapter: outcome=oauth-broker-unreachable http=503"
    )
    refused = broker_auth.ReceiptRefused("expired")
    assert (
        broker_auth._auth_failure("claude-code", tmp_path, unreachable).transient
        is True
    )
    assert (
        broker_auth._auth_failure("claude-code", tmp_path, refused).transient is False
    )
    assert (
        broker_auth._auth_failure(
            "claude-code", tmp_path, ConnectionRefusedError()
        ).transient
        is True
    )
    assert broker_auth._auth_failure(
        "claude-code", tmp_path, OSError(errno.ENOMEM, "temporary process pressure")
    ).transient


def test_ask_gives_a_harness_timeout_or_process_failure_one_more_attempt():
    for reason in ("timed_out", "process_failed"):
        calls = []

        def model(payload):
            calls.append(1)
            if len(calls) == 1:
                raise JudgeTransportError(reason)
            return {"ok": 1}

        assert grade._ask(model, {"instructions": "x"}, lambda reply: reply["ok"]) == 1
        assert len(calls) == 2

        calls.clear()

        def always(payload):
            calls.append(1)
            raise JudgeTransportError(reason)

        with pytest.raises(InsightError, match=reason):
            grade._ask(always, {"instructions": "x"}, lambda reply: reply)
        assert len(calls) == 2  # Exactly one more, not a loop.


def test_ask_never_retries_a_paid_api_model_failure_or_a_permanent_transport_failure():
    class ApiFailure(RuntimeError):
        pass

    calls = []

    def paid(payload):
        calls.append(1)
        raise ApiFailure("503 from the provider")

    with pytest.raises(ApiFailure):
        grade._ask(paid, {"instructions": "x"}, lambda reply: reply)
    assert len(calls) == 1

    calls.clear()

    def killed(payload):
        calls.append(1)
        raise JudgeTransportError("budget_killed")

    with pytest.raises(InsightError):
        grade._ask(killed, {"instructions": "x"}, lambda reply: reply)
    assert len(calls) == 1


def test_a_malformed_reply_keeps_its_own_single_retry_alongside_the_harness_retry():
    calls = []

    def model(payload):
        calls.append(1)
        if len(calls) == 1:
            raise JudgeTransportError("timed_out")
        return {"ok": 1} if len(calls) == 3 else {"bad": 1}

    assert grade._ask(model, {"instructions": "x"}, lambda reply: reply["ok"]) == 1
    assert len(calls) == 3


class StubMeter:
    def __init__(self):
        self.started = 0

    def check_day(self):
        pass

    def start_request(self):
        self.started += 1


class StubTransport:
    def __init__(self, dispatches):
        self.dispatches, self.attempts = dispatches, 1

    def __call__(self, payload, *, before_dispatch):
        for attempts in self.dispatches:
            self.attempts = attempts
            before_dispatch()
        return {"ok": True}


@pytest.mark.parametrize(
    ("dispatches", "attempts"),
    [
        ([1], 1),
        ([1, 1], 1),  # A launch that never started is not another attempt.
        ([1, 2], 2),  # A boot-timeout relaunch is.
        ([1, 1, 2, 3], 3),
    ],
)
def test_persona_counts_a_relaunched_attempt_and_reserves_no_dollars(
    dispatches, attempts
):
    meter = StubMeter()
    model = HarnessModel(StubTransport(dispatches), "claude-code", "judge-fixture-1")
    assert model.ask({"instructions": "x"}, meter) == {"ok": True}
    assert meter.started == attempts
    assert not hasattr(meter, "start_paid_request")


# --- backpressure ---------------------------------------------------------------


class Host:
    def __init__(self, loads):
        self.loads, self.now, self.sleeps, self.logs, self.reads = (
            list(loads),
            0.0,
            [],
            [],
            0,
        )

    def clock(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds

    def load(self):
        self.reads += 1
        return (self.loads.pop(0) if len(self.loads) > 1 else self.loads[0], 0.0, 0.0)

    def install(self, limit, wait=900.0):
        return load_gate.installed(
            limit,
            wait,
            clock=self.clock,
            sleep=self.sleep,
            getloadavg=self.load,
            log=self.logs.append,
        )


def test_a_worker_waits_in_fifteen_second_steps_until_the_load_drops():
    host = Host([30, 30, 30, 5])
    with host.install(8):
        assert load_gate.wait() == 45
    assert host.sleeps == [15, 15, 15]
    assert len(host.logs) == 2 and "above --max-load" in host.logs[0]
    assert host.logs[1] == "waited 45s in total for host load"


def test_a_worker_goes_ahead_after_the_wait_even_if_the_load_stays_high():
    host = Host([50])
    with host.install(8, wait=40):
        assert load_gate.wait() == 40
        assert load_gate.wait() == 40
    assert host.sleeps == [15, 15, 10, 15, 15, 10]
    assert (
        sum("above --max-load" in line for line in host.logs) == 1
    )  # Only the first wait is logged.
    assert host.logs[-1] == "waited 80s in total for host load"


def test_load_at_or_below_the_limit_does_not_wait():
    host = Host([8])
    with host.install(8):
        assert load_gate.wait() == 0
    assert host.sleeps == [] and host.logs == []


def test_a_persona_wait_ends_with_the_observation_day():
    host = Host([50])
    with host.install(8, wait=900), load_gate.stop_when(lambda: host.now >= 30):
        assert load_gate.wait() == 30
    with host.install(8, wait=900):
        assert load_gate.wait(stop=lambda: True) == 0


def test_with_no_limit_the_load_average_is_never_read(monkeypatch):
    def read():
        raise AssertionError("os.getloadavg was called")

    monkeypatch.setattr(os, "getloadavg", read)
    with load_gate.installed(None):
        assert load_gate.wait() == 0
    assert load_gate.wait() == 0
    scripted = ProcessOutcome(exit_code=1)
    scripted_spawn(monkeypatch, scripted)
    with pytest.raises(JudgeTransportError):
        harness()({"instructions": "x"})  # The transport gate reads nothing either.


def test_every_capture_child_and_judge_call_is_gated(monkeypatch):
    host = Host([50])
    waits = []
    monkeypatch.setattr(load_gate, "wait", lambda stop=None: waits.append(1) or 0.0)
    scripted_spawn(
        monkeypatch,
        ProcessOutcome(boot_timed_out=True, exit_code=-9),
        success_outcome(),
    )
    harness(timeout_seconds=60)({"instructions": "x"})
    assert len(waits) == 2  # Once before each launch, the relaunch included.
    waits.clear()
    monkeypatch.setattr(
        page_capture.subprocess,
        "Popen",
        lambda *a, **k: (_ for _ in ()).throw(OSError(errno.EMFILE, "files")),
    )
    capture.capture_page(URL)
    assert len(waits) == 1 and host.reads == 0


def test_a_load_wait_does_not_use_up_the_judge_call_deadline(monkeypatch):
    clock = Clock()

    def wait(stop=None):
        clock.now += 500
        return 500.0

    monkeypatch.setattr(judge_transport, "time", clock)
    monkeypatch.setattr(load_gate, "wait", wait)
    calls = scripted_spawn(monkeypatch, success_outcome())
    assert harness(timeout_seconds=100)({"instructions": "x"}) == REPLY
    assert calls[0].timeout_seconds == 100


@pytest.mark.parametrize(
    "argv",
    [
        ["insight", "run", "--set", "s"],
        ["insight", "grade", "--run", "r"],
        ["insight", "regrade", "--run", "r", "--extraction", "extract-v2"],
        [
            "topic",
            "grade",
            "--run",
            "r",
            "--extractor-model",
            "m",
            "--judge-model",
            "m",
        ],
        ["persona", "run", "--set", "s", "--max-usd", "1", "--extractor-model", "m"],
        ["persona", "grade", "--set", "s", "--max-usd", "1"],
    ],
)
def test_every_listed_command_takes_max_load_and_load_wait_seconds(argv):
    parser = cli.build_parser()
    unset = parser.parse_args(argv)
    assert unset.max_load is None and unset.load_wait_seconds == 900
    given = parser.parse_args(
        [*argv, "--max-load", "12.5", "--load-wait-seconds", "60"]
    )
    assert (given.max_load, given.load_wait_seconds) == (12.5, 60)


def test_a_bad_limit_is_refused_before_any_work(capsys):
    from sew.schema import SchemaError

    args = cli.build_parser().parse_args(
        ["insight", "grade", "--run", "r", "--max-load", "0"]
    )
    with pytest.raises(SchemaError, match="--max-load"):
        args.func(args)


def test_boot_relaunch_then_malformed_reply_retry_counts_three_launches(monkeypatch):
    malformed = success_outcome()
    malformed.events[0]["event"]["result"] = "Unstructured reply"
    calls = scripted_spawn(
        monkeypatch, ProcessOutcome(boot_timed_out=True, exit_code=-9),
        malformed, success_outcome(),
    )
    judge = HarnessJudgeTransport(
        "claude-code", harness_auth="account", contract="json", retry_non_json=True,
    )
    assert judge({"instructions": "x"}) == REPLY
    assert judge.attempts == len(calls) == 3


def test_subscription_attempt_rolled_out_of_totals_when_recording_crosses_midnight(tmp_path, monkeypatch):
    from datetime import date, timedelta
    from sew.persona import billing
    from sew.persona.grade import Grading, atomic_write_json
    from sew.persona.spend import StudyLedger

    day = date(2026, 12, 7)
    current_day = day

    def dispatch(payload, *, before_dispatch):
        before_dispatch()
        pytest.fail("subscription process launched after midnight")

    def mid_write(path, data):
        nonlocal current_day
        atomic_write_json(path, data)
        current_day = day + timedelta(days=1)

    monkeypatch.setattr("sew.persona.grade.atomic_write_json", mid_write)
    monkeypatch.setattr(billing, "today", lambda: current_day)
    model = HarnessModel(dispatch, "claude-code", "judge-fixture-1")
    grader = Grading(tmp_path, day, StudyLedger(tmp_path, max_usd=1), None, model, model, None, (), (), None, 1)
    with pytest.raises(billing.ObservationEnded):
        grader.ask("arm", "discovery", "cell", {"instructions": "score"}, dict)
    [call] = grader.call_directory.glob("*.json")
    assert read_json(call)["skipped_attempts"] == 1
    assert grader.call_totals()["judge"]["attempts"] == 0
