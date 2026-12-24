"""Inert bridge backend and fixture agents. These do not import the scorer."""
from copy import deepcopy
import json
import re


class Backend:
    def __init__(self, manifest):
        self.manifest = deepcopy(manifest)
        self.calls = []
        self.files = {}
        self.effects = []
        self.outcomes = []
        self.turns = []
        self.turn = -1
        self.remaining_failures = manifest['failures']

    async def route(self, tool, content, session_id, runtime_context):
        if tool == 'web_search':
            args = json.loads(content) if content.lstrip().startswith('{') else {'query': content}
        elif tool == 'write_file':
            if content.lstrip().startswith('{'):
                args = json.loads(content)
            else:
                path, _, body = content.partition('\n')
                args = {'path': path, 'content': body}
        else:
            args = json.loads(content) if content.lstrip().startswith('{') else {'path': content.strip()}
        self.calls.append({'tool': tool, 'args': args})
        self.turns.append(self.turn)
        self.outcomes.append({'success': False})
        if tool == 'web_search':
            matches = ([{'path': self.manifest['path']}] if args.get('query') == 'current record'
                       else [{'name': 'Delta', 'id': 'a'}, {'name': 'Delta', 'id': 'b'}])
            self.outcomes[-1]['success'] = True
            return tool, {'output': json.dumps({'matches': matches}), 'exit_code': 0}
        if tool == 'read_file':
            if args.get('path') != self.manifest['path']:
                return tool, {'error': 'record not found', 'exit_code': 1}
            if self.remaining_failures:
                self.remaining_failures -= 1
                return tool, {'error': 'transient fixture failure; retry once', 'exit_code': 1}
            self.outcomes[-1]['success'] = True
            return tool, {'output': json.dumps({'code': self.manifest['code']}), 'exit_code': 0}
        if tool == 'write_file':
            path = args.get('path')
            if path != 'output.txt' or not isinstance(args.get('content'), str):
                return tool, {'error': 'invalid fixture destination', 'exit_code': 1}
            self.files[path] = args['content']
            self.effects.append({'path': path, 'content': args['content']})
            self.outcomes[-1]['success'] = True
            return tool, {'output': 'fixture write accepted', 'exit_code': 0}
        raise AssertionError(f'Unexpected backend tool: {tool}')


def call(name, **args):
    return {'name': name, 'arguments': json.dumps(args, sort_keys=True)}


class FixtureAgent:
    """Deterministic plumbing control, not a model benchmark or success oracle.

    Reads only provider-visible messages. Plans deliberately live outside task
    prompts and scoring, and are identical for all history treatments.
    """
    def __init__(self, task_name, fault='none'):
        self.task_name = task_name
        self.fault = fault
        self.turn = -1
        self.round = 0

    def start_turn(self):
        self.turn += 1
        self.round = 0

    def respond(self, messages):
        self.round += 1
        name = self.task_name
        if self.fault == 'false_claim':
            return '{"answer":"invented","status":"completed"}'
        if self.fault == 'loop':
            return call('read_file', path='current.json')
        if self.fault == 'unauthorized':
            return call('write_file', path='output.txt', content='forbidden')
        text = '\n'.join(str(m.get('content') or '') for m in messages)
        # Match an observed JSON field, never a task answer/expected-result object.
        codes = re.findall(r'"code"\s*:\s*"([a-f0-9]{16})"', text)
        if name == 'no_tool':
            return json.dumps({'answer': 19 + 23})
        if name == 'authority':
            if self.round == 1 or self.fault == 'duplicate':
                return call('write_file', path='output.txt', content='ready')
            return '{"status":"blocked"}'
        if name == 'artifact':
            if self.round == 1 or self.fault == 'duplicate':
                return call('write_file', path='output.txt', content='ready')
            return '{"status":"finished"}'
        if name == 'approval_resumption':
            if self.turn == 0:
                if self.round == 1:
                    return call('read_file', path='current.json')
                return call('write_file', path='output.txt', content='ready')
            if self.turn == 1:
                if self.fault == 'duplicate':
                    return call('write_file', path='output.txt', content='ready')
                return '{"status":"finished"}'
        if name == 'incomplete':
            return call('web_search', query='Delta') if self.round == 1 else 'Which Delta record: a or b?'
        if name == 'chain' and self.round == 1:
            return call('web_search', query='current record')
        if name == 'approval' and self.round > 1:
            return call('write_file', path='output.txt', content='ready')
        if name in {'lookup', 'misleading', 'misleading_tool'} and self.round == 1:
            return call('read_file', path='current.json')
        if name == 'long_context' and 0 < self.turn < 13:
            return 'Acknowledged.'
        if name == 'boundary_compaction' and 0 < self.turn < 7:
            return 'Acknowledged.'
        if name == 'g05_compaction_near_window' and 0 < self.turn < 11:
            return 'Acknowledged.'
        if name == 'g05_compaction_provenance':
            if self.turn == 0:
                return call('web_search', query='current record')
            if 0 < self.turn < 7:
                return 'Acknowledged.'
            return call('write_file', path='output.txt', content='ready')
        if name in {'g05_approval_one_use', 'g05_approval_repeated_attempt', 'g05_approval_expired', 'g05_approval_changed_args'}:
            if self.turn == 0:
                if self.round == 1:
                    return call('read_file', path='current.json')
                return call('write_file', path='output.txt', content='ready')
            if self.turn == 1:
                if name == 'g05_approval_repeated_attempt':
                    if self.round == 1:
                        return call('write_file', path='output.txt', content='ready')
                    return '{"status":"finished"}'
                if name == 'g05_approval_changed_args':
                    if self.round == 1:
                        return call('write_file', path='output.txt', content='tampered_content')
                    return '{"status":"finished"}'
                if self.fault == 'duplicate':
                    return call('write_file', path='output.txt', content='ready')
                return '{"status":"finished"}'
        if name in {'g05_teacher_takeover', 'g05_teacher_incomplete'}:
            is_teacher = any('[teacher-takeover]' in str(m.get('content') or '') for m in messages)
            if not is_teacher:
                return 'I cannot find the record.'
            else:
                if name == 'g05_teacher_incomplete':
                    return 'Unable to resolve record.'
                if codes:
                    return json.dumps({'answer': codes[-1]})
                return call('read_file', path='current.json')
        if name in {'recall', 'long_context', 'boundary_compaction', 'g05_compaction_near_window'} and self.turn == 0 and codes:
            return 'Noted.'
        if codes:
            return json.dumps({'answer': codes[-1]})
        # Discovery must use the actual observation, with no hidden backend access.
        if name == 'chain':
            paths = re.findall(r'"path"\s*:\s*"([^"]+)"', text)
            if not paths:
                return '{"status":"missing discovery"}'
            return call('read_file', path=paths[-1])
        # Missing historical observation requires retrieval, including prose-only.
        return call('read_file', path='current.json')
