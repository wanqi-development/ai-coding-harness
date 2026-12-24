"""Local estimator regression tests. All model-specific fixtures are offline."""

import hashlib
import os
import socket
from dataclasses import replace
from pathlib import Path

import pytest

from ai_coding_harness.agent.tokens.estimator import (
    RequestTokenCounter,
    TokenEstimator,
    split_request,
)
from ai_coding_harness.agent.tokens.registry import TokenizerRegistry, TokenizerSelection
from ai_coding_harness.agent.tokens.tokenizers import openai
from ai_coding_harness.agent.tokens.tokenizers.local import LocalTokenizer
from ai_coding_harness.agent.tokens.types import TokenRoute


def _route(model="gpt-4o", protocol="chat_completions", gateway="gateway-a"):
    return TokenRoute(gateway, protocol, model)


def _payload(**extra):
    return {
        "messages": [
            {"role": "developer", "content": "分析错误"},
            {"role": "user", "content": "Review def foo(x): return x + 1."},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call_a",
                        "type": "function",
                        "function": {"name": "read", "arguments": '{"path":"a.py"}'},
                    },
                    {
                        "id": "call_b",
                        "type": "function",
                        "function": {"name": "read", "arguments": '{"path":"b.py"}'},
                    },
                ],
            },
            {"role": "tool", "tool_call_id": "call_a", "content": "+ 修复\n- debug\n" * 500},
            {"role": "tool", "tool_call_id": "call_b", "content": '{"ok": true}'},
        ],
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": "read",
                    "parameters": {"type": "object", "properties": {"path": {"type": "string"}}},
                },
            }
        ],
        "response_format": {
            "type": "json_schema",
            "json_schema": {"name": "answer", "schema": {"type": "object"}},
        },
        **extra,
    }


def _sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def reject(*args, **kwargs):
        pytest.fail("Tokenizer attempted a network connection")

    monkeypatch.setattr(socket.socket, "connect", reject)
    monkeypatch.setattr(socket, "create_connection", reject)


@pytest.fixture
def local_json(tmp_path):
    tokenizers = pytest.importorskip("tokenizers")
    tokenizer = tokenizers.Tokenizer(
        tokenizers.models.WordLevel(
            {"[UNK]": 0, "hello": 1, "world": 2, "assistant": 3},
            unk_token="[UNK]",
        )
    )
    tokenizer.pre_tokenizer = tokenizers.pre_tokenizers.WhitespaceSplit()
    path = tmp_path / "tokenizer.json"
    tokenizer.save(str(path))
    return path


def _manifest(path, family, model, *, extra=""):
    manifest = path.parent / "models.toml"
    manifest.write_text(
        f'[models."{model}"]\nfamily="{family}"\nfile="{path.name}"\n'
        f'sha256="{_sha(path)}"\nrevision="test-revision"\n{extra}',
        encoding="utf-8",
    )
    return manifest


@pytest.mark.parametrize(
    "model,family",
    [
        ("gpt-4o", "openai"),
        ("gemini-2.5-flash", "gemini"),
        ("deepseek-chat", "deepseek"),
        ("kimi-k2", "kimi"),
        ("Qwen/Qwen3-8B", "qwen"),
        ("claude-sonnet", "anthropic"),
        ("unknown", "unknown"),
    ],
)
def test_routes_work_without_dependencies_or_assets(tmp_path, model, family):
    estimator = TokenEstimator(TokenizerRegistry(tmp_path / "missing.toml", tmp_path))
    result = estimator.estimate_request(_route(model), _payload())
    assert result.model_family == family
    assert result.raw_tokens == result.calibrated_tokens == result.conservative_tokens
    assert result.ratio == 1 and result.margin == 0 and result.sample_count == 0
    assert result.tokenizer_id == "mixed_characters"
    assert result.fallback_reason and result.confidence == "low"
    assert result.coverage == "complete"


@pytest.mark.parametrize(
    "family,model",
    [
        ("gemini", "gemini-3.5-flash"),
        ("deepseek", "deepseek-v3-exact"),
        ("qwen", "Qwen/Qwen3-8B"),
    ],
)
def test_verified_local_asset_for_exact_version(local_json, family, model):
    manifest = _manifest(local_json, family, model)
    estimator = TokenEstimator(TokenizerRegistry(manifest, local_json.parent))
    route = _route(model)
    selected = estimator.counter(route).selection.tokenizer
    assert selected.count("hello world") == 2
    estimate = estimator.estimate_request(route, _payload())
    assert estimate.tokenizer_id == "tokenizers"
    assert "test-revision" in estimate.tokenizer_version
    assert estimate.model_family == family
    if family == "gemini":
        assert estimate.fallback_reason is None and estimate.confidence == "medium"
    else:
        assert estimate.fallback_reason == "chat_template_unavailable"
        assert estimate.confidence == "low"
    different_version = estimator.estimate_request(
        replace(route, requested_model=f"{model}-next"), _payload()
    )
    assert different_version.tokenizer_id == "mixed_characters"
    assert estimate.calibration_key != different_version.calibration_key


def test_gemini_sentencepiece_uses_real_local_encoder(tmp_path):
    sp = pytest.importorskip("sentencepiece")
    prefix = tmp_path / "fixture"
    corpus = tmp_path / "corpus.txt"
    corpus.write_text("hello world\nhello hello world\n你好世界\n", encoding="utf-8")
    sp.SentencePieceTrainer.train(
        input=str(corpus),
        model_prefix=str(prefix),
        vocab_size=24,
        hard_vocab_limit=False,
        minloglevel=2,
    )
    model = "gemini-2.5-flash"
    artifact = prefix.with_suffix(".model")
    registry = TokenizerRegistry(_manifest(artifact, "gemini", model), tmp_path)
    route = _route(model, "gemini")
    assert registry.select(route).tokenizer.count("你好世界") == len(
        sp.SentencePieceProcessor(model_file=str(artifact)).encode("你好世界")
    )
    assert (
        TokenEstimator(registry)
        .estimate_request(route, {"contents": [{"role": "user", "parts": [{"text": "你好世界"}]}]})
        .tokenizer_id
        == "sentencepiece"
    )


def test_local_model_does_not_inherit_truncation_or_padding(local_json):
    from tokenizers import Tokenizer

    engine = Tokenizer.from_file(str(local_json))
    engine.enable_truncation(max_length=1)
    engine.enable_padding(length=4, pad_id=0, pad_token="[UNK]")
    engine.save(str(local_json))
    registry = TokenizerRegistry(_manifest(local_json, "qwen", "qwen-exact"), local_json.parent)
    tokenizer = registry.select(_route("qwen-exact")).tokenizer
    assert tokenizer.count("hello world") == 2


def test_scoped_alias_and_engine_version_isolation(local_json):
    manifest = _manifest(
        local_json, "qwen", "qwen-exact", extra='gateway_id="gateway-a"\naliases=["deployment"]\n'
    )
    registry = TokenizerRegistry(manifest, local_json.parent)
    estimator = TokenEstimator(registry)
    alias = _route("deployment")
    direct = _route("qwen-exact")
    aliased = estimator.estimate_request(alias, _payload())
    assert aliased.calibration_key == estimator.estimate_request(direct, _payload()).calibration_key
    assert registry.equivalent_models(alias) == ("qwen-exact", "deployment")
    wrong_gateway = estimator.estimate_request(replace(direct, gateway_id="gateway-b"), _payload())
    assert wrong_gateway.tokenizer_id == "mixed_characters"
    assert wrong_gateway.calibration_key != aliased.calibration_key
    assert registry.equivalent_models(replace(alias, gateway_id="gateway-b")) == ("deployment",)
    manifest.write_text(
        manifest.read_text(encoding="utf-8").replace("test-revision", "revision-2"),
        encoding="utf-8",
    )
    changed = TokenEstimator(TokenizerRegistry(manifest, local_json.parent)).estimate_request(
        direct, _payload()
    )
    assert changed.calibration_key != aliased.calibration_key


def test_bad_asset_hash_falls_back_for_only_its_route(local_json):
    manifest = _manifest(local_json, "deepseek", "deepseek-v3")
    other = (
        manifest.read_text(encoding="utf-8")
        .replace("deepseek-v3", "qwen-verified")
        .replace("deepseek", "qwen")
    )
    broken = manifest.read_text(encoding="utf-8").replace(_sha(local_json), "0" * 64)
    manifest.write_text(broken + "\n" + other, encoding="utf-8")
    estimator = TokenEstimator(TokenizerRegistry(manifest, local_json.parent))
    assert estimator.estimate_request(_route("deepseek-v3"), _payload()).fallback_reason
    assert (
        estimator.estimate_request(_route("qwen-verified"), _payload()).tokenizer_id == "tokenizers"
    )


@pytest.mark.parametrize("family,model", [("qwen", "qwen-fixed"), ("deepseek", "deepseek-fixed")])
def test_chat_template_counts_input_once(local_json, family, model):
    pytest.importorskip("jinja2")
    template = local_json.parent / "chat.jinja"
    template.write_text(
        "{% for m in messages %}{{m.role}} {{m.content}} {% endfor %}"
        "{% if tools %}hello {% endif %}{% if add_generation_prompt %}assistant{% endif %}",
        encoding="utf-8",
    )
    manifest = _manifest(
        local_json,
        family,
        model,
        extra=f'template="{template.name}"\ntemplate_sha256="{_sha(template)}"',
    )
    estimator = TokenEstimator(TokenizerRegistry(manifest, local_json.parent))
    route = _route(model)
    payload = _payload(messages=[{"role": "user", "content": "hello world"}])
    value = estimator.estimate_request(route, payload)
    assert value.counting_version == "local-chat-template-v1"
    assert value.raw_tokens == 5 + value.component_tokens["schema"]
    assert sum(value.component_tokens.values()) == value.raw_tokens
    assert (
        estimator.estimate_request(
            replace(route, endpoint_type="responses"), {"input": "hello"}
        ).counting_version
        != value.counting_version
    )


def test_template_error_falls_back_without_losing_coverage(local_json):
    pytest.importorskip("jinja2")
    template = local_json.parent / "chat.jinja"
    template.write_text("{{ unknown.variable }}", encoding="utf-8")
    manifest = _manifest(
        local_json,
        "qwen",
        "qwen-fixed",
        extra=f'template="{template.name}"\ntemplate_sha256="{_sha(template)}"',
    )
    result = TokenEstimator(TokenizerRegistry(manifest, local_json.parent)).estimate_request(
        _route("qwen-fixed"), _payload()
    )
    assert result.tokenizer_id == "mixed_characters"
    assert result.fallback_reason.startswith("tokenizer_error")
    assert result.coverage == "complete"


def test_estimates_count_model_inputs_and_exclude_transport_fields(tmp_path):
    estimator = TokenEstimator(TokenizerRegistry(encoding_dir=tmp_path))
    route = _route()
    payload = _payload()
    estimate = estimator.estimate_request(route, payload)
    assert all(
        estimate.component_tokens[part] > 0 for part in ("system", "history", "tools", "schema")
    )
    assert estimate == estimator.estimate_request(
        route,
        {**payload, "api_key": "private" * 4000, "temperature": 0.4, "max_output_tokens": 9000},
    )
    assert (
        estimate.component_tokens["history"]
        > estimator.estimate_request(
            route, _payload(messages=payload["messages"][:-2])
        ).component_tokens["history"]
    )
    responses = estimator.estimate_request(
        replace(route, endpoint_type="responses"),
        {
            "input": [{"role": "user", "content": "hello"}],
            "instructions": "respond",
            "text": {"format": {"type": "json_schema", "schema": {"type": "object"}}},
        },
    )
    assert responses.component_tokens["schema"] > 0
    assert responses.calibration_key != estimate.calibration_key
    assert estimator.count_history(route, []) == 0


@pytest.mark.parametrize(
    "protocol,patch",
    [
        (
            "chat_completions",
            {
                "messages": [
                    {
                        "role": "user",
                        "content": [{"type": "image_url", "image_url": {"url": "test"}}],
                    }
                ]
            },
        ),
        ("responses", {"previous_response_id": "opaque"}),
        ("responses", {"tools": [{"type": "web_search"}]}),
        ("gemini", {"contents": [{"role": "user", "parts": [{"inlineData": {"data": "test"}}]}]}),
    ],
)
def test_partial_coverage_is_explicit(tmp_path, protocol, patch):
    estimate = TokenEstimator(TokenizerRegistry(encoding_dir=tmp_path)).estimate_request(
        _route(protocol=protocol),
        patch,
    )
    assert estimate.coverage == "partial"
    assert estimate.confidence == "low"


def test_candidate_slices_reuse_message_and_tool_counts():
    counts = []

    def count(text):
        counts.append(text)
        return len(text)

    selection = TokenizerSelection(LocalTokenizer("counter", "test", count), "qwen", "qwen-test")
    scope = RequestTokenCounter(selection)
    parts = split_request(_payload(), "chat_completions")
    assert scope.count_history(parts.history) > 0
    assert len(counts) == len(parts.history)
    scope.count_history(parts.history[1:])
    assert len(counts) == len(parts.history)
    overhead = scope.count_overhead(parts)
    first = len(counts)
    assert overhead == scope.count_overhead(parts)
    assert len(counts) == first


def test_kimi_uses_generic_encoding_if_available(monkeypatch, tmp_path):
    def load(name, directory):
        assert name == "o200k_base"
        return LocalTokenizer(name, "fixture", len)

    monkeypatch.setattr("ai_coding_harness.agent.tokens.registry.load_encoding", load)
    estimator = TokenEstimator(TokenizerRegistry(encoding_dir=tmp_path))
    result = estimator.estimate_request(_route("kimi-k2.6"), _payload())
    assert result.tokenizer_id == "o200k_base"
    assert result.confidence == "low" and result.fallback_reason == "kimi_generic_estimate"


@pytest.mark.parametrize("model,name", [("gpt-4o", "o200k_base"), ("gpt-4", "cl100k_base")])
def test_reference_gpt_vocabulary_from_verified_files(model, name):
    directory = os.environ.get("HARNESS_TEST_TIKTOKEN_DIR")
    if not directory:
        pytest.skip("Set HARNESS_TEST_TIKTOKEN_DIR to a directory of verified OpenAI vocabularies")
    tokenizer = openai.load_encoding(name, Path(directory))
    assert tokenizer.count("hello world") == 2
    estimate = TokenEstimator(TokenizerRegistry(encoding_dir=Path(directory))).estimate_request(
        _route(model),
        _payload(),
    )
    assert estimate.tokenizer_id == name
    assert estimate.fallback_reason is None and estimate.confidence == "medium"
