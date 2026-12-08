"""Maintain JDT patches and build shaded packages from released, preview or local artifacts."""

import base64
from copy import deepcopy
import difflib
import hashlib
import io
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import sys
import tempfile
from urllib.parse import urlsplit
import xml.etree.ElementTree as ET
import zipfile

import eclipseDrop
from common import (BATCH, CORE, NS, RELEASE_VERSION, WorkflowError, check_jdk, download, json_bytes, maven,
                    read_json, run, save_json, sha256, stage_file)


SOURCE_ROOTS = {CORE: CORE + "/dom/", "ecj": BATCH + "/src/"}
EXCLUDES = "org.eclipse.platform:org.eclipse.core.filesystem,org.eclipse.platform:org.eclipse.core.expressions,org.eclipse.platform:org.eclipse.equinox.registry,org.eclipse.platform:org.eclipse.equinox.app,net.java.dev.jna:jna,org.eclipse.platform:org.eclipse.core.commands"
MANIFEST = "patches/upstream.json"
SERIES = "patches/series"
PATCH_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*\.patch")
CENTRAL = "https://repo.maven.apache.org/maven2/"
PATCH_CONFLICT_EXIT = 3


class PatchError(WorkflowError):
    pass


class PatchDoesNotApply(PatchError):
    pass


class PatchConflict(PatchError):
    def __init__(self, stage, patch, message):
        super().__init__(message)
        self.stage = stage
        self.patch = patch


def safe_path(value):
    path = PurePosixPath(value)
    if path.is_absolute() or ".." in path.parts or str(path) != value or not path.parts:
        raise PatchError(f"Invalid relative path: {value}")
    return value


def read_series(directory):
    names = [line.split("#", 1)[0].strip()
             for line in (directory / "series").read_text(encoding="utf-8").splitlines()]
    names = [name for name in names if name]
    if any(not PATCH_NAME.fullmatch(name) for name in names) or len(names) != len(set(names)):
        raise PatchError("Patch series contains an invalid or duplicate filename")
    actual = {path.name for path in directory.glob("*.patch")}
    if set(names) != actual:
        raise PatchError(f"Patch series/file mismatch: {sorted(set(names) ^ actual)}")
    return names


def change_series(directory, *, add=None, remove=None):
    """Edit patch entries while preserving comments and formatting on other lines."""
    path = directory / "series"
    data = path.read_bytes()
    if remove is not None:
        data = "".join(line for line in data.decode("utf-8").splitlines(keepends=True)
                       if line.split("#", 1)[0].strip() != remove).encode("utf-8")
    if add is not None:
        if data and not data.endswith((b"\n", b"\r")):
            data += b"\n"
        data += add.encode("utf-8") + b"\n"
    path.write_bytes(data)


def validate_manifest(manifest):
    schema = manifest.get("schemaVersion")
    if schema not in (1, 2) or set(manifest["artifacts"]) != {CORE, "ecj"}:
        raise PatchError("Unsupported upstream manifest")
    if schema == 2:
        eclipseDrop.validate_pins(manifest)
        if 'minimumJava' not in manifest['eclipseDrop']:
            raise PatchError("Missing minimum Java version in the pinned Eclipse preview")
    else:
        for artifact in manifest["artifacts"].values():
            if not RELEASE_VERSION.fullmatch(artifact["version"]):
                raise PatchError("Expected a published release version")
            for key in ("pomSha256", "sourcesSha256"):
                if not re.fullmatch(r"[0-9a-f]{64}", artifact[key]):
                    raise PatchError(f"Invalid {key}")
    destinations = []
    for entry in manifest["files"]:
        safe_path(entry["source"])
        destination = safe_path(entry["destination"])
        if entry["artifact"] not in manifest["artifacts"] or not destination.startswith("src/main/java/org/eclipse/jdt/"):
            raise PatchError(f"Invalid replacement source: {destination}")
        destinations.append(destination)
    if not destinations or len(destinations) != len(set(destinations)):
        raise PatchError("Replacement source list is empty or contains duplicates")


def read_manifest(root):
    manifest = read_json(root / MANIFEST)
    validate_manifest(manifest)
    return manifest


def select_repository(url=None, environment=None):
    """Pick the remote Maven repository and, when it is the CI-provided one, its credentials.

    CI (SonarSource build-maven) exports SONARSOURCE_REPOSITORY_URL, the repox repository used as the Maven mirror,
    with ARTIFACTORY_ACCESS_TOKEN (and ARTIFACTORY_USERNAME). Credentials are only ever sent over HTTPS to that host.
    """
    environment = os.environ if environment is None else environment
    configured = environment.get("SONARSOURCE_REPOSITORY_URL", "")
    url = url or configured or CENTRAL
    url = url if url.endswith("/") else url + "/"
    token = environment.get("ARTIFACTORY_ACCESS_TOKEN", "")
    if not token or not configured or urlsplit(url).scheme != "https" or urlsplit(url).netloc != urlsplit(configured).netloc:
        return url, None
    username = environment.get("ARTIFACTORY_USERNAME", "")
    if username:
        return url, "Basic " + base64.b64encode(f"{username}:{token}".encode()).decode()
    return url, "Bearer " + token


class Artifacts:
    def __init__(self, repository, downloads, offline=False, remote=CENTRAL, authorization=None):
        self.repository = repository
        self.downloads = downloads
        self.offline = offline
        self.remote = remote
        self.authorization = authorization

    @staticmethod
    def relative(artifact, version, suffix):
        return Path("org/eclipse/jdt") / artifact / version / f"{artifact}-{version}{suffix}"

    def get(self, artifact, version, suffix):
        relative = self.relative(artifact, version, suffix)
        for directory in (self.repository, self.downloads):
            path = directory / relative
            if path.is_file():
                return path.read_bytes()
        if self.offline:
            raise PatchError(f"Missing cached artifact: {relative} (offline mode)")
        data = download(self.remote + relative.as_posix(), self.authorization)
        target = self.downloads / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        return data

    def verify(self, artifact, version, suffix, data):
        """Check data (possibly from a local cache) against the SHA-1 published by the remote repository."""
        relative = self.relative(artifact, version, suffix)
        published = download(self.remote + relative.as_posix() + ".sha1", self.authorization).decode("ascii", "replace").split()
        if not published or published[0].lower() != hashlib.sha1(data).hexdigest():
            raise PatchError(f"{relative} does not match the SHA-1 published by {self.remote}")


def make_artifacts(args, downloads):
    remote, authorization = select_repository(args.repository_url)
    return Artifacts(args.maven_repo, downloads, args.offline, remote, authorization)


def ecj_version(pom):
    project = ET.fromstring(pom)
    versions = [dependency.findtext("m:version", namespaces=NS)
                for dependency in project.findall("m:dependencies/m:dependency", NS)
                if dependency.findtext("m:groupId", namespaces=NS) == "org.eclipse.jdt"
                and dependency.findtext("m:artifactId", namespaces=NS) == "ecj"]
    if len(versions) != 1 or not RELEASE_VERSION.fullmatch(versions[0] or ""):
        raise PatchError("JDT Core POM must select exactly one released ECJ version")
    return versions[0]


def project_version(pom):
    project = ET.fromstring(pom)
    versions = [dependency.findtext("m:version", namespaces=NS)
                for dependency in project.findall("m:dependencyManagement/m:dependencies/m:dependency", NS)
                if dependency.findtext("m:groupId", namespaces=NS) == "org.eclipse.jdt"
                and dependency.findtext("m:artifactId", namespaces=NS) == CORE]
    if len(versions) != 1:
        raise PatchError("Project POM must manage exactly one JDT Core dependency")
    return versions[0]


def replace_version(pom, version):
    pattern = (rb"(<dependency>\s*<groupId>org\.eclipse\.jdt</groupId>\s*"
               rb"<artifactId>org\.eclipse\.jdt\.core</artifactId>\s*<version>)[^<]+(</version>)")
    updated, count = re.subn(pattern, lambda match: match[1] + version.encode() + match[2], pom)
    if count != 1 or project_version(updated) != version:
        raise PatchError("Cannot update the literal JDT Core version in pom.xml")
    return updated


def validate_shade(pom, manifest):
    """Every replaced class must be excluded from the upstream JDT jars that maven-shade-plugin merges."""
    project = ET.fromstring(pom)
    excludes = {exclude.text.strip() for exclude in project.findall(
        ".//m:plugin[m:artifactId='maven-shade-plugin']//m:filter[m:artifact='org.eclipse.jdt:*']/m:excludes/m:exclude", NS)
        if exclude.text}
    prefix, missing = "src/main/java/", []
    for entry in manifest["files"]:
        base = entry["destination"][len(prefix):].removesuffix(".java")
        missing += [required for required in (base + ".class", base + ".java") if required not in excludes]
    if missing:
        raise PatchError("pom.xml maven-shade-plugin filter for org.eclipse.jdt:* lacks excludes for replaced sources:\n  "
                         + "\n  ".join(missing))


def baseline(manifest, artifacts, version=None):
    """Verify the pinned baseline, or discover and pin a target release."""
    if version is not None:
        if not RELEASE_VERSION.fullmatch(version):
            raise PatchError(f"Invalid JDT Core release version: {version}")
        if artifacts.offline:
            print("Warning: offline mode cannot verify the new baseline against the repository's published checksums.",
                  file=sys.stderr)
        core_pom = artifacts.get(CORE, version, ".pom")
        manifest = {"schemaVersion": 1, "artifacts": {CORE: {"version": version}, "ecj": {"version": ecj_version(core_pom)}},
                    "files": manifest["files"]}
    else:
        manifest = deepcopy(manifest)
    archives = {}
    for name, metadata in manifest["artifacts"].items():
        for suffix, checksum in ((".pom", "pomSha256"), ("-sources.jar", "sourcesSha256")):
            data = artifacts.get(name, metadata["version"], suffix)
            actual = sha256(data)
            if version is None and actual != metadata[checksum]:
                raise PatchError(f"Checksum mismatch for {name}:{metadata['version']}{suffix}")
            if version is not None and not artifacts.offline:
                # Pinning trusts these bytes from now on: confirm them (including cached copies) against the repository.
                artifacts.verify(name, metadata["version"], suffix, data)
            metadata[checksum] = actual
            if suffix == "-sources.jar":
                archives[name] = data
            else:
                pom = ET.fromstring(data)
                if (pom.findtext("m:artifactId", namespaces=NS) != name
                        or pom.findtext("m:version", namespaces=NS) != metadata["version"]):
                    raise PatchError(f"Unexpected Maven coordinates for {name}:{metadata['version']}")
                if name == CORE:
                    selected_ecj = ecj_version(data)
    if selected_ecj != manifest["artifacts"]["ecj"]["version"]:
        raise PatchError("Pinned ECJ version does not match JDT Core's dependency")
    return manifest, extract_sources(manifest, archives)


def extract_sources(manifest, archives):
    files = {}
    for entry in manifest["files"]:
        with zipfile.ZipFile(io.BytesIO(archives[entry["artifact"]])) as archive:
            source = entry["source"]
            if archive.namelist().count(source) != 1:
                raise PatchError(f"Expected exactly one {source} in the {entry['artifact']} source JAR")
            files[entry["destination"]] = archive.read(source)
    return files


def write_tree(directory, files):
    for name, data in files.items():
        path = directory / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)


def read_tree(directory, paths):
    return {name: (directory / name).read_bytes() for name in paths}


def read_work(stage, paths):
    actual = {path.relative_to(stage / "work").as_posix()
              for path in (stage / "work").rglob("*") if path.is_file()}
    if actual != set(paths):
        raise PatchError(f"Staged work contains missing or unmanaged files: {sorted(actual ^ set(paths))}")
    return read_tree(stage / "work", paths)


def git_apply(directory, *arguments, text=False):
    # A workspace may be inside another checkout or launched by an IDE with
    # GIT_DIR set. Never let Git redirect application to a different worktree.
    environment = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    environment.update(GIT_CEILING_DIRECTORIES=str(directory.parent.resolve()),
                       GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, LC_ALL="C")
    return subprocess.run(["git", "apply", *arguments], cwd=directory, env=environment,
                          capture_output=True, text=text)


def apply_patch(directory, patch, allowed):
    # Check paths before applying: helpers and build files are maintained normally.
    stat = git_apply(directory, "--numstat", "-z", str(patch))
    if stat.returncode or not stat.stdout:
        raise PatchError(f"Invalid or empty patch {patch.name}: {stat.stderr.decode().strip()}")
    try:
        paths = [entry.split(b"\t", 2)[2].decode() for entry in stat.stdout.rstrip(b"\0").split(b"\0")]
    except (IndexError, UnicodeDecodeError) as error:
        raise PatchError(f"Unsupported patch paths in {patch.name}") from error
    if not set(paths) <= set(allowed):
        raise PatchError(f"{patch.name} changes unmanaged paths: {sorted(set(paths) - set(allowed))}")
    for flags in (["--check"], []):
        result = git_apply(directory, *flags, str(patch), text=True)
        if result.returncode:
            message = f"{patch.name}:\n{result.stderr.strip()}"
            # Failures to apply patches trigger Gitar fixes. Missing files and other apply errors are treated as
            # hard failures that need manual investigation.
            if flags and any(line.startswith("error: patch failed:") for line in result.stderr.splitlines()):
                raise PatchDoesNotApply(message)
            raise PatchError(message)


def header(patch):
    return re.split(r"(?m)^(?:diff --git |--- a/)", patch, maxsplit=1)[0].rstrip() + "\n\n"


def make_patch(before, after, description):
    changes = []
    for name in sorted(before):
        if before[name] == after[name]:
            continue
        try:
            # Git patches delimit lines only with LF; other separators are source content.
            before_lines = io.StringIO(before[name].decode("utf-8"), newline="\n").readlines()
            after_lines = io.StringIO(after[name].decode("utf-8"), newline="\n").readlines()
        except UnicodeDecodeError as error:
            raise PatchError(f"Cannot generate patch for {name}: source is not valid UTF-8") from error
        changes.append(f"diff --git a/{name} b/{name}\n")
        for line in difflib.unified_diff(before_lines, after_lines, fromfile="a/" + name, tofile="b/" + name):
            changes.append(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n")
    return (description + "".join(changes)).encode() if changes else None


def replay(directory, pristine, patches, names):
    write_tree(directory, pristine)
    for name in names:
        apply_patch(directory, patches / name, pristine)
    return read_tree(directory, pristine)


def check(root, artifacts, workspace, rc_cache):
    manifest = read_manifest(root)
    pom = (root / "pom.xml").read_bytes()
    if project_version(pom) != manifest["artifacts"][CORE]["version"]:
        raise PatchError("pom.xml JDT Core version differs from patches/upstream.json")
    validate_shade(pom, manifest)
    names = read_series(root / "patches")
    if manifest["schemaVersion"] == 2:
        jars, _ = eclipseDrop.load_pinned(manifest, rc_cache, artifacts.offline, download)
        files = eclipse_sources(manifest, jars)
    else:
        _, files = baseline(manifest, artifacts)
    expected = replay(workspace, files, root / "patches", names)
    mismatches = [name for name in files if not (root / name).is_file() or (root / name).read_bytes() != expected[name]]
    if mismatches:
        raise PatchError("Replacement sources differ from the patch series:\n  " + "\n  ".join(mismatches)
                         + "\nUse 'edit PATCH' to maintain patches and generated sources together.")
    return manifest, files, names


def snapshot(root, files, names):
    paths = ["pom.xml", MANIFEST, SERIES, *files, *("patches/" + name for name in names)]
    return {name: sha256((root / name).read_bytes()) for name in paths}


def save_state(stage, state):
    save_json(stage / "state.json", state)


def ensure_unchanged(root, state):
    for name, expected in state["original"].items():
        if not (root / name).is_file() or sha256((root / name).read_bytes()) != expected:
            raise PatchError(f"Project changed while the update was staged: {name}; start a fresh update")
    actual = {path.name for path in (root / "patches").glob("*.patch")}
    if actual != set(state["originalNames"]):
        raise PatchError("Project patch files changed while the update was staged; start a fresh update")


def publish(root, updates):
    """Prepare every write first; roll back ordinary I/O failures during publication."""
    originals, prepared = {}, {}
    try:
        for name, data in updates.items():
            path = root / name
            originals[name] = path.read_bytes() if path.exists() else None
            if data is not None:
                prepared[name] = stage_file(path, data, path.stat().st_mode & 0o777 if path.exists() else 0o644)
        changed = []
        try:
            for name, data in updates.items():
                if data == originals[name]:
                    continue
                if data is None:
                    (root / name).unlink()
                else:
                    os.replace(prepared[name], root / name)
                changed.append(name)
        except OSError:
            for name in reversed(changed):
                if originals[name] is None:
                    (root / name).unlink()
                else:
                    (root / name).write_bytes(originals[name])
            raise
    finally:
        for temporary in prepared.values():
            temporary.unlink(missing_ok=True)


def finish(stage, state):
    root = Path(state["root"])
    ensure_unchanged(root, state)
    names = read_series(stage / "patches")
    paths = state["paths"]
    with tempfile.TemporaryDirectory(prefix="jdt-verify-") as temporary:
        expected = replay(Path(temporary), read_tree(stage / "base", paths), stage / "patches", names)
        if expected != read_work(stage, paths):
            raise PatchError("Staged sources do not match the refreshed patch series")
    updates = read_work(stage, paths)
    updates.update({MANIFEST: json_bytes(state["manifest"]), SERIES: (stage / SERIES).read_bytes(),
                    "pom.xml": (stage / "pom.xml").read_bytes()})
    for name in set(names) | set(state["originalNames"]):
        updates["patches/" + name] = (stage / "patches" / name).read_bytes() if name in names else None
    publish(root, updates)
    print(f"Updated JDT Core {state['manifest']['artifacts'][CORE]['version']} and {len(names)} patches. No commits created.")
    shutil.rmtree(stage, ignore_errors=True)


def refresh_patch(patch, before, after, paths, drop):
    """Rewrite or drop a patch from the sources before it and the tree contents (name -> bytes) after resolving it."""
    updated = make_patch(read_tree(before, paths), after, header(patch.read_text(encoding="utf-8")))
    if updated is None:
        if not drop:
            raise PatchError(f"{patch.name} has no staged changes. Resolve it before continuing, "
                             "or explicitly use 'continue --drop WORKSPACE' to remove it.")
        patch.unlink()
        change_series(patch.parent, remove=patch.name)
    else:
        if drop:
            raise PatchError("Cannot drop a patch with staged changes; restore the sources from before/ first")
        patch.write_bytes(updated)


def refresh_pending(stage, state, drop=False):
    name = state["pending"]
    refresh_patch(stage / "patches" / name, stage / "before", read_work(stage, state["paths"]), state["paths"], drop)
    if drop:
        state["names"].remove(name)
        print(f"Removed empty patch {name}")
    else:
        state["index"] += 1
    state["pending"] = None
    save_state(stage, state)


def print_retained_workspace(stage, resume_command):
    print(f"Workspace retained at {stage}. Project files were not published.", file=sys.stderr)
    print(f"Resolve any pending patch in {stage / 'work'}, then run:\n  {resume_command(stage)}", file=sys.stderr)


def advance(stage, state, edit=None, new_patch=None):
    while state["index"] < len(state["names"]):
        name = state["names"][state["index"]]
        write_tree(stage / "before", read_tree(stage / "work", state["paths"]))
        patch = stage / "patches" / name
        state["pending"] = name
        save_state(stage, state)
        if name != new_patch:
            try:
                apply_patch(stage / "work", patch, state["paths"])
            except PatchDoesNotApply as error:
                raise PatchConflict(stage, name, str(error)) from error
        if name == edit:
            print(f"Edit replacement sources in {stage / 'work'}")
            print(f"Edit the patch description in {patch} if needed.")
            return stage
        refresh_pending(stage, state)
    finish(stage, state)
    return None


def resume_update(root, stage, drop):
    state = read_json(stage / "state.json")
    if state["schemaVersion"] != 1 or Path(state["root"]) != root:
        raise PatchError("Workspace does not belong to this project")
    ensure_unchanged(root, state)
    if state["pending"]:
        refresh_pending(stage, state, drop)
    elif drop:
        raise PatchError("There is no pending patch to drop")
    advance(stage, state)


def start(root, args, resume_command):
    stage = Path(tempfile.mkdtemp(prefix="jdt-update-"))
    try:
        artifacts = make_artifacts(args, stage / "downloads")
        manifest, pristine, names = check(root, artifacts, stage / "current", args.rc_cache)
        original = snapshot(root, [entry["destination"] for entry in manifest["files"]], names)
        edit = getattr(args, "patch", None)
        if edit:
            target_manifest, files = manifest, pristine
        elif args.eclipse_build_url:
            target_manifest, jars = resolve_eclipse(manifest, artifacts, args.eclipse_build_url, args.rc_cache)
            files = eclipse_sources(target_manifest, jars)
        else:
            target_manifest, files = baseline(manifest, artifacts, args.version)
        write_tree(stage / "base", files)
        write_tree(stage / "work", files)
        shutil.copytree(root / "patches", stage / "patches")
        new_patch = edit if edit and edit not in names else None
        if new_patch:
            if not PATCH_NAME.fullmatch(edit):
                raise PatchError("New patch must have a simple filename ending in .patch")
            names.append(edit)
            (stage / "patches" / edit).write_text(f"Subject: Describe {edit}\n\nPurpose: Explain the fix and relevant upstream context.\nTests: List relevant regression tests.\n\n", encoding="utf-8")
            change_series(stage / "patches", add=edit)
        (stage / "pom.xml").write_bytes(replace_version((root / "pom.xml").read_bytes(), target_manifest["artifacts"][CORE]["version"]))
        state = {"schemaVersion": 1, "root": str(root), "manifest": target_manifest,
                 "paths": list(files), "names": names, "index": 0, "pending": None,
                 "original": original, "originalNames": read_series(root / "patches")}
        save_state(stage, state)
        paused_workspace = advance(stage, state, edit, new_patch)
        if paused_workspace is not None:
            print(f"Then run: {resume_command(paused_workspace)}")
    except PatchConflict:
        raise
    except Exception:
        if (stage / "state.json").exists():
            print_retained_workspace(stage, resume_command)
        else:
            shutil.rmtree(stage)
        raise


def artifact_path(workspace, metadata, suffix):
    return workspace / safe_path(metadata['paths'][suffix])


def freeze_artifact(workspace, name, metadata, sources):
    if metadata.get('groupId') != 'org.eclipse.jdt' or metadata.get('artifactId') != name:
        raise PatchError(f'Unexpected artifact coordinates: {name}')
    if not re.fullmatch(r'[A-Za-z0-9_.-]+', metadata.get('version', '')):
        raise PatchError(f'Expected a literal artifact version: {name}')
    target = {'groupId': 'org.eclipse.jdt', 'artifactId': name, 'version': metadata['version'], 'paths': {}, 'sha256': {}}
    directory = workspace / 'artifacts' / name
    directory.mkdir(parents=True)
    for suffix in ('.pom', '.jar', '-sources.jar'):
        data = sources[suffix]
        path = directory / (name + '-' + metadata['version'] + suffix)
        path.write_bytes(data)
        target['paths'][suffix] = path.relative_to(workspace).as_posix()
        target['sha256'][suffix] = sha256(data)
    pom = ET.fromstring(sources['.pom'])
    if (pom.findtext('m:artifactId', namespaces=NS) != name
            or pom.findtext('m:version', namespaces=NS) != metadata['version']):
        raise PatchError(f'Artifact POM disagrees with build coordinates: {name}')
    return target


def local_package_input(root, workspace, build_record):
    path = build_record.resolve()
    if path.is_dir():
        path /= 'build.json'
    record = read_json(path)
    # Accept records from the previous helper as well as the portable schema-1 records.
    if record.get('schemaVersion', 1) != 1 or record.get('status') != 'built':
        raise PatchError('Expected a successful upstream build record from jdt.py build')
    if set(record['artifacts']) != {CORE, BATCH}:
        raise PatchError('Local build must contain matching Core and compiler-batch artifacts')
    manifest = read_manifest(root)
    artifacts = {}
    for name, metadata in record['artifacts'].items():
        sources = {}
        for suffix in ('.pom', '.jar', '-sources.jar'):
            source = Path(metadata['paths'][suffix])
            source = source if source.is_absolute() else path.parent / safe_path(source.as_posix())
            data = source.read_bytes()
            if sha256(data) != metadata['sha256'][suffix]:
                raise PatchError(f'Local build artifact checksum mismatch: {source}')
            sources[suffix] = data
        artifacts[name] = freeze_artifact(workspace, name, metadata, sources)
    files = {}
    mapping = {CORE: CORE, 'ecj': BATCH}
    for entry in manifest['files']:
        archive = artifact_path(workspace, artifacts[mapping[entry['artifact']]], '-sources.jar')
        with zipfile.ZipFile(archive) as sources:
            data = sources.read(entry['source'])
        source = SOURCE_ROOTS[entry['artifact']] + entry['source']
        if sha256(data) != record['input']['files'].get(source):
            raise PatchError(f'Built source archive differs from recorded working-tree input: {source}')
        files[entry['destination']] = data
    return {'kind': 'local', 'buildRecord': str(path), 'revision': record['input'].get('commit'),
            'workingTreeStatus': record['input'].get('status'), 'artifacts': artifacts, 'artifactMap': mapping}, files


def release_package_input(root, workspace, args):
    artifacts = make_artifacts(args, workspace / 'downloads')
    manifest = read_manifest(root)
    pinned = manifest['schemaVersion'] == 1 and manifest['artifacts'][CORE]['version'] == args.version
    target, files = baseline(manifest, artifacts, None if pinned else args.version)
    jars = {}
    for name, metadata in target['artifacts'].items():
        sources = {suffix: artifacts.get(name, metadata['version'], suffix) for suffix in ('.pom', '.jar', '-sources.jar')}
        if not args.offline:
            artifacts.verify(name, metadata['version'], '.jar', sources['.jar'])
        jars[name] = sources
    return {'kind': 'release', 'version': args.version, 'binaryVerifiedAgainstRepository': not args.offline,
            'manifest': target, 'artifacts': freeze_dependencies(workspace, target, jars),
            'artifactMap': {CORE: CORE, 'ecj': 'ecj'}}, files


def resolve_eclipse(manifest, artifacts, url, cache):
    platform = None
    if manifest['schemaVersion'] == 2:
        platform = manifest['eclipseDrop']['platformDependencies']
    elif not artifacts.offline:
        core = manifest['artifacts'][CORE]
        published_pom = artifacts.get(CORE, core['version'], '.pom')
        if sha256(published_pom) != core['pomSha256']:
            raise PatchError('Checksum mismatch for the published JDT Core POM used for Platform dependencies')
        platform = eclipseDrop.platform_dependencies(published_pom)
    record, jars = eclipseDrop.resolve(url, cache, artifacts.offline, download, platform)
    return {**record, 'files': manifest['files']}, jars


def freeze_dependencies(workspace, manifest, jars):
    captured = {}
    for name, parts in jars.items():
        coordinates = {'groupId': 'org.eclipse.jdt', 'artifactId': name, 'version': manifest['artifacts'][name]['version']}
        captured[name] = freeze_artifact(workspace, name, coordinates, parts)
    return captured


def eclipse_sources(manifest, jars):
    return extract_sources(manifest, {name: parts['-sources.jar'] for name, parts in jars.items()})


def eclipse_package_input(root, workspace, args):
    manifest = read_manifest(root)
    artifacts = make_artifacts(args, workspace / 'downloads')
    target, jars = resolve_eclipse(manifest, artifacts, args.eclipse_build_url, args.rc_cache)
    return {'kind': 'eclipse-drop', 'manifest': target, 'artifacts': freeze_dependencies(workspace, target, jars),
            'artifactMap': {CORE: CORE, 'ecj': 'ecj'}}, eclipse_sources(target, jars)


def prepare(root, args):
    manifest = read_manifest(root)
    if manifest['schemaVersion'] == 1:
        return
    java = preview_java(manifest)
    if args.print_java_version:
        print(java)
        return
    # Installing needs no particular JDK; only the build that consumes these artifacts does.
    print(f'Note: building against this Eclipse preview requires Java {java} or newer.', file=sys.stderr)
    jars, _ = eclipseDrop.load_pinned(manifest, args.rc_cache, args.offline, download)
    with tempfile.TemporaryDirectory(prefix='jdt-prepare-') as temporary:
        workspace = Path(temporary)
        artifacts = freeze_dependencies(workspace, manifest, jars)
        for name, metadata in artifacts.items():
            installed = installed_path(args.maven_repo, name, metadata, '.jar')
            if installed.is_file() and sha256(installed.read_bytes()) != metadata['sha256']['.jar']:
                print(f'Warning: replacing the different {name} {metadata["version"]} in {args.maven_repo}', file=sys.stderr)
        install_artifacts(workspace, artifacts, args.settings, args.maven_repo, args.offline)
        verify_installed_artifacts(artifacts, args.maven_repo)


def verify_package_input(workspace, state):
    if state.get('schemaVersion') != 1:
        raise PatchError('Unsupported packaging workspace schema')
    for metadata in state['source']['artifacts'].values():
        for suffix, checksum in metadata['sha256'].items():
            path = artifact_path(workspace, metadata, suffix)
            if sha256(path.read_bytes()) != checksum:
                raise PatchError(f'Captured artifact checksum mismatch: {path}')
    for name, checksum in state['pristineSha256'].items():
        safe_path(name)
        if sha256((workspace / 'pristine' / name).read_bytes()) != checksum:
            raise PatchError(f'Captured baseline checksum mismatch: {name}')


def stage_project(root, workspace):
    project = workspace / 'packaging'
    shutil.rmtree(project, ignore_errors=True)  # A run that failed before packaging.json was written is restaged.
    project.mkdir()
    for name in ('pom.xml', 'src', 'patches', 'LICENSE', 'NOTICE.txt', 'README.md', '.mvn'):
        source = root / name
        if source.is_dir():
            shutil.copytree(source, project / name)
        elif source.is_file():
            shutil.copy2(source, project / name)
    return project

def apply_packaging_patches(project, workspace, state, resume=False, drop=False):
    files = read_tree(workspace / 'pristine', state['pristineSha256'])
    if resume:
        report = read_json(workspace / 'packaging.json')
        names = read_series(project / 'patches')
        pending = report.get('pending')
        if pending:
            patch = project / 'patches' / pending
            refresh_patch(patch, workspace / 'before', read_tree(project, files), files, drop)
            if drop:
                names.remove(pending)
            else:
                report['applied'].append(pending)
            report.setdefault('resolvedConflicts', []).append({'patch': pending, 'action': 'drop' if drop else 'refresh',
                                                              'error': report.pop('error', None)})
            report.update(pending=None, patches=names)
        elif drop:
            raise PatchError('There is no pending patch to drop')
    else:
        write_tree(project, files)
        names = read_series(project / 'patches')
        report = {'status': 'applying', 'patches': names, 'applied': [], 'pending': None,
                  'pristineSha256': {name: sha256(data) for name, data in files.items()}}
    for name in names[len(report['applied']):]:
        report.update(status='applying', pending=name)
        save_json(workspace / 'packaging.json', report)
        # Keep the exact state before a conflicting patch for manual experiments.
        write_tree(workspace / 'before', read_tree(project, files))
        try:
            apply_patch(project, project / 'patches' / name, files)
        except PatchError as error:
            report.update(status='patch-conflict', error=str(error))
            save_json(workspace / 'packaging.json', report)
            raise PatchError(f'{error}\nResolve experimentally in {project}; originals are in {workspace / "pristine"}') from error
        report['applied'].append(name)
        report['pending'] = None
        save_json(workspace / 'packaging.json', report)
    # Reconstruct independently to verify the overlay rather than trusting previous copies.
    expected = replay(workspace / 'reconstruction', files, project / 'patches', names)
    if expected != read_tree(project, files):
        raise PatchError('Packaging patch reconstruction differs from the staged sources')
    report.pop('error', None)
    report.update(status='patched', pending=None)
    save_json(workspace / 'packaging.json', report)
    return report

def dependency_list(tree):
    result = {}
    def visit(node):
        if (all(node.get(key) for key in ('groupId', 'artifactId', 'version'))
                and str(node.get('optional', 'false')).lower() != 'true'
                and node.get('scope') not in ('test', 'system') and node.get('type') == 'jar'):
            result[(node['groupId'], node['artifactId'])] = node
        for child in node.get('children', []):
            visit(child)
    visit(tree)
    return list(result.values())

def configure_pom(project, dependencies):
    namespace = NS['m']
    ET.register_namespace('', namespace)
    ET.register_namespace('xsi', 'http://www.w3.org/2001/XMLSchema-instance')
    parser = ET.XMLParser(target=ET.TreeBuilder(insert_comments=True))
    tree = ET.parse(project / 'pom.xml', parser=parser)
    pom = tree.getroot()
    tag = lambda name: '{' + namespace + '}' + name
    for management in pom.findall('m:dependencyManagement/m:dependencies', NS):
        for dependency in list(management):
            if dependency.findtext('m:groupId', namespaces=NS) == 'org.eclipse.jdt':
                management.remove(dependency)
    existing = pom.find('m:dependencies', NS)
    if existing is None:
        raise PatchError('Packaging POM has no dependencies element')
    selected = {(node['groupId'], node['artifactId']) for node in dependencies}
    for dependency in list(existing):
        coordinates = (dependency.findtext('m:groupId', namespaces=NS), dependency.findtext('m:artifactId', namespaces=NS))
        if coordinates[0] == 'org.eclipse.jdt' or coordinates in selected:
            existing.remove(dependency)
    for node in dependencies:
        dependency = ET.SubElement(existing, tag('dependency'))
        for key in ('groupId', 'artifactId', 'version'):
            ET.SubElement(dependency, tag(key)).text = node[key]
        scope = node.get('scope')
        if scope:
            ET.SubElement(dependency, tag('scope')).text = scope
        exclusion = ET.SubElement(ET.SubElement(dependency, tag('exclusions')), tag('exclusion'))
        for key in ('groupId', 'artifactId'):
            ET.SubElement(exclusion, tag(key)).text = '*'
    ET.indent(tree, space='  ')
    tree.write(project / 'pom.xml', encoding='utf-8', xml_declaration=True)

def install_artifacts(workspace, artifacts, settings, repository, offline):
    command = maven(settings, repository)
    if offline:
        command.append('--offline')
    for metadata in artifacts.values():
        run(command + ['org.apache.maven.plugins:maven-install-plugin:3.1.4:install-file',
            '-Dfile=' + str(artifact_path(workspace, metadata, '.jar')),
            '-DpomFile=' + str(artifact_path(workspace, metadata, '.pom')),
            '-Dsources=' + str(artifact_path(workspace, metadata, '-sources.jar'))], workspace, workspace / 'install.log')


def installed_path(repository, name, metadata, suffix):
    return repository / 'org/eclipse/jdt' / name / metadata['version'] / (name + '-' + metadata['version'] + suffix)


def verify_installed_artifacts(artifacts, repository):
    for name, metadata in artifacts.items():
        for suffix, checksum in metadata['sha256'].items():
            path = installed_path(repository, name, metadata, suffix)
            if sha256(path.read_bytes()) != checksum:
                raise PatchError(f'Installed artifact changed during packaging: {path}')


def preview_java(manifest):
    return max(21, manifest['eclipseDrop']['minimumJava'])


def build_package(root, workspace, state, resume=False, drop=False):
    verify_package_input(workspace, state)
    minimum_java = 21
    if state['source']['kind'] in ('eclipse-rc', 'eclipse-drop'):
        minimum_java = preview_java(state['source']['manifest'])
    check_jdk(minimum_java)
    # Without packaging.json no patch was attempted yet (for example the JDK check failed): stage from scratch.
    resume = resume and (workspace / 'packaging.json').is_file()
    if drop and not resume:
        raise PatchError('There is no pending patch to drop')
    project = workspace / 'packaging' if resume else stage_project(root, workspace)
    manifest = read_manifest(project)
    validate_shade((project / 'pom.xml').read_bytes(), manifest)
    report = apply_packaging_patches(project, workspace, state, resume, drop)
    artifacts = state['source']['artifacts']
    repository = Path(state['repository'])
    settings = root / 'scripts/jdt-settings.xml'
    try:
        install_artifacts(workspace, artifacts, settings, repository, state['offline'])
        core = artifacts[CORE]
        output = workspace / 'dependency-tree.json'
        command = maven(settings, repository)
        if state.get('offline'):
            command.append('--offline')
        run(command + ['--file', str(artifact_path(workspace, core, '.pom')), 'dependency:tree',
            '-Dexcludes=' + EXCLUDES, '-DoutputEncoding=UTF-8', '-DoutputFile=' + str(output),
            '-DoutputType=json', '-Dscope=compile'], workspace, workspace / 'dependencies.log')
        dependencies = dependency_list(read_json(output))
        for name, metadata in artifacts.items():
            matches = [node for node in dependencies if node['groupId'] == 'org.eclipse.jdt' and node['artifactId'] == name]
            if len(matches) != 1 or matches[0]['version'] != metadata['version']:
                raise PatchError(f'Dependency tree does not select the captured {name}')
        configure_pom(project, dependencies)
        report.update(status='building', dependencies=dependencies)
        save_json(workspace / 'packaging.json', report)
        verify_installed_artifacts(artifacts, repository)
        run(command + ['clean', 'verify'], project, workspace / 'packaging.log')
        verify_installed_artifacts(artifacts, repository)
        report['status'] = 'passed'
    except Exception as error:
        report.update(status='failed', error=str(error))
        raise
    finally:
        save_json(workspace / 'packaging.json', report)
    print(f'Shaded package and test reports: {project / "target"}')


def resume_package(root, workspace, args):
    state = read_json(workspace / 'input.json')
    if Path(state['root']) != root:
        raise PatchError('Packaging workspace belongs to another repository')
    if args.online or args.offline:
        state['offline'] = args.offline
        save_json(workspace / 'input.json', state)
    build_package(root, workspace, state, resume=True, drop=args.drop)


def package(root, args, resume_command):
    check_jdk(21)
    directory = root / 'workdir/patched-jdt'
    directory.mkdir(parents=True, exist_ok=True)
    workspace = Path(tempfile.mkdtemp(prefix='package-', dir=directory))
    print(f'Packaging workspace and logs: {workspace}', flush=True)
    try:
        if args.local_build:
            source, files = local_package_input(root, workspace, args.local_build)
        elif args.eclipse_build_url:
            source, files = eclipse_package_input(root, workspace, args)
        else:
            source, files = release_package_input(root, workspace, args)
        write_tree(workspace / 'pristine', files)
        state = {'schemaVersion': 1, 'root': str(root), 'repository': str(args.maven_repo),
                 'offline': args.offline, 'source': source,
                 'pristineSha256': {name: sha256(data) for name, data in files.items()}}
        save_json(workspace / 'input.json', state)
        build_package(root, workspace, state)
    except Exception:
        print(f'Workspace retained: {workspace}', file=sys.stderr)
        if (workspace / 'input.json').exists():
            print('Resolve any pending patch, JDK or build failure, then run: ' + resume_command(workspace), file=sys.stderr)
        else:
            print('Input capture did not finish; correct the error and rerun the package command.', file=sys.stderr)
        raise
