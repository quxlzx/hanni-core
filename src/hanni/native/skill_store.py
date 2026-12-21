"""Versioned procedures, staged diffs, usage and recoverable lifecycle state."""
from contextlib import contextmanager
import difflib
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import time
from uuid import uuid4
from .skills import load_skills, search_skills, skill_terms


class SkillStore:
    def __init__(self, root):
        self.root = Path(root)
        self.learned = self.root / 'skills'
        self.root.mkdir(parents=True, exist_ok=True)
        with self._db() as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS revisions(name TEXT, revision TEXT, content TEXT, verification TEXT, correction TEXT, created TEXT DEFAULT CURRENT_TIMESTAMP);
                CREATE TABLE IF NOT EXISTS skill_meta(name TEXT PRIMARY KEY, state TEXT NOT NULL DEFAULT 'active', pinned INTEGER NOT NULL DEFAULT 0,
                    created REAL NOT NULL, last_view REAL, last_use REAL, last_patch REAL, views INTEGER DEFAULT 0, uses INTEGER DEFAULT 0, patches INTEGER DEFAULT 0);
                CREATE TABLE IF NOT EXISTS skill_usage(name TEXT, kind TEXT, source TEXT, PRIMARY KEY(name,kind,source));
                CREATE TABLE IF NOT EXISTS skill_events(id TEXT PRIMARY KEY, name TEXT, action TEXT, revision TEXT, source TEXT, created REAL);
                CREATE TABLE IF NOT EXISTS skill_proposals(id TEXT PRIMARY KEY, fingerprint TEXT UNIQUE, payload TEXT, before_text TEXT,
                    after_text TEXT, source TEXT, status TEXT, created REAL, updated REAL);
                CREATE TABLE IF NOT EXISTS skill_routes(query_key TEXT, name TEXT, task TEXT, created REAL,
                    PRIMARY KEY(query_key,name,task));
                CREATE TABLE IF NOT EXISTS skill_sources(name TEXT PRIMARY KEY, repository TEXT, commit_sha TEXT,
                    source_path TEXT, content_sha256 TEXT, installed REAL);
                CREATE TABLE IF NOT EXISTS proposal_sources(id TEXT PRIMARY KEY, proposal TEXT NOT NULL, task TEXT NOT NULL,
                    request_excerpt TEXT, actions TEXT, fixtures TEXT, created REAL);
                CREATE UNIQUE INDEX IF NOT EXISTS proposal_source_pair ON proposal_sources(proposal, task);
                CREATE TABLE IF NOT EXISTS skill_replays(id TEXT PRIMARY KEY, proposal TEXT NOT NULL, fingerprint TEXT,
                    active_revision TEXT, case_hash TEXT, catalog_hash TEXT, matcher_version TEXT, verdict TEXT,
                    detail TEXT, elapsed REAL, config TEXT, created REAL);
            ''')

    @contextmanager
    def _db(self):
        db = sqlite3.connect(self.root / 'skill-revisions.sqlite3', timeout=10)
        db.row_factory = sqlite3.Row
        try:
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def inventory(self):
        bundled = [{**s, 'origin': 'bundled'} for s in load_skills(metadata_only=True)]
        learned = [{**s, 'origin': 'learned'} for s in load_skills(str(self.learned), metadata_only=True)]
        with self._db() as db:
            metadata = {r['name']: dict(r) for r in db.execute('SELECT * FROM skill_meta')}
        bundled_names = {s['name'] for s in bundled}
        return [{**s, 'overrides_bundled': s['origin'] == 'learned' and s['name'] in bundled_names,
                 **metadata.get(s['name'], {'state': 'active', 'pinned': False, 'views': 0, 'uses': 0, 'patches': 0})}
                for s in {s['name']: s for s in [*bundled, *learned]}.values()]

    def catalog(self):
        return [s for s in self.inventory() if s['state'] != 'archived']

    def search(self, query, *, limit=6):
        if not isinstance(query, str) or not 1 <= len(query.strip()) <= 500:
            raise ValueError('Use a skill search of 1 to 500 characters.')
        catalog = self.catalog()
        key = self._route_key(query)
        with self._db() as db:
            learned = {r[0] for r in db.execute('SELECT DISTINCT name FROM skill_routes WHERE query_key=?', (key,))}
        ranked = search_skills(catalog, query, limit=12)
        by_name = {s['name']: s for s in ranked}
        for skill in catalog:
            if skill['name'] in learned:
                by_name[skill['name']] = {**by_name.get(skill['name'], skill), 'learned_match': True}
        return sorted(by_name.values(), key=lambda s: (not s.get('learned_match', False),
            -s.get('extension_match', False), -s.get('score', 0), s['name']))[:max(0, min(limit, 12))]

    @staticmethod
    def _route_key(query):
        # Persist no owner prompt, email content, calendar title or argument values.
        terms = '\n'.join(sorted(skill_terms(query)))
        return hashlib.sha256(terms.encode()).hexdigest() if terms else ''

    def remember_success(self, task, names):
        actions = task.get('actions', [])
        internal = {'skill_search', 'skill_read', 'skill_install', 'skill_save', 'skill_propose',
                    'working_state', 'memory_search', 'history_search', 'session_search', 'hanni_hermes_discover',
                    'delegate_task', 'agent_job'}
        evidence = [a for a in actions if a['spec']['name'] not in internal]
        if (task.get('state') in {'cancelled', 'failed'} or not evidence
                or any(a['state'] != 'fulfilled' or (a.get('receipt') or {}).get('ok') is not True
                       or (a.get('receipt') or {}).get('error') for a in evidence)):
            return []
        for action in evidence:
            data = (action.get('receipt') or {}).get('data')
            if isinstance(data, dict) and (data.get('partial') or data.get('truncated') or data.get('errors')
                    or data.get('state') in {'partial', 'failed', 'api_error', 'unknown'}): return []
        query = task['request']['prompt']
        key = self._route_key(query)
        if not key: return []
        active = {s['name'] for s in self.catalog()}
        names = list(dict.fromkeys(n for n in names if n in active))[:3]
        observed = {str((a['spec'].get('remote') or {}).get('name') or a['spec']['name']) for a in evidence}
        def family(name):
            name = name.replace('google_calendar.', 'google.calendar.')
            if name.startswith('gmail.'): name = 'google.' + name
            return '.'.join(name.split('.')[:2]) if name.startswith('google.') else name
        references = {name: re.findall(r'`([A-Za-z][A-Za-z0-9_.-]+)`', self._read(name)['content']) for name in names}
        focused = [name for name in names if any(family(tool) == family(used)
                   for tool in references[name] for used in observed)]
        generic = [name for name in names if not any('.' in tool or '_' in tool for tool in references[name])]
        names = focused or generic[:1]
        with self._db() as db:
            for name in names:
                inserted = db.execute('INSERT OR IGNORE INTO skill_routes VALUES(?,?,?,?)',
                    (key, name, task['id'], time.time())).rowcount
                if inserted: self._event(db, name, 'learned_match', source='task:' + task['id'])
            db.execute('DELETE FROM skill_routes WHERE rowid IN (SELECT rowid FROM skill_routes ORDER BY created DESC LIMIT -1 OFFSET 2000)')
        return names

    def _read(self, name, resource=None, *, archived=False):
        skill = next((s for s in (self.inventory() if archived else self.catalog()) if s['name'] == name), None)
        if not skill: raise ValueError('Skill not found.')
        path = Path(skill['path'])
        if resource:
            target = (path.parent / resource).resolve()
            if not target.is_relative_to(path.parent.resolve()) or target.suffix.lower() != '.md':
                raise ValueError('Skill reference must be a Markdown file inside the skill.')
            path = target
        raw = path.read_text(encoding='utf-8-sig')
        with self._db() as db:
            origin = db.execute('SELECT * FROM skill_sources WHERE name=?', (name,)).fetchone()
        return {'name': name, 'content': raw[:24000], 'truncated': len(raw) > 24000,
                'revision': hashlib.sha256(raw.encode()).hexdigest(), **({'provenance': dict(origin)} if origin else {})}

    def read(self, name, resource=None, *, source=None):
        result = self._read(name, resource)
        self.track(name, 'view', source=source)
        return result

    def track(self, name, kind, *, source=None):
        if kind not in {'view', 'use'}: raise ValueError('Unknown skill usage.')
        if not any(s['name'] == name for s in self.inventory()): raise ValueError('Skill not found.')
        with self._db() as db:
            if source and not db.execute('INSERT OR IGNORE INTO skill_usage VALUES(?,?,?)', (name, kind, source)).rowcount: return
            db.execute('INSERT OR IGNORE INTO skill_meta(name,created) VALUES(?,?)', (name, time.time()))
            field, count = ('last_use', 'uses') if kind == 'use' else ('last_view', 'views')
            db.execute(f"UPDATE skill_meta SET {field}=?, {count}={count}+1, state=CASE WHEN state='stale' THEN 'active' ELSE state END WHERE name=?", (time.time(), name))

    @staticmethod
    def render(*, name, description, instructions, triggers, verification, correction, expected_revision):
        import yaml
        from ..logs.redaction import redact_text
        if not isinstance(name, str) or not re.fullmatch(r'[a-z0-9][a-z0-9-]{0,62}', name):
            raise ValueError('Use a skill name of lowercase letters, digits and hyphens.')
        if not all(isinstance(s, str) and s.strip() for s in (description, instructions, verification, correction)):
            raise ValueError('Description, procedure, verification evidence and correction are required.')
        if (len(description) > 500 or len(instructions) > 20000 or len(verification) > 3000 or len(correction) > 3000
                or not isinstance(expected_revision, str) or len(expected_revision) not in {0, 64}
                or not isinstance(triggers, list) or not 1 <= len(triggers) <= 12
                or any(not isinstance(t, str) or not t.strip() or len(t) > 100 for t in triggers)):
            raise ValueError('Use bounded skill text, trigger keywords and a current revision.')
        raw = '---\n' + yaml.safe_dump({'name': name, 'description': description,
                  'metadata': {'hanni': {'triggers': triggers}}}, sort_keys=False) + '---\n\n' + instructions.strip() + '\n'
        if len(raw) > 24000 or any(redact_text(s) != s for s in (raw, verification, correction)):
            raise ValueError('Skill exceeds 24KB or contains credential-like content.')
        return raw

    def _event(self, db, name, action, revision='', source='owner'):
        db.execute('INSERT INTO skill_events VALUES(?,?,?,?,?,?)', (uuid4().hex, name, action, revision, source[:200], time.time()))

    def _save(self, db, payload, *, source, resources=None):
        raw = self.render(**payload)
        name = payload['name']
        try: previous = self._read(name, archived=True)
        except ValueError: previous = {'revision': '', 'content': ''}
        if previous['revision'] != payload['expected_revision']:
            raise ValueError('Skill changed. Read its current revision before saving.')
        self.learned.mkdir(parents=True, exist_ok=True)
        folder = self.learned / name
        folder.mkdir(exist_ok=True)
        if folder.is_symlink() or not folder.resolve().is_relative_to(self.learned.resolve()):
            raise ValueError('Skill directory escapes learned procedures.')
        original = next((s for s in load_skills(metadata_only=True) if s['name'] == name), None)
        if original and Path(original['path']).name == 'SKILL.md':
            # A learned override must retain bundled references and support files.
            # Never flatten a package or copy through linked source/target paths.
            import shutil
            base = Path(original['path']).parent
            files = [p for p in base.rglob('*') if p.is_file() and p.name != 'SKILL.md']
            if len(files) > 250 or sum(p.stat().st_size for p in files) > 8 * 1024 * 1024:
                raise ValueError('Skill support package exceeds the copy limit.')
            for path in files:
                target = folder / path.relative_to(base)
                if not path.resolve().is_relative_to(base.resolve()) or not target.resolve().is_relative_to(folder.resolve()):
                    raise ValueError('Skill support path escapes its package.')
                if not target.exists():
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(path, target)
        revision = hashlib.sha256(raw.encode()).hexdigest()
        if previous['revision'] and not db.execute('SELECT 1 FROM revisions WHERE name=? AND revision=?', (name, previous['revision'])).fetchone():
            db.execute('INSERT INTO revisions(name,revision,content,verification,correction) VALUES(?,?,?,?,?)',
                       (name, previous['revision'], previous['content'], 'Previous instruction revision', 'Before update'))
        db.execute('INSERT INTO revisions(name,revision,content,verification,correction) VALUES(?,?,?,?,?)',
                   (name, revision, raw, payload['verification'], payload['correction']))
        fd, temp = tempfile.mkstemp(dir=folder, suffix='.tmp')
        try:
            with os.fdopen(fd, 'w', encoding='utf-8', newline='') as stream:
                for relative, content in (resources or {}).items():
                    target = folder / relative
                    if not target.resolve().is_relative_to(folder.resolve()) or target.is_symlink():
                        raise ValueError('Skill reference escapes its package.')
                    target.parent.mkdir(parents=True, exist_ok=True)
                    if target.exists() and target.read_bytes() != content:
                        raise ValueError('A skill reference already has local changes.')
                    if not target.exists():
                        with target.open('xb') as resource: resource.write(content)
                stream.write(raw)
            os.replace(temp, folder / 'SKILL.md')
        finally:
            if Path(temp).exists(): Path(temp).unlink()
        now = time.time()
        db.execute('INSERT OR IGNORE INTO skill_meta(name,created) VALUES(?,?)', (name, now))
        db.execute("UPDATE skill_meta SET state='active',last_patch=?,patches=patches+1 WHERE name=?", (now, name))
        self._event(db, name, 'updated' if previous['revision'] else 'created', revision, source)
        return {'ok': True, 'data': {'name': name, 'revision': revision, 'verified_by_runtime': False},
                'message': 'Procedure saved for future matching tasks. Model weights were not changed.'}

    def save(self, *, source='agent_tool', **payload):
        with self._db() as db:
            db.execute('BEGIN IMMEDIATE')
            if isinstance(source, str) and source.startswith('task:'):
                # HANNI-04: a blocked proposal must not be silently converted
                # into a direct agent write. Owner saves are untouched.
                document = {**payload, 'absorbs': []}
                fingerprint = hashlib.sha256(json.dumps(document, sort_keys=True).encode()).hexdigest()
                if db.execute("SELECT 1 FROM skill_proposals WHERE fingerprint=? AND status='rejected'",
                              (fingerprint,)).fetchone():
                    raise ValueError('The owner rejected this exact change. An agent cannot re-apply it as a direct save.')
            return self._save(db, payload, source=source)

    def install_package(self, payload, resources, provenance):
        name = payload['name']
        source = 'internet:' + provenance['repository'] + '@' + provenance['commit_sha'] + ':' + provenance['source_path']
        # Validate the complete document before creating any package files.
        self.render(**payload)
        with self._db() as db:
            db.execute('BEGIN IMMEDIATE')
            existing = next((s for s in self.inventory() if s['name'] == name), None)
            if existing:
                origin = db.execute('SELECT * FROM skill_sources WHERE name=?', (name,)).fetchone()
                if origin and all(origin[k] == v for k, v in provenance.items()):
                    return {'ok': True, 'data': {'name': name, 'installed': False, 'state': existing['state'], **provenance},
                            'message': 'This revision is already installed; local instructions were retained.'}
                raise ValueError('A bundled or saved skill already owns this name. Existing instructions were retained.')
            result = self._save(db, payload, source=source, resources=resources)
            db.execute('INSERT INTO skill_sources VALUES(?,?,?,?,?,?)',
                (name, provenance['repository'], provenance['commit_sha'], provenance['source_path'], provenance['content_sha256'], time.time()))
            result['data'].update(installed=True, files=len(resources) + 1, **provenance)
            result['message'] = 'Skill package installed. No downloaded scripts or installers were executed. Load with skill_read and check required tools before use.'
            return result

    PAYLOAD_KEYS = {'name', 'description', 'instructions', 'triggers', 'verification', 'correction', 'expected_revision'}

    def stage(self, payload, *, source='agent_tool', absorbs=None, replaces=None, evidence=None):
        # HANNI-04: a proposal may never carry its own verification flag or
        # unknown fields; evidence is bound from trusted runtime state.
        if not isinstance(payload, dict) or not set(payload) <= self.PAYLOAD_KEYS:
            raise ValueError('A proposal contains unknown or self-asserted fields.')
        if evidence is not None and (not isinstance(evidence, dict) or not isinstance(evidence.get('task'), str)
                                     or not isinstance(evidence.get('actions', []), list)
                                     or any(type(a) is not str for a in evidence.get('actions', []))):
            raise ValueError('Evidence must name the owning task and its action references.')
        fixtures = (evidence or {}).get('fixtures') or []
        if not isinstance(fixtures, list) or len(fixtures) > 12 or any(
                not isinstance(c, dict) or set(c) != {'request', 'expect'} or not isinstance(c['request'], str)
                or not 1 <= len(c['request']) <= 300 or c['expect'] not in {'hit', 'miss'} for c in fixtures):
            raise ValueError('Fixtures are bounded request/expect pairs; failed examples may be test cases, never verified successes.')
        raw = self.render(**payload)
        try: before = self._read(payload['name'], archived=True)
        except ValueError: before = {'revision': '', 'content': ''}
        if before['revision'] != payload['expected_revision']:
            raise ValueError('Skill changed. Read its current revision before staging.')
        absorbs = absorbs or []
        if not isinstance(absorbs, list) or len(absorbs) > 8: raise ValueError('Choose at most eight overlapping learned skills.')
        for target in absorbs:
            if not isinstance(target, dict) or set(target) != {'name', 'revision'} or target['name'] == payload['name']:
                raise ValueError('Choose exact distinct source skills for consolidation.')
            skill = self._managed(target['name'], target['revision'])
            if skill.get('pinned') or skill['overrides_bundled'] or skill['state'] == 'archived' or any(p.name != 'SKILL.md' for p in Path(skill['path']).parent.iterdir()):
                raise ValueError('Pinned, archived and support-file skills must remain standalone.')
        document = {**payload, 'absorbs': absorbs}
        fingerprint = hashlib.sha256(json.dumps(document, sort_keys=True).encode()).hexdigest()
        with self._db() as db:
            db.execute('BEGIN IMMEDIATE')
            previous = None
            if replaces:
                previous = db.execute('SELECT * FROM skill_proposals WHERE id=?', (replaces[0],)).fetchone()
                if not previous or previous['fingerprint'] != replaces[1] or previous['status'] != 'pending':
                    raise ValueError('The proposal changed. Inspect it before revising.')
                old = json.loads(previous['payload'])
                if old['name'] != payload['name'] or old['expected_revision'] != payload['expected_revision']:
                    raise ValueError('A revision must address the same skill and baseline.')
            if db.execute("SELECT count(*) FROM skill_proposals WHERE status='pending'").fetchone()[0] >= 500:
                raise ValueError('Review pending skill proposals before creating more.')
            key, now = uuid4().hex, time.time()
            db.execute('INSERT OR IGNORE INTO skill_proposals VALUES(?,?,?,?,?,?,?,?,?)',
                       (key, fingerprint, json.dumps(document), before['content'], raw, source[:200], 'pending', now, now))
            row = db.execute('SELECT * FROM skill_proposals WHERE fingerprint=?', (fingerprint,)).fetchone()
            if previous and previous['id'] != row['id']:
                db.execute("UPDATE skill_proposals SET status='superseded',updated=? WHERE id=?", (now, previous['id']))
                self._event(db, payload['name'], 'superseded', previous['fingerprint'], source)
            if row['id'] == key: self._event(db, payload['name'], 'proposed', fingerprint, source)
            if evidence:
                # Idempotent per (proposal, source task): identical content
                # from two tasks keeps one proposal and both evidence rows;
                # retries create neither duplicate. Stored text is redacted
                # so raw conversations, credentials and tool payloads never
                # land in the evidence table.
                from ..logs.redaction import redact_text
                safe_fixtures = [{'request': redact_text(c['request']), 'expect': c['expect']} for c in fixtures]
                db.execute('INSERT OR IGNORE INTO proposal_sources VALUES(?,?,?,?,?,?,?)',
                           (uuid4().hex, row['id'], redact_text(evidence['task'])[:120],
                            redact_text(evidence.get('request_excerpt') or '')[:300],
                            json.dumps(sorted(set(evidence.get('actions') or []))[:50]),
                            json.dumps(safe_fixtures), time.time()))
            return self._proposal(row)

    def proposal(self, proposal_id):
        with self._db() as db:
            row = db.execute('SELECT * FROM skill_proposals WHERE id=?', (proposal_id,)).fetchone()
        if not row:
            raise ValueError('Proposal not found.')
        return self._proposal(row)

    def proposal_sources(self, proposal_id):
        with self._db() as db:
            return [{'task': r['task'], 'request_excerpt': r['request_excerpt'],
                     'actions': json.loads(r['actions'] or '[]'), 'fixtures': json.loads(r['fixtures'] or '[]'),
                     'created': r['created']}
                    for r in db.execute('SELECT * FROM proposal_sources WHERE proposal=? ORDER BY created', (proposal_id,))]

    def check_state(self, proposal_id):
        # Owner-facing verdict for the Skills dashboard: the same bindings the
        # acceptance gate enforces, without the transaction.
        from .skill_replay import case_hash, catalog_hash
        from .skills import MATCHER_VERSION
        with self._db() as db:
            row = db.execute('SELECT * FROM skill_proposals WHERE id=?', (proposal_id,)).fetchone()
            if not row: return {'bound': False, 'status': 'unknown'}
            document = json.loads(row['payload'])
            fixtures = self._fixtures(db, row['id'], document['name'])
            replay = db.execute('SELECT * FROM skill_replays WHERE proposal=? ORDER BY created DESC LIMIT 1',
                                (row['id'],)).fetchone()
            if not replay:
                return {'bound': bool(fixtures), 'verdict': None, 'stale': False,
                        'status': 'checks_required' if fixtures else 'replay_not_applicable'}
            try: live_revision = self._read(document['name'], archived=True)['revision']
            except ValueError: live_revision = ''
            live_catalog = self.catalog()
            stale = (replay['fingerprint'] != row['fingerprint'] or replay['matcher_version'] != MATCHER_VERSION
                     or replay['active_revision'] != live_revision
                     or replay['case_hash'] != case_hash(fixtures)
                     or replay['catalog_hash'] != catalog_hash(live_catalog))
            detail = json.loads(replay['detail'] or '{}')
            return {'bound': bool(fixtures), 'verdict': replay['verdict'], 'stale': stale,
                    'status': 'stale' if stale else replay['verdict'],
                    'reason': detail.get('reason'), 'elapsed': replay['elapsed'],
                    'cases': detail.get('cases') or [], 'config': json.loads(replay['config'] or '{}')}

    def record_replay(self, proposal_id, fingerprint, active_revision, case_hash, catalog_hash,
                      matcher_version, verdict, detail, elapsed, config):
        key = uuid4().hex
        with self._db() as db:
            db.execute('INSERT INTO skill_replays VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
                       (key, proposal_id, fingerprint, active_revision, case_hash, catalog_hash,
                        matcher_version, verdict, json.dumps(detail), elapsed, json.dumps(config), time.time()))
        return {'id': key, 'proposal': proposal_id, 'verdict': verdict, 'fingerprint': fingerprint,
                'active_revision': active_revision, 'case_hash': case_hash, 'catalog_hash': catalog_hash,
                'matcher_version': matcher_version, **detail}

    def latest_replay(self, proposal_id):
        with self._db() as db:
            row = db.execute('SELECT * FROM skill_replays WHERE proposal=? ORDER BY created DESC LIMIT 1',
                             (proposal_id,)).fetchone()
        if not row:
            return None
        return {'id': row['id'], 'fingerprint': row['fingerprint'], 'active_revision': row['active_revision'],
                'case_hash': row['case_hash'], 'catalog_hash': row['catalog_hash'],
                'matcher_version': row['matcher_version'], 'verdict': row['verdict'],
                'detail': json.loads(row['detail'] or '{}'), 'elapsed': row['elapsed'],
                'config': json.loads(row['config'] or '{}'), 'created': row['created']}

    @staticmethod
    def _proposal(row):
        return {'id': row['id'], 'revision': row['fingerprint'], 'data': json.loads(row['payload']), 'source': row['source'],
                'status': row['status'], 'created': row['created'],
                'diff': ''.join(difflib.unified_diff(row['before_text'].splitlines(True), row['after_text'].splitlines(True),
                                                  fromfile='current/SKILL.md', tofile='proposed/SKILL.md'))}

    def proposals(self, *, status='pending'):
        with self._db() as db:
            return [self._proposal(r) for r in db.execute('SELECT * FROM skill_proposals WHERE status=? ORDER BY created DESC LIMIT 100', (status,))]

    def review(self, key, revision, action, *, protected=()):
        if action not in {'accept', 'reject'}: raise ValueError('Accept or reject the displayed proposal.')
        with self._db() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT * FROM skill_proposals WHERE id=?', (key,)).fetchone()
            if not row or row['fingerprint'] != revision: raise ValueError('Proposal changed. Inspect it again.')
            status = 'accepted' if action == 'accept' else 'rejected'
            if row['status'] == status: return self._proposal(row)
            if row['status'] != 'pending': raise ValueError('This proposal has already been reviewed.')
            payload = json.loads(row['payload'])
            if action == 'accept':
                # HANNI-04: acceptance requires a passing replay bound to
                # this exact proposal fingerprint, baseline revision, case
                # set, catalog and matcher version. Stale or blocked replays
                # refuse; a stale browser tab cannot bypass the gate.
                self._acceptance_gate(db, row, payload)
                absorbs = payload.pop('absorbs')
                for target in absorbs:
                    skill = self._managed(target['name'], target['revision'])
                    if skill.get('pinned') or skill['overrides_bundled'] or target['name'] in protected or skill['state'] == 'archived' or any(p.name != 'SKILL.md' for p in Path(skill['path']).parent.iterdir()):
                        raise ValueError('A consolidation source became protected. Stage a new proposal.')
                self._save(db, payload, source=row['source'])
                for target in absorbs:
                    db.execute('INSERT OR IGNORE INTO skill_meta(name,created) VALUES(?,?)', (target['name'], time.time()))
                    db.execute("UPDATE skill_meta SET state='archived' WHERE name=?", (target['name'],))
                    self._event(db, target['name'], 'archived', target['revision'], 'consolidated:' + payload['name'])
            db.execute('UPDATE skill_proposals SET status=?,updated=? WHERE id=?', (status, time.time(), key))
            self._event(db, payload['name'], status, revision, row['source'])
            return self._proposal(db.execute('SELECT * FROM skill_proposals WHERE id=?', (key,)).fetchone())

    def _managed(self, name, revision):
        skill = next((s for s in self.inventory() if s['name'] == name), None)
        if not skill or skill['origin'] != 'learned': raise ValueError('Lifecycle changes apply only to learned skills.')
        if self._read(name, archived=True)['revision'] != revision: raise ValueError('Skill changed. Inspect it again.')
        return skill

    def lifecycle(self, name, revision, action):
        if action not in {'archive', 'restore', 'pin', 'unpin'}: raise ValueError('Choose a supported skill action.')
        with self._db() as db:
            db.execute('BEGIN IMMEDIATE')
            self._managed(name, revision)
            db.execute('INSERT OR IGNORE INTO skill_meta(name,created) VALUES(?,?)', (name, time.time()))
            if action in {'archive', 'restore'}:
                db.execute('UPDATE skill_meta SET state=?,last_use=? WHERE name=?', ('archived' if action == 'archive' else 'active', time.time(), name))
            else: db.execute('UPDATE skill_meta SET pinned=? WHERE name=?', (action == 'pin', name))
            self._event(db, name, action, revision)
        return {'name': name, 'action': action}

    def curate(self, *, now=None, stale_days=14, archive_days=30, protected=(), dry_run=False):
        now = time.time() if now is None else now
        changes = []
        with self._db() as db:
            db.execute('BEGIN IMMEDIATE')
            for skill in self.inventory():
                if skill['origin'] != 'learned' or skill['overrides_bundled'] or skill['state'] == 'archived' or skill.get('pinned') or skill['name'] in protected: continue
                created = skill.get('created') or Path(skill['path']).stat().st_mtime
                last = max(skill.get('last_use') or created, skill.get('last_view') or created, skill.get('last_patch') or created)
                days = (now - last) / 86400
                state = 'archived' if days >= archive_days else 'stale' if days >= stale_days else 'active'
                if state == skill['state']: continue
                changes.append({'name': skill['name'], 'from': skill['state'], 'to': state})
                if not dry_run:
                    db.execute('INSERT OR IGNORE INTO skill_meta(name,created) VALUES(?,?)', (skill['name'], created))
                    db.execute('UPDATE skill_meta SET state=? WHERE name=?', (state, skill['name']))
                    self._event(db, skill['name'], state, source='curator')
        return {'changes': changes, 'dry_run': dry_run, 'deletes': 0}

    def detail(self, name, *, track=False):
        row = self._read(name, archived=True)
        if track: self.track(name, 'view')
        import yaml
        from .skills import FRONT
        front = FRONT.match(row['content'])
        meta = yaml.safe_load(front.group(1)) if front else {}
        with self._db() as db:
            history = [dict(r) for r in db.execute('SELECT revision,verification,correction,created FROM revisions WHERE name=? ORDER BY rowid DESC LIMIT 30', (name,))]
        skill = next(s for s in self.inventory() if s['name'] == name)
        return {**row, 'description': meta.get('description', ''), 'triggers': skill['triggers'],
                'instructions': row['content'][front.end():].strip() if front else row['content'], 'history': history}

    def _fixtures(self, db, proposal_id, target):
        cases, seen = [], set()
        for row in db.execute('SELECT fixtures FROM proposal_sources WHERE proposal=? ORDER BY created', (proposal_id,)):
            for case in json.loads(row['fixtures'] or '[]'):
                if case['request'] not in seen:
                    seen.add(case['request']); cases.append({'request': case['request'], 'expect': case['expect'], 'target': target})
        return cases

    def _acceptance_gate(self, db, row, payload):
        from .skill_replay import case_hash, catalog_hash
        from .skills import MATCHER_VERSION
        document = json.loads(row['payload'])
        fixtures = self._fixtures(db, row['id'], document['name'])
        # HANNI-04 proposals carry bound evidence sources; those must prove
        # themselves by replay. Legacy owner-flow proposals without bound
        # sources stay approvable but display as unverified.
        if not fixtures:
            return
        replay = db.execute('SELECT * FROM skill_replays WHERE proposal=? ORDER BY created DESC LIMIT 1',
                            (row['id'],)).fetchone()
        if not replay:
            raise ValueError('A passing replay is required before acceptance: run checks first.')
        try: live_revision = self._read(document['name'], archived=True)['revision']
        except ValueError: live_revision = ''
        live_catalog = self.catalog()
        if (replay['fingerprint'] != row['fingerprint'] or replay['matcher_version'] != MATCHER_VERSION
                or replay['active_revision'] != live_revision
                or replay['case_hash'] != case_hash(fixtures)
                or replay['catalog_hash'] != catalog_hash(live_catalog)):
            raise ValueError('Stale replay: the baseline, case set or catalog changed after the checks. Run them again.')
        if replay['verdict'] != 'routing_verified_eligible':
            detail = json.loads(replay['detail'] or '{}')
            raise ValueError(f'This proposal is not eligible for replay-based approval ({replay["verdict"]}: '
                             f'{detail.get("reason") or "see checks"}).')

    def rollback(self, name, expected_revision, target_revision, *, source='owner'):
        if not isinstance(source, str) or source.startswith('task:'):
            raise ValueError('Only the owner can roll back a skill revision.')
        import yaml as _yaml
        from .skills import FRONT
        with self._db() as db:
            db.execute('BEGIN IMMEDIATE')
            try: current = self._read(name, archived=True)
            except ValueError: raise ValueError('Only learned skills can be rolled back.')
            if expected_revision != current['revision']: raise ValueError('Skill changed. Read its current revision before rolling back.')
            revision = db.execute('SELECT * FROM revisions WHERE name=? AND revision=?', (name, target_revision)).fetchone()
            if not revision: raise ValueError('That revision does not exist for this skill.')
            content = revision['content'] or ''
            match = re.match(FRONT, content)
            meta = _yaml.safe_load(match.group(1)) if match else {}
            triggers = ((meta.get('metadata') or {}).get('hanni') or {}).get('triggers') or []
            payload = {'name': name, 'description': str(meta.get('description') or '')[:500],
                       'instructions': (content[match.end():] if match else content)[:20000],
                       'triggers': [str(t)[:100] for t in triggers][:12] or [name],
                       'verification': revision['verification'] or 'Restored a previously accepted revision.',
                       'correction': revision['correction'] or '', 'expected_revision': expected_revision}
            saved = self._save(db, payload, source=source)
            self._event(db, name, 'rolled_back', saved['data']['revision'], source)
            return saved

    def journey(self, limit=100):
        with self._db() as db:
            return [dict(r) for r in db.execute('SELECT * FROM skill_events ORDER BY created DESC LIMIT ?', (min(200, limit),))]
