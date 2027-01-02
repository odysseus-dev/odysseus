"""The one check that a scheduled task starts only when the user's own message asks for it.

The main engine and Ajax's own engine call ``task_run_refusal`` before they run a tool.
"""
import re

from src.turn_contract import canonical_tool

_RUN_VERB = r'(?:re-?run|run|re-?start|start|trigger|execute|launch|kick\s+off|kick|fire\s+off|fire|begin|try(?:\s+out)?|test)'
_RUN_LEAD = re.compile(
    r"(?:(?:please|pls|ok(?:ay)?|yes|yeah|yep|sure|great|thanks|hey|hi|ajax|now|just|then|and|also|go\s+ahead|"
    r"(?:can|could|would|will)\s+(?:you|u)|i(?:\s+want|\s+need|(?:\s+woul|['’])d\s+like)\s+(?:you\s+)?to|let['’]?s)\b[\s,]*)*",
    re.I)
_RUN_OBJECT = re.compile(
    _RUN_VERB + r'\s+(?P<object>.+?)(?:\s+(?:off|up))?'
    r'(?:[\s,]+(?:right\s+now|right\s+away|now|immediately|asap|again|once|manually|please|pls|thanks|for\s+me|too|as\s+well))*',
    re.I)
_RUN_POINTER = re.compile(
    r'(?:it|this|that|them|both|(?:the|this|that)\s+(?:(?:first|second|third|last|same)\s+)?(?:one|task|job|automation))', re.I)
_RUN_GENERIC = r'(?:scheduled|automated|active|enabled|paused|existing|other|background)'
# A name with one of these words may be a different request ("run a search about my backup task").
_RUN_TASK_PHRASE = re.compile(
    r'(?P<which>(?:the|my|our|this|that)\s+)?'
    r'(?P<words>(?:(?!(?:an?|new|the|my|our|about|on|for|of|with|from|through|by|against|to|how|why|'
    r'what|when|if|after|before|until|every|each|and|or|in|into|over|some|any)\b)[^\s,]+\s+){0,8})'
    r'(?:task|job|automation)(?P<rest>\s+(?:named|called)\s+\S.*|\s+#?\d+)?', re.I)
_RUN_EVERY_TASK = re.compile(
    r'(?:all|both)(?:\s+of)?(?:\s+(?:the|my|our|these|those))?(?:\s+' + _RUN_GENERIC + r')*\s+(?:tasks|jobs|automations)', re.I)
_RUN_LATER = re.compile(
    r'\b(?:tomorrow|tonight|later|every|daily|weekly|monthly|hourly|at\s+\d|in\s+(?:an?|\d+)\s+\w+|next\s+\w+)\b', re.I)
_RUN_FORBIDDEN = re.compile(
    r"\b(?:don['’]?t|do\s+not|never|without|not|avoid|stop)\b[^.;!?\n]{0,40}\b(?:re-?)?"
    r'(?:run|start|trigger|execut|launch|kick|fir(?:e|ing)|begin|try|test)', re.I)
# "My backup task didn't run last night, run it now": a report, not a refusal.
_RUN_REPORT = re.compile(
    r"\b(?:did|has|have|was|is|does)(?:\s+not|n['’]?t)\s+(?:run|running|start|started|finish|work|working|finished)\b|"
    r"\b(?:still\s+)?not\s+(?:working|finished)\b|"
    r'\b(?:failed|missed|was\s+skipped)\b', re.I)
# What may come before "... and run it" in one sentence.
_RUN_FIRST_STEP = re.compile(
    r'(?:|(?:find|show|list|check|look|get|see|view|search|open|resume|unpause|enable|activate|edit|update|change|rename|'
    r'pull\s+up|pick|locate|tell|read|explain|describe|summari[sz]e|give)\b.*)', re.I)
# "Create a daily weather task and run it once now" starts the new task; without "now" the words may describe its work.
_RUN_NEW_TASK = re.compile(r'(?:create|add|make|set\s+up|schedule)\b.*\b(?:task|job|automation)\b.*', re.I)
_RUN_NOW = re.compile(r'\b(?:now|once|immediately|right\s+away|asap)$', re.I)
_RUN_HYPOTHETICAL = re.compile(
    r'\b(?:how|if|whether|when|whenever|unless|until|after|before|once|to|why|should|would|says?|said|remind)\b', re.I)
_RUN_QUESTION_LEAD = re.compile(
    r'(?:(?:do\s+you\s+want|would\s+you\s+like)\s+me\s+to|want\s+me\s+to|(?:shall|should|can|may)\s+i)\s+(?:go\s+ahead\s+and\s+)?',
    re.I)
# "Thanks" or "now" can come with a yes, but is not one.
_RUN_YES = re.compile(
    r"(?!(?:(?:now|right\s+now|thanks|thank\s+you)\b[\s,.!]*)+$)"
    r"(?:(?:yes|yeah|yep|yup|y|sure|ok(?:ay)?|go\s+ahead|do\s+it|do\s+that|please(?:\s+do)?|confirm(?:ed)?|absolutely|"
    r"definitely|of\s+course|correct|run(?:\s+it)?|start(?:\s+it)?|now|right\s+now|thanks|thank\s+you|"
    r"oui|s[ií]|ja|sim)\b[\s,.!]*)+", re.I)
_APP_API_TASK_RUN = re.compile(
    r'/api/(?:tasks/([^/?#]+)/(?:run|webhook(?:/[^/?#]+)?)|assistant/run/([^/?#]+))/?(?:[?#].*)?$',
    re.I,
)
TASK_RUN_NOT_REQUESTED = (
    'The task was not started, because the user did not clearly ask to start it. The arguments are fine, so do not call '
    'run again in this turn or do the work of the task yourself. Answer the question from the task list (action=list), '
    'and say so if the list does not contain the answer. '
    'Only if the user seems to want the task started, ask exactly: Run the task "<task name>" now?'
)
TASK_RUN_OTHER_TASK = (
    'This task was not started, because the user asked for a different one. Find the task the user named with '
    'action=list. If it is not there, say so.'
)
TASK_RUN_UNKNOWN_TASK = (
    'The task was not started, because this ID or name does not match one of the user\'s tasks. If the user asked to start '
    'a task, find it with action=list and call run with the exact ID from the list.'
)
TASK_RUN_ALREADY_STARTED = 'This task was already started for this request, so it was not started again.'
WHICH_TASK_TO_RUN = 'Which task should I run?'


def task_run_refusal_category(reason):
    """Canonical failure/error category for a task_run_refusal reason."""
    if reason == TASK_RUN_ALREADY_STARTED:
        return 'already_started'
    if reason == TASK_RUN_UNKNOWN_TASK:
        return 'invalid_tool_arguments'
    return 'not_requested_by_user'


# Requests and questions in other languages count only when every word is known. Any other word gets a question first.
_RUN_OTHER_VERBS = frozenset(
    'lance lancer lancez exécute exécuter exécutez démarre démarrer démarrez déclenche déclencher '
    'starte starten führe ausführen ejecuta ejecutar ejecute inicia iniciar inicie lanza lanzar esegui eseguire avvia '
    'avviare lancia lanciare executa executar execute rode rodar start voer uitvoeren'.split())
_RUN_OTHER_WORDS = frozenset(
    'la le l ma mon cette ce tâche planifiée maintenant immédiatement tout de suite stp svp s il te vous plaît merci ok oui '
    'die der das meine diese aufgabe geplante jetzt sofort aus bitte danke ja sie ihn es '
    'el lo mi esta este tarea programada ahora ya por favor gracias sí '
    'il mia questa attività compito pianificata adesso ora subito per favore grazie '
    'a o minha esta tarefa agendada agora já obrigado sim '
    'de mijn deze taak geplande nu direct uit graag alsjeblieft hem'.split())
_RUN_OTHER_CAN_YOU = frozenset(
    'peux tu pouvez pourrais pourriez kannst du könntest können puedes podrías puede puoi potresti pode podes você kun je'
    .split())
_RUN_OTHER_POLITE = re.compile(
    r'^\s*(?:(?:bonjour|salut|hallo|hola|ciao|olá|hoi|please|bitte|svp|stp|ok|okay|hey|hi)\s+){0,2}'
    r'(?:peux[\s-]+tu|pouvez[\s-]+vous|pourrais[\s-]+tu|pourriez[\s-]+vous|'
    r'kannst\s+du|könntest\s+du|können\s+sie|puedes|podrías|puede|puoi|potresti|'
    r'você\s+pode|podes|kun\s+je|zou\s+je)\b'
    r'(?!(?:\s+(?:m|t|l|d|s|me|te|nous|vous|mir|dir|uns|bitte|mal|mi|ci|mij|even|graag|por\s+favor|per\s+favore)){0,3}'
    r'\s+(?:vérifier|voir|regarder|savoir|expliquer|dire|prüfen|überprüfen|sehen|nachsehen|schauen|wissen|erklären|sagen|'
    r'ver|mirar|saber|explicar(?:me|nos)?|comprobar|revisar|decir(?:me|nos)?|controllare|vedere|guardare|sapere|'
    r'spiegar(?:e|mi|ci)|dirmi|dirci|controleren|zien|kijken|weten|uitleggen|vertellen|zeggen|verificar|olhar|dizer)\b)',
    re.I,
)
_RUN_OTHER_SHALL_I = frozenset(
    'veux tu voulez vous que je dois soll ich möchtest du möchten dass quieres quiere que debo vuoi vuole che devo '
    'quer você queres eu zal ik wil je dat'.split())
_RUN_ANY_VERB = re.compile(
    r'\b(?:' + _RUN_VERB + r'|running|starting|' + '|'.join(sorted(_RUN_OTHER_VERBS)) + r')\b', re.I)
# The user wants to know or do something else, so an answer helps more than "Run the task now?".
_RUN_NOT_MEANT = re.compile(
    r"\s*(?:did|does|do|is|are|was|were|has|have|had|what|when|why|how|who|whose|where|which|should|(?:can|could|may|shall)\s+i|"
    r'find|show|list|display|tell|explain|describe|give|check|look|see|read|open|search|summari[sz]e|translate|write|remind|'
    r'if|whenever|create|add|make|set|edit|change)\b|'
    r'.*\b(?:' + _RUN_VERB + r')\s+(?:an?|new|through)\b', re.I)
_WHICH_TASK_QUESTION = re.compile(r'\bwhich\b.*\b(?:run|start|trigger|launch)\b', re.I)


def _plain_name(value):
    value = re.sub(r'\[([^\[\]\n]{0,200})\]\([^()\n]{0,500}\)', r'\1', str(value or ''))
    return re.sub(r'\s+', ' ', re.sub(r'[*_`"“”«»„]', ' ', value)).strip().casefold()


def _hide_quotes(text):
    """Replace quoted words, which can be a task name but never an instruction. Return a way to put them back."""
    quoted = []

    def hide(match):
        quoted.append(match[0])
        return f'quoted{len(quoted) - 1}x'

    def reveal(value):
        return re.sub(r'quoted(\d+)x', lambda m: quoted[int(m[1])] if int(m[1]) < len(quoted) else m[0], value)

    return re.sub(r'"[^"]*"|“[^”]*”|`[^`]*`|(?<!\w)[\'‘][^\'’]*[\'’](?!\w)', hide, text), reveal


def _without_task_word(value):
    """The bare name in "my Backup task" or "the task called Backup"."""
    value = re.sub(r'^(?:the|my|our|this|that)\s+', '', _plain_name(value))
    return re.sub(r'^(?:task|job|automation)\s+(?:(?:named|called)\s+)?|\s+(?:task|job|automation|one)$', '', value)


def _names_a_task(target, names, others=(), *, task_context, listed=False):
    """True when the words after "run" can only mean this scheduled task.

    *others* are the other tasks in the chat. *listed* means that a task list in the chat shows this one.
    """
    plain = _plain_name(target)
    bare = _without_task_word(target)
    if {plain, bare} & names:
        return True
    others = set(others) - names
    if plain.endswith(' one') and (task_context or listed):
        # "the joke one" for "Daily joke at 9am", when no other task has that word.
        words = set(bare.split())
        if words and any(words <= set(name.split()) for name in names) and not any(
                words <= set(name.split()) for name in others):
            return True
    if bare in others or _RUN_LATER.search(re.split(r'\b(?:tasks?|jobs?|automations?|it|this|that)\b', plain)[-1]):
        return False
    if _RUN_POINTER.fullmatch(plain):
        return task_context or bool(re.search(r'\b(?:task|job|automation)$', plain))
    if _RUN_EVERY_TASK.fullmatch(plain):
        return True
    match = _RUN_TASK_PHRASE.fullmatch(plain)
    if not match:
        return False
    called = re.sub(r'^\s+(?:(?:named|called)\s+)?', '', match['rest'] or '')
    words = set(re.findall(r'\w+', re.sub(rf'\b{_RUN_GENERIC}\b', ' ', match['words']) + ' ' + called))
    if not words:
        # "my task" means one task only if there is just one.
        return bool(match['which']) and not others
    # "my email task" can be "Send email", if no other task has that word.
    return any(words <= set(re.findall(r'\w+', name)) for name in names) and not any(
        words <= set(re.findall(r'\w+', name)) for name in others)


def _names_another_task(text, names, others):
    """True for "find my Invoice task and run it" when this is not the Invoice task."""
    text = _plain_name(text)
    if _mentions(text, names):
        return False
    phrases = re.findall(
        r'\b(?:the|my|our)\s+(?:[^\s,.;!?]+\s+){1,8}?(?:task|job|automation)\b(?!\s+(?:named|called)\b)|'
        r'\b(?:task|job|automation)\s+(?:named|called)\s+[^\s,.;!?]+', text)
    return any(re.sub(rf'\b(?:{_RUN_GENERIC}|the|my|our|task|job|automation)\b', ' ', phrase).strip()
               and not _names_a_task(phrase, names, others, task_context=False) for phrase in phrases)


def _run_words(text, names):
    """The words of *text*, with "" for the name of the task."""
    text = _plain_name(text)
    for name in sorted(names, key=len, reverse=True):
        text = re.sub(rf'(?<!\w){re.escape(name)}(?!\w)', ' \0 ', text)
    return ['' if word == '\0' else word for word in re.findall(r'\0|\w+', text)]


def _asks_to_run_in_other_words(text, names, extra, *, task_context):
    """True for "lance ma tâche Backup maintenant" and the like: a start verb, the task and nothing unknown."""
    words = _run_words(text, names)
    return bool(
        len(words) <= 20 and (task_context or '' in words) and _RUN_OTHER_VERBS & set(words)
        and set(words) <= _RUN_OTHER_VERBS | _RUN_OTHER_WORDS | extra | {''})


def _split_user_lines(text):
    raw = str(text or '')
    lines = [line.strip() for line in raw.splitlines() if line.strip()]
    first = lines[0] if lines else ''
    tail = '\n'.join(lines[1:]) if len(lines) > 1 else ''
    return first, tail


_TAIL_DEFERRAL_CUE = re.compile(
    r'\b(?:' + _RUN_VERB + r'|do\s+it|instead|wait|actually|make\s+it|schedule)\b', re.I)
_BARE_NEGATION = re.compile(
    r"\bnot\s+(?:right\s+)?(?:now|today|yet)\b"
    r"|\b(?:don['’]?t|do\s+not)(?:\s+(?:do\s+(?:it|that)|bother))?\s*[.!?]*$"
    r"|^\s*cancel\s*[.!?]*$"
    r"|\b(?:never\s*mind|cancel\s+(?:that|it)|scratch\s+that|forget\s+it|hold\s+off)\b",
    re.I,
)
_TAIL_LEADING_STOP = re.compile(r'^\s*(?:no|wait|stop)\b(?:\s*[,!.]|\s*$)', re.I)
_TAIL_LEADING_LATER = re.compile(
    r'^\s*(?:(?:actually|maybe|rather)[,\s]+)?'
    r'(?:tomorrow|tonight|later|next\s+\w+|at\s+\d|in\s+(?:an?|\d+)\s+\w+)\b',
    re.I,
)


def _tail_negates_or_defers(tail):
    if not tail:
        return False
    for line in tail.splitlines():
        hidden_line, _ = _hide_quotes(line)
        cleaned = _RUN_REPORT.sub(' ', hidden_line)
        if (_RUN_FORBIDDEN.search(cleaned)
                or _BARE_NEGATION.search(cleaned)
                or _TAIL_LEADING_STOP.search(cleaned)):
            return True
        if _RUN_LATER.search(hidden_line) and (
                len(hidden_line.split()) <= 4
                or _TAIL_DEFERRAL_CUE.search(hidden_line)
                or _TAIL_LEADING_LATER.search(hidden_line)):
            return True
    return False


def _asks_to_run(text, names, others=(), *, task_context, listed=False, created=False):
    """True when *text* is an instruction to start a task now.

    *created* means that this task was created for the same message.
    """
    raw = str(text or '')
    if len(raw) > 2000:
        return False
    text, tail = _split_user_lines(raw)
    if not text or _tail_negates_or_defers(tail):
        return False
    text, reveal = _hide_quotes(text)
    cleaned_first = _RUN_REPORT.sub(' ', text)
    if _RUN_FORBIDDEN.search(cleaned_first) or _BARE_NEGATION.search(cleaned_first):
        return False
    task_context = task_context or bool(re.search(r'\b(?:tasks?|jobs?|automations?)\b', text, re.I))
    saw_new_task = False
    for sentence in re.findall(r'[^.;!?]+[.;!?]*', text):
        polite = re.match(r'\s*(?:(?:please|ok(?:ay)?|hey|hi|ajax)[\s,]+)*(?:can|could|would|will)\s+(?:you|u)\b', sentence, re.I)
        if '?' in sentence and not polite:
            continue
        before = []
        # A comma or "and" can start the instruction: "find my backup task and run it".
        for part in re.split(r'\s*,\s*(?:and\s+)?(?:then\s+)?|\s+and\s+(?:then\s+)?|\s+then\s+', sentence.rstrip('.;!? ')):
            clause = part.strip()
            clause = clause[_RUN_LEAD.match(clause).end():].strip()
            match = _RUN_OBJECT.fullmatch(clause)
            if match and _RUN_POINTER.fullmatch(match['object']) and (
                    (not before and saw_new_task) or (before and _RUN_NEW_TASK.fullmatch(before[0]))):
                if created and _RUN_NOW.search(clause) and not any(
                        _RUN_HYPOTHETICAL.search(item)
                        for item in before if not _RUN_NEW_TASK.fullmatch(item)):
                    return True
                before.append(clause)
                continue
            if _RUN_NEW_TASK.fullmatch(clause):
                saw_new_task = True
            if match and all(_RUN_REPORT.search(item) or _RUN_FIRST_STEP.fullmatch(item)
                             and not _RUN_HYPOTHETICAL.search(item) for item in before):
                target = reveal(match['object'])
                # "Find the task named Clean up and run backup": the end can be part of the name.
                in_name = any(re.search(r'\b(?:named|called)\b', item, re.I) for item in before)
                if _RUN_POINTER.fullmatch(target) and (_names_another_task(reveal(sentence), names, others) or _names_another_task(reveal(text), names, others)):
                    return False
                if (not in_name or _RUN_POINTER.fullmatch(target)) and _names_a_task(
                        target, names, others, task_context=task_context, listed=listed):
                    return True
            before.append(clause)
    # Every word has to be known here, so the lines after the first count too.
    spoken = raw.strip()
    extra = _RUN_OTHER_CAN_YOU if '?' not in spoken or _RUN_OTHER_CAN_YOU & set(_run_words(spoken, names)) else frozenset()
    if ('?' not in spoken or bool(extra)) and _asks_to_run_in_other_words(
            spoken, names, extra, task_context=task_context):
        return True
    return False


def _mentions(text, names):
    plain = _plain_name(text)
    return any(re.search(rf'(?<!\w){re.escape(name)}(?!\w)', plain) for name in names)


def _matched_name_groups(text, own_names, other_names):
    """Return (mentions_own, mentions_other) via longest-first non-overlapping matching."""
    plain = _plain_name(text)
    own_set = set(own_names) - {''}
    other_set = (set(other_names) - own_set) - {''}
    all_names = sorted(own_set | other_set, key=len, reverse=True)
    if not all_names:
        return False, False
    pattern = re.compile(r'(?<!\w)(?:' + '|'.join(re.escape(name) for name in all_names) + r')(?!\w)')
    found_own = False
    found_other = False
    for match in pattern.finditer(plain):
        hit = match.group(0)
        if hit in own_set:
            found_own = True
        elif hit in other_set:
            found_other = True
    return found_own, found_other


_CREATED_TASK_RE = re.compile(
    r"^(?:AI:\s*)?Created task '(.+)' \(id: ([A-Za-z0-9_-]+)\)(?:\. Next run: [^'\n]*)?\s*$",
    re.S,
)


def _tool_call_names(history):
    """Map tool_call_id -> canonical tool name from assistant tool_calls in *history*."""
    mapping = {}
    for message in history:
        if message.get('role') != 'assistant':
            continue
        for call in message.get('tool_calls') or ():
            if not isinstance(call, dict):
                continue
            call_id = call.get('id')
            fn = call.get('function')
            raw_name = (fn.get('name') if isinstance(fn, dict) else None) or call.get('name') or ''
            if call_id and raw_name:
                mapping[call_id] = canonical_tool(raw_name)
    return mapping


def _is_manage_tasks_tool_message(message, call_tools):
    if message.get('role') != 'tool':
        return False
    name = message.get('name')
    if name:
        return canonical_tool(name) == 'manage_tasks'
    call_id = message.get('tool_call_id')
    if call_id:
        return call_tools.get(call_id) == 'manage_tasks'
    return False


def _created_task_from_tool_content(content):
    """Extract (task_id, name) only from a manage_tasks create result, not arbitrary prompt text."""
    import json
    raw = str(content or '').strip()
    if raw.startswith('{'):
        try:
            payload = json.loads(raw)
        except ValueError:
            payload = None
        if isinstance(payload, dict):
            response = str(payload.get('response') or '').strip()
            match = _CREATED_TASK_RE.match(response)
            if match:
                return match.group(2), match.group(1)
            return None
    match = _CREATED_TASK_RE.match(raw)
    return (match.group(2), match.group(1)) if match else None


def _created_tasks(history, *, call_tools=None):
    """Task IDs and names created by manage_tasks in this chat slice."""
    if call_tools is None:
        call_tools = _tool_call_names(history)
    found = {}
    for message in history:
        if not _is_manage_tasks_tool_message(message, call_tools):
            continue
        parsed = _created_task_from_tool_content(message.get('content'))
        if parsed:
            found[parsed[0]] = parsed[1]
    return found


def _listed_tasks(history):
    """Names by ID from the task lists and links of this chat."""
    call_tools = _tool_call_names(history)
    found = {}
    for message in history:
        role = message.get('role')
        if role not in {'assistant', 'tool'}:
            continue
        if role == 'tool':
            if not _is_manage_tasks_tool_message(message, call_tools):
                continue
            created = _created_task_from_tool_content(message.get('content'))
            if created:
                found[created[0]] = created[1]
        content = str(message.get('content') or '').replace('\\n', '\n').replace('\\"', '"')
        rows = [(task_id, name) for name, task_id in
                re.findall(r'^\s*\d+\. ([^\n]{1,200}?) \(([A-Za-z0-9_-]+)\) —', content, re.M)]
        rows += [(task_id, name) for name, task_id in re.findall(r'\[([^\]\n]{1,200})\]\(#task-([A-Za-z0-9_-]+)\)', content)]
        found.update({task_id: re.sub(r'^.*\n', '', name) for task_id, name in rows})
    return found


def task_lists_from_events(events):
    """The task lists among the tool events the server recorded, as messages for ``task_run_refusal``."""
    return [{'role': 'tool', 'name': 'manage_tasks', 'content': str(event.get('output') or '')} for event in events or ()
            if isinstance(event, dict) and canonical_tool(event.get('tool') or '') == 'manage_tasks']


def _task_in_call(name, args):
    """The ID and the name this call gives for the task it would start, or None when it starts no task."""
    from src.tools.system import normalize_app_api_path
    args = args if isinstance(args, dict) else {}
    tool = canonical_tool(name)
    if tool == 'manage_tasks' and str(args.get('action') or '').strip().casefold() == 'run':
        return str(args.get('task_id') or '').strip(), str(args.get('name') or '').strip()
    path = str(args.get('path') or '')
    if tool == 'app_api' and str(args.get('method') or '').strip().upper() == 'POST' and (
            route := _APP_API_TASK_RUN.search(normalize_app_api_path(path)[0] or path)):
        return (route[1] or route[2]).strip(), ''
    return None


def _matching_tasks(task_id, given, listed):
    """The IDs in *listed* that a call with this ID, or only this name, means."""
    if not task_id:
        return {key for key, value in listed.items() if value == given}
    # The model may shorten an ID to its first characters, or send the name as the ID.
    return {key for key in listed if key == task_id} or {
        key for key, value in listed.items()
        if value == task_id or len(task_id) >= 6 and key.startswith(task_id)}


def task_to_run(name, args, task_names):
    """The ID of the task this call would start, or None when it starts no task."""
    call = _task_in_call(name, args)
    if call is None:
        return None
    found = _matching_tasks(*call, task_names())
    return found.pop() if len(found) == 1 else call[0] or call[1]


def record_task_change(name, args, result, *, task_names, created, started):
    """Remember which task a successful call created or started, for ``task_run_refusal``."""
    task = task_to_run(name, args, task_names)
    if task is not None:
        started.add(task)
    elif (canonical_tool(name) == 'manage_tasks' and str(args.get('action') or 'create').strip().casefold() == 'create'
            and result.get('task_id')):
        created.add(str(result['task_id']))


def task_run_refusal(name, args, *, user_text='', history=(), task_names=None, created=(), started=()):
    """Refuse to start a scheduled task unless the user asked for it, whatever access they have.

    A task can send email or run commands. Return None when the call may go ahead, or what to tell
    the model and, when the user may have meant to start a task, the question that ends the turn.

    *task_names* returns the names by ID of the user's tasks. They decide which task an ID means,
    never a name that the model sends with it. *created* and *started* are the IDs of the tasks
    that were created and started for the same message.
    """
    from src.llm_core import _is_untrusted_context_content
    call = _task_in_call(name, args)
    if call is None:
        return None
    task_id, given = call
    # Context the app adds, such as the clock, stands between the user's messages and is not one of them.
    history = [message for message in history or () if not (
        message.get('role') == 'user' and (message.get('metadata') or {}).get('trusted') is False)]
    listed = task_names() if task_names else _listed_tasks(history)
    own = _matching_tasks(task_id, given, listed)
    if (task_id or given) and not own or given and any(
            _without_task_word(listed[key]) != _without_task_word(given) for key in own):
        return TASK_RUN_UNKNOWN_TASK, ''
    if len(own) == 1 and own <= set(started):
        return TASK_RUN_ALREADY_STARTED, ''
    title = next((listed[key] for key in own), '')
    names = {_plain_name(value) for value in (task_id, *(listed[key] for key in own))} - {''}
    others = {_plain_name(value) for key, value in listed.items() if key not in own} - {''}
    def _is_direct_user(message):
        return (
            message.get('role') == 'user'
            and not message.get('_harness_control')
            and not _is_untrusted_context_content(message.get('content'))
        )

    current = next((index for index in range(len(history) - 1, -1, -1) if _is_direct_user(history[index])), len(history))
    earlier = history[:current]
    start = next((index for index in range(len(earlier) - 1, -1, -1) if _is_direct_user(earlier[index])), 0)
    exchange = [
        message for message in earlier[start:]
        if message.get('role') != 'user' or _is_direct_user(message)
    ]
    created = set(created) | set(_created_tasks(history[current:], call_tools=_tool_call_names(history)))
    task_context = any(
        re.search(r'\btasks?\b|#task-', str(message.get('content') or ''), re.I)
        or any(canonical_tool((call.get('function') or {}).get('name') or '') == 'manage_tasks'
               for call in message.get('tool_calls') or ())
        for message in exchange if message.get('role') in {'user', 'assistant'})
    # "Start it" after an answer about Backup means Backup.
    raw_user = str(user_text or '')
    if len(raw_user) > 2000:
        return TASK_RUN_NOT_REQUESTED, ''
    first_line, tail_lines = _split_user_lines(raw_user)
    shown = ' '.join(str(message.get('content') or '') for message in exchange if message.get('role') in {'user', 'assistant'})
    other_names = others - names
    _, shown_other = _matched_name_groups(shown, names, other_names)
    combined_own, _ = _matched_name_groups(shown + ' ' + raw_user, names, other_names)
    other_shown = shown_other and not combined_own
    user_own, user_other = _matched_name_groups(raw_user, names, other_names)
    if _asks_to_run(raw_user, names, others, task_context=task_context or user_own, listed=bool(own),
                    created=bool(own) and own <= created):
        tail_own, tail_other = _matched_name_groups(tail_lines, names, other_names) if tail_lines else (False, False)
        # "Find my Backup task and run it" must not start another task.
        if (user_other and not user_own) or (tail_other and not tail_own) or (
                other_shown and re.search(r'\b(?:it|this|that)\b', raw_user, re.I)):
            return TASK_RUN_OTHER_TASK, ''
        return None
    reply = raw_user.strip()
    answer = next((str(message['content']) for message in reversed(exchange)
                   if message.get('role') == 'assistant' and str(message.get('content') or '').strip()), '')
    answer, reveal = _hide_quotes(answer.strip())
    question = answer.splitlines()[-1].strip(' *_') if answer else ''
    question = question if answer.count('?') == 1 and question.endswith('?') else ''
    asked = re.split(r'(?<=[.!:])\s+', question)[-1].rstrip('? ')
    agreed = bool(_RUN_YES.fullmatch(reply))
    if agreed and other_shown and re.search(r'\b(?:it|this|that)\b', asked, re.I):
        return TASK_RUN_OTHER_TASK, ''
    if agreed and asked:
        # Only a yes to "Run the task ... now?" counts, not to any other question.
        lead = _RUN_QUESTION_LEAD.match(asked)
        match = _RUN_OBJECT.fullmatch(asked[lead.end():] if lead else asked)
        if match and _names_a_task(reveal(match['object']), names, others, task_context=task_context):
            return None
        if _asks_to_run_in_other_words(reveal(asked), names, _RUN_OTHER_SHALL_I, task_context=task_context):
            return None
    if _WHICH_TASK_QUESTION.search(asked):
        chosen = re.sub(r'\s+(?:one|please|now)$', '', _without_task_word(reply.rstrip('. !')))
        if {chosen, _without_task_word(chosen)} & names:
            return None
    # Not clear enough to start it. Ask, unless the message is about something else.
    line = first_line[:2000]
    hidden = ' '.join(word or 'quoted' for word in _run_words(_hide_quotes(line)[0], names))
    polite = bool(
        re.match(r'(?:\w+\s+)?(?:can|could|would|will)\s+(?:you|u)\b', hidden)
        or _RUN_OTHER_POLITE.search(hidden)
    )
    meant = _RUN_ANY_VERB.search(hidden) and not _RUN_NOT_MEANT.match(hidden) and ('?' not in line or polite)
    cleaned_line = _RUN_REPORT.sub(' ', line)
    if (agreed and _RUN_ANY_VERB.search(asked) or meant) and not (
            _RUN_FORBIDDEN.search(cleaned_line) or _BARE_NEGATION.search(cleaned_line)
            or _RUN_LATER.search(hidden) or _tail_negates_or_defers(tail_lines)):
        line_own, line_other = _matched_name_groups(line, names, other_names)
        if line_other and not line_own:
            return TASK_RUN_OTHER_TASK, ''
        several = re.search(r'\b(?:tasks|jobs|automations)\b', hidden) or not title
        return TASK_RUN_NOT_REQUESTED, WHICH_TASK_TO_RUN if several else f'Run the task "{title}" now?'
    return TASK_RUN_NOT_REQUESTED, ''
