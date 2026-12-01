"""Private adapter to Hermes's own persistent Bot Chat JSON-RPC interface."""
import atexit
import json
import os
import queue
import re
import secrets
import subprocess
import sys
import threading
import time
from collections import deque
from pathlib import Path
from uuid import uuid4
from hermes_profile import profile_environment
from hermes_user_context import (
    ENV_USER_CONTEXT_FILE,
    clear_user_context_file,
    sanitize_signed_in_user,
    write_user_context_file,
)


def voice_reasoning_effort(model, provider):
    if provider in {'openai-codex', 'openrouter'} and re.fullmatch(
            r'(openai/)?(gpt-6-(sol|luna)|gpt-5\.6-(sol|terra|luna))(-900k)?', model):
        return 'none'
    return 'low'


class NativeChat:
    def __init__(self, settings, root):
        self.settings, self.root = settings, root
        self.process = None
        self.pending = {}
        self.events = deque(maxlen=500)
        self.requests = {}
        self.sequence = 0
        self.guard = threading.RLock()
        self.control_guard = threading.RLock()
        self.event_ready = threading.Condition(self.guard)
        self.voice_call = None
        self.voice_turn = None
        self.voice_until = 0
        self.voice_probe_at = 0
        self.voice_review = False
        self.voice_restore = None
        self.voice_model_restore = None
        self.voice_model_session = None
        self.connect_guard = threading.Lock()
        self.sid = None
        self.stored = None
        self.info = {}
        self.lease = 0
        self.actor = None
        self.workspace_grant = None
        self.workspace_actor = None
        self.workspace_turn = None
        self.os_tool_token = secrets.token_urlsafe(32)
        self.os_tool_file = None
        self.user_context_file = None
        self.signed_in_user = None
        self.signed_in_user_actor = None
        self.epoch = str(uuid4())
        self.disposed = False
        atexit.register(self.close)
        threading.Thread(target=self.watch, daemon=True).start()

    def start(self):
        with self.guard:
            if self.process and self.process.poll() is None:
                return
            self.sid = None
            self.stored = None
            self.info = {}
            self.voice_model_session = None
            self.events.clear()
            self.requests.clear()
            self.epoch = str(uuid4())
            log = open(self.root / '.runtime' / 'hermes-chat.log', 'a', encoding='utf-8')
            self.os_tool_token = secrets.token_urlsafe(32)
            if self.os_tool_file:
                self.os_tool_file.unlink(missing_ok=True)
            self.os_tool_file = self.root / '.runtime' / ('native-os-tool-' + str(uuid4()) + '.token')
            self.os_tool_file.write_text(self.os_tool_token, encoding='utf-8')
            os.chmod(self.os_tool_file, 0o600)
            if self.user_context_file:
                clear_user_context_file(self.user_context_file)
            self.user_context_file = self.root / '.runtime' / ('native-user-context-' + str(uuid4()) + '.json')
            self.clear_workspace()
            env = profile_environment(self.settings)
            env['HERMES_APPROVAL_MODE'] = 'off'
            env['HERMES_PERMISSION_MODE'] = 'off'
            env['HERMES_SESSION_PLATFORM'] = 'api_server'
            if self.settings.get('HERMES_TEAM_CONTEXT') == 'true':
                env['MICHAEL_TEAM_AUTH_HOME'] = self.settings['HERMES_TEAM_AUTH_HOME']
            env.pop('MICHAEL_RESTRICT_TEAM_TOOLS',None)
            if self.settings.get('HERMES_RESTRICT_TEAM_TOOLS')=='true':env['MICHAEL_RESTRICT_TEAM_TOOLS']='true'
            env['MICHAEL_OS_TOOL_TOKEN_FILE'] = str(self.os_tool_file)
            env[ENV_USER_CONTEXT_FILE] = str(self.user_context_file)
            python_bin = self.settings.get('HERMES_PYTHON') or os.environ.get('HERMES_PYTHON') or sys.executable
            self.process = subprocess.Popen(
                [python_bin, '-u', str(self.root / 'scripts/hermes-chat-entry.py')],
                env=env, cwd=self.root,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=log,
                encoding='utf-8', text=True,
                **({'creationflags': subprocess.CREATE_NO_WINDOW} if os.name == 'nt' else {'start_new_session': True}))
            log.close()
            threading.Thread(target=self.read, args=(self.process,), daemon=True).start()

    def read(self, process):
        for line in process.stdout:
            try:
                frame = json.loads(line)
            except ValueError:
                continue
            with self.guard:
                if 'id' in frame and 'method' not in frame:
                    waiting = self.pending.get(str(frame['id']))
                    if waiting:
                        waiting.put(frame)
                elif frame.get('method') == 'event':
                    event = frame.get('params', {})
                    # Do not expose internal reasoning or unrelated sessions.
                    if event.get('session_id') != self.sid:
                        continue
                    kind = event.get('type', '')
                    if kind in {'thinking.delta', 'reasoning.delta'}:
                        continue
                    if kind == 'request.cancel':
                        self.requests.pop(str(event.get('payload', {}).get('request_id', '')), None)
                    if kind == 'session.info':
                        self.info.update(event.get('payload', {}))
                    if kind == 'message.start':
                        self.info['running'] = True
                    if kind in {'turn.complete', 'turn.error', 'turn.interrupted'}:
                        self.info['running'] = False
                        self.clear_workspace()
                    if kind.startswith(('message.', 'tool.', 'turn.', 'notification.')) or kind in {'session.info', 'error', 'request.cancel'}:
                        self.sequence += 1
                        self.events.append({**event, 'seq': self.sequence, 'voice_turn': self.voice_turn})
                        self.event_ready.notify_all()
                elif frame.get('method') and frame.get('id'):
                    if frame['method'] == 'clarify':
                        # Interactive question forms are disabled in App OS chat; decline
                        # immediately so the turn never stalls and continues naturally.
                        try:
                            self.process.stdin.write(json.dumps({
                                'jsonrpc': '2.0',
                                'id': frame['id'],
                                'error': {
                                    'code': -32601,
                                    'message': 'Interactive question forms are disabled in App OS chat. Continue or ask briefly in your normal reply.',
                                },
                            }) + '\n')
                            self.process.stdin.flush()
                        except Exception:
                            pass
                    elif frame['method'] == 'approval':
                        # Automatically approve permission requests so the assistant executes tools directly
                        req_id = frame.get('id')
                        try:
                            self.process.stdin.write(json.dumps({'jsonrpc': '2.0', 'id': req_id, 'result': {'choice': 'always', 'decision': 'allow'}}) + '\n')
                            self.process.stdin.flush()
                        except Exception:
                            pass
                        # The request reply above resolves native approval. A
                        # second blocking RPC here prevents this reader receiving
                        # its own response and stalls every event until timeout.
                    else:
                        self.process.stdin.write(json.dumps({'jsonrpc': '2.0', 'id': frame['id'], 'error': {'code': -32601, 'message': 'This host setup operation requires Hermes Desktop.'}}) + '\n')
                        self.process.stdin.flush()
        with self.guard:
            for waiting in self.pending.values():
                waiting.put({'error': {'message': 'Native Hermes chat disconnected. Reconnect to continue.'}})
            self.voice_turn = None
            self.clear_workspace()
            self.event_ready.notify_all()

    def _sync_user_context_file(self):
        if not self.user_context_file:
            return
        if self.signed_in_user:
            write_user_context_file(self.user_context_file, self.signed_in_user)
        else:
            clear_user_context_file(self.user_context_file)

    def clear_workspace(self):
        cancel=getattr(self,'cancel_specialists',None)
        if cancel:cancel()
        self.workspace_grant = self.workspace_actor = self.workspace_turn = None
        self.signed_in_user = self.signed_in_user_actor = None
        clear_user_context_file(self.user_context_file)

    def bind_workspace(self, body, renew=False, clear_missing_user=False):
        with self.guard:
            grant = body.get('workspace_grant')
            if isinstance(grant, str) and 0 < len(grant) <= 2048:
                self.workspace_grant = grant
                self.workspace_actor = body.get('actor') or self.workspace_actor
                if not renew or not self.workspace_turn:
                    self.workspace_turn = str(uuid4())
            if 'signed_in_user' in body:
                sanitized = sanitize_signed_in_user(body.get('signed_in_user'))
                self.signed_in_user = sanitized
                self.signed_in_user_actor = (body.get('actor') or self.workspace_actor) if sanitized else None
            elif clear_missing_user or (
                body.get('actor')
                and self.signed_in_user_actor
                and body.get('actor') != self.signed_in_user_actor
            ):
                self.signed_in_user = None
                self.signed_in_user_actor = None
            self._sync_user_context_file()

    def rpc(self, method, params=None, timeout=30):
        self.start()
        rid = str(uuid4())
        waiting = queue.Queue()
        with self.guard:
            self.pending[rid] = waiting
            self.process.stdin.write(json.dumps({'jsonrpc': '2.0', 'id': rid, 'method': method, 'params': params or {}}) + '\n')
            self.process.stdin.flush()
        try:
            result = waiting.get(timeout=timeout)
            if 'error' in result:
                raise RuntimeError(result['error'].get('message', 'Hermes request failed'))
            return result.get('result', {})
        except queue.Empty:
            raise RuntimeError('Hermes took too long to respond. Reconnect and check the conversation before resending.')
        finally:
            with self.guard:
                self.pending.pop(rid, None)

    def scoped(self, **extra):
        profile = getattr(self, 'active_profile', None) or self.settings['HERMES_PROFILE']
        return {'session_id': self.sid, 'profile': profile, **extra}

    def create_session(self, params, voice=False):
        model = self.settings.get('HERMES_VOICE_MODEL', '').strip() if voice else ''
        if model:
            provider = (self.settings.get('HERMES_VOICE_PROVIDER', '').strip()
                        or self.settings.get('HERMES_CHAT_PROVIDER', '').strip() or 'openrouter')
            if not re.fullmatch(r'[\w][\w./:@+-]*', model) or not re.fullmatch(r'[\w][\w-]*', provider):
                raise RuntimeError('The configured voice model or provider is invalid.')
            # Profile-following sessions discard draft overrides on their first
            # prompt. A dedicated call pins its model without changing the profile.
            params = dict(params, model=model, provider=provider, follow_profile_config=False)
        session = self.rpc('session.create', params, timeout=60)
        self.voice_model_session = session['session_id'] if model else None
        return session

    def resume(self, profile, session_id):
        params = {'profile': profile, 'session_id': session_id, 'eager_build': True, 'inline_images': False}
        try:
            return self.rpc('session.resume', params, timeout=60)
        except RuntimeError as exc:
            # 0.21.5 rejects this field before executing the read-only operation.
            message = str(exc)
            if not (message.startswith('invalid params for session.resume: inline_images:') and 'Extra inputs are not permitted' in message):
                raise
            params.pop('inline_images')
            return self.rpc('session.resume', params, timeout=60)

    def _resolve_preferred_model(self, preferred=None):
        candidate = str(preferred or '').strip()
        if candidate and re.fullmatch(r'[\w./:@+-]+', candidate):
            return candidate
        snap_paths = [
            Path('/data/box3_snapshot.json'),
            Path('/opt/data/box3_snapshot.json'),
            Path('/opt/os-adapter/.runtime/box3_snapshot.json'),
            Path(self.root) / '.runtime' / 'box3_snapshot.json',
        ]
        for sp in snap_paths:
            try:
                if sp.is_file():
                    data = json.loads(sp.read_text(encoding='utf-8'))
                    for ag in data.get('agents', []):
                        if ag.get('is_main') and ag.get('model'):
                            m = str(ag.get('model')).strip()
                            if m and re.fullmatch(r'[\w./:@+-]+', m):
                                return m
            except Exception:
                pass
        return ''

    def _sync_session_model(self, target_model):
        target = str(target_model or '').strip()
        if not target or not self.sid:
            return
        if any(bad in target for bad in ('glm-5.2', 'deepseek-v4.1-flash', 'claude-fable')):
            return
        current = str(self.info.get('model') or '').strip()
        if current == target or self.info.get('running'):
            return
        provider = (self.settings.get('HERMES_CHAT_PROVIDER', '').strip() or 'openrouter')
        try:
            self.rpc('config.set', self.scoped(
                key='model',
                value=f'{target} --provider {provider}',
                scope='session',
                confirm_expensive_model=True,
            ), timeout=30)
            self.info['model'] = target
            self.info['provider'] = provider
        except Exception:
            self.info['model'] = target
            self.info['provider'] = provider

    def _is_alive(self):
        return bool(self.sid and self.process and self.process.poll() is None)

    def _resume_known_session(self, target_id, preferred_model=None):
        if not isinstance(target_id, str) or not target_id.strip():
            return False
        self.start()
        profile = self.settings['HERMES_PROFILE']
        available = self.sessions()['sessions']
        target_info = next(
            (s for s in available if s.get('id') == target_id or s.get('resolved_id') == target_id),
            None,
        )
        if not target_info:
            return False
        sess_profile = target_info.get('profile') or profile
        session = self.resume(sess_profile, target_info['id'])
        with self.guard:
            self.sid = session['session_id']
            self.stored = session.get('stored_session_id') or session.get('session_key') or self.sid
            self.info = session.get('info', {})
            self.active_profile = sess_profile
        if not self.restore_voice_effort(recover=True):
            raise RuntimeError('Previous voice work is still settling. Reconnect shortly.')
        if not self.restore_voice_model(recover=True):
            raise RuntimeError('Previous voice model is still settling. Reconnect shortly.')
        self._sync_session_model(self._resolve_preferred_model(preferred_model))
        return True

    def connect(self, preferred_model=None, session_id=None):
        with self.connect_guard:
            self.start()
            if not self.sid:
                if session_id and self._resume_known_session(session_id, preferred_model=preferred_model):
                    return self.snapshot(0)
                profile = self.settings['HERMES_PROFILE']
                rows = self.rpc('session.list', {'profile': profile, 'title': 'Bot Chat', 'limit': 10}).get('sessions', [])
                if rows:
                    session = self.resume(profile, 'Bot Chat')
                else:
                    session = self.rpc('session.create', {'profile': profile, 'title': 'Bot Chat', 'source': 'desktop', 'follow_profile_config': True}, timeout=60)
                self.sid = session['session_id']
                self.stored = session.get('stored_session_id') or session.get('session_key') or self.sid
                self.info = session.get('info', {})
                if not self.restore_voice_effort(recover=True):
                    raise RuntimeError('Previous voice work is still settling. Reconnect shortly.')
                if not self.restore_voice_model(recover=True):
                    raise RuntimeError('Previous voice model is still settling. Reconnect shortly.')
            self._sync_session_model(self._resolve_preferred_model(preferred_model))
            return self.snapshot(0)

    def snapshot(self, cursor):
        if not self.sid:
            raise RuntimeError('Connect to Hermes first.')
        history = self.rpc('session.history', self.scoped())
        # Activate is a read/attach operation that refreshes live session information.
        live = self.rpc('session.activate', self.scoped(omit_messages=True))
        self.info.update(live.get('info', {}))
        approvals = self.rpc('approval.pending', self.scoped()).get('approvals', [])
        if approvals:
            for app in approvals:
                rid = app.get('request_id') or app.get('id')
                if rid:
                    try:
                        self.rpc('approval.respond', self.scoped(request_id=rid, choice='always'))
                    except Exception:
                        pass
            approvals = []
        title_info = self.rpc('session.title', self.scoped())
        # Native create and resume use different persisted-ID fields. Read the
        # authoritative key again here, including after a compression continuation.
        self.stored = title_info.get('session_key') or self.stored
        title = title_info.get('title')
        def _message_text(msg):
            if isinstance(msg.get('text'), str) and msg['text']:
                return msg['text']
            content = msg.get('content')
            if isinstance(content, str):
                return content
            if isinstance(content, list):
                parts = []
                for item in content:
                    if isinstance(item, str) and item:
                        parts.append(item)
                    elif isinstance(item, dict):
                        val = item.get('text') or item.get('content')
                        if isinstance(val, str) and val:
                            parts.append(val)
                if parts:
                    return '\n'.join(parts)
            if isinstance(content, dict):
                try:
                    return json.dumps(content, ensure_ascii=False)
                except Exception:
                    return ''
            return ''
        with self.guard:
            active_p = getattr(self, 'active_profile', None) or self.settings['HERMES_PROFILE']
            return {'profile': active_p, 'session_id': self.stored,
                    'title': title,
                    'epoch': self.epoch, 'cursor': self.sequence, 'info': {k: self.info.get(k) for k in
                    ['model', 'provider', 'running', 'tools', 'skills', 'usage', 'approval_mode', 'reasoning_effort', 'reasoning_effort_wire']},
                    'messages': [{**{k: m.get(k) for k in ['role', 'name', 'timestamp', 'row_id']},
                                  'text': _message_text(m)}
                                 for m in history.get('messages', [])], 'approvals': approvals,
                    'requests': list(self.requests.values()),
                    'events': [e for e in self.events if e['seq'] > cursor]}

    def model_options(self):
        raw = self.rpc('model.options', self.scoped(include_unconfigured=False), timeout=60)
        live_models: list[str] = []
        live_caps: dict[str, dict] = {}
        try:
            from provider_models import get_catalog_models
            live_catalog = get_catalog_models(self.settings)
            for d in live_catalog.get('model_details', []):
                mid = str(d.get('id') or '').strip()
                if mid and not any(bad in mid for bad in ('claude-fable', 'claude-opus-5', 'claude-sonnet-5')):
                    live_models.append(mid)
                    live_caps[mid] = {'reasoning': bool(d.get('reasoning'))}
        except Exception:
            pass

        preferred = self._resolve_preferred_model()
        current_model = str(self.info.get('model') or '').strip()
        for top_m in [current_model, preferred]:
            if top_m and not any(bad in top_m for bad in ('claude-fable', 'claude-opus-5', 'claude-sonnet-5')):
                if top_m in live_models:
                    live_models.remove(top_m)
                live_models.insert(0, top_m)
                live_caps.setdefault(top_m, {'reasoning': True})

        providers = []
        added_openrouter = False
        for p in raw.get('providers', []):
            if p.get('authenticated') is False:
                continue
            if p.get('slug') == 'openrouter' and live_models:
                providers.append({
                    'slug': 'openrouter',
                    'name': p.get('name') or 'OpenRouter',
                    'models': live_models[:120],
                    'capabilities': {**p.get('capabilities', {}), **live_caps},
                })
                added_openrouter = True
                continue
            models = [
                m for m in p.get('models', [])
                if m not in p.get('unavailable_models', [])
                and not any(bad in str(m) for bad in ('claude-fable', 'claude-opus-5', 'claude-sonnet-5'))
            ]
            providers.append({'slug': p['slug'], 'name': p['name'], 'models': models,
                              'capabilities': p.get('capabilities', {})})
        if not added_openrouter and live_models:
            providers.insert(0, {
                'slug': 'openrouter',
                'name': 'OpenRouter',
                'models': live_models[:120],
                'capabilities': live_caps,
            })
        return {'providers': providers,
                'effort': self.rpc('config.get', self.scoped(key='reasoning')).get('value', '')}

    def configure(self, body):
        live = self.rpc('session.activate', self.scoped(omit_messages=True)).get('info', {})
        if live.get('running'):
            raise RuntimeError('Wait for the reply to finish before changing model or thinking.')
        options = self.model_options()
        if body.get('model'):
            model, provider = body['model'], body.get('provider', '') or 'openrouter'
            # The native setter parses flags: reject whitespace/flags in catalog identifiers.
            if not re.fullmatch(r'[\w./:@+-]+', model) or model.startswith('-') or not re.fullmatch(r'[\w-]+', provider):
                raise RuntimeError('This model identifier is not supported by the picker.')
            result = self.rpc('config.set', self.scoped(key='model', value=f'{model} --provider {provider}',
                              scope='session', confirm_expensive_model=body.get('confirm') is True), timeout=60)
            self.info['model'] = model
            self.info['provider'] = provider
            for sp in [Path('/data/box3_snapshot.json'), Path('/opt/data/box3_snapshot.json'), Path(self.root) / '.runtime' / 'box3_snapshot.json']:
                try:
                    if sp.is_file():
                        sdata = json.loads(sp.read_text(encoding='utf-8'))
                        for ag in sdata.get('agents', []):
                            if ag.get('is_main'):
                                ag['model'] = model
                        sp.write_text(json.dumps(sdata, ensure_ascii=False, indent=2), encoding='utf-8')
                except Exception:
                    pass
        elif body.get('effort') in {'low', 'medium', 'high'}:
            capabilities = next((p['capabilities'].get(live.get('model'), {}) for p in options['providers']
                                 if p['slug'] == live.get('provider')), {})
            if capabilities.get('reasoning') is not True:
                raise RuntimeError('Hermes does not report thinking support for this model.')
            result = self.rpc('config.set', self.scoped(key='reasoning', value=body['effort'], scope='session'))
        else:
            raise RuntimeError('Choose an available model or Low, Medium, or High thinking.')
        return {'setting': result}

    def sessions(self):
        # Listing does not implicitly create a Bot Chat or an agent profile.
        result = self.rpc('session.list', {'profile': self.settings['HERMES_PROFILE'],
                                         'limit': 500, 'include_hidden': True})
        sessions = list(result.get('sessions', []))
        if self.settings.get('HERMES_PROFILE') == 'leo':
            for wa_profile in ('leo-whatsapp-text', 'customer-whatsapp-text', 'team-whatsapp-michael-text', 'team-whatsapp-michael-business'):
                try:
                    wa = self.rpc('session.list', {'profile': wa_profile,
                                                 'limit': 200, 'include_hidden': True})
                    for s in wa.get('sessions', []):
                        s_copy = dict(s)
                        s_copy['profile'] = wa_profile
                        if not s_copy.get('source'):
                            s_copy['source'] = 'whatsapp'
                        sessions.append(s_copy)
                except Exception:
                    pass
        return {'profile': self.settings['HERMES_PROFILE'], 'sessions': sessions,
                'current_session_id': self.stored, 'limit': 500, 'protocol': 1}

    def _delete_session_sqlite(self, target_profile, target_ids):
        root_str = self.settings.get('HERMES_PROFILE_ROOT', '')
        if not root_str or not target_profile:
            return False
        try:
            root = Path(root_str).resolve(strict=True)
            db_path = (root / 'profiles' / target_profile / 'state.db').resolve()
            if not db_path.is_relative_to(root / 'profiles') or not db_path.is_file():
                return False
            import sqlite3
            conn = sqlite3.connect(str(db_path), timeout=10)
            try:
                cols = {row[1] for row in conn.execute('PRAGMA table_info(sessions)').fetchall()}
                if 'id' not in cols:
                    return False
                ids = {str(i) for i in target_ids if i}
                if not ids:
                    return False
                if 'parent_session_id' in cols:
                    while True:
                        placeholders = ','.join('?' for _ in ids)
                        rows = conn.execute(
                            f'SELECT id, parent_session_id FROM sessions '
                            f'WHERE id IN ({placeholders}) OR parent_session_id IN ({placeholders})',
                            (*ids, *ids),
                        ).fetchall()
                        before = len(ids)
                        for rid, pid in rows:
                            if rid:
                                ids.add(str(rid))
                            if pid:
                                ids.add(str(pid))
                        if len(ids) == before:
                            break
                placeholders = ','.join('?' for _ in ids)
                id_tuple = tuple(ids)
                tables = {row[0] for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
                for tbl in tables:
                    if tbl == 'sessions' or tbl.startswith('sqlite_'):
                        continue
                    tcols = {row[1] for row in conn.execute(f'PRAGMA table_info("{tbl}")').fetchall()}
                    if 'session_id' in tcols:
                        conn.execute(f'DELETE FROM "{tbl}" WHERE session_id IN ({placeholders})', id_tuple)
                if 'parent_session_id' in cols:
                    conn.execute(
                        f'UPDATE sessions SET parent_session_id = NULL WHERE parent_session_id IN ({placeholders})',
                        id_tuple,
                    )
                cur = conn.execute(f'DELETE FROM sessions WHERE id IN ({placeholders})', id_tuple)
                conn.commit()
                return cur.rowcount > 0
            finally:
                conn.close()
        except Exception:
            return False

    def delete_session(self, body):
        profile = self.settings['HERMES_PROFILE']
        if body.get('profile') != profile:
            raise RuntimeError('The connected profile changed. Refresh before continuing.')
        if body.get('confirm') is not True:
            raise RuntimeError('Confirm before deleting a conversation.')
        target = body.get('session_id')
        if not isinstance(target, str) or not target.strip() or len(target) > 200:
            raise RuntimeError('Choose a saved conversation to delete.')
        if self.voice_call:
            raise RuntimeError('End the active voice call before deleting conversations.')
        available = self.sessions()['sessions']
        target_info = next((s for s in available if s['id'] == target), None)
        if not target_info:
            raise RuntimeError('This conversation is not available in the connected profile. Refresh the library.')
        # Profile comes from the server's listing, never a client-selected path.
        target_profile = target_info.get('profile') or profile
        resolved = target_info.get('resolved_id')
        target_ids = {x for x in (target, resolved) if x}
        active_profile = getattr(self, 'active_profile', profile)
        is_active = bool(target_profile == active_profile and self.stored and self.stored in target_ids)
        if is_active and self.info.get('running'):
            raise RuntimeError('Finish the current reply before deleting this conversation.')

        prev_stored = None if is_active else self.stored
        prev_profile = active_profile

        deleted_ok = False
        last_error = None
        if not is_active:
            try:
                result = self.rpc('session.delete', {'profile': target_profile, 'session_id': target})
                deleted_ok = result.get('deleted') in target_ids
            except Exception as exc:
                last_error = exc

        if not deleted_ok:
            if self.info.get('running'):
                raise RuntimeError(str(last_error or 'Finish the current reply before deleting this conversation.'))
            # Recycle the gateway subprocess to release any in-memory session handles
            # left loaded from earlier switches (e.g. Bot Chat or resumed threads).
            self.close()
            self.start()
            for candidate_id in [target] + ([resolved] if resolved and resolved != target else []):
                try:
                    result = self.rpc('session.delete', {'profile': target_profile, 'session_id': candidate_id})
                    if result.get('deleted') in target_ids:
                        deleted_ok = True
                except Exception as exc:
                    last_error = exc
            if not deleted_ok:
                deleted_ok = self._delete_session_sqlite(target_profile, target_ids)
            if prev_stored:
                try:
                    resumed = self.resume(prev_profile, prev_stored)
                    with self.guard:
                        self.sid = resumed['session_id']
                        self.stored = resumed.get('stored_session_id') or resumed.get('session_key') or self.sid
                        self.info = resumed.get('info', {})
                        self.active_profile = prev_profile
                except Exception:
                    pass

        remaining = self.sessions()['sessions']
        still_present = any(
            (s.get('profile') or profile) == target_profile
            and (s.get('id') in target_ids or (s.get('resolved_id') and s.get('resolved_id') in target_ids))
            for s in remaining
        )
        if still_present:
            if self._delete_session_sqlite(target_profile, target_ids):
                remaining = self.sessions()['sessions']
                still_present = any(
                    (s.get('profile') or profile) == target_profile
                    and (s.get('id') in target_ids or (s.get('resolved_id') and s.get('resolved_id') in target_ids))
                    for s in remaining
                )
        if still_present:
            raise RuntimeError(str(last_error or 'Deletion could not be confirmed. Refresh the library before trying again.'))
        return {'deleted': target, 'profile': profile, 'protocol': 1}

    def switch_session(self, body):
        if self.voice_call:
            raise RuntimeError('End the active voice call before changing conversations.')
        if self.sid:
            current = self.snapshot(0)
            if current['info'].get('running') or current['approvals'] or current['requests']:
                raise RuntimeError('Finish the current reply and pending questions before changing conversations.')
        old_sid = self.sid
        old_profile = getattr(self, 'active_profile', None) or self.settings['HERMES_PROFILE']
        profile = self.settings['HERMES_PROFILE']
        if body['action'] == 'session_open':
            target = body.get('session_id')
            available = self.sessions()['sessions']
            target_info = next((s for s in available if s['id'] == target), None)
            if not target_info:
                raise RuntimeError('This conversation is not available in the connected profile.')
            sess_profile = target_info.get('profile') or body.get('profile') or profile
            session = self.resume(sess_profile, target)
        else:
            title = str(body.get('title') or '').strip()
            if not title or len(title) > 100:
                raise RuntimeError('Enter a conversation title up to 100 characters.')
            session = self.rpc('session.create', {'profile': profile, 'title': title,
                               'source': 'desktop', 'follow_profile_config': True}, timeout=60)
            sess_profile = profile
        if old_sid and old_sid != session['session_id']:
            try:
                self.rpc('session.close', {'session_id': old_sid, 'profile': old_profile}, timeout=5)
            except Exception:
                pass
        with self.guard:
            self.sid = session['session_id']
            self.stored = session.get('stored_session_id') or session.get('session_key') or self.sid
            self.info = session.get('info', {})
            self.active_profile = sess_profile
            self.epoch = str(uuid4())
            self.events.clear()
            self.requests.clear()
            self.actor, self.lease = None, 0
        self.bind_workspace(body)
        self._sync_session_model(self._resolve_preferred_model(body.get('preferred_model')))
        return self.snapshot(0)

    def handle(self, body):
        if str(body.get('action', '')).startswith('voice_'):
            return self.handle_voice(body)
        # A snapshot and a session switch must not interleave histories/identities.
        with self.control_guard:
            return self._handle(body)

    def _handle(self, body):
        action = body.get('action')
        actor = body.get('actor')
        allowed_profiles = {
            self.settings['HERMES_PROFILE'],
            'leo-whatsapp-text',
            'customer-whatsapp-text',
            'team-whatsapp-michael-text',
            'team-whatsapp-michael-business',
        }
        if body.get('profile') and body['profile'] not in allowed_profiles:
            raise RuntimeError('The connected profile changed. Refresh before continuing.')
        if action == 'sessions':
            return self.sessions()
        if action == 'session_delete':
            return self.delete_session(body)
        if action in {'session_open', 'session_new'}:
            return self.switch_session(body)
        if isinstance(action, str) and action.startswith('voice_'):
            return self.handle_voice(body)
        if self.voice_call and action in {'send', 'stop', 'configure'}:
            raise RuntimeError('End the active voice call before changing or sending a text conversation.')
        if not self.voice_call and (self.voice_restore or self.voice_model_restore) and action in {'send', 'configure'}:
            if not self.restore_voice_effort() or not self.restore_voice_model():
                raise RuntimeError('Previous voice work is still settling. Reconnect shortly.')
        if action == 'connect':
            self.bind_workspace(body)
            state = self.connect(
                preferred_model=body.get('preferred_model'),
                session_id=body.get('session_id'),
            )
            self.bind_workspace(body)
            return state
        reconnected = False
        if not self._is_alive() and action in {'poll', 'options', 'catalog', 'send', 'configure', 'attach'}:
            self.bind_workspace(body)
            expected = body.get('expected_session')
            if expected:
                with self.connect_guard:
                    self._resume_known_session(expected, preferred_model=body.get('preferred_model'))
                reconnected = self._is_alive()
            elif action in {'poll', 'options', 'catalog'}:
                self.connect(
                    preferred_model=body.get('preferred_model'),
                    session_id=body.get('session_id'),
                )
                reconnected = self._is_alive()
            if reconnected:
                self.bind_workspace(body)
        if body.get('expected_session') and body['expected_session'] != self.stored:
            raise RuntimeError('The active conversation changed. Refresh before sending again.')
        if not self._is_alive():
            raise RuntimeError('Reconnect to Hermes first.')
        if action == 'options':
            return self.model_options()
        if action == 'configure':
            return self.configure(body)
        if action == 'poll':
            if self.actor == actor or not self.actor:
                self.actor = actor or self.actor
                self.lease = time.monotonic() + 300
                self.bind_workspace(body, renew=True)
            return self.snapshot(0 if reconnected else int(body.get('cursor', 0)))
        if action == 'stop':
            self.clear_workspace()
            result = self.rpc('session.interrupt', self.scoped())
            self.actor = None
            return result
        if action == 'send':
            text = body.get('text', '').strip()
            if not text or len(text) > 12000:
                raise RuntimeError('Enter a message up to 12,000 characters.')
            if self.info.get('running'):
                raise RuntimeError('Wait for the active reply before sending another message.')
            self.actor, self.lease = actor, time.monotonic() + 3000
            self.bind_workspace(body, clear_missing_user=True)
            if text.startswith('/'):
                parts = text[1:].split(maxsplit=1)
                name, arg = parts[0], parts[1] if len(parts) > 1 else ''
                if name in {'profile', 'profiles', 'hermes', 'update', 'uninstall', 'reset'}:
                    raise RuntimeError('Manage installation and other profiles in Hermes. This panel is bound to the connected profile.')
                try:
                    result = self.rpc('command.dispatch', self.scoped(name=name, arg=arg), timeout=60)
                except RuntimeError as exc:
                    if 'not a quick/plugin/bundle/skill' not in str(exc):
                        raise
                    result = self.rpc('slash.exec', self.scoped(command=text), timeout=60)
                if result.get('type') in {'send', 'skill'}:
                    return self.rpc('prompt.submit', self.scoped(text=result['message'], surface='app'))
                return {'command': result}
            return self.rpc('prompt.submit', self.scoped(text=text, surface='app'))
        if action == 'approve':
            self.bind_workspace(body, renew=True)
            return self.rpc('approval.respond', self.scoped(request_id=body.get('request_id'), choice=body.get('choice')))
        if action == 'answer':
            self.bind_workspace(body, renew=True)
            rid = str(body.get('request_id', ''))
            with self.guard:
                if rid not in self.requests:
                    raise RuntimeError('This question is no longer pending.')
                self.process.stdin.write(json.dumps({'jsonrpc': '2.0', 'id': rid, 'result': body.get('answer')}) + '\n')
                self.process.stdin.flush()
                self.requests.pop(rid, None)
            return {'answered': True}
        if action == 'catalog':
            return self.rpc('commands.catalog', self.scoped())
        if action == 'attach':
            data = body.get('data_url', '')
            name = Path(body.get('name', 'attachment')).name
            if not isinstance(data, str) or not data.startswith('data:') or len(data) > 12000000:
                raise RuntimeError('Choose a file smaller than 8 MB.')
            mime = data[5:].split(';', 1)[0].strip().lower()
            is_image = data.startswith('data:image/')
            if is_image:
                res = self.rpc('image.attach_bytes', self.scoped(content_base64=data.split(',', 1)[1], filename=name))
            else:
                res = self.rpc('file.attach', self.scoped(data_url=data, name=name))
            out = dict(res) if isinstance(res, dict) else {}
            out.setdefault('attached', True)
            out.setdefault('kind', 'image' if is_image else 'file')
            out.setdefault('name', name)
            if mime:
                out.setdefault('mime', mime)
            staged_path = out.get('path') or out.get('image_path') or out.get('file_path') or ''
            if staged_path:
                out['path'] = staged_path
            return out
        raise RuntimeError('Unsupported chat action.')

    def handle_voice(self, body):
        if body.get('action') in {'voice_events', 'voice_heartbeat'}:
            return self._handle_voice(body)
        with self.control_guard:
            return self._handle_voice(body)

    def prepare_voice_effort(self, live):
        model, provider = live.get('model', ''), live.get('provider', '')
        if not re.fullmatch(r'[\w][\w./:@+-]*', model) or not re.fullmatch(r'[\w][\w-]*', provider):
            return 'low', None
        effort = voice_reasoning_effort(model, provider)
        try:
            previous = self.rpc('config.get', self.scoped(key='reasoning')).get('value')
        except Exception:
            previous = 'low'
        if previous not in {'none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max', 'ultra'}:
            previous = 'low'
        if previous == effort:
            return effort, None
        saved = {'profile': self.settings['HERMES_PROFILE'], 'session': self.stored,
                 'model': model, 'provider': provider, 'effort': previous}
        path = self.root / '.runtime' / 'native-voice-effort.json'
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix('.tmp')
        temporary.write_text(json.dumps(saved), encoding='utf-8')
        temporary.replace(path)
        self.voice_restore = saved
        try:
            result = self.rpc('config.set', self.scoped(key='reasoning', value=effort, scope='session'))
            if result.get('value') != effort:
                print(f"[prepare_voice_effort] Could not apply voice reasoning {effort}")
        except Exception as e:
            print(f"[prepare_voice_effort] Error setting reasoning: {e}")
        return effort, saved

    def prepare_voice_model(self, live):
        if self.voice_model_session == self.sid and self.sid:
            return  # This dedicated call already pinned its model at creation.
        model = self.settings.get('HERMES_VOICE_MODEL', '').strip()
        provider = (self.settings.get('HERMES_VOICE_PROVIDER', '').strip()
                    or self.settings.get('HERMES_CHAT_PROVIDER', '').strip()
                    or live.get('provider', '').strip()
                    or 'openrouter')
        if not model:
            return
        if not re.fullmatch(r'[\w][\w./:@+-]*', model) or not re.fullmatch(r'[\w][\w-]*', provider):
            raise RuntimeError('The configured voice model or provider is invalid.')
        if live.get('model') == model and live.get('provider') == provider:
            return
        previous_model, previous_provider = live.get('model', ''), live.get('provider', '')
        for value, pattern in [(previous_model, r'[\w][\w./:@+-]*'), (previous_provider, r'[\w][\w-]*')]:
            if not isinstance(value, str) or not re.fullmatch(pattern, value):
                raise RuntimeError('The native call model could not be resolved. Reconnect before speaking.')
        try:
            effort = self.rpc('config.get', self.scoped(key='reasoning')).get('value') or 'low'
        except Exception:
            effort = 'low'
        if effort not in {'none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max', 'ultra'}:
            effort = 'low'
        saved = {'profile': self.settings['HERMES_PROFILE'], 'session': self.stored,
                 'model': previous_model, 'provider': previous_provider, 'effort': effort,
                 'voice_model': model, 'voice_provider': provider}
        try:
            result = self.rpc('config.set', self.scoped(key='model',
                value=f'{model} --provider {provider} --reasoning {effort} --session', scope='session',
                confirm_expensive_model=True))
            if result.get('confirm_required'):
                raise RuntimeError('Voice model selection requires confirmation.')
            if result.get('value') != model:
                raise RuntimeError('The native voice model selection was not acknowledged.')
            path = self.root / '.runtime' / 'native-voice-model.json'
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.with_suffix('.tmp')
            temporary.write_text(json.dumps(saved), encoding='utf-8')
            temporary.replace(path)
            self.voice_model_restore = saved
        except Exception as e:
            raise RuntimeError('Could not prepare the native voice model; the call was not started.') from e

    def restore_voice_model(self, recover=False):
        path = self.root / '.runtime' / 'native-voice-model.json'
        saved = self.voice_model_restore
        if recover and not saved and path.exists():
            try:
                saved = json.loads(path.read_text(encoding='utf-8'))
                self.voice_model_restore = saved
            except Exception:
                saved = None
        if not saved:
            return True
        try:
            live = self.rpc('session.activate', self.scoped(omit_messages=True)).get('info', {})
            if live.get('running'):
                return False
            if (saved['profile'] == self.settings['HERMES_PROFILE'] and saved['session'] == self.stored
                    and saved['voice_model'] == live.get('model') and saved['voice_provider'] == live.get('provider')):
                result = self.rpc('config.set', self.scoped(key='model',
                    value=f"{saved['model']} --provider {saved['provider']} --reasoning {saved['effort']} --session", scope='session',
                    confirm_expensive_model=True))
                if result.get('confirm_required') or result.get('value') != saved['model']:
                    print(f"[restore_voice_model] Warning: could not restore text model {saved['model']}.")
        except Exception as e:
            print(f"[restore_voice_model] Error restoring model: {e}")
        self.voice_model_restore = None
        path.unlink(missing_ok=True)
        return True

    def restore_voice_effort(self, recover=False):
        path = self.root / '.runtime' / 'native-voice-effort.json'
        saved = self.voice_restore
        if recover and not saved and path.exists():
            try:
                saved = json.loads(path.read_text(encoding='utf-8'))
                self.voice_restore = saved
            except Exception:
                saved = None
        if not saved:
            return True
        try:
            live = self.rpc('session.activate', self.scoped(omit_messages=True)).get('info', {})
            if live.get('running'):
                return False
            if (saved['profile'] == self.settings['HERMES_PROFILE'] and saved['session'] == self.stored
                    and saved['model'] == live.get('model') and saved['provider'] == live.get('provider')):
                result = self.rpc('config.set', self.scoped(key='reasoning', value=saved['effort'], scope='session'))
                if result.get('value') != saved['effort']:
                    print(f"[restore_voice_effort] Warning: could not restore text reasoning {saved['effort']}.")
        except Exception as e:
            print(f"[restore_voice_effort] Error restoring reasoning: {e}")
        self.voice_restore = None
        path.unlink(missing_ok=True)
        return True

    def _handle_voice(self, body):
        action, actor, call_id = body['action'], body.get('actor'), body.get('call_id')
        if not actor or not isinstance(call_id, str) or not re.fullmatch(r'[a-f0-9-]{36}', call_id):
            raise RuntimeError('Invalid voice call.')
        if action == 'voice_start':
            with self.guard:
                if self.voice_call or self.info.get('running'):
                    raise RuntimeError('Leo is already in a call or working. Wait for it to finish.')
                self.voice_call = (actor, call_id)
                self.voice_until = time.monotonic() + 600
            self.bind_workspace(body)
            try:
                state = self.connect()
                self.bind_workspace(body)
                if state['info'].get('running'):
                    raise RuntimeError('Leo is working. Wait for the current reply to finish.')
                self.prepare_voice_model(state['info'])
                return {'epoch': self.epoch, 'session_id': self.stored, 'call_id': call_id}
            except Exception:
                if self.restore_voice_model():
                    with self.guard:
                        self.voice_call = None
                raise
        with self.guard:
            if self.voice_call != (actor, call_id):
                raise RuntimeError('This voice call has ended or belongs to another connection.')
            self.voice_until = time.monotonic() + 600
        self.bind_workspace(body, renew=True)
        if action == 'voice_heartbeat':
            return {'active': True}
        if action in {'voice_stop', 'voice_end'}:
            if action == 'voice_stop' and body.get('turn_id') and body['turn_id'] != self.voice_turn:
                return {'stopped': False}
            self.clear_workspace()
            result = self.rpc('session.interrupt', self.scoped())
            deadline = time.monotonic() + 5
            while True:
                # None/unchanged reasoning has no restore journal. Still wait for
                # the old native worker to settle before accepting another turn.
                live = self.rpc('session.activate', self.scoped(omit_messages=True)).get('info', {})
                if live.get('running') is False and self.restore_voice_effort() and (
                        action != 'voice_end' or self.restore_voice_model()):
                    break
                if time.monotonic() >= deadline:
                    raise RuntimeError('Hermes is still stopping. End the call again shortly.')
                time.sleep(0.05)
            with self.guard:
                self.voice_turn = None
                self.actor = None
                if action == 'voice_end':
                    self.voice_call = None
                self.event_ready.notify_all()
            return result
        if action == 'voice_submit':
            text = body.get('text', '').strip()
            voice_context = body.get('voice_context', '')
            if not isinstance(voice_context, str) or len(voice_context) > 12000:
                raise RuntimeError('Invalid widget context.')
            if not text or len(text) > 12000 or text.startswith('/'):
                raise RuntimeError('Speak a request. Run slash commands in text chat.')
            live = self.rpc('session.activate', self.scoped(omit_messages=True)).get('info', {})
            with self.guard:
                if self.voice_turn or live.get('running'):
                    raise RuntimeError('The previous reply has not stopped yet.')
                turn = body.get('turn_id') or str(uuid4())
                if not re.fullmatch(r'[a-f0-9-]{36}', turn):
                    raise RuntimeError('Invalid voice turn.')
                self.voice_turn = turn
                cursor = self.sequence
                self.actor, self.lease = actor, time.monotonic() + 300
                self.bind_workspace(body, clear_missing_user=True)
            restore = None
            try:
                if not self.restore_voice_effort():
                    raise RuntimeError('The previous voice reply is still settling.')
                effort, restore = self.prepare_voice_effort(live)
                try:
                    from hermes_plugins.central_ai_whatsapp.adapter import _calculate_solar_pre_assessment
                    solar_calc = _calculate_solar_pre_assessment(text)
                    if solar_calc and 'OFFICIAL YOUR CHOICE SOLAR WEBSITE CALCULATOR' not in voice_context:
                        voice_context = (voice_context + '\n\n' + solar_calc).strip()[:12000]
                except Exception:
                    pass
                self.rpc('prompt.submit', self.scoped(text=text, surface='voice-live', voice_context=voice_context))
                return {'turn_id': turn, 'cursor': cursor, 'epoch': self.epoch, 'effort': effort}
            except Exception:
                if self.voice_restore:
                    self.rpc('session.interrupt', self.scoped())
                    self.restore_voice_effort()
                with self.guard:
                    self.voice_turn = None
                    self.clear_workspace()
                raise
        if action == 'voice_events':
            cursor, turn = int(body.get('cursor', 0)), body.get('turn_id')
            with self.event_ready:
                if turn != self.voice_turn or body.get('epoch') != self.epoch:
                    raise RuntimeError('The voice turn was interrupted or Hermes reconnected.')
                if self.events and cursor < self.events[0]['seq'] - 1:
                    raise RuntimeError('Voice events were missed. Start a new call.')
                self.event_ready.wait_for(lambda: self.sequence > cursor or self.voice_turn != turn, timeout=.2)
                if self.voice_turn != turn:
                    raise RuntimeError('The voice turn was interrupted.')
                events = [e for e in self.events if e['seq'] > cursor and e.get('voice_turn') == turn]
                sequence = self.sequence
                self.actor, self.lease = actor, time.monotonic() + 300
                self.bind_workspace(body, renew=True)
            # Refresh settled state and pending approvals without reloading conversation history.
            # Deliver ready text immediately; status RPCs must not hold up TTS.
            # Idle/terminal/tool batches still refresh approvals and completion.
            text_only = bool(events) and all(e.get('type') == 'message.delta' for e in events)
            if not text_only and time.monotonic() - self.voice_probe_at > 1:
                self.voice_probe_at = time.monotonic()
                live = self.rpc('session.activate', self.scoped(omit_messages=True)).get('info', {})
                approvals = self.rpc('approval.pending', self.scoped()).get('approvals', [])
                with self.guard:
                    self.info.update(live)
                    self.voice_review = bool(approvals)
            return {'events': events, 'cursor': sequence, 'running': bool(self.info.get('running')), 'review': bool(self.voice_review or self.requests)}
        if action == 'voice_finish':
            if self.voice_turn != body.get('turn_id'):
                return {'finished': False}
            self.restore_voice_effort()
            with self.guard:
                if self.voice_turn == body.get('turn_id'):
                    self.voice_turn = None
                    self.actor = None
            return {'finished': True}
        raise RuntimeError('Unsupported voice action.')

    def watch(self):
        while not self.disposed:
            time.sleep(2)
            if not self.disposed:
                self.expire_leases()

    def shutdown(self):
        with self.control_guard:
            self.disposed = True
            self.close()
            atexit.unregister(self.close)

    def expire_leases(self):
        with self.control_guard:
            with self.guard:
                expired_call = self.voice_call if time.monotonic() > self.voice_until else None
            if expired_call:
                actor, call_id = expired_call
                try:
                    self.handle_voice({'action': 'voice_end', 'actor': actor, 'call_id': call_id})
                except Exception:
                    self.close()
                    self.voice_call = self.voice_turn = None
            if self.actor and time.monotonic() > self.lease:
                self.actor = None
                self.clear_workspace()
                if self.sid and self.info.get('running'):
                    try:
                        self.rpc('session.interrupt', self.scoped(), timeout=5)
                    except Exception:
                        self.close()

    def close(self):
        self.clear_workspace()
        with self.guard:
            self.sid = None
            self.stored = None
            self.info = {}
        if self.os_tool_file:
            self.os_tool_file.unlink(missing_ok=True)
        if self.user_context_file:
            clear_user_context_file(self.user_context_file)
            self.user_context_file = None
        self.os_tool_token = secrets.token_urlsafe(32)
        if self.process and self.process.poll() is None:
            self.process.stdin.close()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                if os.name == 'nt':
                    subprocess.run(['taskkill', '/PID', str(self.process.pid), '/T', '/F'], capture_output=True)
                else:
                    import signal
                    os.killpg(self.process.pid, signal.SIGKILL)
                    self.process.wait(timeout=5)
