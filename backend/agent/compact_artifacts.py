"""Pure compact-turn artifact preparation and completion proposals.

The stream coordinator remains the sole owner of admission, execution, state,
history, and events.
"""
from __future__ import annotations
from pathlib import Path
import json
import re


def artifact_body_from_handoff(response):
    """Extract a complete textual artifact body from a no-tools recovery turn."""
    raw = str(response or '').strip()
    fenced = re.fullmatch(r'```(?:[\w.+-]+)?\s*\n([\s\S]*?)\n```', raw)
    return (fenced.group(1) if fenced else raw).strip()


def artifact_body_matches_target(body, target):
    """Reject prose that cannot be the requested textual artifact format."""
    candidate = str(body or '').lstrip()
    suffix = Path(str(target or '')).suffix.lower()
    if not candidate:
        return False
    if suffix in {'.html', '.htm'}:
        return bool(re.search(
            r'<(?:!doctype\s+html|html\b|head\b|body\b|main\b|div\b|canvas\b|svg\b|style\b|script\b)',
            candidate[:2048], re.IGNORECASE,
        ))
    if suffix == '.json':
        try:
            json.loads(candidate)
        except (TypeError, ValueError, json.JSONDecodeError):
            return False
    return True


def artifact_completion_tool_schemas(offered_schemas, required_artifacts,
    *,
    Path,
    _NON_TEXT_ARTIFACT_SUFFIXES,
    canonical,
    copy,
    re,
):
    """Bind the sole artifact writer to the runner-declared output file.

    This applies only after native execution enters its reserved artifact-write
    phase.  A JSON-Schema ``const`` gives the provider the exact destination
    instead of relying on it to recover the path from a long conversation.
    Multiple outputs stay unconstrained. A sole directory target constrains the
    writer to a non-empty descendant path while leaving the filename to the
    model.
    """
    targets = [str(path or '').strip().rstrip('/') for path in required_artifacts]
    targets = [path for path in targets if path]
    if len(targets) != 1 or len(tuple(required_artifacts or ())) != 1:
        return offered_schemas
    target = targets[0]
    if not Path(target).suffix:
        bound = copy.deepcopy(offered_schemas)
        for schema in bound:
            function = schema.get('function') or {}
            properties = (function.get('parameters') or {}).get('properties') or {}
            if canonical(function.get('name')) == 'write_file':
                path_schema = properties.get('path')
                if isinstance(path_schema, dict):
                    path_schema['pattern'] = '^' + re.escape(target + '/') + '.+'
                    path_schema['description'] = (
                        f'Write a new file inside the required directory {target}; '
                        'do not use the directory path itself.'
                    )
            elif canonical(function.get('name')) == 'python':
                code_schema = properties.get('code')
                if isinstance(code_schema, dict):
                    code_schema['description'] = (
                        'Complete executable Python that creates one or more non-empty '
                        f'files inside the required directory {target}; not only a path '
                        'string. Reference a descendant path and do not only inspect or '
                        'delete source files.'
                    )
        return bound
    if Path(target).suffix.lower() in _NON_TEXT_ARTIFACT_SUFFIXES:
        # ``write_file`` deliberately accepts UTF-8 text only. Keeping it in
        # a binary artifact completion round lets a forced writer choice trap
        # the model in an impossible retry loop even when Python is offered.
        bound = []
        for source in offered_schemas:
            if canonical((source.get('function') or {}).get('name')) == 'write_file':
                continue
            schema = copy.deepcopy(source)
            function = schema.get('function') or {}
            if canonical(function.get('name')) == 'python':
                properties = (function.get('parameters') or {}).get('properties') or {}
                code_schema = properties.get('code')
                if isinstance(code_schema, dict):
                    code_schema['description'] = (
                        'Complete executable Python that creates or updates this exact '
                        f'required binary artifact path, not only a path string: {target}'
                    )
            bound.append(schema)
        return bound
    bound = copy.deepcopy(offered_schemas)
    for schema in bound:
        function = schema.get('function') or {}
        if canonical(function.get('name')) != 'write_file':
            continue
        properties = (function.get('parameters') or {}).get('properties') or {}
        path_schema = properties.get('path')
        if not isinstance(path_schema, dict):
            continue
        path_schema['const'] = target
        path_schema['description'] = (
            f'Write this exact required artifact path: {target}'
        )
    return bound
