"""Validate private JSONL locally. Diagnostics never include values or input paths."""
import json
import sys
from pathlib import Path
from jsonschema import Draft202012Validator, FormatChecker
from referencing import Registry, Resource

specs = [json.loads(p.read_text()) for p in Path(__file__).parent.glob('*.schema.json')]
registry = Registry().with_resources((s['$id'], Resource.from_contents(s)) for s in specs)
for spec in specs:
    Draft202012Validator.check_schema(spec)
validators = {s['properties']['kind']['const']: Draft202012Validator(s, registry=registry, format_checker=FormatChecker()) for s in specs if 'properties' in s}


def check(record):
    validators[record['kind']].validate(record)
    sources = {s['id']: s for s in record['sources']}
    if len(sources) != len(record['sources']): raise ValueError('duplicate source')
    tokens = record['tokens']
    if 'parts' in tokens and sum(tokens['parts'].values()) != tokens['total']: raise ValueError('token partition')
    if record['kind'] == 'code':
        if len({f['path'] for f in record['files']}) != len(record['files']): raise ValueError('duplicate path')
        return
    segments = set()
    for segment in record['segments']:
        if segment['id'] in segments or ('parent_id' in segment and segment['parent_id'] not in segments): raise ValueError('segment tree')
        segments.add(segment['id'])
    for verification in record['verification']:
        if verification['method'] in ('claim_verified','rights_integrity_verified') and not sources: raise ValueError('missing sources')
        for claim in verification.get('claims', []):
            if claim['segment_id'] not in segments: raise ValueError('claim target')
            if len({sources[c['source_id']]['origin'] for c in claim['citations']}) < 2: raise ValueError('dependent citations')


if __name__ == '__main__':
    if len(sys.argv) != 2: sys.exit('Usage: python schemas/validate.py PRIVATE.jsonl')
    line = 0
    try:
        with open(sys.argv[1], encoding='utf-8') as rows:
            for line, row in enumerate(rows, 1): check(json.loads(row))
        if not line: raise ValueError('empty')
    except Exception:
        sys.exit(f'Validation failed at record {line}; inspect privately.')
    print(f'Validated {line} records.')
