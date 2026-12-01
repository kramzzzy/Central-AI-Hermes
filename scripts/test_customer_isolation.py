"""Exercise the real fast-path function without importing the running server."""
import ast
import json
import os
from pathlib import Path
import re
import unittest
from unittest.mock import patch


class CustomerIsolationTests(unittest.TestCase):
    def test_isolated_request_has_no_enrichment_or_retention(self):
        source = Path(__file__).with_name('local-bridge.py').read_text(encoding='utf-8')
        tree = ast.parse(source)
        fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == '_fast_draft_only_completion')
        scope = dict(os=os, json=json, re=re)
        exec(compile(ast.Module(body=[fn], type_ignores=[]), '<bridge>', 'exec'), scope)
        messages = [{'role': 'system', 'content': 'Assigned profile and knowledge only'},
                    {'role': 'user', 'content': 'My bill is $800. Give a quotation.'}]
        class Response:
            status = 200
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def read(self): return json.dumps({'choices': [{'finish_reason': finish_reason, 'message': {'content': response_content}}]}).encode()
        def provider(request, **kwargs):
            self.assertEqual(json.loads(request.data)['messages'], messages)
            self.assertEqual(json.loads(request.data)['model'], expected_model)
            expected_reasoning = {'enabled': False} if expected_model in {'deepseek/deepseek-v4.1-flash', 'z-ai/glm-5.2'} else None
            self.assertEqual(json.loads(request.data).get('reasoning'), expected_reasoning)
            return Response()
        # Recall, classification and retention helpers are deliberately absent.
        for selected in ['deepseek/deepseek-v4.1-flash', 'z-ai/glm-5.2', 'workspace-default', 'hermes', '']:
            expected_model = selected if selected not in {'workspace-default', 'hermes', ''} else 'configured/default'
            finish_reason = 'stop'
            response_content = 'No approved price is available.'
            with self.subTest(model=selected), patch.dict(os.environ, {}, clear=True), patch('urllib.request.urlopen', provider):
                result = scope['_fast_draft_only_completion']({
                    'model': selected, 'execution_mode': 'draft-only', 'context_isolation': 'provided-only',
                    'memory_keys': ['customer-test'], 'messages': messages,
                }, {'OPENROUTER_API_KEY': 'local-test-only', 'HERMES_CHAT_MODEL': 'configured/default'})
            self.assertEqual(result['context_isolation'], 'provided-only')
            self.assertEqual(result['choices'][0]['message']['content'], 'No approved price is available.')

        # Reproduce provider exhaustion, including apparently valid but truncated approval JSON.
        for finish_reason, response_content in [('length', ''), ('length', '{"approved":true,"violations":[]}'),
                                                ('content_filter', 'Partial answer'), (None, 'Unknown completion')]:
            with self.subTest(finish_reason=finish_reason), patch.dict(os.environ, {}, clear=True), patch('urllib.request.urlopen', provider):
                result = scope['_fast_draft_only_completion']({
                    'execution_mode': 'draft-only', 'context_isolation': 'provided-only', 'messages': messages,
                }, {'OPENROUTER_API_KEY': 'local-test-only', 'HERMES_CHAT_MODEL': 'configured/default'})
            self.assertIsNone(result)

    def test_image_parts_and_structured_review_are_preserved(self):
        tree = ast.parse(Path(__file__).with_name('local-bridge.py').read_text(encoding='utf-8'))
        fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == '_fast_draft_only_completion')
        scope = dict(os=os, json=json, re=re)
        exec(compile(ast.Module(body=[fn], type_ignores=[]), '<bridge>', 'exec'), scope)
        verdict = json.dumps({'approved': False, 'violations': ['Unsupported promise (note: not sent)']})
        class Response:
            status = 200
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def read(self): return json.dumps({'choices': [{'finish_reason': 'stop', 'message': {'content': verdict}}]}).encode()
        image = {'type': 'image_url', 'image_url': {'url': 'data:image/webp;base64,YmlsbA=='}}
        messages = [{'role': 'system', 'content': 'Assigned instructions'}, {'role': 'user', 'content': [{'type': 'text', 'text': 'Read my bill'}, image]}]
        body = {'execution_mode': 'draft-only', 'context_isolation': 'provided-only', 'messages': messages, 'response_format': {'type': 'json_object'}}
        with patch.dict(os.environ, {}, clear=True), patch('urllib.request.urlopen', return_value=Response()) as provider:
            result = scope['_fast_draft_only_completion'](body, {'OPENROUTER_API_KEY': 'test-only'})
            payload = json.loads(provider.call_args.args[0].data)
            self.assertEqual(payload['messages'], messages)
            self.assertEqual(payload['response_format'], {'type': 'json_object'})
            self.assertEqual(result['choices'][0]['message']['content'], verdict)
            for uri in ['https://private.example/image', 'file:///etc/passwd', 'data:image/svg+xml;base64,YmlsbA==']:
                image['image_url']['url'] = uri
                provider.reset_mock()
                self.assertIsNone(scope['_fast_draft_only_completion'](body, {'OPENROUTER_API_KEY': 'test-only'}))
                provider.assert_not_called()

    def test_job_and_profile_preserve_selected_models(self):
        root = Path(__file__).parent
        job = ast.parse((root / 'hermes-job.py').read_text(encoding='utf-8'))
        body = next(n for n in job.body if isinstance(n, ast.With)).body
        start = next(i for i, n in enumerate(body) if isinstance(n, ast.Assign) and isinstance(n.targets[0], ast.Name) and n.targets[0].id == 'requested_model')
        end = next(i for i, n in enumerate(body) if isinstance(n, ast.Assign) and isinstance(n.targets[0], ast.Name) and n.targets[0].id == 'runtime')
        profile = ast.parse((root / 'hermes_profile.py').read_text(encoding='utf-8'))
        profile_body = next(n for n in profile.body if isinstance(n, ast.FunctionDef) and n.name == 'load_profile').body
        default_gate = profile_body[-2]
        for selected in ['deepseek/deepseek-v4.1-flash', 'z-ai/glm-5.2']:
            with self.subTest(model=selected), patch.dict(os.environ, {'HERMES_CHAT_MODEL': selected}, clear=True):
                scope = {'os': os, 'body': {'model': selected}, 'config': {'default': 'another/model'}}
                exec(compile(ast.Module(body=body[start:end], type_ignores=[]), '<job routing>', 'exec'), scope)
                self.assertEqual(scope['model'], selected)
                for config in [{'default': selected}, {}]:
                    scope['config'] = config
                    exec(compile(ast.Module(body=[default_gate], type_ignores=[]), '<profile routing>', 'exec'), scope)
                    self.assertEqual(config['default'], selected)

    def test_app_tools_fast_path_preserves_json_and_falls_back_on_provider_error(self):
        import io
        import urllib.error
        tree = ast.parse(Path(__file__).with_name('local-bridge.py').read_text(encoding='utf-8'))
        fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == '_fast_draft_only_completion')
        scope = dict(os=os, json=json, re=re)
        exec(compile(ast.Module(body=[fn], type_ignores=[]), '<bridge>', 'exec'), scope)
        json_reply = json.dumps({
            'kind': 'action',
            'tool': 'social_prepare_post',
            'input': {'platform': 'facebook', 'message': 'Sunny family holiday (note: solar lifestyle)'},
            'finish': True,
        })
        class Response:
            status = 200
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def read(self): return json.dumps({'choices': [{'finish_reason': 'stop', 'message': {'content': json_reply}}]}).encode()
        seen = []
        def provider(request, **kwargs):
            payload = json.loads(request.data)
            seen.append((payload['model'], kwargs.get('timeout'), payload['messages'][0]['content']))
            if len(seen) == 1:
                raise urllib.error.HTTPError(request.full_url, 502, 'Bad Gateway', {}, io.BytesIO(b'bad gateway'))
            return Response()
        messages = [
            {'role': 'system', 'content': 'You are Social Media. You operate App OS through the supplied role-scoped tool catalog.'},
            {'role': 'user', 'content': 'Schedule this post for Dec 2 12 PM'},
        ]
        with patch.dict(os.environ, {}, clear=True), patch('urllib.request.urlopen', provider):
            result = scope['_fast_draft_only_completion'](
                {'model': 'custom/slow-model', 'execution_mode': 'draft-only', 'messages': messages, 'max_tokens': 4096},
                {'OPENROUTER_API_KEY': 'local-test-only', 'HERMES_CHAT_MODEL': 'deepseek/deepseek-chat-v3-0324'},
            )
        self.assertEqual(len(seen), 2)
        self.assertEqual(seen[0][0], 'custom/slow-model')
        self.assertEqual(seen[0][1], 90)
        self.assertEqual(seen[1][0], 'deepseek/deepseek-chat-v3-0324')
        self.assertEqual(result['choices'][0]['message']['content'], json_reply)

        # Draft-only runtime policy must explicitly disable desktop_ui/browser/clarify/michael_os.
        from hermes_runtime_policy import tool_options
        draft_opts = tool_options('draft-only')
        self.assertEqual(draft_opts['enabled_toolsets'], [])
        for blocked in ('desktop_ui', 'browser', 'clarify', 'michael_os'):
            self.assertIn(blocked, draft_opts['disabled_toolsets'])

    def test_bootstrap_preserves_managed_models(self):
        tree = ast.parse(Path(__file__).with_name('central_ai_service.py').read_text(encoding='utf-8'))
        body = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == 'bootstrap').body
        end = next(i for i, n in enumerate(body) if isinstance(n, ast.If))
        models = {'HERMES_CHAT_MODEL': 'deepseek/deepseek-v4.1-flash',
                  'WHATSAPP_CHAT_MODEL': 'z-ai/glm-5.2', 'HERMES_VOICE_MODEL': 'z-ai/glm-5.2'}
        with patch.dict(os.environ, {}, clear=True):
            exec(compile(ast.Module(body=body[:end], type_ignores=[]), '<bootstrap routing>', 'exec'),
                 {'os': os, 'config': {'integrations': models}})
            self.assertEqual({key: os.environ[key] for key in models}, models)


if __name__ == '__main__':
    unittest.main()
