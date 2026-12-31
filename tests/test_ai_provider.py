import json
import os
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, call, patch

import httpx
from httpx import Request
from google.genai._interactions import (
    APIConnectionError as GeminiAPIConnectionError,
    APITimeoutError as GeminiAPITimeoutError,
    BadRequestError as GeminiBadRequestError,
    RateLimitError as GeminiRateLimitError,
)
from services import ai_provider
from services.ai_provider import AIProviderConfigurationError, AIProviderError, AIProviderTimeout


class AIProviderTests(unittest.TestCase):
    def test_generate_json_builds_openai_json_and_image_request(self):
        response = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content='{"result":"ok"}'))]
        )
        with (
            patch.dict(os.environ, {
                "CURRENT_AI": "OPENAI",
                "OPENAI_API_KEY": "test-key",
                "OPENAI_MODEL": "",
            }),
            patch("services.ai_provider.OpenAI") as client_factory,
        ):
            client = client_factory.return_value
            client.chat.completions.create.return_value = response

            result = ai_provider.generate_json(
                "Return JSON only.",
                "Extract the receipt.",
                image_bytes=b"receipt",
                image_mime_type="image/png",
            )

        self.assertEqual(result, '{"result":"ok"}')
        client_factory.assert_called_once_with(
            api_key="test-key",
            timeout=20,
            max_retries=0,
        )
        request = client.chat.completions.create.call_args.kwargs
        self.assertEqual(request["model"], ai_provider.DEFAULT_MODEL)
        self.assertEqual(request["response_format"], {"type": "json_object"})
        self.assertEqual(
            request["messages"][1]["content"][1]["image_url"]["url"],
            "data:image/png;base64,cmVjZWlwdA==",
        )

    def test_missing_api_key_fails_before_creating_client(self):
        with (
            patch.dict(os.environ, {"CURRENT_AI": "OPENAI", "OPENAI_API_KEY": ""}),
            patch("services.ai_provider.OpenAI") as client_factory,
        ):
            with self.assertRaises(AIProviderConfigurationError) as raised:
                ai_provider.generate_json("System prompt", "User prompt")

        self.assertIn("OPENAI_API_KEY", str(raised.exception))
        client_factory.assert_not_called()

    def test_openai_timeout_is_translated_to_bounded_provider_error(self):
        with (
            patch.dict(os.environ, {"CURRENT_AI": "OPENAI", "OPENAI_API_KEY": "test-key"}),
            patch("services.ai_provider.OpenAI") as client_factory,
        ):
            client = client_factory.return_value
            client.chat.completions.create.side_effect = ai_provider.OpenAITimeoutError(
                request=Request("POST", "https://api.openai.com/v1/chat/completions"),
            )

            with self.assertRaises(AIProviderTimeout) as raised:
                ai_provider.generate_json("System prompt", "User prompt")

        self.assertEqual(raised.exception.http_status, 504)
        client_factory.assert_called_once_with(
            api_key="test-key",
            timeout=20,
            max_retries=0,
        )

    def test_stream_text_yields_openai_content_chunks(self):
        events = [
            SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="Spent "))]),
            SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="wisely."))]),
        ]
        with (
            patch.dict(os.environ, {"CURRENT_AI": "OPENAI", "OPENAI_API_KEY": "test-key"}),
            patch("services.ai_provider.OpenAI") as client_factory,
        ):
            client = client_factory.return_value
            client.chat.completions.create.return_value = iter(events)

            chunks = list(ai_provider.stream_text("System prompt", "User prompt"))

        self.assertEqual(chunks, ["Spent ", "wisely."])
        self.assertTrue(client.chat.completions.create.call_args.kwargs["stream"])

    def test_gemini_is_the_default_provider_and_uses_requested_model(self):
        response = SimpleNamespace(output_text='{"receipt":"ok"}')
        with (
            patch.dict(os.environ, {
                "GEMINI_API_KEY": "test-key",
                "GEMINI_MODEL": "gemini-3.8-flash",
            }, clear=True),
            patch("services.ai_provider.genai.Client") as client_factory,
        ):
            client = client_factory.return_value
            client.interactions.create.return_value = response

            result = ai_provider.generate_json("System prompt", "User prompt")

        self.assertEqual(result, '{"receipt":"ok"}')
        request = client.interactions.create.call_args.kwargs
        self.assertEqual(
            request,
            {
                "model": "gemini-3.8-flash",
                "input": "User prompt",
                "system_instruction": "System prompt",
                "generation_config": {
                    "max_output_tokens": 700,
                    "thinking_level": "low",
                },
                "response_format": {"type": "text", "mime_type": "application/json"},
                "store": False,
            },
        )
        client.close.assert_called_once()
        self.assertTrue(ai_provider.is_configured())

    def test_gemini_receipt_image_is_passed_inline_and_not_stored(self):
        response = SimpleNamespace(output_text='{"receipt":"ok"}')
        with (
            patch.dict(os.environ, {
                "CURRENT_AI": "GEMINI",
                "GEMINI_API_KEY": "test-key",
                "GEMINI_MODEL": "",
            }),
            patch("services.ai_provider.genai.Client") as client_factory,
        ):
            client = client_factory.return_value
            client.interactions.create.return_value = response

            ai_provider.generate_json(
                "Extract a receipt.",
                "Analyze the image.",
                image_bytes=b"receipt",
                image_mime_type="image/png",
            )

        request = client.interactions.create.call_args.kwargs
        self.assertEqual(
            request["response_format"],
            {"type": "text", "mime_type": "application/json"},
        )
        self.assertEqual(request["input"][1]["type"], "image")
        self.assertEqual(request["input"][1]["mime_type"], "image/png")
        self.assertEqual(
            request["generation_config"],
            {"max_output_tokens": 700, "thinking_level": "minimal"},
        )
        self.assertFalse(request["store"])

    def test_gemini_helium_uses_minimal_thinking_to_preserve_final_output_budget(self):
        self.assertEqual(
            ai_provider._gemini_generation_config("gemini-helium", 1200),
            {"max_output_tokens": 1200, "thinking_level": "minimal"},
        )
        self.assertEqual(
            ai_provider._gemini_generation_config("GEMINI-HELIUM-preview", 700),
            {"max_output_tokens": 700, "thinking_level": "minimal"},
        )
        self.assertEqual(
            ai_provider._gemini_generation_config("gemini-3.8-flash", 700),
            {"max_output_tokens": 700, "thinking_level": "low"},
        )

    def test_gemini_extracts_final_text_from_interaction_steps(self):
        response = SimpleNamespace(
            output_text=None,
            steps=[
                SimpleNamespace(
                    type="thought",
                    summary=[SimpleNamespace(type="text", text="private thought")],
                ),
                SimpleNamespace(
                    type="model_output",
                    content=[SimpleNamespace(type="text", text='{"receipt":"ok"}')],
                ),
            ],
        )
        with (
            patch.dict(os.environ, {
                "CURRENT_AI": "GEMINI",
                "GEMINI_API_KEY": "test-key",
            }),
            patch("services.ai_provider.genai.Client") as client_factory,
        ):
            client_factory.return_value.interactions.create.return_value = response

            result = ai_provider.generate_json("System prompt", "User prompt")

        self.assertEqual(result, '{"receipt":"ok"}')

    def test_gemini_empty_output_reports_status_and_thinking_usage(self):
        response = SimpleNamespace(
            output_text="",
            model="gemini-helium",
            status="incomplete",
            steps=[
                SimpleNamespace(type="thought", summary=None),
                SimpleNamespace(
                    type="model_output",
                    content=[],
                ),
            ],
            usage=SimpleNamespace(total_output_tokens=500, total_thought_tokens=480),
            errors=[],
        )
        with (
            patch.dict(os.environ, {
                "CURRENT_AI": "GEMINI",
                "GEMINI_API_KEY": "test-key",
            }),
            patch("services.ai_provider.genai.Client") as client_factory,
        ):
            client_factory.return_value.interactions.create.return_value = response

            with self.assertLogs("services.ai_provider", level="WARNING") as logs:
                with self.assertRaises(AIProviderError) as raised:
                    ai_provider.generate_json("System prompt", "User prompt")

        self.assertIn("status=incomplete", str(raised.exception))
        self.assertIn("thought_tokens=480/500", str(raised.exception))
        self.assertIn("low thinking effort", str(raised.exception))
        self.assertIn("thought_tokens=480", logs.output[0])

    def test_gemini_client_uses_bounded_retries_for_server_errors_only(self):
        with patch("services.ai_provider.genai.Client") as client_factory:
            ai_provider._gemini_client("test-key", 12)

        options = client_factory.call_args.kwargs["http_options"]
        self.assertEqual(options.timeout, 12000)
        self.assertEqual(
            options.retry_options.model_dump(exclude_none=True),
            {
                "attempts": 1,
                "initial_delay": 0.25,
                "max_delay": 0.25,
                "exp_base": 1.0,
                "jitter": 0.0,
                "http_status_codes": [500, 502, 503, 504],
            },
        )

    def test_gemini_timeout_is_translated_to_gateway_timeout(self):
        with (
            patch.dict(os.environ, {"CURRENT_AI": "GEMINI", "GEMINI_API_KEY": "test-key"}),
            patch("services.ai_provider.genai.Client") as client_factory,
        ):
            client = client_factory.return_value
            client.interactions.create.side_effect = GeminiAPITimeoutError(
                request=Request(
                    "POST",
                    "https://generativelanguage.googleapis.com/v1beta/interactions",
                ),
            )

            with self.assertRaises(AIProviderTimeout) as raised:
                ai_provider.generate_json("System prompt", "User prompt")

        self.assertEqual(raised.exception.http_status, 504)
        self.assertEqual(raised.exception.provider_name, "GEMINI")
        self.assertIn("timed out", str(raised.exception))

    def test_gemini_connection_error_is_reported_as_provider_unavailable(self):
        with (
            patch.dict(os.environ, {"CURRENT_AI": "GEMINI", "GEMINI_API_KEY": "test-key"}),
            patch("services.ai_provider.genai.Client") as client_factory,
        ):
            client_factory.return_value.interactions.create.side_effect = GeminiAPIConnectionError(
                request=Request(
                    "POST",
                    "https://generativelanguage.googleapis.com/v1beta/interactions",
                ),
            )

            with self.assertRaises(AIProviderError) as raised:
                ai_provider.generate_json("System prompt", "User prompt")

        self.assertEqual(raised.exception.http_status, 503)
        self.assertIn("connect to Gemini", str(raised.exception))

    def test_gemini_quota_error_is_not_misreported_as_generic_failure(self):
        response = httpx.Response(
            429,
            request=Request("POST", "https://generativelanguage.googleapis.com/v1beta/interactions"),
        )
        provider_error = GeminiRateLimitError(
            "Quota exceeded",
            response=response,
            body={"error": {"message": "Quota exceeded"}},
        )
        with (
            patch.dict(os.environ, {"CURRENT_AI": "GEMINI", "GEMINI_API_KEY": "test-key"}),
            patch("services.ai_provider.genai.Client") as client_factory,
        ):
            client_factory.return_value.interactions.create.side_effect = provider_error

            with self.assertRaises(AIProviderError) as raised:
                ai_provider.generate_json("System prompt", "User prompt")

        self.assertEqual(raised.exception.http_status, 503)
        self.assertEqual(raised.exception.provider_status, 429)
        self.assertIn("quota", str(raised.exception))

    def test_gemini_interactions_errors_are_translated_instead_of_escaping(self):
        response = httpx.Response(
            400,
            request=Request("POST", "https://generativelanguage.googleapis.com/v1beta/interactions"),
        )
        provider_error = GeminiBadRequestError(
            "Gemini request rejected",
            response=response,
            body={"error": {"message": "invalid request"}},
        )
        with (
            patch.dict(os.environ, {"CURRENT_AI": "GEMINI", "GEMINI_API_KEY": "test-key"}),
            patch("services.ai_provider.genai.Client") as client_factory,
        ):
            client = client_factory.return_value
            client.interactions.create.side_effect = provider_error

            with self.assertLogs("services.ai_provider", level="WARNING") as logs:
                with self.assertRaises(AIProviderError) as raised:
                    ai_provider.generate_json("System prompt", "User prompt")

        self.assertEqual(raised.exception.provider_name, "GEMINI")
        self.assertEqual(raised.exception.provider_status, 400)
        self.assertEqual(raised.exception.http_status, 502)
        self.assertIn("invalid request", logs.output[0])
        client.close.assert_called_once()

    def test_gemini_stream_yields_only_text_deltas(self):
        stream = MagicMock()
        stream.__enter__.return_value = stream
        stream.__iter__.return_value = iter([
            SimpleNamespace(
                event_type="content.delta",
                delta=SimpleNamespace(text="Gemini "),
            ),
            SimpleNamespace(event_type="content.start", delta=None),
            SimpleNamespace(
                event_type="content.delta",
                delta=SimpleNamespace(text="response"),
            ),
        ])
        with (
            patch.dict(os.environ, {"CURRENT_AI": "GEMINI", "GEMINI_API_KEY": "test-key"}),
            patch("services.ai_provider.genai.Client") as client_factory,
        ):
            client = client_factory.return_value
            client.interactions.create.return_value = stream

            chunks = list(ai_provider.stream_text("System prompt", "User prompt"))

        self.assertEqual(chunks, ["Gemini ", "response"])
        self.assertTrue(client.interactions.create.call_args.kwargs["stream"])
        self.assertFalse(client.interactions.create.call_args.kwargs["store"])
        self.assertEqual(
            client.interactions.create.call_args.kwargs["generation_config"],
            {"max_output_tokens": 1200, "thinking_level": "minimal"},
        )

    def test_claude_json_and_streaming_use_selected_provider(self):
        with (
            patch.dict(os.environ, {
                "CURRENT_AI": "CLAUDE",
                "CLAUDE_API_KEY": "test-key",
                "CLAUDE_MODEL": "claude-test",
            }),
            patch("services.ai_provider.Anthropic") as client_factory,
        ):
            client = client_factory.return_value
            client.messages.create.return_value = SimpleNamespace(
                content=[SimpleNamespace(type="text", text='{"ok":true}')]
            )
            response = ai_provider.generate_json("JSON only.", "Prompt.")

            stream_context = unittest.mock.MagicMock()
            stream_context.__enter__.return_value.text_stream = iter(["Claude ", "response"])
            client.messages.stream.return_value = stream_context
            chunks = list(ai_provider.stream_text("System prompt", "User prompt"))

        self.assertEqual(response, '{"ok":true}')
        self.assertEqual(chunks, ["Claude ", "response"])
        self.assertEqual(client.messages.create.call_args.kwargs["model"], "claude-test")

    def test_grok_uses_responses_api_without_server_storage(self):
        with (
            patch.dict(os.environ, {
                "CURRENT_AI": "GROK",
                "GROK_API_KEY": "test-key",
                "GROK_MODEL": "grok-test",
            }),
            patch("services.ai_provider.OpenAI") as client_factory,
        ):
            client = client_factory.return_value
            client.responses.create.side_effect = [
                SimpleNamespace(output_text='{"ok":true}'),
                iter([
                    SimpleNamespace(type="response.output_text.delta", delta="Grok "),
                    SimpleNamespace(type="response.output_text.delta", delta="response"),
                ]),
            ]

            response = ai_provider.generate_json("JSON only.", "Prompt.")
            response_request_kwargs = client.responses.create.call_args.kwargs
            chunks = list(ai_provider.stream_text("System prompt", "User prompt"))

        self.assertEqual(response, '{"ok":true}')
        self.assertEqual(chunks, ["Grok ", "response"])
        self.assertEqual(client_factory.call_count, 2)
        expected_client_args = call(
            api_key="test-key",
            timeout=20,
            max_retries=0,
            base_url=ai_provider.GROK_API_BASE,
        )
        self.assertEqual(client_factory.call_args_list[0], expected_client_args)
        self.assertEqual(client_factory.call_args_list[1], expected_client_args)
        self.assertEqual(response_request_kwargs["model"], "grok-test")
        self.assertFalse(response_request_kwargs["store"])
        self.assertEqual(
            response_request_kwargs["text"],
            {"format": {"type": "json_object"}},
        )
        self.assertTrue(client.responses.create.call_args.kwargs["stream"])

    def test_grok_receipt_image_uses_responses_api_image_format(self):
        with (
            patch.dict(os.environ, {
                "CURRENT_AI": "GROK",
                "GROK_API_KEY": "test-key",
                "GROK_MODEL": "grok-test",
            }),
            patch("services.ai_provider.OpenAI") as client_factory,
        ):
            client = client_factory.return_value
            client.responses.create.return_value = SimpleNamespace(output_text='{"ok":true}')

            ai_provider.generate_json(
                "JSON only.",
                "Inspect receipt.",
                image_bytes=b"receipt",
                image_mime_type="image/jpeg",
            )

        request = client.responses.create.call_args.kwargs
        image_part = request["input"][0]["content"][1]
        self.assertEqual(image_part["type"], "input_image")
        self.assertEqual(
            image_part["image_url"],
            "data:image/jpeg;base64,cmVjZWlwdA==",
        )

    def test_openrouter_auto_routes_json_receipt_image(self):
        response = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=[
                SimpleNamespace(type="text", text='{"amount":1340}'),
            ]))]
        )
        with (
            patch.dict(os.environ, {
                "CURRENT_AI": "OpenRouter",
                "OpenRouter_Key": "test-key",
                "OPENROUTER_MODEL": "",
            }, clear=True),
            patch("services.ai_provider.OpenAI") as client_factory,
        ):
            client = client_factory.return_value
            client.chat.completions.create.return_value = response

            result = ai_provider.generate_json(
                "Return JSON only.",
                "Read the total from this receipt.",
                image_bytes=b"receipt",
                image_mime_type="image/jpeg",
            )

        self.assertEqual(result, '{"amount":1340}')
        client_factory.assert_called_once_with(
            api_key="test-key",
            timeout=20,
            max_retries=0,
            base_url=ai_provider.OPENROUTER_API_BASE,
        )
        request = client.chat.completions.create.call_args.kwargs
        self.assertEqual(request["model"], "openrouter/auto")
        self.assertEqual(request["response_format"], {"type": "json_object"})
        self.assertEqual(request["reasoning_effort"], "none")
        self.assertEqual(request["max_tokens"], 700)
        self.assertNotIn("max_completion_tokens", request)
        image = request["messages"][1]["content"][1]
        self.assertEqual(image["type"], "image_url")
        self.assertEqual(
            image["image_url"]["url"],
            "data:image/jpeg;base64,cmVjZWlwdA==",
        )

    def test_openrouter_streaming_uses_compatible_token_parameter(self):
        events = [
            SimpleNamespace(
                choices=[SimpleNamespace(delta=SimpleNamespace(content="OpenRouter "))],
            ),
            SimpleNamespace(
                choices=[SimpleNamespace(delta=SimpleNamespace(content="response"))],
            ),
        ]
        with (
            patch.dict(os.environ, {
                "CURRENT_AI": "OPENROUTER",
                "OpenRouter_Key": "test-key",
                "OPENROUTER_MODEL": "provider/model",
            }, clear=True),
            patch("services.ai_provider.OpenAI") as client_factory,
        ):
            client = client_factory.return_value
            client.chat.completions.create.return_value = iter(events)

            chunks = list(ai_provider.stream_text("System prompt", "User prompt"))

        self.assertEqual(chunks, ["OpenRouter ", "response"])
        client_factory.assert_called_once_with(
            api_key="test-key",
            timeout=20,
            max_retries=0,
            base_url=ai_provider.OPENROUTER_API_BASE,
        )
        request = client.chat.completions.create.call_args.kwargs
        self.assertEqual(request["model"], "provider/model")
        self.assertEqual(request["reasoning_effort"], "none")
        self.assertEqual(request["max_tokens"], 1200)
        self.assertNotIn("max_completion_tokens", request)
        self.assertTrue(request["stream"])

    def test_openrouter_explains_when_reasoning_uses_the_completion_budget(self):
        response = SimpleNamespace(
            choices=[SimpleNamespace(
                message=SimpleNamespace(content=None, reasoning="private reasoning"),
                finish_reason="length",
            )],
            model="meta/muse-example",
            usage=SimpleNamespace(
                completion_tokens=500,
                completion_tokens_details=SimpleNamespace(reasoning_tokens=498),
            ),
        )
        with (
            patch.dict(os.environ, {
                "CURRENT_AI": "OPENROUTER",
                "OpenRouter_Key": "test-key",
            }, clear=True),
            patch("services.ai_provider.OpenAI") as client_factory,
        ):
            client_factory.return_value.chat.completions.create.return_value = response

            with self.assertLogs("services.ai_provider", level="WARNING") as logs:
                with self.assertRaises(AIProviderError) as raised:
                    ai_provider.generate_json("System prompt", "User prompt")

        self.assertIn("internal reasoning", str(raised.exception))
        self.assertIn("finish_reason=length", str(raised.exception))
        self.assertIn("OPENROUTER_MODEL", str(raised.exception))
        self.assertNotIn("private reasoning", str(raised.exception))
        self.assertIn("reasoning_tokens=498", logs.output[0])

    def test_openrouter_request_serializes_with_openai_sdk(self):
        request_body = {}

        def respond(request):
            request_body.update(json.loads(request.content))
            return httpx.Response(
                200,
                json={
                    "id": "test-completion",
                    "object": "chat.completion",
                    "created": 1,
                    "model": "openrouter/auto",
                    "choices": [{
                        "index": 0,
                        "message": {"role": "assistant", "content": '{"ok":true}'},
                        "finish_reason": "stop",
                    }],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3},
                },
                request=request,
            )

        sdk_client = ai_provider.OpenAI(
            api_key="test-key",
            base_url=ai_provider.OPENROUTER_API_BASE,
            max_retries=0,
            http_client=httpx.Client(transport=httpx.MockTransport(respond)),
        )
        with (
            patch.dict(os.environ, {
                "CURRENT_AI": "OPENROUTER",
                "OpenRouter_Key": "test-key",
            }, clear=True),
            patch("services.ai_provider.OpenAI", return_value=sdk_client),
        ):
            result = ai_provider.generate_json("System prompt", "User prompt")

        self.assertEqual(result, '{"ok":true}')
        self.assertEqual(request_body["reasoning_effort"], "none")
        self.assertEqual(request_body["max_tokens"], 700)
        self.assertNotIn("reasoning", request_body)

    def test_openrouter_requires_a_configured_key(self):
        with (
            patch.dict(os.environ, {"CURRENT_AI": "OPENROUTER"}, clear=True),
            patch("services.ai_provider.OpenAI") as client_factory,
        ):
            with self.assertRaises(AIProviderConfigurationError) as raised:
                ai_provider.generate_json("System prompt", "User prompt")

        self.assertIn("OpenRouter_Key", str(raised.exception))
        client_factory.assert_not_called()

    def test_invalid_current_ai_fails_explicitly(self):
        with patch.dict(os.environ, {"CURRENT_AI": "UNKNOWN"}):
            with self.assertRaises(AIProviderConfigurationError):
                ai_provider.generate_json("System prompt", "User prompt")


if __name__ == "__main__":
    unittest.main()
