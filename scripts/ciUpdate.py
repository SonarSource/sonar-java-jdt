"""Prepare, verify, and publish JDT upgrades from GitHub Actions."""

import argparse
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import time

from common import RELEASE_VERSION, WorkflowError, read_json
import eclipseDrop
import jdt
import patch as ecj


BRANCH_PREFIX = "automation/jdt-"
PR_MARKER = "<!-- jdt-update -->"
MAVEN_FAILURE_MARKER = "<!-- jdt-update-maven-failure -->"
REQUEST_MARKER = "<!-- jdt-update-gitar-request -->"
GITAR_LABEL = "gitar-managed"


def output(*command):
    return subprocess.check_output(command, text=True)


def gh_api(path, *args):
    return json.loads(output("gh", "api", f"repos/{os.environ['GITHUB_REPOSITORY']}/{path}", *args))


def emit(**values):
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as stream:
        for name, value in values.items():
            print(f"{name}={value}", file=stream)


def drop_url(target):
    if RELEASE_VERSION.fullmatch(target):
        return None
    url = f"{eclipseDrop.DROP_URL}{target}/"
    eclipseDrop.identify_drop(url)
    return url


def update_arguments(target):
    url = drop_url(target)
    return ["update", "--eclipse-build-url", url] if url else ["update", target]


def already_current(target, manifest):
    if manifest["schemaVersion"] == 2:
        return manifest["eclipseDrop"]["dropId"] == target
    if drop_url(target):
        return False
    current = manifest["artifacts"][ecj.CORE]["version"]
    return tuple(map(int, target.split("."))) <= tuple(map(int, current.split(".")))


def prepare(version, eclipse_build_url):
    if eclipse_build_url is not None:
        target, _ = eclipseDrop.identify_drop(eclipse_build_url)
    else:
        if not RELEASE_VERSION.fullmatch(version):
            raise ecj.PatchError(f"Invalid JDT Core release version: {version!r}")
        target = version
    manifest = ecj.read_manifest(Path.cwd())
    if ecj.project_version(Path("pom.xml").read_bytes()) != manifest["artifacts"][ecj.CORE]["version"]:
        raise ecj.PatchError("pom.xml JDT Core version differs from patches/upstream.json")
    if already_current(target, manifest):
        print(f"The current JDT baseline already meets the requested target {target}.")
        return
    with tempfile.TemporaryDirectory(prefix="jdt-update-ci-") as temporary:
        conflict_file = Path(temporary) / "conflict.json"
        result = jdt.main([*update_arguments(target), "--conflict-file", str(conflict_file)])
        if result == ecj.PATCH_CONFLICT_EXIT:
            patch = read_json(conflict_file)["patch"]
            if not ecj.PATCH_NAME.fullmatch(patch):
                raise ecj.PatchError(f"Invalid pending patch: {patch!r}")
            emit(target=target, pending_patch=patch)
        elif result:
            return result
        else:
            emit(target=target, pending_patch="")


def git_file(revision, path):
    return subprocess.check_output(["git", "show", f"{revision}:{path}"])


def validate(target, base):
    url = drop_url(target)
    base_manifest = json.loads(git_file(base, ecj.MANIFEST))
    ecj.validate_manifest(base_manifest)
    if already_current(target, base_manifest):
        raise ecj.PatchError(f"The base branch already meets the requested JDT target {target}")
    original = output("git", "merge-base", base, "HEAD").strip()
    old_manifest = json.loads(git_file(original, ecj.MANIFEST))
    preview_transition = url or old_manifest["schemaVersion"] == 2 or base_manifest["schemaVersion"] == 2
    if preview_transition and old_manifest != base_manifest:
        raise ecj.PatchError("The base branch JDT baseline changed. Start a fresh update from the base branch.")
    old_patches = {path for path in output("git", "ls-tree", "-rz", "--name-only", original, "patches/").split("\0")
                   if path.endswith(".patch")}
    allowed = {"pom.xml", ecj.MANIFEST, ecj.SERIES, *old_patches,
               *(entry["destination"] for entry in old_manifest["files"])}
    changed = set(output("git", "diff", "--name-only", "--no-renames", "-z", original).split("\0"))
    changed.update(output("git", "ls-files", "--others", "--exclude-standard", "-z").split("\0"))
    changed.discard("")
    unexpected = (changed - allowed) | {path for path in changed if Path(path).is_symlink()}
    if unexpected:
        raise ecj.PatchError(f"Unexpected JDT update paths: {sorted(unexpected)}")
    manifest = ecj.read_manifest(Path.cwd())
    version = manifest["artifacts"][ecj.CORE]["version"]
    if url:
        matches_target = manifest["schemaVersion"] == 2 and manifest["eclipseDrop"]["dropUrl"] == url
    else:
        matches_target = manifest["schemaVersion"] == 1 and version == target
    if not matches_target or manifest["files"] != old_manifest["files"]:
        raise ecj.PatchError(f"{ecj.MANIFEST} must pin {target} and preserve the managed sources")
    old_pom = git_file(original, "pom.xml")
    if Path("pom.xml").read_bytes() != ecj.replace_version(old_pom, version):
        raise ecj.PatchError(f"pom.xml must change only the JDT Core dependency to {version}")
    emit(target=target, version=version, ecj_version=manifest["artifacts"]["ecj"]["version"],
         changed_patches=", ".join(Path(path).name for path in sorted(changed & old_patches)) or "None")


def run_url():
    return f"{os.environ['GITHUB_SERVER_URL']}/{os.environ['GITHUB_REPOSITORY']}/actions/runs/{os.environ['GITHUB_RUN_ID']}"


def source_note(target):
    url = drop_url(target)
    return f"\n\nEclipse drop: [`{target}`]({url})." if url else ""


def update_body(target, maven_failed=False):
    verification = (
        f"Patch reconstruction passed, but [`mvn -B verify` failed]({run_url()}).\n\n{MAVEN_FAILURE_MARKER}"
        if maven_failed else f"[Patch reconstruction and Maven verification]({run_url()})."
    )
    return (
        f"{PR_MARKER}\n\n"
        f"Update JDT Core to `{os.environ['JDT_VERSION']}` and ECJ to `{os.environ['ECJ_VERSION']}`."
        f"{source_note(target)}\n\n"
        f"Patch files changed: {os.environ['CHANGED_PATCHES']}.\n\n"
        f"{verification}"
    )


def push_branch(branch):
    git_env = {**os.environ, "GH_TOKEN": os.environ["GH_PUSH_TOKEN"]}
    git = ["git", "-c", "credential.helper=", "-c", "credential.helper=!gh auth git-credential"]
    ref = f"refs/heads/{branch}"
    if subprocess.check_output([*git, "ls-remote", "--heads", "origin", ref], env=git_env):
        subprocess.run([*git, "fetch", "origin", ref], env=git_env, check=True)
        diff = subprocess.run(["git", "diff", "--quiet", "FETCH_HEAD", "--"], check=False)
        if diff.returncode == 1:
            raise ecj.PatchError(f"Remote branch {branch} already exists and differs from this update. "
                                 "Delete it and rerun the workflow.")
        diff.check_returncode()
        return
    subprocess.run(["git", "-c", "user.name=github-actions[bot]", "-c",
                    "user.email=41898282+github-actions[bot]@users.noreply.github.com",
                    "commit", "--allow-empty", "-am", f"Update JDT Core to {branch.removeprefix(BRANCH_PREFIX)}"], check=True)
    # Require a new ref even if another publisher created the branch after ls-remote.
    subprocess.run([*git, "push", f"--force-with-lease={ref}:", "origin", f"HEAD:{ref}"], env=git_env, check=True)


def ask_gitar(pr, target, patch):
    issue = f"issues/{pr['number']}"
    if not any(label["name"] == GITAR_LABEL for label in pr["labels"]):
        label_pages = gh_api("labels", "--paginate", "--slurp")
        if not any(label["name"] == GITAR_LABEL for page in label_pages for label in page):
            subprocess.run(["gh", "label", "create", GITAR_LABEL, "--color", "2d0f44",
                            "--repo", os.environ["GITHUB_REPOSITORY"]], check=True)
        gh_api(f"{issue}/labels", "--method", "POST", "-f", f"labels[]={GITAR_LABEL}")
        # Give Gitar time to observe auto-apply before it receives the request.
        time.sleep(5)
    comments = gh_api(f"{issue}/comments", "--paginate", "--slurp")
    if any(REQUEST_MARKER in (comment.get("body") or "")
           and (comment.get("user") or {}).get("id") == pr["user"]["id"]
           for page in comments for comment in page):
        return
    if MAVEN_FAILURE_MARKER in (pr["body"] or ""):
        instructions = (
            "The patches applied cleanly, but Maven verification failed. Read the failed run linked in the PR "
            "description and reproduce the failure from this PR checkout, which already contains the upgrade. "
            "If the fix requires changes outside the existing patch series and other managed update files, "
            "report what needs a manual fix."
        )
    else:
        conflict = f"The updater stopped on `{patch}`." if patch else "The updater previously encountered a patch conflict."
        command = shlex.join(["python3", "scripts/jdt.py", *update_arguments(target)])
        instructions = (
            f"{conflict} [Update run]({run_url()}).\n\n"
            f"Run `{command}` in this PR checkout to recreate the workspace. "
            "For each conflict, read the pending patch's purpose and adapt the managed Java files under the "
            "workspace's `work/` directory. Run `python3 scripts/jdt.py continue WORKSPACE` and repeat as needed.\n\n"
            "Preserve the intent of each patch. If upstream already implements a fix, explain the evidence in this PR "
            "before using `continue --drop`."
        )
    preview_steps = (
        " For this Eclipse preview, select the JDK reported by `python3 scripts/jdt.py prepare --print-java-version` "
        "and run `python3 scripts/jdt.py prepare` before Maven verification."
        if drop_url(target) else ""
    )
    prompt = (
        f"gitar repair the JDT Core update to {target}.\n\n"
        f"{instructions}\n\n"
        "Keep changes scoped to the dependency version, baseline metadata, existing patch "
        f"series and managed replacement sources. Run `python3 scripts/jdt.py check`.{preview_steps} "
        "Run `mvn verify`, push the completed changes to this PR, and summarize the repairs. "
        "If blocked, report what remains.\n\n"
        f"{REQUEST_MARKER}"
    )
    gh_api(f"{issue}/comments", "--method", "POST", "-f", f"body={prompt}")


def owned(pr):
    if PR_MARKER not in (pr["body"] or ""):
        return False
    query = "query($id: ID!) { node(id: $id) { ... on PullRequest { viewerDidAuthor } } }"
    result = json.loads(output("gh", "api", "graphql", "-f", f"query={query}", "-f", f"id={pr['node_id']}"))
    return (result["data"]["node"] or {}).get("viewerDidAuthor") is True


def publish(target):
    note = source_note(target)
    branch = f"{BRANCH_PREFIX}{target}"
    owner = os.environ["GITHUB_REPOSITORY_OWNER"]
    base = os.environ["BASE_BRANCH"]
    patch = os.environ["PENDING_PATCH"]
    maven_outcome = os.environ.get("MAVEN_OUTCOME")
    if not patch and maven_outcome not in {"success", "failure"}:
        raise ecj.PatchError("Cannot publish a cleanly applied JDT update without a Maven verification result")
    maven_failed = maven_outcome == "failure"
    matches = gh_api("pulls", "--method", "GET", "-f", f"head={owner}:{branch}", "-f", f"base={base}", "-f", "state=all")
    pr = next((pr for pr in matches if pr["state"] == "open"), None)
    if pr is not None:
        if not owned(pr):
            raise ecj.PatchError(f"Existing PR is outside JDT update automation: {pr['html_url']}")
    else:
        merged = next((pr for pr in matches if pr["merged_at"]), None)
        if merged is not None:
            print(f"PR already merged: {merged['html_url']}")
            return
        push_branch(branch)
        body = (f"{PR_MARKER}\n\n"
                f"JDT Core update to `{target}` stopped on `{patch}`. [Update run]({run_url()}).{note}"
                if patch else update_body(target, maven_failed))
        pr = gh_api("pulls", "--method", "POST", "-f", f"title=Update JDT Core to {target}",
                    "-f", f"head={branch}", "-f", f"base={base}", "-f", f"body={body}",
                    "-F", f"draft={str(bool(patch) or maven_failed).lower()}")
    print(pr["html_url"])
    if pr["draft"]:
        ask_gitar(pr, target, patch)


def ready(target, number, sha):
    drop_url(target)
    pr = gh_api(f"pulls/{number}")
    if (pr["state"] != "open" or not pr["draft"] or not owned(pr)
            or pr["head"]["sha"] != sha or pr["head"]["ref"] != f"{BRANCH_PREFIX}{target}"
            or (pr["head"]["repo"] or {}).get("full_name") != os.environ["GITHUB_REPOSITORY"]
            or pr["base"]["ref"] != os.environ["BASE_BRANCH"]):
        print(f"PR no longer matches the verified draft: {pr['html_url']}")
        return
    gh_api(f"pulls/{number}", "--method", "PATCH", "-f", f"body={update_body(target)}")
    subprocess.run(["gh", "pr", "ready", str(number), "--repo", os.environ["GITHUB_REPOSITORY"]], check=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    prepare_parser = commands.add_parser("prepare")
    source = prepare_parser.add_mutually_exclusive_group(required=True)
    source.add_argument("version", nargs="?")
    source.add_argument("--eclipse-build-url")
    prepare_parser.set_defaults(handler=prepare)
    for command, handler, extra in (("validate", validate, ("base",)), ("publish", publish, ()),
                                    ("ready", ready, ("number", "sha"))):
        subparser = commands.add_parser(command)
        subparser.add_argument("target")
        for name in extra:
            subparser.add_argument(name)
        subparser.set_defaults(handler=handler)
    args = parser.parse_args()
    try:
        positional = {name: value for name, value in vars(args).items() if name not in {"command", "handler"}}
        return args.handler(**positional)
    except (WorkflowError, subprocess.CalledProcessError, OSError, KeyError, ValueError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
