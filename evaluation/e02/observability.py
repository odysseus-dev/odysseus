"""Transparent protocol and resource measurements, independent of task scoring."""
from pathlib import Path
import resource


def protocol_errors(messages):
    """Validate the provider-visible native call/result adjacency contract."""
    pending = set()
    seen = set()
    errors = []
    for message in messages:
        if message.get('role') == 'tool':
            identity = message.get('tool_call_id')
            if identity not in pending:
                errors.append('orphan or duplicate tool result')
            pending.discard(identity)
            continue
        if pending:
            errors.append('unanswered tool call before another message')
            pending.clear()
        for call in message.get('tool_calls') or []:
            identity = call.get('id')
            if not identity or identity in seen or message.get('role') != 'assistant':
                errors.append('invalid or reused native call identity')
            seen.add(identity)
            pending.add(identity)
    if pending:
        errors.append('unanswered terminal tool call')
    return errors


def resources():
    """Linux cgroup values are workload totals; RSS is process lifetime high-water."""
    usage = resource.getrusage(resource.RUSAGE_SELF)
    result = {'process_peak_rss_kib': usage.ru_maxrss,
              'process_cpu_seconds': usage.ru_utime + usage.ru_stime}
    try:
        group = next(line.split(':', 2)[2] for line in Path('/proc/self/cgroup').read_text().splitlines()
                     if line.startswith('0::'))
        root = Path('/sys/fs/cgroup') / group.lstrip('/')
        result['cgroup'] = {name: (root / name).read_text().strip() for name in
                            ('memory.max', 'memory.swap.max', 'memory.current', 'memory.peak', 'memory.swap.current')}
    except (OSError, StopIteration):
        result['cgroup'] = None
    return result
