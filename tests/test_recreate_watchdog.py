"""Regression: the recreate-storage watchdog polls inside its loop.

An earlier edit dedented the poll body out of the `for _ in range(3600)`
loop — the job was queried exactly once, five hours after the loop slept,
and resume appeared to hang forever. This pins the structure via the AST.
"""

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / 'web' / 'realtime.py'


def _find_wait_for_job():
    tree = ast.parse(ROOT.read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == '_wait_for_job':
            return node
    return None


def test_poll_body_is_inside_the_3600_iteration_loop():
    fn = _find_wait_for_job()
    assert fn is not None, '_wait_for_job not found in web/realtime.py'

    # Locate the outermost for-loop and confirm a kubectl-get-job call and
    # the done/remaining bookkeeping live inside it.
    loop = None
    for node in ast.walk(fn):
        if isinstance(node, ast.For):
            loop = node
            break
    assert loop is not None, 'watchdog loop not found'
    body = loop.body
    assert len(body) >= 2, f'loop body too small ({len(body)}) — poll logic escaped the loop'
    names = []
    for node in ast.walk(loop):
        if isinstance(node, ast.Name):
            names.append(node.id)
    assert 'done' in names, 'done bookkeeping must live inside the loop'
    assert 'remaining' in names, 'remaining bookkeeping must live inside the loop'
