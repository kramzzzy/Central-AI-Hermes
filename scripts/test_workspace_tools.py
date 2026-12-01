"""Local tool parity and owner boundary regression checks; no network or provider calls."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch, MagicMock
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from hermes_plugins.central_ai_app_os import TOOLS, client, register
from hermes_os import SECTIONS, WORKSPACE_TOOLS_NOTE, _without_app_blocks
from hermes_voice import VOICE_CALL_NOTE


class WorkspaceToolsTests(unittest.TestCase):
    def test_registered_task_control_executes_once_and_preserves_readback(self):
        context = MagicMock()
        register(context)
        tool = next(call.kwargs for call in context.register_tool.call_args_list
                    if call.kwargs['name'] == 'mcp__michael_os__manage_tasks')
        self.assertIn('stop', tool['schema']['parameters']['properties']['action']['enum'])
        task_id = '00000000-0000-4000-8000-000000000001'
        pending = {'ok': True, 'task_id': task_id, 'status': 'running', 'cancel_requested': True}
        snapshot = {'tasks': [{'task_id': task_id, 'latest_run_id': 'different-run',
            'worker_status': 'cancelling', 'heartbeat_at': '2026-11-04T00:00:00Z',
            'cancel_requested_at': '2026-11-04T00:00:00Z', 'error': None}]}
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory) / 'owner'; home.mkdir(); (home/'config.yaml').write_text('{}')
            with patch.dict(os.environ, {'HERMES_HOME': str(home), 'MICHAEL_RESTRICT_TEAM_TOOLS': 'false'}), patch.object(client, '_call_app_os_mcp', side_effect=[json.dumps(pending), json.dumps(snapshot)]) as call:
                self.assertTrue(tool['check_fn']())
                self.assertEqual(json.loads(tool['handler']({'action': 'stop', 'task_id': task_id})), pending)
                self.assertEqual(call.call_count, 1)
                self.assertEqual(call.call_args.args, ('central_ai_manage_tasks', {'action': 'stop', 'task_id': task_id}))
                self.assertFalse(call.call_args.kwargs['retry'])
                self.assertEqual(json.loads(tool['handler']({'action': 'list'})), snapshot)
                self.assertTrue(call.call_args.kwargs['retry'])
            for configuration in ('phone_business_context: true', 'os_specialist: {id: fixture}'):
                (home/'config.yaml').write_text(configuration)
                with patch.dict(os.environ, {'HERMES_HOME': str(home), 'MICHAEL_RESTRICT_TEAM_TOOLS': 'false'}), patch.object(client, '_call_app_os_mcp') as call:
                    self.assertFalse(tool['check_fn']())
                    self.assertIn('error', json.loads(tool['handler']({'action': 'stop', 'task_id': task_id})))
                    call.assert_not_called()

    def test_new_sections_validate_and_do_not_fabricate_empty_snapshot(self):
        sections = {'communications', 'comments', 'submissions', 'social_posts', 'files', 'capabilities'}
        schema = TOOLS['mcp__michael_os__inspect_workspace']['schema']['parameters']['properties']['section']['enum']
        for section in sections:
            client.validate({'section': section})
            self.assertIn(section, SECTIONS)
            self.assertIn(section, schema)
            self.assertIsNone(client._inspect_from_snapshot({'section': section}, {}))
        submissions_tool = TOOLS['mcp__michael_os__manage_submissions']['schema']['parameters']
        self.assertEqual(['action', 'id'], submissions_tool['required'])
        self.assertIn('delete', submissions_tool['properties']['action']['enum'])
        social_tool = TOOLS['mcp__michael_os__manage_social']['schema']['parameters']
        self.assertEqual(['action'], social_tool['required'])
        self.assertEqual(['create_invite', 'list_outside_posts', 'include_post', 'remove_post', 'delete_post', 'set_post_auto_chat', 'approval_alerts_status', 'configure_approval_alerts', 'resend_approval_alert', 'approve_post', 'schedule_post', 'unschedule_post', 'retry_post', 'list_revision_requests', 'request_post_changes', 'submit_post_revision', 'skip_post_revision'], social_tool['properties']['action']['enum'])
        self.assertEqual('string', social_tool['properties']['scheduled_for']['type'])
        self.assertIs(TOOLS['mcp__michael_os__social_media']['check_fn'], client.owner_tools_available)
        self.assertNotIn('publish_post', TOOLS['mcp__michael_os__social_media']['schema']['parameters']['properties']['operation']['enum'])
        self.assertEqual('boolean', social_tool['properties']['enabled']['type'])
        self.assertEqual('array', social_tool['properties']['approver_user_ids']['type'])
        self.assertEqual('string', social_tool['properties']['run_id']['type'])
        self.assertEqual('integer', social_tool['properties']['step']['type'])

    def test_owner_tools_shared_and_restricted_context_denied(self):
        with tempfile.TemporaryDirectory() as directory:
            home=Path(directory) / 'owner'
            home.mkdir(); (home/'config.yaml').write_text('{}')
            with patch.dict(os.environ, {'HERMES_HOME': str(home), 'MICHAEL_RESTRICT_TEAM_TOOLS': 'false'}), patch.object(client, '_call_app_os_mcp', return_value='{"ok":true}') as call:
                self.assertTrue(client.owner_tools_available())
                self.assertTrue(json.loads(client.generate_image({'prompt':'solar poster','aspect_ratio':'3:4'}))['ok'])
                self.assertEqual(call.call_args.args[0], 'central_ai_generate_image')
                self.assertFalse(call.call_args.kwargs['retry'])
                self.assertTrue(json.loads(client.manage_social({'action':'include_post','platform':'facebook','account':'123','post':'123_456'}))['ok'])
                self.assertEqual(call.call_args.args[0], 'central_ai_manage_social')
                self.assertEqual(call.call_args.args[1]['post'], '123_456')
                self.assertTrue(json.loads(client.manage_social({'action':'set_post_auto_chat','platform':'facebook','account':'123','post':'123_456','enabled':False}))['ok'])
                self.assertEqual(call.call_args.args[0], 'central_ai_manage_social')
                self.assertIs(call.call_args.args[1]['enabled'], False)
                self.assertTrue(json.loads(client.manage_social({'action':'configure_approval_alerts','enabled':True,'approver_user_ids':['u1','u2']}))['ok'])
                self.assertEqual(call.call_args.args[0], 'central_ai_manage_social')
                self.assertEqual(call.call_args.args[1]['approver_user_ids'], ['u1','u2'])
                self.assertTrue(json.loads(client.manage_social({'action':'approve_post','run_id':'11111111-1111-4111-8111-111111111111','confirmed':True}))['ok'])
                self.assertEqual(call.call_args.args[0], 'central_ai_manage_social')
                self.assertTrue(call.call_args.args[1]['confirmed'])
                self.assertTrue(json.loads(client.manage_social({'action':'approve_post','confirmed':True,'posts':[{'platform':'facebook','message':'Hello'}]}))['ok'])
                self.assertEqual(call.call_args.args[1]['posts'][0]['platform'], 'facebook')
                self.assertTrue(json.loads(client.social_media({'operation':'status'}))['ok'])
                self.assertEqual(call.call_args.args[0], 'central_ai_social_media')
                self.assertIn('error', json.loads(client.social_media({'operation':'publish_post','message':'bypass'})))
                for config in ['phone_business_context: true', 'os_specialist: {id: fixture}']:
                    (home/'config.yaml').write_text(config)
                    call.reset_mock()
                    for tool in (client.generate_image, client.manage_video, client.manage_communications, client.manage_tasks, client.manage_social, client.social_media):
                        self.assertIn('error', json.loads(tool({})))
                    self.assertIn('error', json.loads(client.inspect_workspace({'section':'communications'})))
                    call.assert_not_called()
                (home/'config.yaml').write_text('{}')
                with patch.dict(os.environ, {'MICHAEL_RESTRICT_TEAM_TOOLS':'true'}):
                    self.assertFalse(client.owner_tools_available())

    def test_voice_and_prompt_refresh_use_same_workflow_once(self):
        self.assertIn(WORKSPACE_TOOLS_NOTE, VOICE_CALL_NOTE)
        refreshed = _without_app_blocks('Configured identity\n'+WORKSPACE_TOOLS_NOTE)+'\n'+WORKSPACE_TOOLS_NOTE
        self.assertEqual(refreshed.count('[Current workspace workflow]'),1)
        self.assertIn('Configured identity',refreshed)
        for tool in ('manage_tasks','manage_communications','generate_image','manage_video'):
            self.assertIn('mcp__michael_os__'+tool, TOOLS)

    def test_mcp_child_inherits_active_profile_and_team_restriction(self):
        import types
        from hermes_os import install_process_token
        config = types.SimpleNamespace(_build_safe_env=lambda supplied: dict(supplied))
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory) / 'owner'
            home.mkdir(); (home / 'config.yaml').write_text('{}')
            with patch.dict(sys.modules, {'tools': types.SimpleNamespace(mcp_tool_config=config)}), patch.dict(os.environ, {'HERMES_HOME': str(home), 'MICHAEL_RESTRICT_TEAM_TOOLS': 'true'}):
                install_process_token()
                child = config._build_safe_env({'MICHAEL_OS_INHERIT_TOOL_TOKEN':'true', 'HERMES_HOME':'wrong', 'MICHAEL_RESTRICT_TEAM_TOOLS':'false'})
                self.assertEqual(child['HERMES_HOME'], str(home))
                self.assertEqual(child['MICHAEL_RESTRICT_TEAM_TOOLS'], 'true')
                with patch.dict(os.environ, child, clear=True):
                    self.assertFalse(client.owner_tools_available())
                os.environ.pop('MICHAEL_RESTRICT_TEAM_TOOLS')
                child = config._build_safe_env({'MICHAEL_OS_INHERIT_TOOL_TOKEN':'true'})
                with patch.dict(os.environ, child, clear=True):
                    self.assertTrue(client.owner_tools_available())
                unrelated = config._build_safe_env({})
                self.assertNotIn('HERMES_HOME', unrelated)

    def test_mcp_tool_errors_remain_machine_readable(self):
        from unittest.mock import MagicMock
        response = MagicMock()
        response.__enter__.return_value.read.return_value = json.dumps({'result': {'isError':True, 'content':[{'type':'text','text':'An assigned skill is no longer installed.'}]}}).encode()
        opener = MagicMock(); opener.open.return_value = response
        with patch.object(client, '_hermes_api_key',return_value='fixture'), patch.object(client,'_app_os_urls',return_value=['http://fixture.invalid']), patch.object(client.urllib.request,'build_opener',return_value=opener):
            result = json.loads(client._call_app_os_mcp('central_ai_manage_tasks', {}, retry=False))
            self.assertEqual(result['error'], 'An assigned skill is no longer installed.')
            self.assertEqual(opener.open.call_count,1)

    def test_task_fallback_only_when_request_could_not_connect(self):
        import socket
        import urllib.error
        from unittest.mock import MagicMock
        for reason, expected_calls in [(ConnectionRefusedError(), 2), (socket.gaierror(), 2), (TimeoutError(), 1), (ConnectionResetError(), 1)]:
            with self.subTest(reason=type(reason).__name__):
                response = MagicMock()
                response.__enter__.return_value.read.return_value = json.dumps({'result':{'content':[{'text':'{"task_id":"fixture-task"}'}]}}).encode()
                opener = MagicMock(); opener.open.side_effect = [urllib.error.URLError(reason), response]
                with patch.object(client, '_hermes_api_key',return_value='fixture'), patch.object(client,'_app_os_urls',return_value=['http://old.invalid','http://current.invalid']), patch.object(client.urllib.request,'build_opener',return_value=opener):
                    result=json.loads(client._call_app_os_mcp('central_ai_manage_tasks', {}, retry=False))
                    self.assertEqual(opener.open.call_count, expected_calls)
                    self.assertIn('task_id' if expected_calls == 2 else 'error', result)

    def test_mcp_prioritizes_internal_urls_and_recovers_from_proxy_blocks(self):
        import errno
        import io
        import ssl
        import urllib.error
        from unittest.mock import MagicMock
        with tempfile.TemporaryDirectory() as directory:
            runtime_dir = Path(directory) / '.runtime'
            runtime_dir.mkdir()
            (runtime_dir / 'app_os_url.json').write_text(json.dumps({
                'url': 'https://app.example.com',
                'urls': ['https://app.example.com', 'http://box3-container:3000', 'http://10.0.1.7:3000'],
            }), encoding='utf-8')
            fake_client_path = Path(directory) / 'hermes_plugins' / 'central_ai_app_os' / 'client.py'
            with patch.object(client, '__file__', str(fake_client_path)):
                urls = client._app_os_urls()
            self.assertEqual(urls[:3], ['http://box3-container:3000', 'http://10.0.1.7:3000', 'https://app.example.com'])

        ok_response = MagicMock()
        ok_response.__enter__.return_value.read.return_value = json.dumps({
            'result': {'content': [{'text': '{"file_id":"img-1","url":"/api/files/img-1/download"}'}]}
        }).encode()

        # Non-JSON-RPC 403 (Cloudflare WAF), 308 redirect, SSL error, and EHOSTUNREACH never reach /api/mcp -> safe to fall through even with retry=False.
        pre_delivery_errors = [
            urllib.error.HTTPError('https://app.example.com/api/mcp', 403, 'Forbidden', {}, io.BytesIO(b'<html>Cloudflare 1010</html>')),
            urllib.error.HTTPError('http://app.example.com/api/mcp', 308, 'Permanent Redirect', {}, io.BytesIO(b'')),
            urllib.error.URLError(ssl.SSLError('handshake failed')),
            urllib.error.URLError(OSError(errno.EHOSTUNREACH, 'No route to host')),
        ]
        for err in pre_delivery_errors:
            with self.subTest(err=type(err).__name__):
                opener = MagicMock()
                opener.open.side_effect = [err, ok_response]
                with patch.object(client, '_hermes_api_key', return_value='fixture'), patch.object(
                    client, '_app_os_urls', return_value=['https://app.example.com', 'http://10.0.1.7:3000']
                ), patch.object(client.urllib.request, 'build_opener', return_value=opener):
                    result = json.loads(client._call_app_os_mcp('central_ai_generate_image', {'prompt': 'solar'}, retry=False))
                self.assertEqual(opener.open.call_count, 2)
                self.assertEqual(result['file_id'], 'img-1')
                sent_req = opener.open.call_args_list[0].args[0]
                self.assertEqual(sent_req.get_header('User-agent'), 'CentralOS/1.0')

        # Real JSON-RPC 401 surfaces its actual error message instead of vague "Result unconfirmed".
        auth_err = urllib.error.HTTPError(
            'http://10.0.1.7:3000/api/mcp', 401, 'Unauthorized', {},
            io.BytesIO(json.dumps({'jsonrpc': '2.0', 'error': {'code': -32001, 'message': 'Unauthorized. Supply valid HERMES_API_KEY.'}}).encode())
        )
        opener = MagicMock(); opener.open.side_effect = [auth_err, ok_response]
        with patch.object(client, '_hermes_api_key', return_value='fixture'), patch.object(
            client, '_app_os_urls', return_value=['http://10.0.1.7:3000', 'http://web:3000']
        ), patch.object(client.urllib.request, 'build_opener', return_value=opener):
            result = json.loads(client._call_app_os_mcp('central_ai_generate_image', {'prompt': 'solar'}, retry=False))
        self.assertEqual(opener.open.call_count, 1)
        self.assertIn('HERMES_API_KEY', result['error'])

        # 504 Gateway Timeout on retry=False must NOT retry (could duplicate charge/task) and includes HTTP 504 hint.
        gw_err = urllib.error.HTTPError('https://app.example.com/api/mcp', 504, 'Gateway Timeout', {}, io.BytesIO(b'timeout'))
        opener = MagicMock(); opener.open.side_effect = [gw_err, ok_response]
        with patch.object(client, '_hermes_api_key', return_value='fixture'), patch.object(
            client, '_app_os_urls', return_value=['https://app.example.com', 'http://10.0.1.7:3000']
        ), patch.object(client.urllib.request, 'build_opener', return_value=opener):
            result = json.loads(client._call_app_os_mcp('central_ai_generate_image', {'prompt': 'solar'}, retry=False))
        self.assertEqual(opener.open.call_count, 1)
        self.assertIn('HTTP 504', result['error'])

    def test_public_call_excludes_private_tools(self):
        import types
        import hermes_phone_tools as phone
        names=['clarify','mcp__michael_os__get_live_weather','mcp__michael_os__inspect_workspace','mcp__michael_os__manage_tasks','mcp__michael_os__generate_image']
        module=types.SimpleNamespace(get_tool_definitions=lambda:[{'function':{'name':n}} for n in names])
        with patch.dict(sys.modules, {'model_tools':module}), patch.object(phone, '_public_phone_only',True):
            phone.configure_phone_tools()
            self.assertEqual([t['function']['name'] for t in module.get_tool_definitions()],['mcp__michael_os__get_live_weather'])
        # Normal App OS web/team chats also strip the blocking clarify tool while keeping workspace tools.
        web_module=types.SimpleNamespace(get_tool_definitions=lambda:[{'function':{'name':n}} for n in names])
        with patch.dict(sys.modules, {'model_tools':web_module}), patch.object(phone, '_public_phone_only',False):
            phone.configure_phone_tools()
            self.assertEqual(
                [t['function']['name'] for t in web_module.get_tool_definitions()],
                ['mcp__michael_os__get_live_weather','mcp__michael_os__inspect_workspace','mcp__michael_os__manage_tasks','mcp__michael_os__generate_image'],
            )

    def test_solar_calculator_planning_v2_matches_website(self):
        # 5x sunlight + OpenSolar battery cycling parity: $1,200/quarter ($400/month) -> 13.3 kW + 28.8 kWh -> $4,679/yr.
        qtr = client.calculate_solar_planning_v2({
            'bill_amount_aud': 1200,
            'period': 'quarter',
            'city': 'Gold Coast, QLD',
            'battery_interest': 'yes',
        })
        self.assertFalse(qtr['custom_setup'])
        self.assertEqual(qtr['tier'], {'panels': 13.3, 'storage': 28.8})
        self.assertEqual(qtr['battery_storage_kwh'], 28.8)
        self.assertEqual(qtr['panel_wattage_w'], 475)
        self.assertEqual(qtr['estimated_panels'], 28)
        self.assertEqual(qtr['estimated_annual_savings_aud'], 4082)
        self.assertEqual(qtr['export_credit_aud'], 596)
        self.assertEqual(qtr['annual_benefit_aud'], 4679)

        # Solar-only "Lower my bills" excludes battery and gives lower savings than "$0 bill with a battery".
        lower = client.calculate_solar_planning_v2({
            'purpose': 'Lower my bills',
            'bill_amount_aud': 189,
            'period': 'month',
            'city': 'Brisbane, QLD',
        })
        zero = client.calculate_solar_planning_v2({
            'purpose': 'Aim for a $0 bill with a battery',
            'bill_amount_aud': 189,
            'period': 'month',
            'city': 'Brisbane, QLD',
            'battery_interest': 'yes',
        })
        self.assertEqual(lower['tier'], {'panels': 6.65, 'storage': 0})
        self.assertEqual(lower['battery_storage_kwh'], 0)
        self.assertEqual(lower['estimated_panels'], 14)
        self.assertEqual(zero['tier'], {'panels': 6.65, 'storage': 18.0})
        self.assertLess(lower['annual_benefit_aud'], zero['annual_benefit_aud'])

        # $600+/month triggers custom setup with no automated estimate.
        custom = client.calculate_solar_planning_v2({'bill_amount_aud': 750, 'period': 'month', 'battery_interest': 'not_sure'})
        self.assertTrue(custom['custom_setup'])
        self.assertIsNone(custom['recommended_kw'])
        self.assertIsNone(custom['annual_benefit_aud'])
        self.assertIn('custom solar and battery setup', custom['summary_for_customer'])

        custom_solar = client.calculate_solar_planning_v2({'bill_amount_aud': 750, 'period': 'month', 'battery_interest': 'no'})
        self.assertTrue(custom_solar['custom_setup'])
        self.assertIn('custom solar setup', custom_solar['summary_for_customer'])

        # Fallback workspace includes the synced solar calculator knowledge card.
        kb_titles = [c['title'] for c in client._DEFAULT_YCS_SNAPSHOT['knowledge']]
        self.assertIn('YCS — solar calculator (planning-v2)', kb_titles)

if __name__ == '__main__':
    unittest.main()
