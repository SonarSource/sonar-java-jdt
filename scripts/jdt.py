#!/usr/bin/env python3
"""Maintain SonarJava's JDT patches, upstream builds and shaded packages."""

import argparse
from pathlib import Path
import shlex
import sys
import tempfile
import xml.etree.ElementTree as ET
import zipfile

import build
from common import ROOT, WorkflowError, check_jdk, resume_workspace, save_json, select_jdk
import patch


def check(root, args):
    with tempfile.TemporaryDirectory(prefix='jdt-check-') as temporary:
        directory = Path(temporary)
        artifacts = patch.make_artifacts(args, directory / 'downloads')
        patch.check(root, artifacts, directory / 'work', args.rc_cache)
    print('Patch series reconstructs all committed replacement sources exactly.')


def resume_command(workspace):
    return shlex.join([sys.executable, str(Path(__file__).resolve()), 'continue', str(workspace.resolve())])


def upstream(root, args):
    if args.command != 'checkout':
        check_jdk()
    workdir = root / 'workdir/local-jdt'
    repository = workdir / 'm2'
    settings = root / 'scripts/jdt-settings.xml'
    workdir.mkdir(parents=True, exist_ok=True)
    checkout = build.prepare_checkout(workdir, args.branch, args.fetch)
    if args.command == 'build':
        workspace, _ = build.build(checkout, workdir, settings, repository)
        print(f'Build record for jdt.py package --local-build: {workspace / "build.json"}')
    elif args.command == 'test':
        build.test_checkout(checkout, workdir, settings, repository, args.test, args.compliance, args.module)
    print(f'JDT checkout: {checkout}')


def source_options(command, repository, *, released=True):
    command.add_argument('--maven-repo', type=Path, default=repository, help=f'Maven repository (default: {repository})')
    command.add_argument('--rc-cache', type=Path, help='Eclipse download cache (default: workdir/patched-jdt/eclipse-rc)')
    if released:
        command.add_argument('--repository-url', help='Remote Maven repository for missing released artifacts '
                             '(default: $SONARSOURCE_REPOSITORY_URL or Maven Central)')
    command.add_argument('--offline', action='store_true', help='Use cached artifacts and Maven dependencies')


def parser_for(root):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    local_repository = Path.home() / '.m2/repository'
    for name, help_text in (
        ('check', 'Reconstruct the managed sources from the pinned upstream baseline'),
        ('update', 'Update the pinned JDT release or Eclipse preview and refresh the patch series'),
        ('edit', 'Edit an existing patch or append a new one'),
        ('prepare', 'Install the pinned Eclipse preview for a normal Maven build'),
    ):
        command = commands.add_parser(name, help=help_text)
        source_options(command, local_repository, released=name != 'prepare')
        if name == 'update':
            source = command.add_mutually_exclusive_group(required=True)
            source.add_argument('version', nargs='?', help='Published JDT Core version')
            source.add_argument('--eclipse-build-url', help='Download page URL for a timestamped Eclipse RC or Y build')
            command.add_argument('--conflict-file', type=Path, help='Write patch conflict details as JSON')
        elif name == 'edit':
            command.add_argument('patch', help='Existing patch filename or a new filename to append')
        elif name == 'prepare':
            command.add_argument('--java-home', type=Path)
            command.add_argument('--settings', type=Path, help='Optional Maven settings file')
            command.add_argument('--print-java-version', action='store_true',
                                 help='Print the pinned preview JDK version for CI')

    command = commands.add_parser('continue', help='Resume an update, patch edit or packaging workspace')
    command.add_argument('workspace', type=Path)
    command.add_argument('--drop', action='store_true', help='Remove the pending patch after restoring its sources')
    command.add_argument('--conflict-file', type=Path, help='Write patch conflict details as JSON')
    command.add_argument('--java-home', type=Path, help='JDK for resuming a packaging build')
    network = command.add_mutually_exclusive_group()
    network.add_argument('--online', action='store_true', help='Allow Maven downloads when resuming packaging')
    network.add_argument('--offline', action='store_true', help='Use cached Maven dependencies when resuming packaging')

    command = commands.add_parser('package', help='Patch, shade and test JDT in an isolated workspace')
    source_options(command, root / 'workdir/patched-jdt/m2')
    source = command.add_mutually_exclusive_group(required=True)
    source.add_argument('--version', help='Published JDT Core version')
    source.add_argument('--local-build', type=Path, help='Upstream build directory or build.json')
    source.add_argument('--eclipse-build-url', help='Download page URL for a timestamped Eclipse RC or Y build')
    command.add_argument('--java-home', type=Path)

    for name, help_text in (
        ('checkout', 'Check out an upstream JDT branch'),
        ('build', 'Build upstream JDT and capture its Maven artifacts'),
        ('test', 'Run a targeted upstream JDT test after building'),
    ):
        command = commands.add_parser(name, help=help_text)
        command.add_argument('branch', nargs='?', help='Select a branch or use the current checkout')
        command.add_argument('--fetch', action='store_true', help='Fetch without moving or merging local branches')
        command.add_argument('--java-home', type=Path)
        if name == 'test':
            command.add_argument('--test', required=True, help='Upstream test class, optionally Class#method')
            command.add_argument('--compliance', type=int, default=25)
            command.add_argument('--module', default='org.eclipse.jdt.core.tests.compiler')
    return parser


def main(argv=None, root=ROOT):
    root = root.resolve()
    args = parser_for(root).parse_args(argv)
    if hasattr(args, 'maven_repo'):
        args.maven_repo = args.maven_repo.resolve()
        args.rc_cache = (args.rc_cache or root / 'workdir/patched-jdt/eclipse-rc').resolve()
    if getattr(args, 'settings', None):
        args.settings = args.settings.resolve()
    select_jdk(getattr(args, 'java_home', None))
    try:
        if args.command in ('update', 'edit'):
            patch.start(root, args, resume_command)
        elif args.command == 'check':
            check(root, args)
        elif args.command == 'continue':
            resume_workspace(root, args, patch.resume_update, patch.resume_package)
        elif args.command == 'package':
            patch.package(root, args, resume_command)
        elif args.command == 'prepare':
            patch.prepare(root, args)
        else:
            upstream(root, args)
    except patch.PatchConflict as error:
        patch.print_retained_workspace(error.stage, resume_command)
        print(f'Error: {error}', file=sys.stderr)
        conflict_file = getattr(args, 'conflict_file', None)
        if conflict_file is not None:
            try:
                save_json(conflict_file, {'workspace': str(error.stage.resolve()), 'patch': error.patch})
            except OSError as write_error:
                print(f'Error writing conflict details: {write_error}', file=sys.stderr)
                return 1
        return patch.PATCH_CONFLICT_EXIT
    except (WorkflowError, OSError, ValueError, KeyError, ET.ParseError, zipfile.BadZipFile) as error:
        print(f'Error: {error}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
