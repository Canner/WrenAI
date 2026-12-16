"""Read-only AST verifier. No execution, provider, benchmark, or expected values."""
import json
import sys
from pathlib import Path

import sqlglot
from wren.context_adapter import load_snapshot
from wren.declared_default_check import DefaultsChecker
from wren.declared_default_fx import evaluate

def verify(checker, sql):
    try:
        verdict = evaluate(checker, sqlglot.parse_one(sql, read='duckdb'))
        if verdict is None:
            return {'checks': {}, 'reason': 'ast_verifier_no_verdict'}
        return {'checks': verdict.checks, 'violations': list(verdict.violations),
                'undetermined': list(verdict.undetermined), 'unverified': list(verdict.unverified)}
    except Exception:
        return {'checks': {}, 'reason': 'ast_verifier_unavailable'}


def main():
    snapshot = load_snapshot(Path(sys.argv[1]))
    models = snapshot.catalog['models']
    checker = DefaultsChecker(snapshot.declarations, {**snapshot.manifest, 'models': models}, 'duckdb')
    payload = json.load(sys.stdin)
    print(json.dumps([verify(checker, sql) for sql in payload['sql']]))


if __name__ == '__main__':
    main()
