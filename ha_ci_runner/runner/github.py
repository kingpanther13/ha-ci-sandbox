"""The few read-only GitHub calls the broker makes. Conditional requests keep idle polling free."""
import io
import json
import os
import urllib.error
import urllib.parse
import urllib.request
import zipfile

API = os.environ.get('RUNNER_TEST_API') or 'https://api.github.com'
ARTIFACT = 'ci-runner-request'
MEMBER = 'request.sealed'


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        return None


class GitHub:
    def __init__(self, repository, token):
        self.repository, self.token, self.cache = repository, token, {}
        self.opener = urllib.request.build_opener(NoRedirect)

    def _open(self, path, etag=None, accept='application/vnd.github+json'):
        headers = {'Accept': accept, 'X-GitHub-Api-Version': '2022-11-28',
                   'User-Agent': 'ha-ci-runner'}
        if self.token:
            headers['Authorization'] = 'Bearer ' + self.token
        if etag:
            headers['If-None-Match'] = etag
        return self.opener.open(urllib.request.Request(f'{API}/repos/{self.repository}{path}', headers=headers), timeout=30)

    def get(self, path):
        etag, cached = self.cache.get(path, (None, None))
        try:
            with self._open(path, etag) as response:
                body = json.loads(response.read(8 * 1024 * 1024))
                if len(self.cache) > 200:
                    self.cache.clear()
                self.cache[path] = (response.headers.get('ETag'), body)
                return body
        except urllib.error.HTTPError as error:
            if error.code == 304:
                return cached
            raise

    def requests(self):
        rows = self.get('/actions/artifacts?' + urllib.parse.urlencode({'name': ARTIFACT, 'per_page': 30}))
        return [row for row in rows.get('artifacts', []) if not row.get('expired') and row.get('name') == ARTIFACT
                and 0 < row.get('size_in_bytes', 0) <= 64 * 1024]

    def run(self, run_id):
        return self.get(f'/actions/runs/{int(run_id)}')

    def _download(self, path, limit, accept='application/vnd.github+json'):
        """A file behind GitHub's redirect to storage. The token never follows the redirect."""
        try:
            with self._open(path, accept=accept) as response:
                return response.read(limit)
        except urllib.error.HTTPError as error:
            location = error.headers.get('Location', '')
            if error.code != 302 or not (location.startswith('https://') or os.environ.get('RUNNER_TEST_API')):
                raise
            with urllib.request.urlopen(location, timeout=120) as response:
                return response.read(limit)

    def release_asset(self, tag, name):
        """(id, sha256) of a release's asset, as GitHub recorded it."""
        for asset in self.get('/releases/tags/' + urllib.parse.quote(tag, safe='')).get('assets', []):
            digest = asset.get('digest') or ''
            if asset.get('name') == name and digest.startswith('sha256:'):
                return asset['id'], digest.removeprefix('sha256:')
        raise ValueError(f'the release {tag} has no {name} with a checksum')

    def asset_bytes(self, asset_id):
        return self._download(f'/releases/assets/{int(asset_id)}', 512 * 1024 * 1024, accept='application/octet-stream')

    def request_bytes(self, artifact_id):
        payload = self._download(f'/actions/artifacts/{int(artifact_id)}/zip', 128 * 1024)
        with zipfile.ZipFile(io.BytesIO(payload)) as archive:
            names = archive.infolist()
            if len(names) != 1 or names[0].filename != MEMBER or names[0].file_size > 64 * 1024:
                raise ValueError('The request artifact has an unexpected shape')
            return archive.read(names[0])
