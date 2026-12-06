#!/usr/bin/env python3
"""Proposed first Test262 focus ledger (Python 3.9+, no guest execution).

Default: JSON summary. --jsonl: same summary on line one, then one record
per pinned test/ entry, in path-byte order (including nonmatches and fixtures).
--self-test: synthetic metadata/selection/accounting checks without Git.

Variants are *required interpretations of the source*, not runnable cases,
outcomes or a conformance score. The inclusive selector is a union of named
path families and exact frontmatter tags/esids; it does not examine JS bodies
for semantic coverage. No support, edition, staging or manifest filter is
applied. Exit 1 publishes diagnostics with unresolved accounting; exit 2 is
an inventory/provenance error. Uses only local Git objects, not vendor files.
"""

import argparse
from collections import Counter, defaultdict
from contextlib import contextmanager
import json
from pathlib import Path
import re
import subprocess
import sys


BASE = '8d2bccf3af9db632bb38050869ad99341d808f13'
PIN = '2a1ade303f72d3de80565c921d685222405c32ce'
SUBMODULE = 'vendor/test262'
EXCEPTION = ('test/language/statements/using/'
             'initializer-disposed-at-end-of-each-iteration-of-forofstatementjs')
REGULAR = {'100644', '100755'}
MAX_TREE = 16 * 1024 * 1024
MAX_BLOB = 8 * 1024 * 1024
MAX_METADATA = 64 * 1024
OID = re.compile(r'[a-f0-9]{40}')
ATOM = r'[a-zA-Z0-9_.%+@-]+'
INCLUDE = rf'(?:{ATOM}/)*{ATOM}'
# The exact pin has standalone delimiter lines even in raw cases with
# executable/invalid prefixes (notably the hashbang tests). No JS lexer.
LINE_PREFIX = re.compile(rb'(?:\A(?:\xef\xbb\xbf)?|[\r\n]|\xe2\x80[\xa8\xa9])[ \t]*\Z')
FLAGS = set('noStrict onlyStrict raw module async generated CanBlockIsFalse CanBlockIsTrue '
            'non-deterministic'.split())
LIST_KEYS = {'flags', 'features', 'includes', 'locale'}
TEXT_KEYS = {'description', 'info', 'author', 'es5id', 'es6id'}
DEFAULT_HARNESS = ('assert.js', 'sta.js')
ASYNC_HARNESS = 'doneprintHandle.js'
STANDARD_ROOT = 'test/built-ins'
BUILTIN_ROOTS = (STANDARD_ROOT, 'test/annexB/built-ins', 'test/staging/built-ins',
                 'test/staging/sm')
LANGUAGE_ROOTS = ('test/language', 'test/annexB/language')
ECMA402 = ('test/intl402/', 'test/staging/intl402/')

# Prefixes have a terminal slash (Array never matches ArrayBuffer, etc.).
def family(roots, children):
    return tuple(f'{root}/{child}/' for root in roots for child in children.split())


PATHS = {
    'math': family(BUILTIN_ROOTS, 'Math'),
    'array': family(BUILTIN_ROOTS, 'Array') + tuple(f'{root}Array/' for root in ECMA402),
    'array-iterator-prototype': family(BUILTIN_ROOTS, 'ArrayIteratorPrototype'),
    'iterator': family(BUILTIN_ROOTS, 'Iterator'),
    'object': family(BUILTIN_ROOTS, 'Object') + ('test/staging/sm/object/',),
    'function': family(BUILTIN_ROOTS, 'Function'),
    'related-symbol': family(BUILTIN_ROOTS, 'Symbol'),
    'related-buffers': family(BUILTIN_ROOTS, 'ArrayBuffer SharedArrayBuffer DataView TypedArray '
                              'TypedArrayConstructors Int8Array Int16Array Int32Array Uint8Array '
                              'Uint8ClampedArray Uint16Array Uint32Array Float16Array Float32Array '
                              'Float64Array BigInt64Array BigUint64Array'),
    'related-reflect-proxy': family(BUILTIN_ROOTS, 'Reflect Proxy'),
    'related-generator-intrinsics': family(BUILTIN_ROOTS, 'GeneratorPrototype GeneratorFunction '
                                           'AsyncGeneratorPrototype AsyncGeneratorFunction '
                                           'AsyncFunction ThrowTypeError AsyncGenerators'),
    'language-array-spread-call-new': family(LANGUAGE_ROOTS, 'expressions/array expressions/call '
                                              'expressions/new expressions/new.target '
                                              'rest-parameters arguments-object') + (
                                                  'test/staging/sm/expressions/array/',
                                                  'test/staging/sm/expressions/call/',
                                                  'test/staging/sm/expressions/new/',
                                              ),
    'language-destructuring': family(LANGUAGE_ROOTS, 'destructuring expressions/assignment/dstr '
                                     'expressions/assignment/destructuring') + (
                                         'test/staging/sm/destructuring/',
                                     ),
    'language-object-class-prototype': family(LANGUAGE_ROOTS, 'expressions/class statements/class '
                                              'expressions/object expressions/super expressions/this '
                                              'expressions/instanceof expressions/in '
                                              'expressions/member-expression expressions/property-accessors '
                                              'computed-property-names types/object statements/for-in') + family(
                                                  ('test/staging/sm',), 'class fields PrivateName'),
    'language-functions-iteration': family(LANGUAGE_ROOTS, 'expressions/function expressions/arrow-function '
                                            'expressions/async-arrow-function expressions/async-function '
                                            'expressions/async-generator expressions/generators '
                                            'expressions/yield function-code statements/function '
                                            'statements/async-function statements/generators '
                                            'statements/async-generator statements/for-of '
                                            'statements/for-await-of') + family(
                                                ('test/staging/sm',), 'generators async-functions '
                                                'statements/for-of statements/for-await-of'),
}
EXACT_PATHS = {
    'language-object-class-prototype': ('test/staging/sm/extensions/array-inherited-__proto__.js',),
    'language-destructuring': ('test/language/statements/for/head-let-destructuring.js',),
    # For-of resource-management cases live in otherwise separate suites.
    'language-functions-iteration': (
        EXCEPTION,
        'test/staging/explicit-resource-management/await-using-in-for-of-statement.js',
        'test/language/statements/using/syntax/using-invalid-assignment-statement-body-for-of.js',
        'test/language/statements/await-using/initializer-Symbol.asyncDispose-called-at-end-of-each-iteration-of-forofstatement.js',
        'test/language/statements/await-using/initializer-Symbol.dispose-called-at-end-of-each-iteration-of-forofstatement.js',
        'test/language/statements/await-using/syntax/await-using-invalid-assignment-statement-body-for-of.js',
        'test/language/statements/await-using/syntax/await-using-valid-for-await-using-of-of.js',
    ),
}
# Whole intrinsic directories with this suffix, discovered from the pinned
# Git tree paths. A filename with this suffix is not a directory.
ITERATOR_ROOTS = BUILTIN_ROOTS + tuple(root.rstrip('/') for root in ECMA402)
ITERATOR_DIR = re.compile(r'^(?:' + '|'.join(map(re.escape, ITERATOR_ROOTS)) + r')/[^/]*IteratorPrototype/')
STAGING_DSTR = re.compile(r'^test/staging/sm/expressions/destructuring-(?:array|object)-[^/]+\.js\Z')
DIRECT_GROUPS = {
    'primary': ('math', 'array', 'iterator', 'iterator-prototypes'),
    'companion': ('object', 'function'),
}
# dstr/destructuring directories nested in language declarations, parameters,
# catch bindings, etc. Select exact components, not arbitrary name substrings.
DSTR_COMPONENTS = ('dstr', 'destructuring')
FEATURES = {
    'math': 'Math.sumPrecise',
    'array': ('array-find-from-last Array.fromAsync Array.prototype.at Array.prototype.flat '
              'Array.prototype.flatMap Array.prototype.includes Array.prototype.values '
              'array-grouping change-array-by-copy stable-array-sort Symbol.isConcatSpreadable'),
    'iterator': ('async-iteration for-of iterator-chunking iterator-helpers iterator-includes '
                 'iterator-sequencing Iterator.prototype.join joint-iteration '
                 'Symbol.iterator Symbol.asyncIterator'),
    'object': 'Object.fromEntries Object.hasOwn Object.is __proto__ __getter__ __setter__',
    'function': 'caller tail-call-optimization',
    'related-symbol': ('Symbol symbols-as-weakmap-keys Symbol.asyncIterator Symbol.hasInstance '
                       'Symbol.isConcatSpreadable Symbol.iterator Symbol.match Symbol.matchAll '
                       'Symbol.prototype.description Symbol.replace Symbol.search Symbol.species '
                       'Symbol.split Symbol.toPrimitive Symbol.toStringTag Symbol.unscopables'),
    'related-buffers': ('ArrayBuffer arraybuffer-transfer align-detached-buffer-semantics-with-web-reality '
                        'resizable-arraybuffer immutable-arraybuffer SharedArrayBuffer TypedArray '
                        'TypedArray.prototype.at stable-typedarray-sort Float16Array Float32Array Float64Array '
                        'Int8Array Int16Array Int32Array Uint8Array Uint8ClampedArray Uint16Array Uint32Array '
                        'uint8array-base64 DataView DataView.prototype.getFloat32 DataView.prototype.getFloat64 '
                        'DataView.prototype.getInt16 DataView.prototype.getInt32 DataView.prototype.getInt8 '
                        'DataView.prototype.getUint16 DataView.prototype.getUint32 DataView.prototype.setUint8'),
    'related-reflect-proxy': 'Proxy proxy-missing-checks Reflect Reflect.construct Reflect.set Reflect.setPrototypeOf',
    'language-array-spread-call-new': 'new.target rest-parameters',
    'language-destructuring': 'destructuring-assignment destructuring-binding object-rest',
    'language-object-class-prototype': ('class class-fields-private class-fields-private-in class-fields-public '
                                        'class-methods-private class-static-block class-static-fields-private '
                                        'class-static-fields-public class-static-methods-private computed-property-names '
                                        'super object-spread __proto__ decorators nonextensible-applies-to-private'),
    'language-functions-iteration': 'async-iteration for-of arrow-function async-functions default-parameters generators',
}
ESIDS = {
    'iterator': ('sec-@@iterator sec-getiterator sec-iteratorclose sec-createasyncfromsynciterator '
                 'sec-asynciteratorclose sec-asyncfromsynciteratorcontinuation '
                 'sec-%segmentsprototype%-@@iterator'),
    'language-array-spread-call-new': ('sec-argument-lists-runtime-semantics-argumentlistevaluation '
                                      'sec-new-operator sec-new-operator-runtime-semantics-evaluation '
                                      'sec-function-calls-runtime-semantics-evaluation prod-SuperCall'),
    'language-destructuring': 'prod-AssignmentPattern',
    'language-object-class-prototype': ('sec-__proto__-property-names-in-object-initializers '
                                        'sec-immutable-prototype-exotic-objects-setprototypeof-v '
                                        'prod-ClassDeclaration prod-ClassExpression prod-ClassTail '
                                        'prod-ClassElement prod-SuperProperty'),
}
REVERSE_TAGS = {
    kind: {tag: tuple(category for category, tags in groups.items() if tag in tags.split())
           for tag in sorted({tag for tags in groups.values() for tag in tags.split()})}
    for kind, groups in (('features', FEATURES), ('esid', ESIDS))
}
# Review hints, NOT selection predicates. Deliberately produce false positives;
# there is no claim that the complement is semantically unrelated.
BOUNDARY_HINT = re.compile(r'array|iterat|for-?of|destructur|spread|proto(?:type)?|'
                           r'construct|(?:^|[-/])call(?:[-./]|$)', re.I)
BOUNDARY_NOTES = (
    'Untagged or differently tagged use outside these directories is not automatically in focus; '
    'path-name hints and the full outside complement are emitted for review, not semantic proof.',
    'Math does not automatically include Number, BigInt, arithmetic operators, or numeric conversions. '
    'Iterator does not automatically include whole Map, Set, String, RegExp, Promise, or Atomics suites.',
    'Annex B and staging are not filtered out. ECMA-402 is a separate capability gap: the pin '
    'calls for skipping these tests on non-402 implementations, but they remain in this goal.',
    'The direct suite is a checkpoint within the focus. It uses named suite paths only; '
    'language cases, exact cross-suite paths and metadata tags do not contribute to it.',
    'Fixtures are never standalone variants. No import/dependency graph or JS $262 call-site analysis '
    'is performed; same-directory module fixtures and host APIs may add requirements.',
    'Test262 package version is not an ECMAScript edition. features.txt gives pinned proposed/standard/host '
    'classes, not minimum editions or evidence that any engine implements a feature.',
    'Each unmodified non-module Script variant is labeled script-as-is (default/noStrict) or script-raw; '
    'its body may itself choose strict mode. raw+module is one unchanged module, not a Script.',
    'Metadata flags and includes are nominal declarations, not instructions to run setup for every phase. '
    'Capability tags are scope annotations; phase_prerequisites are not evidence of supplied support.',
    'A future runner must record the actual observed phase, not copy expected_phase. A negative '
    'requires a typed error from the test at that phase; earlier-phase, baseline setup, unsupported '
    'syntax and untyped parser failures get no credit. Never evaluate parse or resolution negatives, '
    'including poison. Executable raw skips harness files, not the pinned host ABI.',
    'A 100% result needs a standard harness/host and variant-aware runner; the existing reviewed '
    'slice is not that runner. Iterator helpers are ES2025; resizable buffers are ES2024. '
    'Proposal and later-edition cases remain in the denominator; there is no automatic version carve-out.',
)


def git_args(repo, *args):
    return ['git', '--no-replace-objects', '--no-lazy-fetch', '--literal-pathspecs',
            '-C', str(repo), *args]


GIT_ENV = {'PATH': '/usr/bin:/bin', 'LC_ALL': 'C', 'GIT_CONFIG_NOSYSTEM': '1',
           'GIT_CONFIG_GLOBAL': '/dev/null', 'GIT_ALLOW_PROTOCOL': ''}


def git(repo, *args, limit=MAX_METADATA):
    with subprocess.Popen(git_args(repo, *args), env=GIT_ENV, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as proc:
        data = proc.stdout.read(limit + 1)
        if len(data) > limit:
            proc.kill()
            raise ValueError(f'Git {args[0]} output exceeds {limit} bytes')
        if proc.wait() != 0:
            raise ValueError(f'Git {args[0]} failed: {ascii(data[:512])}')
        return data


def tree(data):
    if not data or not data.endswith(b'\0'):
        raise ValueError('empty or unterminated pinned Git tree')
    seen = set()
    for row in sorted(data[:-1].split(b'\0'), key=lambda row: row.partition(b'\t')[2]):
        head, tab, path = row.partition(b'\t')
        fields = head.decode('ascii').split()
        if not tab or not path or path in seen or len(fields) != 3 or not OID.fullmatch(fields[2]):
            raise ValueError('invalid or duplicate pinned Git tree entry')
        seen.add(path)
        yield (*fields, path.decode('utf-8', 'surrogateescape'))


@contextmanager
def open_blobs(repo):
    # One batch process, one request in flight; no pipes with undrained stderr,
    # no arbitrary revisions/paths in requests and no filters or textconv.
    with subprocess.Popen(git_args(repo, 'cat-file', '--batch'), env=GIT_ENV,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc:
        def read_blob(oid):
            if not OID.fullmatch(oid):
                raise ValueError('invalid blob id')
            req = oid.encode('ascii')
            proc.stdin.write(req + b'\n')
            proc.stdin.flush()
            head = proc.stdout.readline(128).split()
            if len(head) != 3 or head[:2] != [req, b'blob'] or not head[2].isdigit():
                raise ValueError(f'missing or invalid pinned blob {oid}')
            size = int(head[2])
            if size > MAX_BLOB:
                raise ValueError(f'pinned blob {oid} exceeds {MAX_BLOB} bytes; no truncated inventory')
            data = proc.stdout.read(size)
            if len(data) != size or proc.stdout.read(1) != b'\n':
                raise ValueError(f'truncated pinned blob {oid}')
            return data

        try:
            yield read_blob
            proc.stdin.close()
            if proc.wait() != 0:
                raise ValueError('Git cat-file batch failed')
        except BaseException:
            proc.kill()
            raise


def feature_registry(data):
    headings = {'## Proposed language features': 'proposed', '## Standard language features': 'standard',
                '## Test-Harness Features': 'host'}
    group = None
    known = {}
    for line in data.decode('utf-8').splitlines():
        group = headings.get(line.strip(), group)
        tag = line.partition('#')[0].strip()
        if tag:
            if not group or tag in known or not re.fullmatch(ATOM, tag):
                raise ValueError(f'invalid pinned feature registry entry: {ascii(tag)}')
            known[tag] = group
    if not set(REVERSE_TAGS['features']) <= known.keys() or set(known.values()) != set(headings.values()):
        raise ValueError('selector and pinned feature registry disagree')
    return known


def kind_of(mode, kind, path):
    if mode not in REGULAR or kind != 'blob':
        return 'unknown'
    if '_FIXTURE' in path.rsplit('/', 1)[-1]:
        return 'fixture-js' if path.endswith('.js') else 'fixture-other'
    if path == EXCEPTION:
        return 'test-reviewed-filename'
    return 'test-js' if path.endswith('.js') else 'unknown'


def fields_of(body):
    """Read the pin's top-level map with indented continuations, not general YAML."""
    fields = {}
    current = None
    lines = [line for line in body.split('\n') if line.strip() and not line.lstrip(' ').startswith('#')]
    baseline = min((len(line) - len(line.lstrip(' ')) for line in lines), default=0)
    for line in lines:
        line = line[baseline:]
        if line.startswith(' ') and not line.lstrip(' ').startswith('\t') and current is not None:
            fields[current][1].append(line)
            continue
        match = re.fullmatch(r'([a-zA-Z][a-zA-Z0-9_-]*):(?=[ ]|$) *(.*)', line)
        if not match:
            raise ValueError('unsupported-map-syntax')
        current, head = match.groups()
        if current in fields:
            raise ValueError(f'duplicate-key:{current}')
        fields[current] = (head.rstrip(), [])
    return fields


def atoms(head, tail, atom):
    """Flat flow list or uniformly indented block list of plain atom strings."""
    if not tail and re.fullmatch(r'\[[^\[\]]*\]', head):
        inner = head[1:-1].strip()
        values = [part.strip(' ') for part in inner.split(',')] if inner else []
    elif not head and tail:
        indent = len(tail[0]) - len(tail[0].lstrip(' '))
        entries = [re.fullmatch(r' {%d}- +(%s) *' % (indent, atom), line) for line in tail]
        if not all(entries):
            raise ValueError
        values = [entry[1] for entry in entries]
    else:
        raise ValueError
    if any(not re.fullmatch(atom, word) for word in values) or len(set(values)) != len(values):
        raise ValueError
    return values


def negative_of(head, tail):
    if head or not tail:
        raise ValueError
    indent = len(tail[0]) - len(tail[0].lstrip(' '))
    values = {}
    for line in tail:
        match = re.fullmatch(r' {%d}(phase|type): +([a-zA-Z][a-zA-Z0-9]*) *' % indent, line)
        if not match or match[1] in values:
            raise ValueError
        values[match[1]] = match[2]
    if set(values) != {'phase', 'type'} or values['phase'] not in {'parse', 'resolution', 'runtime'}:
        raise ValueError
    return values


def metadata(source, registry, harness):
    """Projected metadata, or explicit issues. Never assume default mode on an error.

    Informational prose is opaque (not used to select or plan variants).
    The recognized semantic fields accept only the pin's plain scalar/list/map
    forms. Anchors, aliases, nested flow mappings, quoted semantic atoms, etc.
    are not interpreted as YAML. Absent frontmatter is an audit issue for this
    reviewed pin, even though upstream's general format permits absent metadata.
    """
    try:
        start, end = source.find(b'/*---'), source.find(b'---*/')
        if (start < 0 or end < start + 5 or source.count(b'/*---') != 1
                or source.count(b'---*/') != 1):
            raise ValueError('missing-or-ambiguous-frontmatter')
        if not LINE_PREFIX.search(source, 0, start):
            raise ValueError('unsupported-frontmatter-opening-line')
        body = source[start + 5:end]
        if len(body) > MAX_METADATA:
            raise ValueError('frontmatter-size-limit')
        clean = body.decode('utf-8').replace('\r\n', '\n').replace('\r', '\n')
        if (not clean.startswith('\n') or not clean.rstrip(' \t').endswith('\n')
                or not re.match(rb'(?:[ \t]*(?:[\r\n]|\xe2\x80[\xa8\xa9]|\Z))', source[end + 5:])):
            raise ValueError('unsupported-frontmatter-boundary')
        if re.search(r'[\x00-\x08\x0b-\x1f\x7f]', clean):
            raise ValueError('control-character-in-frontmatter')
        fields = fields_of(clean)
    except UnicodeDecodeError:
        return {}, ['non-utf8-frontmatter']
    except ValueError as exc:
        return {}, [str(exc)]

    facts = {'flags': [], 'features': [], 'includes': [], 'locale': [], 'negative': None, 'esid': None}
    issues = []
    for key, (head, tail) in fields.items():
        try:
            if key in LIST_KEYS:
                values = atoms(head, tail, INCLUDE if key == 'includes' else ATOM)
                if key == 'includes' and any(part in {'.', '..'} for value in values for part in value.split('/')):
                    raise ValueError
                facts[key] = values
            elif key == 'negative':
                facts[key] = negative_of(head, tail)
            elif key == 'esid':
                if tail or not re.fullmatch(ATOM, head):
                    raise ValueError
                facts[key] = head
            elif key in TEXT_KEYS:
                if tail and not re.fullmatch(r'[|>][+-]?', head):
                    raise ValueError
            else:
                issues.append(f'unknown-key:{key}')
        except ValueError:
            facts[key] = None
            issues.append(f'unsupported-or-malformed:{key}')

    flags = set(facts['flags'] or ())
    for key, known in (('flags', FLAGS), ('features', registry), ('includes', harness)):
        issues.extend(f'unknown-{key}:{value}' for value in facts[key] or () if value not in known)
    if (len(flags & {'noStrict', 'onlyStrict'}) > 1
            or flags & {'noStrict', 'onlyStrict'} and flags & {'module', 'raw'}):
        issues.append('conflicting-script-modes')
    if 'raw' in flags and ('async' in flags or facts['includes']):
        issues.append('raw-with-harness-requirements')
    if {'CanBlockIsFalse', 'CanBlockIsTrue'} <= flags:
        issues.append('conflicting-can-block-flags')
    if (facts['negative'] and facts['negative']['phase'] == 'resolution'
            and 'module' not in flags):
        issues.append('resolution-negative-without-module')
    return facts, sorted(issues)


def classify(path, facts):
    matched = defaultdict(list)
    for category, prefixes in PATHS.items():
        for prefix in prefixes:
            if path.startswith(prefix):
                matched[category].append(f'prefix:{prefix}')
    for category, paths in EXACT_PATHS.items():
        if path in paths:
            matched[category].append(f'path:{path}')
    iterator = ITERATOR_DIR.match(path)
    if iterator:
        matched['iterator-prototypes'].append(f'prefix:{iterator[0]}')
    if STAGING_DSTR.fullmatch(path):
        matched['language-destructuring'].append('filename-family:staging-sm-destructuring-array-or-object')
    for root in LANGUAGE_ROOTS:
        if path.startswith(root + '/'):
            for part in sorted(set(path.split('/')[2:-1]) & set(DSTR_COMPONENTS)):
                matched['language-destructuring'].append(f'directory-component:{part}')
    for key, values in (('features', facts.get('features') or ()), ('esid', (facts.get('esid'),))):
        for value in values:
            for category in REVERSE_TAGS[key].get(value, ()):
                matched[category].append(f'{key}:{value}')
    return {category: sorted(reasons) for category, reasons in sorted(matched.items())}


def variant_modes(flags):
    if 'module' in flags:
        return ['module-raw' if 'raw' in flags else 'module']
    if 'raw' in flags:
        return ['script-raw']
    return (['script-as-is'] if 'onlyStrict' not in flags else []) + (
            ['script-strict-prefix'] if 'noStrict' not in flags else [])


def direct_suite(reasons):
    matches = [(group, suite, reason.removeprefix('prefix:'))
               for group, suites in DIRECT_GROUPS.items() for suite in suites
               for reason in reasons.get(suite, ()) if reason.startswith('prefix:')]
    if not matches:
        return None
    if len(matches) != 1:
        raise ValueError('overlapping direct suite prefixes')
    group, suite, prefix = matches[0]
    root = 'standard' if prefix.startswith(STANDARD_ROOT + '/') else 'augmented'
    return {'group': group, 'suite': suite, 'prefix': prefix, 'root_partition': root}


def protocol(facts):
    flags = facts['flags']
    negative = facts['negative']
    phase = negative['phase'] if negative else 'runtime'
    # Stages describe required capabilities, not a runner schedule. Only the
    # harness list fixes evaluation order; setup must precede test evaluation.
    steps = ['fresh-realm-with-required-host'] if phase == 'runtime' else []
    steps.append('parse-and-check-early-errors')
    if 'module' in flags and phase != 'parse':
        steps.append('load-and-link-modules')
    setup = []
    if phase == 'runtime':
        if 'raw' not in flags:
            setup.extend(DEFAULT_HARNESS)
            if 'async' in flags:
                setup.append(ASYNC_HARNESS)
            setup.extend(facts['includes'])
            steps.append('evaluate-harness-before-test')
        steps.append('evaluate-test')
        if 'async' in flags:
            steps.append('observe-async-completion')
    return phase, {'stages': steps, 'harness_evaluation_order': setup,
                   'expected_error_type': negative['type'] if negative else None}


def record(mode, obj_kind, oid, path, load_blob, registry, harness):
    kind = kind_of(mode, obj_kind, path)
    facts, issues = ({}, ['unknown-tree-entry'] if kind == 'unknown' else [])
    if kind.startswith('test-'):
        facts, issues = metadata(load_blob(oid), registry, harness)
    reasons = classify(path, facts)
    state = 'included' if reasons else 'unresolved' if issues else 'outside'
    flags = facts.get('flags') or ()
    phase, prerequisites = None, None
    capabilities = ['ECMA-402'] if path.startswith(ECMA402) else []
    if kind.startswith('test-') and not issues:
        phase, prerequisites = protocol(facts)
        if facts.get('locale'):
            capabilities.append('locale')
        capabilities.extend(flag for flag in flags if flag.startswith('CanBlock'))
        capabilities.extend(f'{registry[tag]}:{tag}' for tag in facts.get('features') or ()
                            if registry.get(tag) in {'proposed', 'host'})
    return {
        'path': path, 'oid': oid, 'mode': mode, 'kind': kind, 'selection': state,
        'reasons': reasons, 'metadata': facts or None, 'issues': issues,
        'variants': (None if issues else variant_modes(flags) if kind.startswith('test-') else []),
        'direct_suite': direct_suite(reasons), 'expected_phase': phase,
        'phase_prerequisites': prerequisites, 'capability_requirements': sorted(capabilities),
        'boundary_hint': state != 'included' and bool(BOUNDARY_HINT.search(path.removeprefix('test/'))),
    }


def tally(rows, detailed=True):
    counts = Counter({'entries': 0, 'test_files': 0, 'fixtures': 0, 'unknown_entries': 0,
                      'variants_known': 0, 'entries_with_variants_withheld': 0})
    breakdown = defaultdict(Counter)
    for row in rows:
        counts['entries'] += 1
        kind, facts, variants = row['kind'], row['metadata'] or {}, row['variants']
        breakdown['entry_kinds'][kind] += 1
        for issue in row['issues']:
            breakdown['issues'][issue] += 1
        counts['entries_with_variants_withheld'] += variants is None
        if kind.startswith('fixture-'):
            counts['fixtures'] += 1
        elif kind == 'unknown':
            counts['unknown_entries'] += 1
        else:
            counts['test_files'] += 1
            n = len(variants or ())
            counts['variants_known'] += n
            breakdown['variant_modes'].update(variants or ())
            if not detailed:
                continue
            for dim, labels in (
                ('flags', facts.get('flags') or ()),
                ('features', facts.get('features') or ()),
                ('harness_includes', facts.get('includes') or ()),
                ('capability_requirements', row['capability_requirements']),
                ('expected_phase', (row['expected_phase'],) if row['expected_phase'] else ()),
                ('phase_stages', (row['phase_prerequisites'] or {}).get('stages', ())),
                ('expectation', ((f"negative:{facts['negative']['phase']}:{facts['negative']['type']}",)
                                 if facts.get('negative') else ('positive',) if variants is not None else ())),
            ):
                for label in labels:
                    breakdown[f'{dim}_files'][label] += 1
                    breakdown[f'{dim}_variants_known'][label] += n
    return {**counts, **breakdown}


def is_path_reason(reason):
    return reason.startswith(('prefix:', 'path:', 'directory-component:', 'filename-family:'))


def summarize_direct(focus):
    groups = {'primary': [], 'companion': [], 'combined': []}
    by_suite = defaultdict(list)
    for row in focus:
        direct = row['direct_suite']
        if direct:
            groups[direct['group']].append(row)
            groups['combined'].append(row)
            by_suite[direct['suite']].append(row)

    def partition(group):
        return {'all_direct': tally(group, detailed=False), **{
            root: tally((row for row in group if row['direct_suite']['root_partition'] == root), detailed=False)
            for root in ('standard', 'augmented')
        }}

    return {**{name: partition(group) for name, group in groups.items()},
            'by_suite': {name: partition(group) for name, group in by_suite.items()}}


def summarize(rows):
    by_category, by_selection, outside_area, pure_paths, by_prefix = (defaultdict(list) for _ in range(5))
    for row in rows:
        state = row['selection']
        by_selection[state].append(row)
        if state != 'included':
            outside_area[row['path'].split('/')[1]].append(row)
        for category, reasons in row['reasons'].items():
            by_category[category].append(row)
            if any(map(is_path_reason, reasons)):
                pure_paths[category].append(row)
        for prefix in {reason.removeprefix('prefix:') for reasons in row['reasons'].values()
                       for reason in reasons if reason.startswith('prefix:')}:
            by_prefix[prefix].append(row)
    focus = by_selection['included']
    path_matches, metadata_only, core_or_language, related_only = [], [], [], []
    for row in focus:
        groups = row['reasons']
        has_path = any(is_path_reason(reason) for reasons in groups.values() for reason in reasons)
        (path_matches if has_path else metadata_only).append(row)
        only_related = all(category.startswith('related-') for category in groups)
        (related_only if only_related else core_or_language).append(row)
    return {
        'corpus': tally(rows),
        'focus_union': tally(focus),
        'direct_suites': summarize_direct(focus),
        'focus_path_union': tally(path_matches, detailed=False),
        'focus_metadata_only_union': tally(metadata_only, detailed=False),
        'focus_core_or_language_union': tally(core_or_language, detailed=False),
        'focus_related_only_union': tally(related_only, detailed=False),
        'focus_overlapping_categories': {key: tally(group) for key, group in by_category.items()},
        'focus_overlapping_category_path_matches': {key: tally(group, detailed=False)
                                                    for key, group in pure_paths.items()},
        'focus_overlapping_prefixes': {key: tally(group, detailed=False) for key, group in by_prefix.items()},
        'outside_selector': tally(by_selection['outside']),
        'unresolved_membership': tally(by_selection['unresolved']),
        'outside_by_area': {area: {
            'outside_test_files': sum(row['selection'] == 'outside' and row['kind'].startswith('test-')
                                      for row in group),
            'unresolved_entries': sum(row['selection'] == 'unresolved' for row in group),
            'boundary_hint_entries': sum(row['boundary_hint'] for row in group),
        } for area, group in outside_area.items()},
        'boundary_notes': BOUNDARY_NOTES,
    }


def inventory(root):
    gitlink = list(tree(git(root, 'ls-tree', '-z', BASE, '--', SUBMODULE)))
    if gitlink != [('160000', 'commit', PIN, SUBMODULE)]:
        raise ValueError('fixed superproject base does not record the expected Test262 pin')
    repo = root / SUBMODULE
    if not (repo / '.git').exists():
        raise ValueError(f'{SUBMODULE} must have the pinned Git objects initialized locally; no remote fallback')
    pin_type = git(repo, 'cat-file', '-t', PIN).strip()
    if pin_type != b'commit':
        raise ValueError('fixed Test262 pin is not a commit')
    sources = {}
    for name in ('INTERPRETING.md', 'features.txt', 'package.json'):
        [(mode, kind, oid, path)] = list(tree(git(repo, 'ls-tree', '-z', PIN, '--', name)))
        if mode not in REGULAR or kind != 'blob' or path != name:
            raise ValueError(f'invalid pinned metadata source {name}')
        sources[name] = oid
    git(repo, 'cat-file', 'blob', sources['INTERPRETING.md'])
    registry = feature_registry(git(repo, 'cat-file', 'blob', sources['features.txt']))
    package = json.loads(git(repo, 'cat-file', 'blob', sources['package.json']))
    if package.get('name') != 'test262' or not isinstance(package.get('version'), str):
        raise ValueError('invalid pinned Test262 package')
    harness = {path.removeprefix('harness/') for mode, kind, _, path in
               tree(git(repo, 'ls-tree', '-rz', PIN, '--', 'harness/', limit=MAX_TREE))
               if kind == 'blob' and mode in REGULAR and path.startswith('harness/')}
    if not {*DEFAULT_HARNESS, ASYNC_HARNESS} <= harness:
        raise ValueError('missing pinned default/async harness prerequisites')
    entries = list(tree(git(repo, 'ls-tree', '-rz', PIN, '--', 'test/', limit=MAX_TREE)))
    if any(not path.startswith('test/') for _, _, _, path in entries):
        raise ValueError('unexpected pinned entry outside test/')
    with open_blobs(repo) as read_blob:
        rows = [record(*entry, read_blob, registry, harness) for entry in entries]
    by_path = {row['path']: row for row in rows}
    if not all(by_path.get(path, {}).get('kind', '').startswith('test-')
               for paths in EXACT_PATHS.values() for path in paths):
        raise ValueError('stale exact path selector')
    if by_path[EXCEPTION]['kind'] != 'test-reviewed-filename':
        raise ValueError('stale pinned filename exception')
    summary = {
        'schema': 'test262-focus-v2', 'base': BASE, 'test262_pin': PIN,
        'test262_package_version': package['version'], 'metadata_source_blobs': sources,
        'pinned_feature_classes': registry,
        'evaluation_harness_order': {'default': DEFAULT_HARNESS, 'async_append': ASYNC_HARNESS,
                                     'then': 'metadata.includes (preserve order)', 'raw': []},
        'selector': {
            'path_prefixes': PATHS, 'exact_paths': EXACT_PATHS,
            'direct_groups': DIRECT_GROUPS, 'direct_standard_root': STANDARD_ROOT + '/',
            'staging_destructuring_pattern': STAGING_DSTR.pattern,
            'iterator_prototype_pattern': ITERATOR_DIR.pattern,
            'iterator_prototype_prefixes': sorted({reason.removeprefix('prefix:') for row in rows
                                                    for reason in row['reasons'].get('iterator-prototypes', [])}),
            'destructuring_directory_components_under': LANGUAGE_ROOTS,
            'destructuring_directory_components': DSTR_COMPONENTS,
            'exact_features': {k: v.split() for k, v in FEATURES.items()},
            'exact_esids': {k: v.split() for k, v in ESIDS.items()},
            'outside_path_review_hint_pattern': BOUNDARY_HINT.pattern,
        },
        **summarize(rows),
    }
    return summary, rows


def self_test():
    def case(path, content='', mode='100644', kind='blob'):
        source = f'/*---\n{content}\n---*/\n'.encode('utf-8')
        return record(mode, kind, 'a' * 40, f'test/{path}', lambda _: source,
                      {'for-of': 'standard', 'Iterator.prototype.join': 'proposed',
                       'Symbol.iterator': 'standard'}, {'b.js', 'a.js'})

    assert case('built-ins/Math/x.js')['variants'] == ['script-as-is', 'script-strict-prefix']
    assert case('built-ins/Array/x.js', 'flags: [noStrict]')['variants'] == ['script-as-is']
    assert case('built-ins/Array/x.js', 'flags: [onlyStrict]')['variants'] == ['script-strict-prefix']
    assert case('built-ins/Array/x.js', 'flags: [generated, raw]')['variants'] == ['script-raw']
    assert case('built-ins/Array/x.js', 'flags: [module, raw]')['variants'] == ['module-raw']
    data = case('built-ins/ArrayIteratorPrototype/x.js',
                'flags:\n  - module\n  - async\nfeatures: [Symbol.iterator, Iterator.prototype.join]\n'
                'includes: [b.js, a.js]\nnegative:\n    type: SyntaxError\n    phase: resolution')
    facts = data['metadata']
    assert data['variants'] == ['module'] and facts['negative'] == {'phase': 'resolution', 'type': 'SyntaxError'}
    assert facts['includes'] == ['b.js', 'a.js']
    assert data['expected_phase'] == 'resolution'
    assert data['phase_prerequisites'] == {
        'stages': ['parse-and-check-early-errors', 'load-and-link-modules'],
        'harness_evaluation_order': [], 'expected_error_type': 'SyntaxError',
    }
    assert data['capability_requirements'] == ['proposed:Iterator.prototype.join']
    parse = case('built-ins/Math/x.js', 'flags: [module, async]\nincludes: [a.js]\n'
                 'negative:\n  phase: parse\n  type: SyntaxError')
    assert parse['expected_phase'] == 'parse' and parse['metadata']['includes'] == ['a.js']
    assert parse['phase_prerequisites'] == {
        'stages': ['parse-and-check-early-errors'],
        'harness_evaluation_order': [], 'expected_error_type': 'SyntaxError',
    }
    runtime = case('built-ins/Math/x.js', 'flags: [async]\nincludes: [b.js, a.js]\n'
                   'negative:\n  phase: runtime\n  type: TypeError')
    assert runtime['expected_phase'] == 'runtime' and len(runtime['variants']) == 2
    assert runtime['phase_prerequisites'] == {
        'stages': ['fresh-realm-with-required-host', 'parse-and-check-early-errors',
                   'evaluate-harness-before-test', 'evaluate-test', 'observe-async-completion'],
        'harness_evaluation_order': ['assert.js', 'sta.js', 'doneprintHandle.js', 'b.js', 'a.js'],
        'expected_error_type': 'TypeError',
    }
    raw = case('built-ins/Array/x.js', 'flags: [module, raw]')
    assert raw['expected_phase'] == 'runtime'
    assert raw['phase_prerequisites'] == {
        'stages': ['fresh-realm-with-required-host', 'parse-and-check-early-errors',
                   'load-and-link-modules', 'evaluate-test'],
        'harness_evaluation_order': [], 'expected_error_type': None,
    }
    assert set(data['reasons']) == {'array-iterator-prototype', 'iterator', 'iterator-prototypes', 'related-symbol'}
    assert set(case('built-ins/SetIteratorPrototype/x.js')['reasons']) == {'iterator-prototypes'}
    assert set(case('built-ins/TypedArray/x.js')['reasons']) == {'related-buffers'}
    assert case('built-ins/ArrayLike/x.js')['selection'] == 'outside'
    assert case('staging/sm/Math/x.js')['reasons'] == {'math': ['prefix:test/staging/sm/Math/']}
    assert case('language/statements/let/dstr/x.js')['selection'] == 'included'
    assert case('language/statements/let/not-dstr/x.js')['selection'] == 'outside'
    assert case('other/x.js', 'esid: sec-getiterator')['reasons'] == {'iterator': ['esid:sec-getiterator']}
    assert case('other/x.js', 'esid: sec-getiterator-more')['selection'] == 'outside'
    assert case('other/x.js', 'description: |\n  features: [for-of]')['selection'] == 'outside'
    intl = case('intl402/Array/prototype/local.js')
    assert intl['capability_requirements'] == ['ECMA-402']
    assert intl['direct_suite'] == {'group': 'primary', 'suite': 'array',
                                   'prefix': 'test/intl402/Array/', 'root_partition': 'augmented'}
    assert case('intl402/x.js', 'features: [for-of]')['direct_suite'] is None
    segments = case('intl402/Segmenter/prototype/segment/nested-next.js',
                    'esid: sec-%segmentsprototype%-@@iterator')
    assert segments['reasons'] == {'iterator': ['esid:sec-%segmentsprototype%-@@iterator']}
    assert segments['direct_suite'] is None and segments['capability_requirements'] == ['ECMA-402']
    assert case('intl402/Segmenter/x.js', 'esid: sec-%segmentsprototype%-@@iterator-extra')['selection'] == 'outside'
    assert case('intl402/ArrayLike/x.js')['selection'] == 'outside'
    assert case('staging/sm/expressions/destructuring-array-default-class.js')['selection'] == 'included'
    assert case('staging/sm/expressions/destructuring-object-__proto__-1.js')['selection'] == 'included'
    assert case('staging/sm/expressions/destructuring-other-x.js')['selection'] == 'outside'
    assert case('staging/sm/expressions/destructuring-object-x/more.js')['selection'] == 'outside'
    for category, paths in EXACT_PATHS.items():
        for path in paths:
            exact = case(path.removeprefix('test/'))
            assert exact['reasons'] == {category: [f'path:{path}']} and exact['direct_suite'] is None
    assert data['direct_suite']['suite'] == 'iterator-prototypes'
    direct = summarize([data, intl, case('annexB/built-ins/Function/x.js'),
                        case('other/x.js', 'features: [Symbol.iterator]')])['direct_suites']
    assert direct['primary']['all_direct']['test_files'] == 2
    assert direct['primary']['standard']['variants_known'] == 1
    assert direct['primary']['augmented']['variants_known'] == 2
    assert direct['companion']['augmented']['test_files'] == 1
    assert direct['combined']['all_direct']['variants_known'] == 5
    assert case(EXCEPTION.removeprefix('test/'))['kind'] == 'test-reviewed-filename'
    fixture = case('language/statements/for-of/a_FIXTURE.wasm', 'unknown-field: ignored')
    assert (fixture['kind'], fixture['selection'], fixture['variants']) == ('fixture-other', 'included', [])
    assert fixture['expected_phase'] is None and fixture['phase_prerequisites'] is None
    unknown = case('built-ins/Math/symlink.js', mode='120000')
    assert (unknown['kind'], unknown['selection'], unknown['variants']) == ('unknown', 'included', None)
    for content, issue in (
        ('flags: [invented]', 'unknown-flags:invented'),
        ('flags:[onlyStrict]', 'unsupported-map-syntax'),
        ('flags: [noStrict, onlyStrict]', 'conflicting-script-modes'),
        ('flags: [raw, async]', 'raw-with-harness-requirements'),
        ('includes: [missing.js]', 'unknown-includes:missing.js'),
        ('features: [for-of-extra]', 'unknown-features:for-of-extra'),
        ('feature: [for-of]', 'unknown-key:feature'),
        ('flags: [module]\nflags: []', 'duplicate-key:flags'),
        ('features:\n  - for-of\n   - for-of', 'unsupported-or-malformed:features'),
        ('negative:\n  phase: runtime\n  phase: parse\n  type: TypeError', 'unsupported-or-malformed:negative'),
        ('negative:\n  phase: resolution\n  type: TypeError', 'resolution-negative-without-module'),
    ):
        rejected = case('other/x.js', content)
        assert rejected['selection'] == 'unresolved' and rejected['variants'] is None
        assert issue in rejected['issues'], rejected
    assert metadata(b'not frontmatter', {}, {})[1] == ['missing-or-ambiguous-frontmatter']
    assert metadata(b'/*---\n---*/ /*---\n---*/', {}, {})[1] == ['missing-or-ambiguous-frontmatter']
    assert metadata(b'const x = "/*---\nflags: []\n---*/";', {}, {})[1] == ['unsupported-frontmatter-opening-line']
    assert metadata(b' #!\n// metadata follows source\n/*---\r flags: [raw]\r---*/\r', {}, {})[1] == []
    assert metadata(b'/*---\nincludes: [sm/helper.js]\n---*/', {}, {'sm/helper.js'})[1] == []
    assert metadata(b'/*---\nincludes: [sm/../helper.js]\n---*/', {}, {})[1] == ['unsupported-or-malformed:includes']
    assert metadata(b'/*---\r\nflags: []\r\n---*/', {}, {})[1] == []
    summary = summarize([data, fixture, unknown, case('other/array-like.js')])
    assert summary['corpus']['entries'] == 4 and summary['focus_union']['entries'] == 3
    assert summary['focus_union']['variants_known'] == 1 and summary['focus_union']['fixtures'] == 1
    assert summary['focus_union']['entries_with_variants_withheld'] == 1
    assert sum(group['variants_known'] for group in summary['focus_overlapping_categories'].values()) == 4
    assert summary['outside_by_area']['other']['boundary_hint_entries'] == 1
    assert list(tree(b'100644 blob ' + b'a' * 40 + b'\ttest/\xff\t.js\0'))[0][-1] == 'test/\udcff\t.js'
    print('Test262 focus inventory synthetic self-test passed')


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    options = parser.add_mutually_exclusive_group()
    options.add_argument('--jsonl', action='store_true', help='emit the summary followed by every entry record')
    options.add_argument('--self-test', action='store_true', help='run synthetic checks only')
    args = parser.parse_args()
    if args.self_test:
        if not __debug__:
            parser.error('--self-test requires assertions')
        self_test()
        return 0
    try:
        summary, rows = inventory(Path(__file__).resolve().parent.parent)
    except (ValueError, OSError) as exc:
        print(f'Test262 focus inventory: {exc}', file=sys.stderr)
        return 2
    if args.jsonl:
        print(json.dumps({'summary': summary}, sort_keys=True, separators=(',', ':')))
        for row in rows:
            print(json.dumps(row, sort_keys=True, separators=(',', ':')))
    else:
        print(json.dumps(summary, sort_keys=True, indent=2))
    if summary['corpus']['entries_with_variants_withheld']:
        print('Test262 focus inventory: unresolved accounting; see issues and --jsonl', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
