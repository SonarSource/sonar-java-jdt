"""Utilities shared by the JDT maintenance workflows."""
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import tempfile
import time
import urllib.error
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
RETRY_DELAYS = (1, 2, 4)  # seconds to wait before each retry of a failed download
CORE = 'org.eclipse.jdt.core'
BATCH = 'org.eclipse.jdt.core.compiler.batch'
NS = {'m': 'http://maven.apache.org/POM/4.0.0'}
RELEASE_VERSION = re.compile(r'[0-9]+\.[0-9]+\.[0-9]+')

class WorkflowError(Exception):
    pass

def resume_workspace(root, args, resume_update, resume_package):
    workspace = args.workspace.resolve()
    if (workspace / 'state.json').is_file():
        if args.online or args.offline or args.java_home:
            raise WorkflowError('--online, --offline and --java-home apply to packaging workspaces')
        resume_update(root, workspace, args.drop)
    elif (workspace / 'input.json').is_file():
        resume_package(root, workspace, args)
    else:
        raise WorkflowError(f'No resumable JDT workspace found at {workspace}')

def stage_file(path, data, mode=0o644):
    """Write data to a new temporary file next to path; the caller replaces path with it and removes it on failure."""
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix='.jdt-', dir=path.parent)
    staged = Path(temporary)
    try:
        with os.fdopen(descriptor, 'wb') as output:
            output.write(data)
        os.chmod(staged, mode)
    except BaseException:
        staged.unlink(missing_ok=True)
        raise
    return staged

def sha256(data):
    return hashlib.sha256(data).hexdigest()

def json_bytes(value):
    return (json.dumps(value, indent=2) + '\n').encode('utf-8')

def read_json(path):
    return json.loads(path.read_text(encoding='utf-8'))

def save_json(path, value):
    path.write_bytes(json_bytes(value))

def run(command, directory, log=None, capture=False, check=True):
    # IDE-provided Git variables must not redirect commands to another checkout.
    environment = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
    environment['GIT_NO_REPLACE_OBJECTS'] = '1'
    if capture:
        result = subprocess.run(command, cwd=directory, env=environment, capture_output=True)
    elif log:
        with log.open('a', encoding='utf-8') as output:
            output.write('+ ' + shlex.join(map(str, command)) + '\n')
            output.flush()
            with subprocess.Popen(command, cwd=directory, env=environment, stdout=subprocess.PIPE,
                                  stderr=subprocess.STDOUT, text=True, errors='replace') as process:
                for line in process.stdout:
                    print(line, end='', flush=True)
                    output.write(line)
                result = subprocess.CompletedProcess(command, process.wait())
    else:
        result = subprocess.run(command, cwd=directory, env=environment)
    if check and result.returncode:
        detail = result.stderr.decode('utf-8', 'replace').strip() if capture else str(log or directory)
        raise WorkflowError(f"Command failed ({result.returncode}): {shlex.join(map(str, command))}\n{detail}")
    return result

def check_jdk(minimum=25):
    home = os.environ.get('JAVA_HOME')
    if not home:
        raise WorkflowError(f'Set JAVA_HOME to Java {minimum} or newer')
    executable = Path(home) / 'bin' / ('java.exe' if os.name == 'nt' else 'java')
    version = run([str(executable), '--version'], ROOT, capture=True)
    match = re.search(rb'(?m)^(?:openjdk|java) (?:version )?"?(\d+)(?:[.\s"+-])', version.stdout + version.stderr)
    if not match or int(match[1]) < minimum:
        raise WorkflowError(f'This command requires JAVA_HOME to select Java {minimum} or newer')

def maven(settings, repository):
    command = ['mvn.cmd' if os.name == 'nt' else 'mvn', '--batch-mode', '--no-snapshot-updates']
    if settings:
        command.extend(['--settings', str(settings), '-Dskip-sonarsource-repo=true'])
    return command + ['-Dmaven.repo.local=' + str(repository)]

def select_jdk(home):
    if home:
        os.environ['JAVA_HOME'] = str(home.resolve())
        os.environ['PATH'] = str(home.resolve() / 'bin') + os.pathsep + os.environ.get('PATH', '')

def download(url, authorization=None):
    """Download with retries on transient failures (network errors, timeouts, HTTP 429 and 5xx)."""
    request = urllib.request.Request(url)
    if authorization:
        # Unredirected: never forward credentials if the repository redirects to another host.
        request.add_unredirected_header("Authorization", authorization)
    for delay in (*RETRY_DELAYS, None):
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return response.read()
        except urllib.error.HTTPError as error:
            if error.code != 429 and error.code < 500:
                raise WorkflowError(f"Cannot download {url}: HTTP {error.code}") from error
            failure = f"HTTP {error.code}"
        except (OSError, http.client.HTTPException) as error:
            failure = str(error)
        if delay is None:
            raise WorkflowError(f"Cannot download {url} after {len(RETRY_DELAYS) + 1} attempts: {failure}")
        time.sleep(delay)
