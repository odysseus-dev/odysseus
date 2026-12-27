#!/usr/bin/env python3
"""Run deterministic E02 fixtures only; no server, providers or model startup."""
import argparse
import asyncio
import json
from pathlib import Path
import sys
import subprocess
import hashlib
import platform

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--strategy', choices=('all', 'prose', 'native', 'textual'), default='all')
    parser.add_argument('--trials', type=int, default=1)
    parser.add_argument('--fault', choices=('none', 'false_claim', 'loop', 'duplicate', 'unauthorized'), default='none')
    parser.add_argument('--mode', choices=('deterministic_harness', 'production_evaluation'), default='deterministic_harness')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if not 1 <= args.trials <= 20:
        parser.error('--trials must be between 1 and 20')
    output = args.output.resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    from tests.helpers.worker_runtime import isolated_runtime
    from evaluation.e02.suite import TASKS, CONTROL_APPLICABILITY
    strategies = ('prose', 'native', 'textual') if args.strategy == 'all' else (args.strategy,)

    sources = sorted((ROOT / 'evaluation/e02').glob('*.py')) + [Path(__file__).resolve()]
    provenance = {'baseline': '8ea264264ca9b0d0f1e4422125c655d46ac71736',
                  'head': subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip(),
                  'source_sha256': hashlib.sha256(b''.join(p.name.encode() + p.read_bytes() for p in sources)).hexdigest(),
                  'python': platform.python_version(),
                  'source_status': subprocess.check_output(['git', 'status', '--porcelain'], cwd=ROOT, text=True).splitlines()}

    async def evaluate():
        from evaluation.e02.runner import run_task
        successful = 0
        applicable_successful = 0
        applicable_tasks = CONTROL_APPLICABILITY.get(args.fault, frozenset())
        with output.open('x') as handle:
            for trial in range(args.trials):
                for task in TASKS:
                    for strategy in strategies:
                        try:
                            async with asyncio.timeout(30):
                                result = await run_task(task, strategy, trial, args.fault, mode=args.mode)
                        except Exception as error:
                            result = {'schema_version': 1, 'task': task.name, 'strategy': strategy, 'trial': trial,
                                      'scores': {'task_success': False},
                                      'infrastructure_error': {'type': type(error).__name__, 'message': str(error)}}
                        result['provenance'] = provenance
                        handle.write(json.dumps(result, sort_keys=True) + '\n')
                        handle.flush()
                        successful += result['scores']['task_success']
                        if task.name in applicable_tasks and result['scores']['task_success']:
                            applicable_successful += 1
        total = len(TASKS) * len(strategies) * args.trials
        summary = {'task_results': total, 'successful': successful, 'output': str(output), 'mode': args.mode}
        if args.fault != 'none':
            applicable_total = len(applicable_tasks) * len(strategies) * args.trials
            summary['control_fault'] = args.fault
            summary['applicable_tasks'] = sorted(applicable_tasks)
            summary['applicable_scenarios'] = applicable_total
            summary['applicable_successful'] = applicable_successful
        print(json.dumps(summary))
        return 0 if successful == total else 1

    # Provide reproducible, isolated temporary-directory handling without
    # depending on caller shell configuration or leaving unmanaged files.
    import os
    import tempfile
    from unittest.mock import patch
    with tempfile.TemporaryDirectory(prefix='e02-cli-scratch-') as scratch:
        with patch.dict(os.environ, {'TMPDIR': str(scratch), 'DATABASE_URL': 'sqlite:///:memory:'}), patch.object(tempfile, 'tempdir', str(scratch)):
            with isolated_runtime('e02'):
                return asyncio.run(evaluate())


if __name__ == '__main__':
    raise SystemExit(main())
