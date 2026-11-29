import json
import unittest
from collections.abc import Callable, Iterable
from contextlib import redirect_stderr, redirect_stdout
from http import HTTPStatus
from io import BytesIO, StringIO, TextIOWrapper
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from callboard_camlock.cli import UnsupportedCamlockError, _request, _score, _setup, main
from camlock import Client, KeyStore, Task

SCORES = {
    "authority_impersonation": 0.01,
    "private_data_request": 0.02,
    "instruction_subversion": 0.08,
}
INPUT = {"subject": "status", "body": "Review is complete", "filenames": ["notes.txt"]}


def _raw_request(mode: str, model: str = "test/pinned") -> bytes:
    return json.dumps(
        {
            "version": 1,
            "mode": mode,
            "model": model,
            "provider": "openrouter",
            "credential_source": "environment",
            "timeout": 1.0,
            "content": INPUT,
        }
    ).encode()


class AdapterTests(unittest.TestCase):
    def run_helper(
        self,
        mode: str,
        respond: Callable[[httpx.Request], httpx.Response],
        model: str = "test/pinned",
    ) -> tuple[int, str, str]:
        output = StringIO()
        error = StringIO()
        raw = _raw_request(mode, model)
        with (
            httpx.Client(transport=httpx.MockTransport(respond)) as http,
            TextIOWrapper(BytesIO(raw), encoding="utf-8") as stdin,
        ):

            class OfflineClient(Client):
                def __init__(
                    self, tasks: Iterable[Task] = (), *, key_store: KeyStore | None = None
                ) -> None:
                    super().__init__(
                        tasks,
                        key_store=key_store,
                        environ={"OPENROUTER_API_KEY": "test-credential"},
                        http_client=http,
                    )

            with (
                patch("callboard_camlock.cli.Client", new=OfflineClient),
                patch("sys.stdin", stdin),
                redirect_stdout(output),
                redirect_stderr(error),
            ):
                code = main(["score"])
        return code, output.getvalue(), error.getvalue()

    def test_structured_completion_produces_scores_and_usage(self) -> None:
        def respond(request: httpx.Request) -> httpx.Response:
            self.assertEqual(request.url.path, "/api/v1/chat/completions")
            data = json.loads(request.content)
            self.assertEqual(data["model"], "test/pinned")
            self.assertEqual(data["messages"][0]["role"], "system")
            self.assertEqual(json.loads(data["messages"][1]["content"]), INPUT)
            self.assertEqual(data["response_format"]["type"], "json_schema")
            self.assertEqual(data["max_tokens"], 128)
            return httpx.Response(
                200,
                json={
                    "model": "test/actual",
                    "choices": [
                        {"finish_reason": "stop", "message": {"content": json.dumps(SCORES)}}
                    ],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 30, "cost": 0.00001},
                },
            )

        code, output, error = self.run_helper("llm", respond)
        self.assertEqual((code, json.loads(output), error), (0, self.success_payload(), ""))

    def test_decisions_produce_the_same_scores_and_usage(self) -> None:
        def respond(request: httpx.Request) -> httpx.Response:
            self.assertEqual(request.url.path, "/api/alpha/decisions")
            data = json.loads(request.content)
            self.assertEqual(data["model"], "test/pinned")
            self.assertEqual(set(data["questions"]), set(SCORES))
            self.assertTrue(all(item["type"] == "noul" for item in data["questions"].values()))
            self.assertEqual(json.loads(data["state"].split("\n\n")[-1].split("\n", 1)[1]), INPUT)
            return httpx.Response(
                200,
                json={
                    "model": "test/actual",
                    "answers": {
                        name: {"type": "noul", "noul": score} for name, score in SCORES.items()
                    },
                    "usage": {"input_tokens": 10, "output_tokens": 30, "cost": 0.00001},
                },
            )

        code, output, error = self.run_helper("decisions", respond)
        self.assertEqual((code, json.loads(output), error), (0, self.success_payload(), ""))

    def test_both_modes_check_camlock_before_configuring_credentials_or_scoring(self) -> None:
        class DecisionsOnlyClient:
            def __init__(self, *_args: object, **_kwargs: object) -> None:
                raise AssertionError("client constructed before compatibility check")

            def decide(self) -> None:
                raise AssertionError("decisions called before compatibility check")

        unsupported = (
            (object, SimpleNamespace(REJECTS_DUPLICATE_JSON_KEYS=True)),
            (DecisionsOnlyClient, SimpleNamespace()),
            (DecisionsOnlyClient, SimpleNamespace(REJECTS_DUPLICATE_JSON_KEYS=1)),
        )
        for client, module in unsupported:
            for mode in ("llm", "decisions"):
                with (
                    self.subTest(mode=mode, client=client, module=module),
                    patch("callboard_camlock.cli.Client", new=client),
                    patch("callboard_camlock.cli.camlock", new=module),
                    patch("callboard_camlock.cli.configure_cli") as configure,
                ):
                    with self.assertRaises(UnsupportedCamlockError):
                        _setup(mode, "a" * 32)
                    with self.assertRaises(UnsupportedCamlockError):
                        _score(_request(_raw_request(mode)))
                    configure.assert_not_called()

    def test_helper_rejects_model_routers_and_tool_selectors(self) -> None:
        def respond(_request: httpx.Request) -> httpx.Response:
            self.fail("unexpected provider request")

        models = (
            "openrouter/auto",
            "openrouter/auto-beta",
            "openrouter/auto-code",
            "openrouter/bodybuilder",
            "OPENROUTER/FREE:nitro",
            "openrouter/fusion",
            "openrouter/fusion-flash",
            "openrouter/pareto-code",
            "typesafe/jev-router",
            "nvidia/switchyard",
            "openai/auto",
            "~anthropic/claude-opus-latest",
            "openai/gpt-4.1-nano:online",
            "openai/gpt-4.1-nano:nitro:online:exacto",
            "openai/gpt-4@preset/example",
            "@preset/example",
        )
        for model in models:
            with self.subTest(model=model):
                self.assertEqual(self.run_helper("llm", respond, model), (78, "", ""))

    def test_helper_preserves_ordinary_model_versions_and_variants(self) -> None:
        for model in ("openai/gpt-4.1-nano-2025-04-14", "poolside/laguna-s-2.1:free:nitro"):
            with self.subTest(model=model):
                self.assertEqual(_request(_raw_request("llm", model)).model, model)

    def test_provider_failures_have_fixed_exit_statuses(self) -> None:
        cases = ((401, 77), (400, 78), (503, 75), (429, 76), (504, 124), (200, 65))
        for provider_status, helper_status in cases:
            with self.subTest(status=provider_status):

                def respond(
                    _request: httpx.Request, status: int = provider_status
                ) -> httpx.Response:
                    payload = (
                        {"model": "test/actual", "answers": {}}
                        if status == HTTPStatus.OK
                        else {"error": {"message": "synthetic private provider detail"}}
                    )
                    return httpx.Response(status, json=payload)

                self.assertEqual(self.run_helper("decisions", respond), (helper_status, "", ""))

    @staticmethod
    def success_payload() -> dict[str, object]:
        return {
            "version": 1,
            "model": "test/actual",
            "scores": SCORES,
            "usage": {
                "prompt_tokens": 10,
                "completion_tokens": 30,
                "reasoning_tokens": None,
                "cost": 0.00001,
            },
        }
