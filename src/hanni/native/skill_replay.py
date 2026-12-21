"""HANNI-04: deterministic routing replay for staged skill proposals.

Two isolated catalogs are built from one snapshot; only the candidate
entry changes. The production selection path (match_skills) decides
both sides, and results name the selected skills — identities, not
rendered text. A trigger-only edit whose target miss becomes a hit,
with every prior success kept and every negative control still
negative, earns Routing verified. Instruction-body changes, new
skills and consolidations can only ever report Behavior not verified:
a routing replay cannot show that a model followed instructions.
No model requests, no tools, no live catalog changes, no approval
side effects."""
from __future__ import annotations
import hashlib
import json
import time

from .skills import match_skills, MATCHER_VERSION

REPLAY_CONFIG = {'max_skills': 3, 'char_budget': 6000}


def selected_names(catalog, request):
    rendered = match_skills(catalog, request, max_skills=REPLAY_CONFIG['max_skills'],
                            char_budget=REPLAY_CONFIG['char_budget'])
    return sorted({line.split('### skill: ', 1)[1].split('\n', 1)[0]
                   for line in rendered.splitlines() if line.startswith('### skill: ')})


def catalog_hash(catalog):
    return hashlib.sha256(json.dumps(
        sorted([(s['name'], sorted(s.get('triggers') or []), s.get('description') or '') for s in catalog]),
    ).encode()).hexdigest()


def case_hash(cases):
    return hashlib.sha256(json.dumps(
        [{'request': c['request'], 'expect': c['expect'], 'target': c['target']} for c in cases],
        sort_keys=True).encode()).hexdigest()


def _classify(store, payload):
    try:
        detail = store.detail(payload['name'])
    except (KeyError, ValueError):
        return 'new'
    if payload.get('absorbs'):
        return 'consolidation'
    same_text = (detail['description'] or '') == payload['description'] and (detail['instructions'] or '').strip() == payload['instructions'].strip()
    return 'triggers' if same_text else 'behavior'


def _evaluate(baseline, candidate, cases, target):
    outcomes = []
    for case in cases:
        base_names = selected_names(baseline, case['request'])
        cand_names = selected_names(candidate, case['request'])
        base_hit = target in base_names
        cand_hit = target in cand_names
        if case['expect'] == 'hit':
            status = 'kept' if (base_hit and cand_hit) else 'fixed' if cand_hit else 'failed'
        else:
            status = 'regressed_negative' if cand_hit else 'kept'
        outcomes.append({'request': case['request'], 'expect': case['expect'],
                         'baseline_selected': base_names, 'candidate_selected': cand_names,
                         'status': status})
    return outcomes


def replay_proposal(store, proposal_id):
    started = time.time()
    proposal = store.proposal(proposal_id)
    payload = proposal['data']
    target = payload['name']
    fixtures = []
    seen_requests = set()
    for source in store.proposal_sources(proposal_id):
        for case in source.get('fixtures') or []:
            if case['request'] not in seen_requests:
                seen_requests.add(case['request'])
                fixtures.append({'request': case['request'], 'expect': case['expect'], 'target': target})
    classification = _classify(store, payload)
    if not fixtures:
        return store.record_replay(proposal_id, proposal['revision'], _active(store, target),
                                   '', catalog_hash(store.catalog()), MATCHER_VERSION,
                                   'unverified', {'reason': 'no test cases are attached to this proposal',
                                                  'change_class': classification},
                                   time.time() - started, REPLAY_CONFIG)

    def run():
        baseline = store.catalog()
        candidate = [{**s, 'triggers': list(payload['triggers'])} if s['name'] == target else s for s in baseline]
        return baseline, candidate, _evaluate(baseline, candidate, fixtures, target)

    try:
        baseline, candidate, outcomes = run()
        again_catalog, again_candidate, again_outcomes = run()
    except Exception as exc:
        return store.record_replay(proposal_id, proposal['revision'], _active(store, target),
                                   case_hash(fixtures), catalog_hash(store.catalog()), MATCHER_VERSION,
                                   'unverified', {'reason': f'matcher raised {type(exc).__name__}',
                                                  'change_class': classification},
                                   time.time() - started, REPLAY_CONFIG)
    if outcomes != again_outcomes:
        return store.record_replay(proposal_id, proposal['revision'], _active(store, target),
                                   case_hash(fixtures), catalog_hash(baseline), MATCHER_VERSION,
                                   'unverified', {'reason': 'replay was not deterministic',
                                                  'change_class': classification},
                                   time.time() - started, REPLAY_CONFIG)

    # Correct-decision accounting: expected hits selected AND expected
    # misses left out — the 2/3 vs 3/3 columns of the demonstration table.
    baseline_decisions = [(target in o['baseline_selected']) if o['expect'] == 'hit' else (target not in o['baseline_selected']) for o in outcomes]
    candidate_decisions = [(target in o['candidate_selected']) if o['expect'] == 'hit' else (target not in o['candidate_selected']) for o in outcomes]
    reason = None
    if classification != 'triggers':
        verdict = 'behavior_unverified'
        reason = {'behavior': 'instruction body changed; routing replay cannot verify behavior',
                  'new': 'new skills have no baseline to replay against',
                  'consolidation': 'consolidations change the catalog shape, not only triggers'}[classification]
    elif any(o['status'] == 'failed' for o in outcomes):
        verdict, reason = 'blocked', 'a required match is missing in the candidate'
    elif any(o['status'] == 'regressed_negative' for o in outcomes):
        verdict, reason = 'blocked', 'the candidate selects the skill where it must not'
    elif not any(o['status'] == 'fixed' for o in outcomes):
        verdict, reason = 'blocked', 'the targeted miss does not become a hit'
    else:
        verdict = 'routing_verified_eligible'

    return store.record_replay(proposal_id, proposal['revision'], _active(store, target),
                               case_hash(fixtures), catalog_hash(baseline), MATCHER_VERSION,
                               verdict, {'reason': reason, 'change_class': classification, 'cases': outcomes,
                                         'baseline_decisions': baseline_decisions,
                                         'candidate_decisions': candidate_decisions},
                               time.time() - started, REPLAY_CONFIG)


def _active(store, name):
    try:
        return store.detail(name)['revision']
    except (KeyError, ValueError):
        return ''
