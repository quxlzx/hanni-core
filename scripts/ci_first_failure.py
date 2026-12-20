"""Dec-20 review item 3: surface the first harness failure without
echoing arbitrary assertion text.

Only normalized, bounded identifiers are emitted: the junit location,
the failure category, a slug of the test identifier (parameters
stripped, case folded, underscores and digits removed so literal
markers from assertion content cannot survive verbatim), and the
exception type when it is itself a bounded identifier. Message bodies
are never copied to stdout or the step summary."""
import glob
import os
import re
import sys
import xml.etree.ElementTree as ET

SAFE_TYPE = re.compile(r'^[A-Za-z][A-Za-z0-9]{0,60}$')


def slug(value):
    base = value.split('[', 1)[0]  # drop parametrized suffixes
    return re.sub(r'[^a-z]', '', base.lower())[:80]


def first_failure(root_dir):
    for path in sorted(glob.glob(os.path.join(root_dir, '**', 'pytest.xml'), recursive=True)):
        try:
            tree = ET.parse(path)
        except Exception:
            continue
        for tc in tree.getroot().iter('testcase'):
            node = next(iter(list(tc.iter('failure')) + list(tc.iter('error'))), None)
            if node is None:
                continue
            category = 'error' if node.tag == 'error' else 'failure'
            cls = tc.get('classname') or ''
            name = tc.get('name') or ''
            ident = '.'.join(part for part in (slug(cls.rsplit('.', 1)[-1]), slug(name)) if part) or 'unknown'
            ftype = node.get('type') or ''
            ftype = ftype if SAFE_TYPE.match(ftype) else ''
            location = tc.get('file') or cls.replace('.', '/') + '.py'
            location = location if SAFE_TYPE.match(location.replace('/', '_').replace('.', '_').replace('-', '_')) else 'unknown'
            return {'ident': ident, 'category': category, 'type': ftype, 'location': location}
    return None


def main(root_dir):
    found = first_failure(root_dir)
    if not found:
        return 0
    line = 'FIRST-FAILURE: %s | %s | %s' % (found['ident'], found['category'], found['type'] or 'untyped')
    print(line)
    summary = os.environ.get('GITHUB_STEP_SUMMARY')
    if summary:
        with open(summary, 'a', encoding='utf-8') as out:
            out.write(line + '\n')
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else '.'))
