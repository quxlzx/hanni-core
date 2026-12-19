"""Owner-configured model routing for child jobs (improvement plan 2026-12-18 item 3).

A model may request a task class; host, model and limits resolve only from
the owner-controlled model configuration file. Endpoint URLs are never
accepted from a prompt — the delegate_task schema rejects extra keys, and
routes reference models by id within the same configuration the
supervisor itself is selected from.
"""
from __future__ import annotations
import os
from pathlib import Path

MAX_TOKEN_ALLOWANCE = 200_000
MAX_DEADLINE_SECONDS = 3600


def _config_path() -> Path:
    from .provider import DEFAULT_CONFIG
    return Path(os.environ.get('HANNI_MODEL_CONFIG', DEFAULT_CONFIG))


def routes(config_path=None) -> dict:
    """Validate the optional top-level `routes:` map against declared models.

    Malformed routing configuration fails closed: the whole map is rejected
    rather than partially trusted.
    """
    import yaml
    path = Path(config_path) if config_path is not None else _config_path()
    if not path.exists():
        return {}
    doc = yaml.safe_load(path.read_text(encoding='utf-8')) or {}
    models = {entry.get('id') for entry in (doc.get('models') or []) if isinstance(entry, dict)}
    declared = doc.get('routes') or {}
    if not isinstance(declared, dict):
        raise ValueError('Routing configuration must be a mapping of task class to route.')
    resolved = {}
    for task_class, route in declared.items():
        if not isinstance(task_class, str) or not 1 <= len(task_class) <= 48:
            raise ValueError(f'Routing key {task_class!r} is not a bounded task-class name.')
        if not isinstance(route, dict) or set(route) - {'model', 'deadline_seconds', 'token_allowance', 'pilot_read_only',
                                                 'strict_usage'}:
            raise ValueError(f'Route for {task_class!r} carries unknown or missing fields.')
        model = route.get('model')
        if not isinstance(model, str) or model not in models:
            raise ValueError(f'Route for {task_class!r} selects model {model!r} which is not defined in {path}.')
        deadline = route.get('deadline_seconds', 900)
        allowance = route.get('token_allowance', MAX_TOKEN_ALLOWANCE)
        pilot = route.get('pilot_read_only', True)
        strict = route.get('strict_usage', False)
        # Policy booleans are explicit (R4 · H49): YAML empty values, zero
        # and the string "false" all coerce silently in unsafe directions.
        if not isinstance(pilot, bool):
            raise ValueError(f'Route for {task_class!r} requires pilot_read_only to be an explicit boolean.')
        if not isinstance(strict, bool):
            raise ValueError(f'Route for {task_class!r} requires strict_usage to be an explicit boolean.')
        if not isinstance(deadline, int) or not 1 <= deadline <= MAX_DEADLINE_SECONDS:
            raise ValueError(f'Route for {task_class!r} has a deadline outside 1..{MAX_DEADLINE_SECONDS}.')
        if not isinstance(allowance, int) or not 1 <= allowance <= MAX_TOKEN_ALLOWANCE:
            raise ValueError(f'Route for {task_class!r} has a token allowance outside 1..{MAX_TOKEN_ALLOWANCE}.')
        resolved[task_class] = {'model': model, 'deadline_seconds': deadline,
                                'token_allowance': allowance, 'pilot_read_only': pilot,
                                'strict_usage': strict}
    return resolved


def resolve(task_class, config_path=None):
    if task_class is None:
        return None
    return routes(config_path).get(task_class)
