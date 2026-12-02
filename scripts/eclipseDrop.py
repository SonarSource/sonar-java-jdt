"""Import immutable JDT binaries and sources from an Eclipse Platform drop."""

import io
import json
import re
import xml.etree.ElementTree as ET
import zipfile

from common import BATCH, CORE, NS, RELEASE_VERSION, WorkflowError, json_bytes, read_json, sha256, stage_file


ECJ = 'ecj'
BUNDLES = {CORE: CORE, ECJ: BATCH}
BUNDLE_VERSION = re.compile(r'([0-9]+\.[0-9]+\.[0-9]+)\.v[0-9]{8}-[0-9]{4}')
DROP_URL = 'https://download.eclipse.org/eclipse/downloads/drops4/'
P2_URL = 'https://download.eclipse.org/eclipse/updates/'
RC_ID = re.compile(r'S-(4\.[0-9]+)(RC[1-9][0-9]*)-([0-9]{8})([0-9]{4})')
Y_ID = re.compile(r'Y[0-9]{8}-[0-9]{4}')
SUFFIXES = {'.jar': 'binarySha256', '-sources.jar': 'sourcesSha256'}


def endpoints(drop_id, rc, release_short):
    provenance = {'dropId': drop_id, 'dropUrl': DROP_URL + drop_id + '/'}
    if rc:
        release, candidate, date, time = rc.groups()
        provenance['p2Url'] = f'{P2_URL}{release}-I-builds/I{date}-{time}/'
        return provenance, release + candidate
    if not re.fullmatch(r'4\.[0-9]+', release_short or ''):
        raise WorkflowError('Missing or invalid Eclipse Platform release in the Y-build metadata')
    provenance['releaseShort'] = release_short
    provenance['p2Url'] = f'{P2_URL}{release_short}-Y-builds/{drop_id}/'
    return provenance, drop_id


def identify_drop(drop_url):
    drop_id = drop_url.removesuffix('/').removeprefix(DROP_URL)
    rc = RC_ID.fullmatch(drop_id)
    if not drop_url.startswith(DROP_URL) or not (rc or Y_ID.fullmatch(drop_id)):
        raise WorkflowError('Expected a timestamped Eclipse RC (S-4.xxRCn-YYYYMMDDHHMM) or Y-build '
                            '(Y<YYYYMMDD>-<HHMM>) drop URL on download.eclipse.org')
    return drop_id, rc


def validate_pins(record):
    drop = record['eclipseDrop']
    drop_id, rc = identify_drop(drop['dropUrl'])
    provenance, _ = endpoints(drop_id, rc, drop.get('releaseShort'))
    if record['schemaVersion'] != 2 or any(drop.get(key) != value for key, value in provenance.items()):
        raise WorkflowError('Eclipse preview provenance does not match the requested drop')
    if 'minimumJava' in drop and (type(drop['minimumJava']) is not int or drop['minimumJava'] <= 0):
        raise WorkflowError('Invalid Eclipse preview minimum Java version')
    platform = drop['platformDependencies']
    if not platform or any(not RELEASE_VERSION.fullmatch(pin) for pin in platform.values()):
        raise WorkflowError('Invalid pinned Eclipse Platform dependency version')
    if set(record['artifacts']) != set(BUNDLES):
        raise WorkflowError('Expected JDT Core and ECJ in the Eclipse preview record')
    for name, item in record['artifacts'].items():
        if item['version'] != maven_version(item['bundleVersion'], drop_id):
            raise WorkflowError(f'Unexpected Maven coordinates for Eclipse preview artifact {name}')
        for key in (*SUFFIXES.values(), 'pomSha256'):
            if not re.fullmatch(r'[0-9a-f]{64}', item[key]):
                raise WorkflowError(f'Invalid {key} for Eclipse preview artifact {name}')


def maven_version(bundle_version, drop_id):
    match = BUNDLE_VERSION.fullmatch(bundle_version)
    if not match:
        raise WorkflowError(f'Invalid Eclipse bundle version: {bundle_version}')
    return f'{match[1]}-eclipse-{drop_id}'


def pom_bytes(name, version, compiler_version, platform, optional):
    # No embedded descriptors exist in the preview JARs; generate standalone Maven POMs.
    # Sort dependencies so reordering JSON keys in a manifest doesn't change the POM's hash.
    project = ET.Element('project', xmlns='http://maven.apache.org/POM/4.0.0')
    for key, value in (('modelVersion', '4.0.0'), ('groupId', 'org.eclipse.jdt'),
                       ('artifactId', name), ('version', version), ('packaging', 'jar')):
        ET.SubElement(project, key).text = value
    if name == CORE:
        dependencies = ET.SubElement(project, 'dependencies')
        for group, artifact, pin in [('org.eclipse.jdt', ECJ, compiler_version),
                                      *(('org.eclipse.platform', part, platform[part]) for part in sorted(platform))]:
            dependency = ET.SubElement(dependencies, 'dependency')
            for key, value in (('groupId', group), ('artifactId', artifact), ('version', pin)):
                ET.SubElement(dependency, key).text = value
            if artifact in optional:
                ET.SubElement(dependency, 'optional').text = 'true'
    ET.indent(project, space='  ')
    return ET.tostring(project, encoding='utf-8', xml_declaration=True) + b'\n'


def plugin_name(name, suffix, version):
    source = '.source' if suffix == '-sources.jar' else ''
    return f'{BUNDLES[name]}{source}_{version}.jar'


def platform_dependencies(data):
    pom = ET.fromstring(data)
    dependencies = {
        node.findtext('m:artifactId', namespaces=NS): node.findtext('m:version', namespaces=NS)
        for node in pom.findall('m:dependencies/m:dependency', NS)
        if node.findtext('m:groupId', namespaces=NS) == 'org.eclipse.platform'
    }
    if not dependencies or any(not RELEASE_VERSION.fullmatch(version or '') for version in dependencies.values()):
        raise WorkflowError('Expected explicit Eclipse Platform releases in the published JDT Core POM')
    return dependencies


def check_platform_requirements(headers, platform, compiler_version):
    requirements = {}
    optional = set()
    for clause in re.split(r',\s*(?=[a-zA-Z])', headers.get('Require-Bundle', '')):
        bundle = clause.split(';', 1)[0]
        version = re.search(r';\s*bundle-version="([^"]+)"', clause)
        if not version:
            raise WorkflowError(f'Missing bundle-version for Eclipse requirement {bundle}')
        requirements[bundle] = version[1]
        if 'resolution:=optional' in clause:
            optional.add(bundle)
    pins = {**platform, BUNDLES[ECJ]: compiler_version}
    if set(requirements) != set(pins):
        raise WorkflowError('Eclipse bundle requirements differ from the published Platform dependencies: '
                            + ', '.join(sorted(set(requirements) ^ set(pins))))
    for bundle, requirement in requirements.items():
        maven_pin = pins[bundle]
        selected = version_tuple(maven_pin, bundle)
        if requirement.startswith(('[', '(')):
            bounds = requirement[1:-1].split(',')
            if len(bounds) != 2 or requirement[-1] not in '])':
                raise WorkflowError(f'Unsupported version range for Eclipse requirement {bundle}: {requirement}')
            low, high = (version_tuple(bound, bundle) for bound in bounds)
            matches = low < selected < high or (selected == low and requirement[0] == '[') or (
                selected == high and requirement[-1] == ']')
        else:
            matches = selected >= version_tuple(requirement, bundle)
        if not matches:
            raise WorkflowError(f'{bundle} {maven_pin} does not satisfy Eclipse requirement {requirement}')
    return optional


def version_tuple(text, bundle):
    """Numeric major.minor.micro of an OSGi version; a qualifier or other non-numeric tail is ignored."""
    parts = []
    for part in text.strip().split('.'):
        if not (part.isascii() and part.isdecimal()):
            break
        parts.append(int(part))
    if not parts:
        raise WorkflowError(f'Cannot parse version "{text}" for Eclipse requirement {bundle}')
    return tuple(parts + [0] * (3 - len(parts)))


def manifest_headers(archive, label):
    try:
        data = archive.read('META-INF/MANIFEST.MF')
    except KeyError as error:
        raise WorkflowError(f'Missing META-INF/MANIFEST.MF in {label}') from error
    headers = {}
    for line in data.replace(b'\r\n', b'\n').replace(b'\n ', b'').split(b'\n\n', 1)[0].splitlines():
        key, separator, value = line.decode('utf-8').partition(': ')
        if not separator:
            raise WorkflowError(f'Malformed MANIFEST.MF header in {label}: {line[:60]!r}')
        headers[key] = value
    return headers


def verify_bundle(data, name, suffix, version, scan=True):
    bundle = BUNDLES[name]
    source = suffix == '-sources.jar'
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        headers = manifest_headers(archive, plugin_name(name, suffix, version))
        if (headers.get('Bundle-SymbolicName', '').split(';', 1)[0] != bundle + ('.source' if source else '')
                or headers.get('Bundle-Version') != version):
            raise WorkflowError(f'Unexpected Eclipse bundle identity for {plugin_name(name, suffix, version)}')
        if source:
            declared = headers.get('Eclipse-SourceBundle', '')
            if not re.fullmatch(rf'{re.escape(bundle)};\s*version="{re.escape(version)}"(?:\s*;.*)?', declared):
                raise WorkflowError(f'{bundle}.source does not match binary version {version}')
            return headers, 0
        return headers, archive_java_floor(archive) if scan else 0


def archive_java_floor(archive):
    floor = 0
    for entry in archive.infolist():
        if entry.filename.endswith('.class') and not entry.filename.startswith('META-INF/versions/'):
            with archive.open(entry) as stream:
                header = stream.read(8)
            if not header.startswith(b'\xca\xfe\xba\xbe') or len(header) != 8:
                raise WorkflowError(f'Invalid classfile header: {entry.filename}')
            floor = max(floor, int.from_bytes(header[6:8], 'big') - 44)
    if not floor:
        raise WorkflowError('No base classfiles found in Eclipse binary JAR')
    return floor


def save(path, data):
    staged = stage_file(path, data)
    try:
        staged.replace(path)
    finally:
        staged.unlink(missing_ok=True)


def fetch_bundles(record, cache, offline, download, *, pinned=False):
    rc = record['eclipseDrop']
    artifacts = record['artifacts']
    result, floor = {}, 0
    platform = rc['platformDependencies']
    # A pinned record already holds the classfile floor of these exact bytes (their SHA-256 is checked below).
    scan = not (pinned and 'minimumJava' in rc)
    for name, artifact in artifacts.items():
        result[name] = {}
        for suffix, key in SUFFIXES.items():
            filename = plugin_name(name, suffix, artifact['bundleVersion'])
            expected = artifact[key]
            if not re.fullmatch(r'[0-9a-f]{64}', expected):
                raise WorkflowError(f'Invalid SHA-256 for Eclipse artifact {filename}')
            path = cache / rc['dropId'] / (expected + '.jar')
            data = path.read_bytes() if path.is_file() else None
            if data is None:
                if offline:
                    raise WorkflowError(f'Missing cached Eclipse artifact {filename} (offline mode): {path}')
                data = download(rc['p2Url'] + 'plugins/' + filename)
            if sha256(data) != expected:
                raise WorkflowError(f'Checksum mismatch for Eclipse artifact {filename}')
            headers, java = verify_bundle(data, name, suffix, artifact['bundleVersion'], scan)
            floor = max(floor, java)
            if name == CORE and suffix == '.jar':
                optional = check_platform_requirements(headers, platform, artifacts[ECJ]['bundleVersion'])
            if not path.exists():
                save(path, data)
            result[name][suffix] = data
    for name, artifact in artifacts.items():
        pom = pom_bytes(name, artifact['version'], artifacts[ECJ]['version'], platform, optional)
        checksum = sha256(pom)
        if pinned and checksum != artifact['pomSha256']:
            raise WorkflowError(f'Generated POM checksum mismatch for Eclipse {name}')
        artifact['pomSha256'] = checksum
        result[name]['.pom'] = pom
    return result, (floor if scan else rc['minimumJava'])


def discover(provenance, label, drop, download):
    if drop.get('identifier') != provenance['dropId'] or drop.get('label') != label:
        raise WorkflowError('Eclipse buildproperties.json does not identify the requested drop')
    with zipfile.ZipFile(io.BytesIO(download(provenance['p2Url'] + 'artifacts.jar'))) as jar:
        index = ET.fromstring(jar.read('artifacts.xml'))
    artifacts = {}
    for name, bundle in BUNDLES.items():
        metadata = artifacts[name] = {}
        for suffix, key in SUFFIXES.items():
            bundle_id = bundle + ('.source' if suffix == '-sources.jar' else '')
            candidates = [entry for entry in index.findall('./artifacts/artifact')
                          if entry.get('id') == bundle_id and entry.get('classifier') == 'osgi.bundle']
            if len(candidates) != 1:
                raise WorkflowError(f'Expected exactly one p2 artifact for {bundle_id}, got {len(candidates)}')
            candidate = candidates[0]
            version = candidate.attrib['version']
            if suffix == '.jar':
                metadata.update(bundleVersion=version, version=maven_version(version, provenance['dropId']))
            elif version != metadata['bundleVersion']:
                raise WorkflowError(f'{bundle_id} does not match the binary version in the Eclipse p2 index')
            props = {prop.get('name'): prop.get('value') for prop in candidate.findall('./properties/property')}
            checksum = props.get('download.checksum.sha-256', '')
            if not re.fullmatch(r'[0-9a-f]{64}', checksum):
                raise WorkflowError(f'No valid published SHA-256 for {bundle_id}')
            metadata[key] = checksum
            if name == ECJ:
                # For the batch bundles, also confirm the p2 artifacts are the ones listed by the drop itself.
                filename = ('ecjsrc-' if suffix == '-sources.jar' else 'ecj-') + label + '.jar'
                expected = [item['sha512'] for item in drop['jdtCompiler'] if item['name'] == filename]
                if expected != [props.get('download.checksum.sha-512')] or not re.fullmatch(r'[0-9a-f]{128}', expected[0]):
                    raise WorkflowError(f'Eclipse drop and p2 checksums disagree for {filename}')
    return artifacts


def load_pinned(record, cache, offline, download):
    validate_pins(record)
    jars, floor = fetch_bundles(record, cache, offline, download, pinned=True)
    if floor != record['eclipseDrop'].get('minimumJava', floor):
        raise WorkflowError('Eclipse preview binaries disagree with the pinned minimum Java version')
    return jars, floor


def resolve(drop_url, cache, offline, download, platform):
    drop_id, rc = identify_drop(drop_url)
    index = cache / drop_id / 'rc.json'
    if offline:
        if not index.is_file():
            raise WorkflowError(f'Missing Eclipse drop input record (offline mode): {index}')
        record = read_json(index)
        if record['eclipseDrop']['dropId'] != drop_id:
            raise WorkflowError(f'Eclipse input record does not match the requested drop: {index}')
        jars, floor = load_pinned(record, cache, offline, download)
        record['eclipseDrop']['minimumJava'] = floor
        return record, jars
    drop = json.loads(download(DROP_URL + drop_id + '/buildproperties.json'))
    provenance, label = endpoints(drop_id, rc, drop.get('releaseShort'))
    record = {
        'schemaVersion': 2,
        'eclipseDrop': {**provenance, 'platformDependencies': platform},
        'artifacts': discover(provenance, label, drop, download),
    }
    artifacts, floor = fetch_bundles(record, cache, offline, download)
    record['eclipseDrop']['minimumJava'] = floor
    validate_pins(record)
    save(index, json_bytes(record))
    return record, artifacts
