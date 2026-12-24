"""Resolve application bundles and persistent data profiles before namespaces start."""
import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import shutil
import tarfile
import tempfile
import urllib.parse
import urllib.request

JAR_DIR = '/data/jars'


def resolve(options):
    count = options.get('instances', 1)
    if type(count) is not int or not 1 <= count <= 8:
        raise ValueError('instances must be an integer from 1 to 8')
    overrides = {}
    for row in options.get('instance_profiles', []):
        number = row.get('instance')
        if type(number) is not int or not 1 <= number <= count or number in overrides:
            raise ValueError('Each instance profile must name a unique enabled instance')
        if not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}', row.get('profile', '')):
            raise ValueError('profile must contain 1..64 letters, digits, underscores or hyphens')
        overrides[number] = row
    plans = []
    for number in range(1, count + 1):
        row = overrides.get(number, {})
        profile = row.get('profile', '')
        custom_source = bool(row.get('bundle_dir') or row.get('bundle_url'))
        source = row if custom_source else options
        directory = source.get('bundle_dir') or ('' if custom_source else '/share/ha-ci-sandbox')
        url = source.get('bundle_url') or ''
        checksum = (row.get('bundle_sha256') or source.get('bundle_sha256') or '').lower()
        if directory and (not directory.startswith('/share/') or '..' in PurePosixPath(directory).parts):
            raise ValueError('bundle_dir must be a directory below /share')
        if url and urllib.parse.urlsplit(url).scheme not in ('http', 'https'):
            raise ValueError('bundle_url must use HTTP or HTTPS')
        if checksum and not re.fullmatch(r'[0-9a-f]{64}', checksum):
            raise ValueError('bundle_sha256 must be a SHA-256 hex digest')
        if url and not checksum and urllib.parse.urlsplit(url).scheme == 'http':
            raise ValueError('bundle_url needs bundle_sha256 unless it uses HTTPS')
        # app_jar_* replaces only app.jar; it follows the bundle's inheritance (a row with its
        # own bundle source or its own app_jar_url does not take the shared one).
        if row.get('app_jar_sha256') and not row.get('app_jar_url'):
            raise ValueError('An instance profile with app_jar_sha256 needs its own app_jar_url')
        jar_source = row if (row.get('app_jar_url') or custom_source) else options
        jar_url = jar_source.get('app_jar_url') or ''
        jar_sha = (jar_source.get('app_jar_sha256') or '').lower()
        if jar_url and urllib.parse.urlsplit(jar_url).scheme not in ('http', 'https'):
            raise ValueError('app_jar_url must use HTTP or HTTPS')
        if jar_url and not re.fullmatch(r'[0-9a-f]{64}', jar_sha):
            raise ValueError('app_jar_url needs app_jar_sha256 (a SHA-256 hex digest)')
        needs = row.get('needs')
        if needs is not None and (type(needs) is not int or not 1 <= needs <= count or needs == number or overrides.get(needs, {}).get('needs')):
            raise ValueError('needs must name another enabled instance that needs none itself')
        suffix = '' if number == 1 else f'-{number}'
        data = f'/data/hub{suffix}'
        work = f'/data/work{suffix}'
        cache = '/data/bundle'
        if profile:
            root = f'/data/profiles/{profile}/instance-{number}'
            data, work = root + '/hub', root + '/work'
            key = hashlib.sha256(json.dumps([directory, url, checksum]).encode()).hexdigest()[:24]
            cache = f'/data/bundles/{profile}/{key}'
        plans.append(dict(instance=number, profile=profile, needs=needs, data_dir=data, work_dir=work,
                          bundle_dir=directory, bundle_url=url, bundle_sha256=checksum,
                          cache_dir=cache, app_jar_url=jar_url, app_jar_sha256=jar_sha,
                          app_jar=f'{JAR_DIR}/{jar_sha}.jar' if jar_url else ''))
    return plans


def check_network(options):
    shared = options.get('shared_network', [])
    if len(set(shared)) != len(shared) or not all(type(number) is int and 1 <= number <= options.get('instances', 1) for number in shared):
        raise ValueError('shared_network must list enabled instances, each once')


def has_bundle(path):
    return bool(path) and (Path(path) / 'app.jar').is_file() and (Path(path) / 'launcher/start.sh').is_file()


def extract_bundle(archive_path, destination):
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.bundle-', dir=destination.parent) as tmp:
        staging = Path(tmp)
        with tarfile.open(archive_path, 'r:gz') as archive:
            members = archive.getmembers()
            for member in members:
                path = PurePosixPath(member.name)
                if (path.is_absolute() or '..' in path.parts or '\\' in member.name
                        or not (member.isfile() or member.isdir())):
                    raise ValueError('Bundle archive contains an unsafe path or non-regular entry')
            archive.extractall(staging, members=members, filter='data')
        source = staging
        if not has_bundle(source):
            children = list(staging.iterdir())
            if len(children) != 1 or not children[0].is_dir() or not has_bundle(children[0]):
                raise ValueError('Bundle needs app.jar and launcher/start.sh')
            source = children[0]
        # Publish only a complete bundle; never touch a database or a working copy.
        if destination.is_symlink() or has_bundle(destination):
            raise ValueError('Refusing to replace a complete bundle or symlink')
        with tempfile.TemporaryDirectory(prefix='.previous-', dir=destination.parent) as previous:
            backup = Path(previous) / 'bundle'
            if destination.exists():
                destination.rename(backup)
            try:
                source.rename(destination)
            except OSError:
                if backup.exists():
                    backup.rename(destination)
                raise


class HttpsOnly(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, response, code, message, headers, target):
        if urllib.parse.urlsplit(target).scheme != 'https':
            raise ValueError('a download without a checksum may not leave HTTPS')
        return super().redirect_request(request, response, code, message, headers, target)


def prepare_bundle(plan):
    target = Path(plan['cache_dir'])
    stamp = target.with_name(target.name + '.sha256')  # which download the cached bundle is
    outdated = plan['bundle_sha256'] and (not stamp.is_file() or stamp.read_text() != plan['bundle_sha256'])
    if has_bundle(plan['bundle_dir']) or not plan['bundle_url'] or has_bundle(target) and not outdated:
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    if has_bundle(target):  # not the configured one: the instance waits rather than start it
        shutil.rmtree(target)
    with tempfile.TemporaryDirectory(prefix='.download-', dir=target.parent) as tmp:
        archive = Path(tmp) / 'bundle.tar.gz'
        digest = hashlib.sha256()
        fetch = urllib.request.urlopen if plan['bundle_sha256'] else urllib.request.build_opener(HttpsOnly).open
        with fetch(plan['bundle_url'], timeout=60) as response, archive.open('wb') as output:
            while chunk := response.read(1024 * 1024):
                digest.update(chunk)
                output.write(chunk)
        if plan['bundle_sha256'] and digest.hexdigest() != plan['bundle_sha256']:
            raise ValueError('Bundle checksum mismatch')
        extract_bundle(archive, target)
        stamp.write_text(digest.hexdigest())


def file_sha256(path):
    digest = hashlib.sha256()
    with Path(path).open('rb') as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def prepare_app_jar(plan):
    # Cached by checksum, so a restart with the same option downloads nothing; a damaged cached
    # copy is removed and downloaded again.
    if not plan['app_jar_url']:
        return
    target = Path(plan['app_jar'])
    if target.is_file() and not target.is_symlink() and file_sha256(target) == plan['app_jar_sha256']:
        return
    target.unlink(missing_ok=True)
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(prefix='.download-', dir=target.parent, delete=False) as output:
        partial = Path(output.name)
        try:
            digest = hashlib.sha256()
            with urllib.request.urlopen(plan['app_jar_url'], timeout=60) as response:
                while chunk := response.read(1024 * 1024):
                    digest.update(chunk)
                    output.write(chunk)
            output.close()
            if digest.hexdigest() != plan['app_jar_sha256']:
                raise ValueError('app.jar checksum mismatch')
            partial.rename(target)
        finally:
            partial.unlink(missing_ok=True)


def prune_app_jars(plans, directory=JAR_DIR):
    keep = {Path(plan['app_jar']).name for plan in plans if plan['app_jar']}
    for path in Path(directory).glob('*.jar'):
        if path.name not in keep:
            path.unlink(missing_ok=True)


def prepare_instances(plans, output):
    for plan in plans:
        for step, what in ((prepare_bundle, 'bundle'), (prepare_app_jar, 'app.jar')):
            try:
                step(plan)
            except Exception as error:
                # Signed URLs may appear in exception messages; keep them out of logs.
                print(f"Instance {plan['instance']} {what} preparation failed ({type(error).__name__}); waiting for its {what}.", flush=True)
        for key in ('data_dir', 'work_dir'):
            Path(plan[key]).mkdir(parents=True, exist_ok=True)
    # The shell's debug tracing and application namespaces need paths, not signed URLs.
    runtime_plans = [{key: value for key, value in plan.items()
                      if key not in ('bundle_url', 'bundle_sha256', 'app_jar_url', 'app_jar_sha256')}
                     for plan in plans]
    output.write_text(json.dumps(runtime_plans))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--options', type=Path, default=Path('/data/options.json'))
    parser.add_argument('--output', type=Path, default=Path('/run/sb/instances.json'))
    args = parser.parse_args()
    options = json.loads(args.options.read_text())
    plans = resolve(options)
    check_network(options)
    prepare_instances(plans, args.output)
    if Path(JAR_DIR).is_dir():
        prune_app_jars(plans)


if __name__ == '__main__':
    main()
