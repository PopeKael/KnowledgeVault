from __future__ import annotations

import sys
import io
import json
import os
import importlib
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from run_rebuild_pilot import final_content, model_request
import run_rebuild_pilot as pilot


class OllamaAdapterTests(unittest.TestCase):
    def tearDown(self) -> None:
        importlib.reload(pilot)

    def test_preflight_and_chat_use_enrichment_listener_instead_of_ipv6_localhost(self) -> None:
        requests = []
        def response(request, **kwargs):
            requests.append(request.full_url)
            if request.full_url.endswith('/api/tags'):
                model = 'nomic-embed-text:latest' if 'localhost' in request.full_url else 'gpt-oss:20b'
                payload = {'models': [{'name': model}]}
            else:
                payload = {'message': {'content': 'verified'}}
            return io.BytesIO(json.dumps(payload).encode())
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop('VAULT_ENRICHMENT_OLLAMA_URL', None)
            importlib.reload(pilot)
            with patch.object(pilot.urllib.request, 'urlopen', side_effect=response), \
                 patch.object(pilot, 'host_inference_lease', return_value=nullcontext()) as lease:
                self.assertIn('gpt-oss:20b', pilot.verify_model_available())
                _, result, error = pilot.invoke_ollama({'model': 'gpt-oss:20b'})
            self.assertIsNone(error)
            self.assertEqual(result['message']['content'], 'verified')
            self.assertEqual(requests, ['http://127.0.0.1:11434/api/tags', 'http://127.0.0.1:11434/api/chat'])
            lease.assert_called_once_with('gpt-oss:20b', 'http://127.0.0.1:11434',
                                      context_length=pilot.ENRICHMENT_CONTEXT_TOKENS, inference_kind='generate')

    def test_explicit_enrichment_endpoint_override_is_shared_by_both_requests(self) -> None:
        with patch.dict(os.environ, {'VAULT_ENRICHMENT_OLLAMA_URL': 'http://enrichment.test:11435/'}):
            importlib.reload(pilot)
            with patch.object(pilot.urllib.request, 'urlopen', return_value=io.BytesIO(b'{"models":[{"name":"gpt-oss:20b"}]}')) as request:
                pilot.verify_model_available()
                self.assertEqual(request.call_args.args[0].full_url, 'http://enrichment.test:11435/api/tags')
            with patch.object(pilot.urllib.request, 'urlopen', return_value=io.BytesIO(b'{"message":{"content":"ok"}}')) as request, \
                 patch.object(pilot, 'host_inference_lease', return_value=nullcontext()):
                pilot.invoke_ollama({'model': 'gpt-oss:20b'})
                self.assertEqual(request.call_args.args[0].full_url, 'http://enrichment.test:11435/api/chat')

    def test_missing_enrichment_model_still_fails_preflight(self) -> None:
        with patch.object(pilot.urllib.request, 'urlopen', return_value=io.BytesIO(b'{"models":[{"name":"nomic-embed-text:latest"}]}')):
            with self.assertRaisesRegex(RuntimeError, 'required model gpt-oss:20b'):
                pilot.verify_model_available()

    def test_uses_verified_chat_schema_adapter(self) -> None:
        record = {"stable_source_id": "sha256:test", "title": "Test", "source_type": "markdown"}
        request = model_request(record, "The server is named Cerberus.", ["Infrastructure"])
        self.assertEqual(request["model"], "gpt-oss:20b")
        self.assertFalse(request["stream"])
        self.assertIn("messages", request)
        self.assertNotIn("prompt", request)
        self.assertEqual(request["think"], "low")
        self.assertEqual(request["format"]["required"], ["proposed_domains", "summary", "entities", "people", "concepts", "links", "confidence", "notes"])
        self.assertEqual(request["format"]["properties"]["proposed_domains"]["items"]["enum"], ["Infrastructure"])
        self.assertEqual(request["options"], {"temperature": 0, "seed": 42, "num_ctx": pilot.ENRICHMENT_CONTEXT_TOKENS,
                                               "num_predict": pilot.ENRICHMENT_OUTPUT_TOKENS})

    def test_reads_chat_final_content_and_thinking(self) -> None:
        content, thinking = final_content({"message": {"content": '{"answer":"Cerberus"}', "thinking": "brief reasoning"}})
        self.assertEqual(content, '{"answer":"Cerberus"}')
        self.assertEqual(thinking, "brief reasoning")


if __name__ == "__main__":
    unittest.main()
