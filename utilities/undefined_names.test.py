"""Catch names absent from an entire product module after code is moved or removed."""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import ast, builtins, unittest
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
BASE = set(dir(builtins)) | {'__file__', '__name__', '__doc__', '__spec__', '__package__', '__path__', '__builtins__', '__loader__', 'WindowsError'}
def missing(path):
    source = path.read_text(encoding='utf-8')
    if source.startswith(('#!/bin/sh', '#!/usr/bin/env sh', '#!/bin/bash', '#!/usr/bin/env bash')): return []
    tree = ast.parse(source, filename=str(path))
    lazy = any(isinstance(n, ast.ImportFrom) and n.module == '__future__' and any(a.name == 'annotations' for a in n.names) for n in tree.body)
    known, loads, notes = set(BASE), [], set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and any(a.name == '*' for a in node.names): return []
        if lazy:
            for part in (getattr(node, 'annotation', None), getattr(node, 'returns', None)):
                if isinstance(part, ast.AST): notes.update(map(id, ast.walk(part)))
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)): known.add(node.name)
        elif isinstance(node, (ast.Import, ast.ImportFrom)): known.update((a.asname or a.name).split('.')[0] for a in node.names)
        elif isinstance(node, ast.Name):
            if isinstance(node.ctx, (ast.Store, ast.Del)): known.add(node.id)
            elif isinstance(node.ctx, ast.Load): loads.append(node)
        elif isinstance(node, ast.arg): known.add(node.arg)
        elif isinstance(node, (ast.Global, ast.Nonlocal)): known.update(node.names)
        elif isinstance(node, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) and node.name: known.add(node.name)
        elif isinstance(node, ast.MatchMapping) and node.rest: known.add(node.rest)
    return [f'{path.relative_to(ROOT)}:{n.lineno}: {n.id}' for n in loads if n.id not in known and id(n) not in notes]
class UndefinedNames(unittest.TestCase):
    def test_product_modules(self):
        paths = []
        for top in ('utilities', 'tools', 'hooks', 'adapters'):
            for d, dirs, files in os.walk(ROOT / top):
                dirs[:] = [x for x in dirs if x not in ('fixtures', '__pycache__', 'node_modules', 'tests')]
                paths.extend(Path(d) / f for f in files if f.endswith('.py') and '.test.' not in f and not f.startswith('test_'))
        with ProcessPoolExecutor(max_workers=4) as pool: errors = [e for group in pool.map(missing, paths, chunksize=16) for e in group]
        self.assertFalse(errors, '\n' + '\n'.join(errors))
if __name__ == '__main__': unittest.main()
