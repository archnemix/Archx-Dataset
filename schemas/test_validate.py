"""Structural fixtures only (no dataset content). Run: python schemas/test_validate.py"""
import unittest
from jsonschema.exceptions import ValidationError
from validate import check


def envelope(kind):
    blob = dict(private_ref='fixture', sha256='0'*64, media_type='text/plain')
    return dict(kind=kind, schema_version='1.0.0', sample_id='fixture', category='fixture', task='fixture',
                split='dev', difficulty='test', languages=['en'], rights='fixture', sources=[],
                tokens=dict(tokenizer='test', revision='1', rendering='test', special_tokens=False, total=1),
                provenance=dict(method='fixture', producer='test', created_at='2026-01-01T00:00:00Z', batch_id='fixture'),
                quality=dict(profile='test', gates=[dict(name='test', version='1', evidence=blob)])), blob


class ValidationTests(unittest.TestCase):
    def test_text(self):
        r, blob = envelope('text')
        r.update(genre='fixture', segments=[dict(id='p',role='page',text='fixture'),dict(id='s',parent_id='p',role='caption',text='fixture')], verification=[dict(method='rubric_reviewed',rubric='test',evidence=blob)])
        check(r)
        r['segments'][0]['parent_id']='s'
        with self.assertRaises(ValueError): check(r)

    def test_code(self):
        r, blob = envelope('code')
        report=dict(version=1, phase='execute', elapsed_ms=1, process_samples=0, inspection_errors=0, peer_socket_observed=False, hook_loaded=False, http_send=False, inet_attempt=False, status='unavailable')
        step=dict(name='test',command='fixture',exit_code=0,timed_out=False,stdout='',stderr='',network_report=[report])
        r.update(instruction='fixture',files=[dict(path='fixture',role='asset',language='binary',blob=blob)], oracle=dict(method='fixture',acceptance='fixture',evidence=blob), verification_label='execution_verified',runs=[dict(cell_id='test',platform='test',runtime='test',steps=[step])])
        check(r)
        step['exit_code']=1
        with self.assertRaises(ValidationError): check(r)

    def test_sources(self):
        r, _ = envelope('text')
        r.update(genre='fixture',segments=[dict(id='a',role='answer',text='fixture')])
        for sid in ('s1','s2'):
            r['sources'].append(dict(id=sid,origin=sid,title='test',publisher='fixture',locator='fixture',retrieved_at='2026-01-01T00:00:00Z',rights='fixture'))
        refs=[dict(source_id=s['id'],location='test',support='test',grade='B',grade_reason='test',entailment=.8) for s in r['sources']]
        r['verification']=[dict(method='claim_verified',coverage=1,claims=[dict(segment_id='a',claim='test',citations=refs)])]
        check(r)
        r['sources'][1]['origin']='s1'
        with self.assertRaises(ValueError): check(r)

if __name__ == '__main__': unittest.main()
