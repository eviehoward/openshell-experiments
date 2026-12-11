"""Tests for the EnMaaS Chat Completions streaming client."""

from types import SimpleNamespace

import pytest

import llm


class FakeCompletions:
    def __init__(self, stream=None, error=None, unsupported_stream_options=False):
        self.stream = stream
        self.error = error
        self.unsupported_stream_options = unsupported_stream_options
        self.kwargs = None
        self.calls = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        self.kwargs = kwargs
        if self.error is not None:
            raise self.error
        if (
            self.unsupported_stream_options
            and "stream_options" in kwargs
            and len(self.calls) == 1
        ):
            raise UnsupportedStreamOptionsError(
                "stream_options include_usage is not supported"
            )
        return iter(self.stream)


class FakeClient:
    def __init__(self, stream=None, error=None, unsupported_stream_options=False, **kwargs):
        self.init_kwargs = kwargs
        self.completions = FakeCompletions(
            stream=stream,
            error=error,
            unsupported_stream_options=unsupported_stream_options,
        )
        self.chat = SimpleNamespace(completions=self.completions)


class UnsupportedStreamOptionsError(Exception):
    pass


def _chunk(content=None, finish_reason=None, usage=None, choices=True):
    choice = SimpleNamespace(
        delta=SimpleNamespace(content=content),
        finish_reason=finish_reason,
    )
    return SimpleNamespace(
        choices=[choice] if choices else [],
        usage=usage,
    )


def _usage(prompt_tokens=25, completion_tokens=7, total_tokens=32):
    return SimpleNamespace(
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=total_tokens,
    )


def _stream(content="review output", finish_reason="stop", usage=None, choices=True):
    return [
        _chunk(content=content, choices=choices),
        _chunk(finish_reason=finish_reason, choices=choices),
        _chunk(usage=usage, choices=False),
    ]


def test_generate_review_streams_direct_chat_completion_request(monkeypatch, caplog):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    client_holder = {}

    def fake_openai(**kwargs):
        client = FakeClient(
            stream=_stream(usage=_usage()),
            **kwargs,
        )
        client_holder["client"] = client
        return client

    monkeypatch.setattr(llm, "OpenAI", fake_openai)

    with caplog.at_level("INFO", logger=llm.log.name):
        result = llm.generate_review("review prompt", "test-model", 123)

    assert result == "review output"
    client = client_holder["client"]
    assert client.init_kwargs == {
        "base_url": llm.DEFAULT_ENMAAS_BASE_URL,
        "api_key": "test-key",
        "timeout": 123,
        "max_retries": 0,
    }
    assert client.completions.kwargs == {
        "model": "test-model",
        "messages": [{"role": "user", "content": "review prompt"}],
        "temperature": 0.2,
        "stream": True,
        "stream_options": {"include_usage": True},
        "max_tokens": 4096,
    }
    assert "finish_reason=stop" in caplog.text
    assert "prompt_tokens=25" in caplog.text
    assert "completion_tokens=7" in caplog.text
    assert "total_tokens=32" in caplog.text


def test_generate_review_honors_base_url_override(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://example.test/v1/")
    client_holder = {}

    def fake_openai(**kwargs):
        client = FakeClient(stream=_stream(), **kwargs)
        client_holder["client"] = client
        return client

    monkeypatch.setattr(llm, "OpenAI", fake_openai)

    llm.generate_review("prompt", "model", 10)

    assert client_holder["client"].init_kwargs["base_url"] == "https://example.test/v1"


def test_generate_review_falls_back_when_usage_metadata_is_unsupported(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://example.test/v1/")

    client_holder = {}

    monkeypatch.setattr(llm, "BadRequestError", UnsupportedStreamOptionsError)

    def fake_openai(**kwargs):
        client = FakeClient(
            stream=_stream(),
            unsupported_stream_options=True,
            **kwargs,
        )
        client_holder["client"] = client
        return client

    monkeypatch.setattr(llm, "OpenAI", fake_openai)

    result = llm.generate_review("prompt", "model", 10)

    assert result == "review output"
    completions = client_holder["client"].completions
    assert len(completions.calls) == 2
    assert "stream_options" not in completions.calls[1]


def test_unsupported_stream_options_persists_across_budget_expiry(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://example.test/v1/")
    monkeypatch.setenv("REVIEW_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("ENMAAS_REQUESTS_PER_HOUR", "1")
    monkeypatch.setattr(llm.time, "time", lambda: 5000)
    monkeypatch.setattr(llm, "BadRequestError", UnsupportedStreamOptionsError)
    clients = []

    def fake_openai(**kwargs):
        client = FakeClient(stream=_stream(), unsupported_stream_options=True, **kwargs)
        clients.append(client)
        return client

    monkeypatch.setattr(llm, "OpenAI", fake_openai)
    with pytest.raises(SystemExit) as deferred:
        llm.generate_review("prompt", "model", 10)
    assert deferred.value.code == 75
    assert len(clients[0].completions.calls) == 1
    assert "stream_options" in clients[0].completions.calls[0]

    monkeypatch.setattr(llm.time, "time", lambda: 8600)
    assert llm.generate_review("prompt", "model", 10) == "review output"
    assert len(clients[1].completions.calls) == 1
    assert "stream_options" not in clients[1].completions.calls[0]
    with pytest.raises(SystemExit):
        llm._reserve_request()
    assert llm._stream_options_supported("https://another.example/v1")


def test_generate_review_requires_api_key(monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    with pytest.raises(llm.ReviewModelError, match="OPENAI_API_KEY"):
        llm.generate_review("prompt", "model", 10)


@pytest.mark.parametrize(
    "stream,match",
    [
        (_stream(content="   "), "empty"),
        (_stream(finish_reason="length"), "truncated"),
        (_stream(finish_reason=None), "did not complete"),
        (_stream(finish_reason="content_filter"), "did not complete"),
    ],
)
def test_generate_review_rejects_invalid_streams(monkeypatch, stream, match):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setattr(
        llm,
        "OpenAI",
        lambda **kwargs: FakeClient(stream=stream, **kwargs),
    )

    with pytest.raises(llm.ReviewModelError, match=match):
        llm.generate_review("prompt", "model", 10)


def test_generate_review_rejects_slow_stream(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setattr(llm, "OpenAI", lambda **kwargs: FakeClient(stream=_stream(), **kwargs))
    times = iter([0, 11])
    monkeypatch.setattr(llm.time, "monotonic", lambda: next(times))
    with pytest.raises(llm.ReviewModelError, match="exceeded"):
        llm.generate_review("prompt", "model", 10)


def test_generate_review_propagates_api_errors_for_outer_retry(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    error = RuntimeError("temporary upstream failure")
    monkeypatch.setattr(
        llm,
        "OpenAI",
        lambda **kwargs: FakeClient(error=error, **kwargs),
    )

    with pytest.raises(RuntimeError, match="temporary upstream failure"):
        llm.generate_review("prompt", "model", 10)


def test_request_budget_is_shared_and_expires(tmp_path, monkeypatch):
    monkeypatch.setenv("REVIEW_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("ENMAAS_REQUESTS_PER_HOUR", "2")
    monkeypatch.setattr(llm.time, "time", lambda: 5000)
    llm._reserve_request()
    llm._reserve_request()

    with pytest.raises(SystemExit) as deferred:
        llm._reserve_request()
    assert deferred.value.code == 75

    monkeypatch.setattr(llm.time, "time", lambda: 8600)
    llm._reserve_request()
