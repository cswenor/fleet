from copy import deepcopy
import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr
from http.client import HTTPConnection
from io import StringIO
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import DEFAULT, patch
from urllib.error import HTTPError
from urllib.parse import unquote, urlsplit

import yaml

from fleet import config
from fleet import publication
from fleet.review_bot_api import APIError, GitHub
from fleet.review_bot_apps import ManifestCallback, initialize, manifest, verify_app, verify_installation
from fleet.review_bot_files import create_environment, private_parent, read_config, save_config
from fleet.review_bot_ruleset import desired_ruleset, ruleset, verify_live_ruleset
from fleet.review_bot_status import status


TRUSTED_FILES = {
    '.github/review-policy.md': '# Review policy',
    '.omp/config.yml': 'modelRoles:\n  review: openai-codex/gpt-6.2-sol\n',
    '.omp/unadvised-review.yml': 'advisors: off',
    'bot/verdict-thresholds.json': json.dumps({
        'model': 'jev-1.2.3', 'calibratedModel': 'jev-1.2.3', 'block': 1,
        'approveBlockingMax': 0, 'approveSevereMax': 0.1, 'priorResolvedMin': 0.2}),
}


def trusted_main_request(path, files=TRUSTED_FILES, modes=None):
    root = '/repos/owner/project'
    revision = 'a' * 40
    if path == f'{root}/git/ref/heads/main':
        return {'ref': 'refs/heads/main', 'object': {'type': 'commit', 'sha': revision}}
    tree = 'c' * 40
    if path == f'{root}/git/commits/{revision}':
        return {'sha': revision, 'tree': {'sha': tree}}
    tree_ids = {name: f'{index:040x}' for index, name in enumerate(('.github', '.omp', 'bot'), 10)}
    if path == f'{root}/git/trees/{tree}':
        return {'sha': tree, 'truncated': False, 'tree': [
            {'path': directory, 'type': 'tree', 'sha': oid} for directory, oid in tree_ids.items()]}
    if path == f'{root}/git/trees/{revision}':
        raise APIError(404)
    tree_id = path.rsplit('/', 1)[-1] if '/git/trees/' in path else None
    entries = []
    for index, name in enumerate(TRUSTED_FILES, 1):
        if name not in files:
            continue
        sha = f'{index:040x}'
        directory, filename = name.split('/')
        if tree_id == tree_ids[directory]:
            mode = (modes or {}).get(name, '100644')
            kind = {'040000': 'tree', '160000': 'commit'}.get(mode, 'blob')
            entries.append({'path': filename, 'mode': mode, 'type': kind, 'sha': sha})
        if path == f'{root}/git/blobs/{sha}':
            data = files[name]
            if isinstance(data, str):
                data = data.encode()
            return {'sha': sha, 'encoding': 'base64', 'content': base64.b64encode(data).decode()}
    if tree_id in tree_ids.values():
        return {'sha': tree_id, 'truncated': False, 'tree': entries}
    raise AssertionError(f'unexpected GitHub read: {path}')


class ReviewBotTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name)
        self.root = self.base.resolve() / 'repo'
        self.root.mkdir()
        self.private = self.base / 'private'
        self.private.mkdir(mode=0o700)
        self.path = self.private / 'fleet.yml'
        self.raw = {
            'version': 1, 'repo': 'owner/project', 'root': str(self.root), 'orca': '/orca',
            'orca_repo_id': 'repo', 'pad_workspace': 'workspace',
            'builder': {'model': 'provider/model', 'resolved_model': 'provider/model',
                        'rules_file': 'RULES.md', 'slots': [str(self.root)]},
            'coordinator': {'run': 'run', 'terminal': 'main'},
            'review_bot': {
                'apps': {'owner': 'owner', 'owner_type': 'organization',
                         'review': {'name': 'project-review', 'env_file': str(self.private / 'review.env')},
                         'builder': {'name': 'project-builder', 'env_file': str(self.private / 'builder.env')}},
                'webhook_url': 'https://review.example/github',
                'ruleset': {'required_checks': [{'context': 'CI', 'integration_id': 15368}]},
            },
        }

    def load(self):
        self.path.write_text(yaml.safe_dump(self.raw))
        self.path.chmod(0o600)
        c = self.load_fixture(self.path)
        c['_state'] = str(self.private / 'state')
        return c

    def load_fixture(self, path):
        # Historical publication activation still has unit coverage, but
        # only an explicit log config can go through the public loader.
        raw = yaml.safe_load(path.read_text())
        if raw.get('lane_log') == 'log':
            return config.load(path)
        validation = path.with_suffix('.validation.yml')
        validation.write_text(yaml.safe_dump({**raw, 'lane_log': 'log'}))
        try:
            c = config.load(validation)
        finally:
            validation.unlink()
        del c['lane_log']
        c['_path'] = str(path.resolve())
        return c

    def source(self):
        return {'repository': 'example/review-bot', 'version': 'v1.2.3', 'commit': 'a' * 40,
                'image': 'ghcr.io/example/review-bot@sha256:' + 'b' * 64}

    def test_source_pin_rejects_mutable_partial_and_cross_repository_images(self):
        valid = self.source()
        for changed in ({'image': 'ghcr.io/example/review-bot:v1.2.3'},
                        {'image': 'ghcr.io/other/review-bot@sha256:' + 'b' * 64},
                        {'version': 'v01.2.3'}, {'commit': 'main'}):
            self.raw['review_bot']['source'] = {**valid, **changed}
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                self.load()
        self.raw['review_bot']['source'] = {'version': 'v1.2.3'}
        with self.assertRaises(ValueError):
            self.load()

    def test_app_credentials_cannot_cross_roles_checkout_or_owner(self):
        for mutate in (
                lambda bot: bot['apps']['builder'].update(env_file=bot['apps']['review']['env_file']),
                lambda bot: bot['apps']['review'].update(env_file=str(self.root / 'secret.env')),
                lambda bot: bot['apps'].update(owner='another-owner'),
                lambda bot: [bot['apps'][role].update(id=1007, slug='project-' + role) for role in ('review', 'builder')],
                lambda bot: bot['ruleset'].update(required_checks=[{'context': 'app-approval', 'integration_id': 15368}])):
            original = deepcopy(self.raw)
            mutate(self.raw['review_bot'])
            with self.assertRaises(ValueError):
                self.load()
            self.raw = original

    def test_unrepresentable_app_identity_is_rejected_before_runtime_rounding(self):
        self.raw['review_bot']['apps']['review'].update(id=9007199254740992, slug='project-review')
        with self.assertRaisesRegex(ValueError, 'JavaScript-safe'):
            self.load()

    def test_private_credential_promotion_never_overwrites_existing_file(self):
        path = self.private / 'review.env'
        create_environment(path, {'GITHUB_APP_ID': '1007'})
        before = path.read_bytes()
        with self.assertRaises(ValueError):
            create_environment(path, {'GITHUB_APP_ID': '1008'})
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_credential_parent_in_another_checkout_is_rejected_before_mkdir(self):
        another = self.base / 'another-checkout'
        another.mkdir()
        (another / '.git').write_text('gitdir: /unused/worktree-metadata\n')
        destination = another / 'private' / 'secret.env'
        with self.assertRaisesRegex(ValueError, 'Git checkout'):
            private_parent(destination)
        self.assertFalse(destination.parent.exists())

    def test_atomic_config_write_preserves_an_intervening_owner_edit(self):
        c = self.load()
        document, encoded = read_config(c)
        document['publication'] = {'mode': 'auto_merge', 'review_app': 'project-review'}
        owner_edit = self.path.read_bytes() + b'owner_note: keep-this\n'
        self.path.write_bytes(owner_edit)
        with self.assertRaisesRegex(ValueError, 'changed'):
            save_config(c, document, encoded)
        self.assertEqual(self.path.read_bytes(), owner_edit)

    def test_merge_group_manifest_has_required_merge_queue_permission(self):
        payload = manifest({'name': 'project-review'}, 'review',
                           'https://review.example/github', 'http://127.0.0.1/callback')
        self.assertIn('merge_group', payload['default_events'])
        self.assertEqual(payload['default_permissions']['merge_queues'], 'read')

    def test_review_app_requires_read_only_merge_queue_grant(self):
        c = self.load()
        app = c['review_bot']['apps']['review']
        app.update(id=1007, slug='project-review')
        payload = manifest(app, 'review', c['review_bot']['webhook_url'], 'http://127.0.0.1/callback')
        remote = {'id': app['id'], 'slug': app['slug'], 'name': app['name'],
                  'owner': {'login': 'owner', 'type': 'Organization'},
                  'permissions': {**payload['default_permissions'], 'metadata': 'read'},
                  'events': payload['default_events']}
        class Client:
            def request(self, method, path):
                if path == '/app':
                    return deepcopy(remote)
                return {'url': c['review_bot']['webhook_url']}
        self.assertEqual(verify_app(c, 'review', Client()), remote)
        for grant in (None, 'write'):
            with self.subTest(grant=grant):
                if grant is None:
                    remote['permissions'].pop('merge_queues')
                else:
                    remote['permissions']['merge_queues'] = grant
                with self.assertRaisesRegex(ValueError, 'permissions'):
                    verify_app(c, 'review', Client())

    def test_recorded_app_extras_require_exact_live_permissions(self):
        extras = {'actions': 'read', 'checks': 'read', 'statuses': 'read', 'workflows': 'write'}
        for role, recorded in (('builder', extras), ('review', {'discussions': 'read'})):
            with self.subTest(role=role):
                self.raw['review_bot']['apps'][role]['extra_permissions'] = recorded
                c = self.load()
                app = c['review_bot']['apps'][role]
                app.update(id=1007, slug='project-' + role)
                payload = manifest(app, role, c['review_bot']['webhook_url'], 'http://127.0.0.1/callback')
                self.assertTrue(set(recorded).isdisjoint(payload['default_permissions']))
                remote = {'id': app['id'], 'slug': app['slug'], 'name': app['name'],
                          'owner': {'login': 'owner', 'type': 'Organization'},
                          'permissions': {**payload['default_permissions'], 'metadata': 'read'},
                          'events': payload['default_events']}

                class Client:
                    def request(self, method, path):
                        return deepcopy(remote) if path == '/app' else {'url': c['review_bot']['webhook_url']}

                with self.assertRaisesRegex(ValueError, 'permissions'):
                    verify_app(c, role, Client())
                remote['permissions'].update(recorded)
                self.assertEqual(verify_app(c, role, Client()), remote)
                app.pop('extra_permissions')
                with self.assertRaisesRegex(ValueError, 'permissions'):
                    verify_app(c, role, Client())
                for permission in recorded:
                    remote['permissions'].pop(permission)
                self.assertEqual(verify_app(c, role, Client()), remote)

    def test_extra_permission_policy_is_enforced_at_config_load(self):
        forbidden = ({'administration': 'read'}, {'organization_projects': 'read'},
                     {'organization_custom': 'write'}, {'members': 'read'},
                     {'secrets': 'read'}, {'environments': 'read'}, {'actions': 'write'},
                     {'metadata': 'write'})
        for role in ('review', 'builder'):
            for extras in forbidden:
                with self.subTest(role=role, extras=extras):
                    self.raw['review_bot']['apps'][role]['extra_permissions'] = extras
                    with self.assertRaisesRegex(ValueError, 'forbidden extra permission'):
                        self.load()
            for extras in (None, [], {'checks': 'admin'}, {'Bad-Key': 'read'},
                           {'pull_requests': 'read'}):
                with self.subTest(role=role, extras=extras):
                    self.raw['review_bot']['apps'][role]['extra_permissions'] = extras
                    with self.assertRaises(ValueError):
                        self.load()
            self.raw['review_bot']['apps'][role].pop('extra_permissions')
        for permission in ('contents', 'workflows', 'discussions', 'issues', 'statuses'):
            self.raw['review_bot']['apps']['review']['extra_permissions'] = {permission: 'write'}
            with self.subTest(permission=permission), self.assertRaisesRegex(ValueError, 'forbidden'):
                self.load()

    def test_manifest_callback_rejects_wrong_state_and_never_logs_one_use_code(self):
        flow = ManifestCallback({'name': 'project-review'}, 'review', 'owner', 'organization',
                                'https://review.example/github')
        outcome = []
        errors = StringIO()
        with redirect_stderr(errors):
            thread = threading.Thread(target=lambda: outcome.append(flow.wait(10)))
            thread.start()
            self.addCleanup(thread.join, 12)
            port = urlsplit(flow.start_url).port
            connection = HTTPConnection('127.0.0.1', port, timeout=5)
            connection.request('GET', urlsplit(flow.callback_url).path + '?state=wrong&code=one-use-fixture-code')
            response = connection.getresponse()
            self.assertEqual(response.status, 403)
            response.read()
            connection.close()
            connection = HTTPConnection('127.0.0.1', port, timeout=5)
            connection.request('GET', urlsplit(flow.callback_url).path + '?state=' + flow.nonce + '&code=one-use-fixture-code')
            response = connection.getresponse()
            self.assertEqual(response.status, 303)
            self.assertEqual(response.getheader('Referrer-Policy'), 'no-referrer')
            self.assertNotIn('one-use-fixture-code', response.getheader('Location'))
            response.read()
            connection.close()
            thread.join(5)
        self.assertEqual(outcome, ['one-use-fixture-code'])
        self.assertNotIn('one-use-fixture-code', errors.getvalue())

    def test_conversion_errors_do_not_expose_secret_request_path_or_body(self):
        github = GitHub()
        failure = HTTPError('https://api.github.com/app-manifests/one-use-secret/conversions',
                            422, 'sensitive provider response', {}, None)
        with patch.object(github.opener, 'open', side_effect=failure):
            with self.assertRaises(APIError) as raised:
                github.request('POST', '/app-manifests/one-use-secret/conversions')
        self.assertEqual(raised.exception.status, 422)
        self.assertNotIn('one-use-secret', str(raised.exception))
        self.assertNotIn('sensitive', str(raised.exception))

    def test_selected_token_cannot_conceal_a_broad_app_installation(self):
        c = self.load()
        c['review_bot']['apps']['review']['id'] = 1007
        installation = {'id': 1008, 'app_id': 1007, 'repository_selection': 'selected',
                        'account': {'login': 'owner'}, 'suspended_at': None}
        installation['permissions'] = manifest(
            {'name': 'project-review'}, 'review', c['review_bot']['webhook_url'],
            'http://127.0.0.1/callback')['default_permissions']
        class Client:
            def request(self, method, path, body=None):
                return deepcopy(installation) if method == 'GET' else {'token': 'synthetic-installation-token'}
        class Scoped:
            def request(self, method, path, body=None):
                if method == 'DELETE':
                    return None
                return {'total_count': 2, 'repositories': [{'full_name': 'owner/project'}, {'full_name': 'owner/another'}]}
        with patch('fleet.review_bot_apps.GitHub', return_value=Scoped()):
            with self.assertRaisesRegex(ValueError, 'ONLY'):
                verify_installation(c, 'review', Client())
        installation['repository_selection'] = 'all'
        with self.assertRaisesRegex(ValueError, 'selected-repository'):
            verify_installation(c, 'review', Client())

    def test_recorded_extras_require_owner_accepted_installation_grants(self):
        self.raw['review_bot']['apps']['builder']['extra_permissions'] = {'workflows': 'write'}
        c = self.load()
        c['review_bot']['apps']['builder']['id'] = 1007
        installation = {'id': 1008, 'app_id': 1007, 'repository_selection': 'selected',
                        'account': {'login': 'owner'}, 'suspended_at': None,
                        'permissions': {'contents': 'write', 'pull_requests': 'write'}}

        class Client:
            def request(self, method, path, body=None):
                if method == 'GET':
                    return deepcopy(installation)
                return {'token': 'synthetic-installation-token'}

        class Scoped:
            def request(self, method, path, body=None):
                return None if method == 'DELETE' else {
                    'total_count': 1, 'repositories': [{'full_name': 'owner/project'}]}

        with patch('fleet.review_bot_apps.GitHub', return_value=Scoped()):
            with self.assertRaisesRegex(ValueError, 'installation permissions'):
                verify_installation(c, 'builder', Client())
            installation['permissions']['workflows'] = 'write'
            self.assertEqual(verify_installation(c, 'builder', Client()), 1008)
            installation['permissions']['issues'] = 'read'
            with self.assertRaisesRegex(ValueError, 'installation permissions'):
                verify_installation(c, 'builder', Client())

    def existing(self, c):
        desired = desired_ruleset(c)
        return {**desired, 'id': 1009, 'source_type': 'Repository', 'source': c['repo']}

    def test_existing_protection_cannot_be_weakened_by_ruleset_replacement(self):
        c = self.installed()
        existing = self.existing(c)
        c['review_bot']['ruleset']['id'] = existing['id']
        pull = existing['rules'][0]['parameters']
        pull['required_approving_review_count'] = 2
        with self.assertRaisesRegex(ValueError, 'reduce'):
            desired_ruleset(c, existing)
        pull['required_approving_review_count'] = 1
        pull['require_code_owner_review'] = True
        existing['rules'].append({'type': 'required_signatures'})
        planned = desired_ruleset(c, existing)
        self.assertTrue(planned['rules'][0]['parameters']['require_code_owner_review'])
        self.assertIn({'type': 'required_signatures'}, planned['rules'])
        self.assertEqual(planned['rules'][0]['parameters']['required_approving_review_count'], 0)
        checks = planned['rules'][1]['parameters']
        self.assertTrue(checks['strict_required_status_checks_policy'])
        for context in ('codex-review', 'app-approval'):
            self.assertIn({'context': context, 'integration_id': 1007}, checks['required_status_checks'])
        unrelated = deepcopy(existing)
        unrelated['name'] = 'owner-protection'
        with self.assertRaisesRegex(ValueError, 'reduce'):
            desired_ruleset(c, unrelated)
        c['review_bot']['ruleset'].pop('id')
        with self.assertRaisesRegex(ValueError, 'reduce'):
            desired_ruleset(c, existing)
        c['review_bot']['ruleset']['id'] = existing['id']
        c['review_bot']['apps']['review'].pop('id')
        with self.assertRaisesRegex(ValueError, 'reduce'):
            desired_ruleset(c, existing)
        existing['conditions']['ref_name']['include'].append('refs/heads/release')
        with self.assertRaisesRegex(ValueError, 'only literal'):
            desired_ruleset(c, existing)

    def test_ruleset_plan_preserves_or_restores_strict_checks_as_configured(self):
        self.raw['review_bot']['ruleset']['id'] = 1009
        c = self.installed()
        live = self.existing(c)
        live['rules'][1]['parameters']['strict_required_status_checks_policy'] = False
        for strict in (False, True):
            with self.subTest(strict=strict):
                c['publication']['strict_required_checks'] = strict
                plan = ruleset(c, github=self.client(c, live))
                self.assertEqual(plan['blockers'], [])
                self.assertIs(
                    plan['desired']['rules'][1]['parameters']['strict_required_status_checks_policy'], strict)
                self.assertEqual(bool(plan['diff']), strict)

    def test_unrelated_zero_count_ruleset_preserves_last_push_protection(self):
        c = self.installed()
        existing = self.existing(c)
        c['review_bot']['ruleset']['id'] = existing['id']
        existing['name'] = 'owner-protection'
        existing['rules'][0]['parameters']['require_last_push_approval'] = True
        planned = desired_ruleset(c, existing)
        self.assertTrue(planned['rules'][0]['parameters']['require_last_push_approval'])
        existing['name'] = 'fleet-review-bot'
        migrated = desired_ruleset(c, existing)
        self.assertFalse(migrated['rules'][0]['parameters']['require_last_push_approval'])

    def test_ruleset_403_is_a_capability_blocker_not_absence(self):
        c = self.installed()
        result = ruleset(c, github=self.client(c, None, capability=APIError(403)))
        self.assertTrue(any('GitHub403' in blocker for blocker in result['blockers']))
        with patch('fleet.review_bot_ruleset.verify_pin', side_effect=AssertionError('blocked plan reached apply')):
            with self.assertRaisesRegex(ValueError, 'plan recorded publication blockers'):
                ruleset(c, apply=True, plan_id=result['plan_id'], github=self.client(c, None))

    def test_ruleset_apply_requires_review_of_current_app_receipts(self):
        self.raw['review_bot']['ruleset']['id'] = 1009
        c = self.installed()
        live = self.existing(c)
        builder = self.raw['review_bot']['apps']['builder']
        installation_id = builder.pop('installation_id')
        c = self.load()
        blocked = ruleset(c, github=self.client(c, live))
        self.assertIn('verified builder App receipts required before ruleset --apply', blocked['blockers'])
        builder['installation_id'] = installation_id
        c = self.load()
        with patch('fleet.review_bot_ruleset.verify_pin', side_effect=AssertionError('stale plan reached apply')):
            with self.assertRaisesRegex(ValueError, 'plan recorded publication blockers'):
                ruleset(c, apply=True, plan_id=blocked['plan_id'], github=self.client(c, live))
            reviewed = ruleset(c, github=self.client(c, live))
            builder['installation_id'] += 1
            c = self.load()
            with self.assertRaisesRegex(ValueError, 'current diff'):
                ruleset(c, apply=True, plan_id=reviewed['plan_id'], github=self.client(c, live))

    def test_ruleset_apply_requires_a_fresh_plan_after_webhook_migration(self):
        self.raw['review_bot']['ruleset']['id'] = 1009
        c = self.installed()
        live = self.existing(c)
        reviewed = ruleset(c, github=self.client(c, live))
        self.raw['review_bot']['webhook_url'] = 'https://replacement.example/github'
        c = self.load()
        with patch('fleet.review_bot_ruleset.verify_pin', side_effect=AssertionError('stale plan reached apply')):
            with self.assertRaisesRegex(ValueError, 'current diff'):
                ruleset(c, apply=True, plan_id=reviewed['plan_id'], github=self.client(c, live))

    def test_changed_live_rules_invalidate_a_previously_reviewed_apply_plan(self):
        c = self.load()
        c['review_bot']['source'] = self.source()
        for index, role in enumerate(('review', 'builder')):
            c['review_bot']['apps'][role].update(id=1007 + index, slug='project-' + role, installation_id=1010 + index)
        live = self.existing(c)
        c['review_bot']['ruleset']['id'] = live['id']
        class Client:
            def request(self, method, path, body=None):
                if method != 'GET':
                    raise AssertionError('stale plan must never mutate GitHub')
                if path == '/repos/owner/project':
                    return {'id': 45, 'full_name': 'owner/project', 'default_branch': 'main', 'permissions': {'admin': True}}
                if '/rulesets?' in path:
                    return [{'id': live['id'], 'name': live['name']}]
                if '/git/' in path or '/contents/' in path:
                    return trusted_main_request(path)
                return deepcopy(live)
        plan_id = ruleset(c, github=Client())['plan_id']
        live['rules'].append({'type': 'required_signatures'})
        with self.assertRaisesRegex(ValueError, 'current diff'):
            ruleset(c, apply=True, plan_id=plan_id, github=Client())

    def test_protection_drift_during_remote_verification_never_overwrites_owner_changes(self):
        for creating in (False, True):
            with self.subTest(creating=creating):
                self.raw['review_bot']['ruleset'].pop('id', None)
                c = self.installed()
                c['_state'] = str(self.private / ('create-drift' if creating else 'update-drift'))
                live = None if creating else self.existing(c)
                if live:
                    c['review_bot']['ruleset']['id'] = live['id']
                    self.raw['review_bot']['ruleset']['id'] = live['id']
                    self.path.write_text(yaml.safe_dump(self.raw))
                class Client:
                    def request(self, method, path, body=None):
                        if method != 'GET':
                            raise AssertionError('concurrent owner protection must not be overwritten')
                        if path == '/repos/owner/project':
                            return {'id': 45, 'full_name': c['repo'], 'default_branch': 'main',
                                    'permissions': {'admin': True}}
                        if '/rulesets?' in path:
                            return [{'id': live['id'], 'name': live['name']}] if live else []
                        if '/git/' in path or '/contents/' in path:
                            return trusted_main_request(path)
                        return deepcopy(live)
                github = Client()
                plan_id = ruleset(c, github=github)['plan_id']
                before = self.path.read_bytes()
                def owner_change(*args):
                    nonlocal live
                    if creating:
                        live = self.existing(c)
                    else:
                        live['rules'].append({'type': 'required_signatures'})
                        live['rules'][0]['parameters']['required_approving_review_count'] = 2
                with (patch('fleet.review_bot_ruleset.verify_pin', side_effect=owner_change),
                      patch('fleet.review_bot_ruleset.app_client'),
                      patch('fleet.review_bot_ruleset.verify_app'),
                      patch('fleet.review_bot_ruleset.verify_installation')):
                    with self.assertRaises(ValueError):
                        ruleset(c, apply=True, plan_id=plan_id, github=github)
                self.assertEqual(self.path.read_bytes(), before)

    def test_config_drift_during_remote_verification_preserves_owner_ci_and_never_mutates(self):
        c = self.installed()
        github = self.client(c, None)
        plan_id = ruleset(c, github=github)['plan_id']
        extra = {'context': 'owner-security-scan', 'integration_id': 15368}
        def owner_change(*args):
            document = yaml.safe_load(self.path.read_text())
            document['review_bot']['ruleset']['required_checks'].append(extra)
            self.path.write_text(yaml.safe_dump(document))
        with (patch('fleet.review_bot_ruleset.verify_pin', side_effect=owner_change),
              patch('fleet.review_bot_ruleset.app_client'),
              patch('fleet.review_bot_ruleset.verify_app'),
              patch('fleet.review_bot_ruleset.verify_installation')):
            with self.assertRaises(ValueError):
                ruleset(c, apply=True, plan_id=plan_id, github=github)
        persisted = yaml.safe_load(self.path.read_text())['review_bot']['ruleset']
        self.assertIn(extra, persisted['required_checks'])
        self.assertNotIn('id', persisted)

    def test_init_rejects_config_drift_before_creation_or_activation(self):
        changed_publication = {'merge_method': 'rebase', 'strict_required_checks': False}
        for during, field in (('pin', 'app'), ('app', 'app'), ('pin', 'merge_method'),
                              ('pin', 'strict_required_checks')):
            with self.subTest(during=during, field=field):
                c = self.installed()
                github = self.client(c, None)
                plan_id = initialize(c, github=github)['plan_id']
                before_publication = yaml.safe_load(self.path.read_text()).get('publication')
                def owner_change(*args):
                    document = yaml.safe_load(self.path.read_text())
                    if field in changed_publication:
                        document.setdefault('publication', {})[field] = changed_publication[field]
                    else:
                        document['review_bot']['apps']['review']['installation_id'] = 9876
                    self.path.write_text(yaml.safe_dump(document))
                with (patch('fleet.review_bot_apps.verify_pin', side_effect=owner_change if during == 'pin' else None),
                      patch('fleet.review_bot_apps.app_client'),
                      patch('fleet.review_bot_apps.verify_app', side_effect=owner_change if during == 'app' else None),
                      patch('fleet.review_bot_apps.verify_installation'),
                      patch('fleet.review_bot_apps.ManifestCallback', side_effect=AssertionError('creation forbidden'))):
                    with self.assertRaises(ValueError):
                        initialize(c, apply=True, plan_id=plan_id, github=github)
                persisted = yaml.safe_load(self.path.read_text())
                if field in changed_publication:
                    self.assertEqual(persisted['publication'],
                                     {**(before_publication or {}), field: changed_publication[field]})
                else:
                    self.assertEqual(persisted['review_bot']['apps']['review']['installation_id'], 9876)
                    self.assertEqual(persisted.get('publication'), before_publication)

    def installed(self):
        self.raw['review_bot']['source'] = self.source()
        for index, role in enumerate(('review', 'builder')):
            self.raw['review_bot']['apps'][role].update(
                id=1007 + index, slug='project-' + role, installation_id=1010 + index)
        return self.load()

    def client(self, c, live, *, capability=None, files=TRUSTED_FILES, labels=None, modes=None, merge_flags=None):
        label_store = {'hold': {'name': 'hold'}} if labels is None else labels
        if merge_flags is None:
            merge_flags = dict.fromkeys(('allow_squash_merge', 'allow_merge_commit', 'allow_rebase_merge'), True)
        class Client:
            def request(self, method, path, body=None):
                root = '/repos/owner/project'
                if method == 'POST' and path == root + '/labels' and labels is not None:
                    key = body['name'].casefold()
                    if key in label_store:
                        raise AssertionError('must not create an existing label')
                    label_store[key] = deepcopy(body)
                    return deepcopy(body)
                if method != 'GET':
                    raise AssertionError('read-only protection verification must not mutate GitHub')
                if path == '/repos/owner/project':
                    return {'id': 45, 'full_name': c['repo'], 'owner': {'type': 'Organization'},
                            'default_branch': 'main', 'allow_auto_merge': True,
                            'permissions': {'admin': True}, **merge_flags}
                if '/rulesets?' in path:
                    if capability:
                        raise capability
                    return [{'id': live['id'], 'name': live['name']}] if live else []
                if live and path == f'/repos/owner/project/rulesets/{live["id"]}':
                    return deepcopy(live)
                if path.startswith(root + '/labels/'):
                    key = unquote(path.removeprefix(root + '/labels/')).casefold()
                    if key not in label_store:
                        raise APIError(404)
                    return deepcopy(label_store[key])
                return trusted_main_request(path, files, modes)
        return Client()

    def test_overlapping_dry_runs_remain_independently_applicable(self):
        self.raw['review_bot']['ruleset']['id'] = 1009
        self.raw['publication'] = {'mode': 'auto_merge', 'review_app': 'project-review'}
        c = self.installed()
        live = self.existing(c)
        plan_ids = {}
        for operation, run, module in (('init', initialize, 'apps'), ('ruleset', ruleset, 'ruleset')):
            with self.subTest(operation=operation):
                github = self.client(c, live)
                read = github.request
                writes = []

                def request(method, path, body=None):
                    if method == 'PUT' and path == '/repos/owner/project/rulesets/1009':
                        writes.append(body)
                        return {'id': 1009}
                    return read(method, path, body)

                github.request = request
                started = threading.Event()
                finish = threading.Event()

                class SlowClient:
                    def request(self, method, path, body=None):
                        if path == '/repos/owner/project':
                            started.set()
                            if not finish.wait(3):
                                raise AssertionError('other dry-run did not finish')
                        return github.request(method, path, body)

                with ThreadPoolExecutor(max_workers=1) as pool:
                    slow = pool.submit(run, c, github=SlowClient())
                    try:
                        self.assertTrue(started.wait(3))
                        older = run(c, github=github)
                    finally:
                        finish.set()
                    latest = slow.result()

                with patch(f'fleet.review_bot_{module}.verify_pin',
                           side_effect=AssertionError('unreviewed plan reached apply')):
                    for invalid, message in ((None, 'requires --plan'), ('../plan', 'requires --plan'),
                                             ('0' * 32, 'unknown .* plan ID')):
                        with self.assertRaisesRegex(ValueError, message):
                            run(c, apply=True, plan_id=invalid, github=github)
                    for other in plan_ids.values():
                        with self.assertRaisesRegex(ValueError, 'unknown .* plan ID'):
                            run(c, apply=True, plan_id=other, github=github)

                self.assertNotEqual(older['plan_id'], latest['plan_id'])
                plan_ids[operation] = older['plan_id']
                with patch.multiple(f'fleet.review_bot_{module}', verify_pin=DEFAULT, app_client=DEFAULT,
                                    verify_app=DEFAULT, verify_installation=lambda cfg, role, _: (
                                        cfg['review_bot']['apps'][role]['installation_id'])):
                    for reviewed in (older, latest):
                        applied = run(c, apply=True, plan_id=reviewed['plan_id'], github=github)
                        if operation == 'init':
                            self.assertTrue(applied['publication']['applied'])
                        else:
                            self.assertEqual(applied['ruleset_id'], live['id'])
                if operation == 'ruleset':
                    self.assertEqual(writes, [older['desired'], latest['desired']])

    def test_plan_cannot_be_applied_to_another_config_for_the_same_repository(self):
        c = self.installed()
        other_path = self.path.with_name('other.yml')
        other_path.write_bytes(self.path.read_bytes())
        other_path.chmod(0o600)
        other = self.load_fixture(other_path)
        other['_state'] = c['_state']
        github = self.client(c, None)
        for operation, run, module in (('init', initialize, 'apps'), ('ruleset', ruleset, 'ruleset')):
            with self.subTest(operation=operation):
                plan_id = run(c, github=github)['plan_id']
                with patch(f'fleet.review_bot_{module}.verify_pin',
                           side_effect=AssertionError('another config reached apply')):
                    with self.assertRaisesRegex(ValueError, 'different config'):
                        run(other, apply=True, plan_id=plan_id, github=github)

    def test_init_does_not_create_a_hold_label_the_plan_would_keep(self):
        self.raw['review_bot']['ruleset']['id'] = 1009
        c = self.installed()
        labels = {'hold': {'name': 'hold'}}
        github = self.client(c, self.existing(c), labels=labels)
        dry = initialize(c, github=github)
        self.assertEqual(dry['hold_label_action'], 'keep')
        labels.clear()
        with (patch('fleet.review_bot_apps.verify_pin'), patch('fleet.review_bot_apps.app_client'),
              patch('fleet.review_bot_apps.verify_app'),
              patch('fleet.review_bot_apps.verify_installation',
                    side_effect=lambda cfg, role, _: cfg['review_bot']['apps'][role]['installation_id'])):
            with self.assertRaisesRegex(ValueError, 'hold label action changed'):
                initialize(c, apply=True, plan_id=dry['plan_id'], github=github)
        self.assertNotIn('hold', labels)

    def test_init_capability_failure_preserves_config_and_never_creates_apps(self):
        c = self.installed()
        before = self.path.read_bytes()
        github = self.client(c, None, capability=APIError(403))
        with patch('fleet.review_bot_apps.ManifestCallback', side_effect=AssertionError('App creation forbidden')):
            plan = initialize(c, github=github)
            self.assertTrue(any('GitHub403' in reason for reason in plan['bootstrap_blockers']))
            with patch('fleet.review_bot_apps.verify_pin', side_effect=AssertionError('blocked plan reached apply')):
                with self.assertRaisesRegex(ValueError, 'plan recorded bootstrap blockers'):
                    initialize(c, apply=True, plan_id=plan['plan_id'], github=self.client(c, None))
        self.assertEqual(self.path.read_bytes(), before)
        self.assertFalse((self.private / 'review.env').exists())
        self.assertFalse((self.private / 'builder.env').exists())

    def test_init_requires_fresh_plan_after_repository_auto_merge_is_enabled(self):
        self.raw['review_bot']['ruleset']['id'] = 1009
        self.raw['publication'] = {'mode': 'manual'}
        c = self.installed()
        live = self.existing(c)
        labels = {}
        disabled = self.client(c, live, labels=labels, merge_flags={'allow_auto_merge': False})
        plan = initialize(c, github=disabled)
        enabled = self.client(c, live, labels=labels)
        with (patch('fleet.review_bot_apps.verify_pin'), patch('fleet.review_bot_apps.app_client'),
              patch('fleet.review_bot_apps.verify_app'),
              patch('fleet.review_bot_apps.verify_installation',
                    side_effect=lambda cfg, role, _: cfg['review_bot']['apps'][role]['installation_id'])):
            self.assertTrue(any('auto-merge' in reason for reason in plan['publication_blockers']))
            bootstrapped = initialize(c, apply=True, plan_id=plan['plan_id'], github=enabled)
            self.assertFalse(bootstrapped['publication']['applied'])
            self.assertEqual(bootstrapped['hold_label_action'], 'created')
            self.assertEqual(yaml.safe_load(self.path.read_text())['publication'], self.raw['publication'])
            fresh = initialize(c, github=enabled)
            applied = initialize(c, apply=True, plan_id=fresh['plan_id'], github=enabled)
        self.assertTrue(applied['publication']['applied'])

    def test_log_mode_init_bootstraps_without_activating_publication(self):
        self.raw['review_bot']['ruleset']['id'] = 1009
        self.raw['publication'] = {'mode': 'manual'}
        self.raw['builder']['slots'] = [str(self.root.resolve())]
        legacy = self.installed()
        labels = {}
        github = self.client(legacy, self.existing(legacy), labels=labels)
        legacy_plan = initialize(legacy, github=github)
        self.assertEqual(legacy_plan['blockers'], [])

        self.raw['lane_log'] = 'log'
        c = self.load()
        plan = initialize(c, github=github)
        blocker = 'Log-mode init does not activate publication'
        self.assertEqual(plan['bootstrap_blockers'], [])
        self.assertIn(blocker, plan['publication_blockers'])
        with (patch('fleet.review_bot_apps.verify_pin'), patch('fleet.review_bot_apps.app_client'),
              patch('fleet.review_bot_apps.verify_app'),
              patch('fleet.review_bot_apps.verify_installation',
                    side_effect=lambda cfg, role, _: cfg['review_bot']['apps'][role]['installation_id'])):
            with self.assertRaisesRegex(ValueError, 'configuration or release changed'):
                initialize(c, apply=True, plan_id=legacy_plan['plan_id'], github=github)
            result = initialize(c, apply=True, plan_id=plan['plan_id'], github=github)
        self.assertIn(blocker, result['blockers'])
        self.assertFalse(result['publication']['applied'])
        self.assertEqual(result['hold_label_action'], 'created')
        self.assertEqual(config.load(self.path)['publication']['mode'], 'manual')

    def test_init_requires_fresh_plan_after_protection_is_activated(self):
        self.raw['review_bot']['ruleset']['id'] = 1009
        c = self.installed()
        live = self.existing(c)
        live['enforcement'] = 'disabled'
        github = self.client(c, live)
        blocked = initialize(c, github=github)
        live['enforcement'] = 'active'
        with (patch('fleet.review_bot_apps.verify_pin'), patch('fleet.review_bot_apps.app_client'),
              patch('fleet.review_bot_apps.verify_app'),
              patch('fleet.review_bot_apps.verify_installation',
                    side_effect=lambda cfg, role, _: cfg['review_bot']['apps'][role]['installation_id'])):
            applied = initialize(c, apply=True, plan_id=blocked['plan_id'], github=github)
            self.assertFalse(applied['publication']['applied'])
            self.assertTrue(any('repository-owned, active' in reason for reason in applied['blockers']))
            self.assertNotIn('publication', yaml.safe_load(self.path.read_text()))
            fresh = initialize(c, github=github)
            applied = initialize(c, apply=True, plan_id=fresh['plan_id'], github=github)
        self.assertTrue(applied['publication']['applied'])

    def test_init_plan_blocks_if_trusted_main_moves_during_protection_read(self):
        self.raw['review_bot']['ruleset']['id'] = 1009
        c = self.installed()
        github = self.client(c, self.existing(c))
        request = github.request
        moved = False

        def move_main(method, path, body=None):
            nonlocal moved
            response = request(method, path, body)
            if path.endswith('/rulesets/1009'):
                moved = True
            if moved and path.endswith('/git/ref/heads/main'):
                response['object']['sha'] = 'b' * 40
            return response

        with patch.object(github, 'request', side_effect=move_main):
            plan = initialize(c, github=github)
        with (patch('fleet.review_bot_apps.verify_pin'), patch('fleet.review_bot_apps.app_client'),
              patch('fleet.review_bot_apps.verify_app'),
              patch('fleet.review_bot_apps.verify_installation',
                    side_effect=lambda cfg, role, _: cfg['review_bot']['apps'][role]['installation_id'])):
            applied = initialize(c, apply=True, plan_id=plan['plan_id'], github=github)
        self.assertFalse(applied['publication']['applied'])
        self.assertTrue(any('trusted main changed during init planning' in b for b in applied['blockers']))

    def test_init_cannot_override_publication_policy_changed_after_dry_run(self):
        self.raw['review_bot']['ruleset']['id'] = 1009
        self.raw['publication'] = {'mode': 'manual', 'release': 'none'}
        c = self.installed()
        github = self.client(c, self.existing(c))
        plan = initialize(c, release='none', github=github)
        self.raw['publication']['release'] = 'main'
        c = self.load()
        with patch('fleet.review_bot_apps.verify_pin', side_effect=AssertionError('stale plan reached apply')):
            with self.assertRaisesRegex(ValueError, 'configuration or release changed'):
                initialize(c, apply=True, plan_id=plan['plan_id'], release='none', github=github)
        self.assertEqual(yaml.safe_load(self.path.read_text())['publication'], self.raw['publication'])

    def test_init_preserves_publication_until_live_protection_then_reuses_apps(self):
        self.raw['publication'] = {'mode': 'manual', 'release': 'main', 'review_app': '',
                                   'hold_label': 'hold', 'merge_method': 'rebase'}
        c = self.installed()
        github = self.client(c, None)
        with (patch('fleet.review_bot_apps.verify_pin'), patch('fleet.review_bot_apps.app_client'),
              patch('fleet.review_bot_apps.verify_app'),
              patch('fleet.review_bot_apps.verify_installation', side_effect=lambda cfg, role, client: cfg['review_bot']['apps'][role]['installation_id']),
              patch('fleet.review_bot_apps.ManifestCallback', side_effect=AssertionError('existing Apps must be reused'))):
            plan_id = initialize(c, release='none', github=github)['plan_id']
            with self.assertRaisesRegex(ValueError, 'release changed'):
                initialize(c, apply=True, plan_id=plan_id, github=github)
            pending = initialize(c, apply=True, plan_id=plan_id, release='none', github=github)
            self.assertTrue(pending['blockers'])
            self.assertFalse(pending['publication']['applied'])
            after = yaml.safe_load(self.path.read_text())
            self.assertEqual(after['publication'], self.raw['publication'])
            self.assertEqual(after['review_bot']['apps'], self.raw['review_bot']['apps'])
            c = self.load_fixture(self.path)
            c['_state'] = str(self.private / 'state')
            live = self.existing(c)
            c['review_bot']['ruleset']['id'] = live['id']
            document = yaml.safe_load(self.path.read_text())
            document['review_bot']['ruleset']['id'] = live['id']
            self.path.write_text(yaml.safe_dump(document))
            plan_id = initialize(c, release='none', github=self.client(c, live))['plan_id']
            blocked = initialize(c, apply=True, plan_id=plan_id, release='none',
                                 github=self.client(c, live, merge_flags={'allow_rebase_merge': False}))
            self.assertRegex(blocked['blockers'][0], r'merge_method=rebase.*allow_rebase_merge')
            self.assertFalse(blocked['publication']['applied'])
            self.assertEqual(yaml.safe_load(self.path.read_text())['publication'], self.raw['publication'])
            pull = live['rules'][0]['parameters']
            pull['allowed_merge_methods'] = ['squash']
            blocked = initialize(c, apply=True, plan_id=plan_id, release='none', github=self.client(c, live))
            self.assertRegex(blocked['blockers'][0],
                             r'merge_method=rebase.*pull_request.*choose a method allowed by both')
            self.assertNotIn('ruleset --apply', blocked['blockers'][0])
            self.assertFalse(blocked['publication']['applied'])
            self.assertEqual(yaml.safe_load(self.path.read_text())['publication'], self.raw['publication'])
            del pull['allowed_merge_methods']
            complete = initialize(c, apply=True, plan_id=plan_id, release='none', github=self.client(c, live))
        self.assertEqual(complete['blockers'], [])
        self.assertTrue(complete['publication']['applied'])
        publication = yaml.safe_load(self.path.read_text())['publication']
        self.assertEqual(publication, {'mode': 'auto_merge', 'release': 'none',
                                      'review_app': 'project-review', 'hold_label': 'hold',
                                      'merge_method': 'rebase'})

    def test_non_queue_verifies_only_the_configured_repository_merge_method(self):
        c = self.installed()
        live = self.existing(c)
        c['review_bot']['ruleset']['id'] = live['id']
        methods = {'squash': 'allow_squash_merge', 'merge': 'allow_merge_commit',
                   'rebase': 'allow_rebase_merge'}
        for method, setting in methods.items():
            c['publication'] = ({'merge_method': method} if method != 'squash' else {})
            for value in (True, False, None, 'true'):
                with self.subTest(method=method, value=value):
                    flags = dict.fromkeys(methods.values(), value is not True)
                    if value is None:
                        flags.pop(setting)
                    else:
                        flags[setting] = value
                    github = self.client(c, live, merge_flags=flags)
                    if value is True:
                        self.assertTrue(verify_live_ruleset(c, github)['verified'])
                    else:
                        with self.assertRaisesRegex(ValueError, rf'merge_method={method}.*{setting}'):
                            verify_live_ruleset(c, github)

    def test_non_queue_verifies_the_live_pull_request_merge_methods(self):
        c = self.installed()
        c['publication']['merge_method'] = 'rebase'
        live = self.existing(c)
        c['review_bot']['ruleset']['id'] = live['id']
        pull = live['rules'][0]['parameters']
        self.assertTrue(verify_live_ruleset(c, self.client(c, live))['verified'])
        pull['allowed_merge_methods'] = ['squash', 'rebase']
        self.assertTrue(verify_live_ruleset(c, self.client(c, live))['verified'])
        for allowed in (['merge', 'squash'], [], 'rebase', None):
            with self.subTest(allowed=allowed):
                pull['allowed_merge_methods'] = allowed
                with self.assertRaisesRegex(ValueError, r'merge_method=rebase.*pull_request.*allowed_merge_methods'):
                    verify_live_ruleset(c, self.client(c, live))

    def test_live_authority_rejects_invisible_bypass_wrong_app_and_missing_checks(self):
        c = self.installed()
        live = self.existing(c)
        c['review_bot']['ruleset']['id'] = live['id']
        receipt = verify_live_ruleset(c, self.client(c, live))
        self.assertEqual(receipt['ruleset_id'], live['id'])
        mutations = (
            lambda value: value.pop('bypass_actors'),
            lambda value: value.update(bypass_actors=[{'actor_type': 'RepositoryRole', 'actor_id': 5, 'bypass_mode': 'always'}]),
            lambda value: value.update(enforcement='evaluate'),
            lambda value: value['conditions']['ref_name']['include'].append('refs/heads/release'),
            lambda value: value['rules'][1]['parameters']['required_status_checks'][-1].update(integration_id=1234),
            lambda value: value['rules'][1]['parameters'].update(strict_required_status_checks_policy=False),
        )
        for mutation in mutations:
            changed = deepcopy(live)
            mutation(changed)
            with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                verify_live_ruleset(c, self.client(c, changed))

    def test_launch_protection_accepts_explicitly_non_strict_checks_only_when_configured(self):
        self.raw['publication'] = {'mode': 'auto_merge', 'review_app': 'project-review'}
        c = self.installed()
        live = self.existing(c)
        c['review_bot']['ruleset']['id'] = live['id']
        params = live['rules'][1]['parameters']
        key = 'strict_required_status_checks_policy'
        with patch.object(GitHub, 'owner', return_value=self.client(c, live)):
            for strict, live_strict, accepted in (
                    (True, True, True), (True, False, False),
                    (False, True, True), (False, False, True),
                    (False, 'false', False), (False, 0, False), (False, None, False)):
                with self.subTest(strict=strict, live_strict=live_strict):
                    c['publication']['strict_required_checks'] = strict
                    params[key] = live_strict
                    self.assertIs(publication.guard(c)['verified'], accepted)
            del params[key]
            self.assertFalse(publication.guard(c)['verified'])
            params[key] = False
            params['required_status_checks'][-1]['integration_id'] = 1234
            self.assertFalse(publication.guard(c)['verified'])

    def test_app_checks_are_required_independently_of_human_approval_count(self):
        c = self.installed()
        live = self.existing(c)
        c['review_bot']['ruleset']['id'] = live['id']
        for count in (0, 1):
            live['rules'][0]['parameters'] = {'required_approving_review_count': count}
            self.assertTrue(verify_live_ruleset(c, self.client(c, live))['verified'])
            for context in ('CI', 'codex-review', 'app-approval'):
                for missing in (True, False):
                    changed = deepcopy(live)
                    checks = changed['rules'][1]['parameters']['required_status_checks']
                    if missing:
                        checks[:] = [check for check in checks if check['context'] != context]
                    else:
                        next(check for check in checks if check['context'] == context)['integration_id'] = 1234
                    with self.subTest(count=count, context=context, missing=missing), self.assertRaises(ValueError):
                        verify_live_ruleset(c, self.client(c, changed))


    def test_ruleset_creation_accepts_server_defaults_but_never_an_added_bypass(self):
        for unsafe in (False, True):
            with self.subTest(unsafe=unsafe):
                c = self.installed()
                c['_state'] = str(self.private / ('unsafe-state' if unsafe else 'safe-state'))
                class Client:
                    live = None

                    def request(self, method, path, body=None):
                        if method == 'POST' and path == '/repos/owner/project/rulesets':
                            self.live = {**deepcopy(body), 'id': 1009,
                                         'source_type': 'Repository', 'source': c['repo']}
                            self.live['rules'].reverse()
                            for rule in self.live['rules']:
                                if rule['type'] == 'pull_request':
                                    rule['parameters']['allowed_merge_methods'] = ['merge', 'squash', 'rebase']
                                if rule['type'] == 'required_status_checks':
                                    rule['parameters']['required_status_checks'].reverse()
                            if unsafe:
                                self.live['bypass_actors'] = [{'actor_type': 'RepositoryRole', 'actor_id': 5, 'bypass_mode': 'always'}]
                            return {'id': 1009}
                        if method == 'GET' and ('/git/' in path or '/contents/' in path):
                            return trusted_main_request(path)
                        if method == 'GET' and path == '/repos/owner/project':
                            return {'id': 45, 'full_name': c['repo'], 'default_branch': 'main',
                                    'allow_auto_merge': True, 'allow_squash_merge': True,
                                    'permissions': {'admin': True}}
                        if method == 'GET' and '/rulesets?' in path:
                            return [] if self.live is None else [{'id': 1009, 'name': self.live['name']}]
                        if method == 'GET' and path == '/repos/owner/project/rulesets/1009':
                            return deepcopy(self.live)
                        raise AssertionError('unexpected ruleset operation')
                github = Client()
                plan_id = ruleset(c, github=github)['plan_id']
                with (patch('fleet.review_bot_ruleset.verify_pin'),
                      patch('fleet.review_bot_ruleset.app_client'),
                      patch('fleet.review_bot_ruleset.verify_app'),
                      patch('fleet.review_bot_ruleset.verify_installation')):
                    if unsafe:
                        with self.assertRaises(ValueError):
                            ruleset(c, apply=True, plan_id=plan_id, github=github)
                        self.assertNotIn('id', yaml.safe_load(self.path.read_text())['review_bot']['ruleset'])
                    else:
                        ruleset(c, apply=True, plan_id=plan_id, github=github)
                        reloaded = self.load_fixture(self.path)
                        self.assertEqual(reloaded['review_bot']['ruleset']['id'], 1009)
                        self.assertTrue(verify_live_ruleset(reloaded, github)['verified'])


    def test_publication_drift_never_applies_a_stale_queue_plan(self):
        self.raw['review_bot']['ruleset']['merge_queue'] = True
        for changed in ({'merge_method': 'merge'}, {'strict_required_checks': False}):
            with self.subTest(changed=changed):
                c = self.installed()
                github = self.client(c, None)
                def owner_change(*args):
                    document = yaml.safe_load(self.path.read_text())
                    document['publication'] = changed
                    self.path.write_text(yaml.safe_dump(document))
                with (patch('fleet.review_bot_ruleset._queue_workflow_warnings', return_value=[]),
                      patch('fleet.review_bot_ruleset.verify_pin', side_effect=owner_change),
                      patch('fleet.review_bot_ruleset.app_client'),
                      patch('fleet.review_bot_ruleset.verify_app'),
                      patch('fleet.review_bot_ruleset.verify_installation')):
                    plan_id = ruleset(c, github=github)['plan_id']
                    with self.assertRaisesRegex(ValueError, 'configuration changed'):
                        ruleset(c, apply=True, plan_id=plan_id, github=github)
                self.assertEqual(yaml.safe_load(self.path.read_text())['publication'], changed)

    def test_queue_mapping_enables_empty_defaults_and_honors_project_overrides(self):
        for selection in (True, {}, {'max_entries_to_build': 1, 'grouping_strategy': 'HEADGREEN'}):
            self.raw['review_bot']['ruleset']['merge_queue'] = selection
            c = self.installed()
            c['publication'] = {'merge_method': 'merge'}
            live = self.existing(c)
            c['review_bot']['ruleset']['id'] = live['id']
            queue = next(rule['parameters'] for rule in live['rules'] if rule['type'] == 'merge_queue')
            live['rules'][0]['parameters']['allowed_merge_methods'] = ['squash']
            self.assertEqual(queue, {
                'grouping_strategy': 'HEADGREEN' if selection and selection is not True else 'ALLGREEN',
                'max_entries_to_build': 1 if selection and selection is not True else 5,
                'max_entries_to_merge': 5, 'min_entries_to_merge': 1,
                'min_entries_to_merge_wait_minutes': 0, 'check_response_timeout_minutes': 120,
                'merge_method': 'MERGE'})
            self.assertTrue(verify_live_ruleset(c, self.client(c, live))['verified'])
            queue['max_entries_to_build'] += 1
            with self.assertRaisesRegex(ValueError, 'queue parameters'):
                verify_live_ruleset(c, self.client(c, live))

    def test_queue_config_rejects_unknown_fields_types_and_out_of_api_ranges(self):
        for key, low, high in (
                ('max_entries_to_build', 0, 100), ('max_entries_to_merge', 0, 100),
                ('min_entries_to_merge', 0, 100), ('min_entries_to_merge_wait_minutes', 0, 360),
                ('check_response_timeout_minutes', 1, 360)):
            for value in (low, high):
                self.raw['review_bot']['ruleset']['merge_queue'] = {key: value}
                self.load()
            for value in (low - 1, high + 1, True, '1', 1.5, None):
                self.raw['review_bot']['ruleset']['merge_queue'] = {key: value}
                with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                    self.load()
        for selection in (None, [], 1, 'true', {'merge_method': 'MERGE'},
                          {'grouping_strategy': 'INVALID'}, {'unexpected': 1}):
            self.raw['review_bot']['ruleset']['merge_queue'] = selection
            with self.subTest(selection=selection), self.assertRaises(ValueError):
                self.load()


    def test_queue_plan_migrates_only_selected_app_check_and_rolls_back(self):
        c = self.installed()
        live = self.existing(c)
        c['review_bot']['ruleset'].update(id=live['id'], merge_queue=True)
        live['rules'].append({'type': 'required_signatures'})
        planned = desired_ruleset(c, live)
        rules = {rule['type']: rule['parameters'] for rule in planned['rules'] if 'parameters' in rule}
        self.assertEqual(rules['required_status_checks']['required_status_checks'], [
            {'context': 'CI', 'integration_id': 15368}, {'context': 'app-approval', 'integration_id': 1007}])
        self.assertTrue(rules['required_status_checks']['strict_required_status_checks_policy'])
        self.assertEqual(rules['pull_request']['required_approving_review_count'], 0)
        self.assertEqual(planned['bypass_actors'], [])
        self.assertIn({'type': 'required_signatures'}, planned['rules'])
        for method in ('squash', 'merge', 'rebase'):
            c['publication'] = {'merge_method': method}
            candidate = desired_ruleset(c, live)
            queue = next(rule['parameters'] for rule in candidate['rules'] if rule['type'] == 'merge_queue')
            self.assertEqual(queue['merge_method'], method.upper())
            self.assertEqual(queue['grouping_strategy'], 'ALLGREEN')
        migrated = {**live, **planned}
        c['review_bot']['ruleset']['merge_queue'] = False
        rollback = desired_ruleset(c, migrated)
        self.assertNotIn('merge_queue', [rule['type'] for rule in rollback['rules']])
        checks = next(rule['parameters']['required_status_checks'] for rule in rollback['rules']
                      if rule['type'] == 'required_status_checks')
        self.assertIn({'context': 'codex-review', 'integration_id': 1007}, checks)
        migrated['name'] = 'owner-policy'
        with self.assertRaisesRegex(ValueError, 'refusing to remove'):
            desired_ruleset(c, migrated)
        c['review_bot']['ruleset']['merge_queue'] = True
        live['name'] = 'owner-policy'
        with self.assertRaisesRegex(ValueError, 'refusing to remove codex-review'):
            desired_ruleset(c, live)
        live['name'] = 'fleet-review-bot'
        live['rules'][1]['parameters']['required_status_checks'][1]['integration_id'] = 999
        with self.assertRaisesRegex(ValueError, 'refusing to remove codex-review'):
            desired_ruleset(c, live)

    def test_queue_live_authority_rejects_weaker_protection_and_stalling_check(self):
        c = self.installed()
        c['review_bot']['ruleset']['merge_queue'] = True
        live = self.existing(c)
        c['review_bot']['ruleset']['id'] = live['id']
        self.assertTrue(verify_live_ruleset(c, self.client(c, live, merge_flags={}))['verified'])
        mutations = [
            lambda value: value.pop('bypass_actors'),
            lambda value: value.update(bypass_actors=[{'actor_id': 1}]),
            lambda value: value['rules'].pop(),
            lambda value: value['rules'][-1]['parameters'].update(merge_method='REBASE'),
            lambda value: value['rules'][-1]['parameters'].update(grouping_strategy='HEADGREEN'),
            lambda value: value['rules'][1]['parameters'].update(strict_required_status_checks_policy=False),
            lambda value: value['rules'][1]['parameters']['required_status_checks'].append(
                {'context': 'codex-review', 'integration_id': 1007}),
        ]
        for context in ('CI', 'app-approval'):
            for missing in (False, True):
                changed = deepcopy(live)
                checks = changed['rules'][1]['parameters']['required_status_checks']
                if missing:
                    checks[:] = [check for check in checks if check['context'] != context]
                else:
                    next(check for check in checks if check['context'] == context)['integration_id'] = 999
                with self.subTest(context=context, missing=missing), self.assertRaises(ValueError):
                    verify_live_ruleset(c, self.client(c, changed))
        for mutation in mutations:
            changed = deepcopy(live)
            mutation(changed)
            with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                verify_live_ruleset(c, self.client(c, changed))

    def test_queue_workflow_preflight_warns_only_readable_matching_missing_trigger(self):
        c = self.installed()
        c['review_bot']['ruleset']['merge_queue'] = True
        client = self.client(c, None)
        original = client.request
        workflow = 'on: pull_request\njobs:\n  test:\n    name: CI\n    runs-on: ubuntu-latest\n'
        def request(method, path, body=None):
            if '/contents/.github/workflows?' in path:
                return [{'path': '.github/workflows/ci.yml', 'type': 'file'}]
            if '/contents/.github/workflows/ci.yml?' in path:
                return {'encoding': 'base64', 'content': base64.b64encode(workflow.encode()).decode()}
            return original(method, path, body)
        client.request = request
        result = ruleset(c, github=client)
        self.assertEqual(result['blockers'], [])
        self.assertIn('lacks a merge_group trigger', result['warnings'][0])
        for triggers in ('[pull_request, merge_group]', '{pull_request: {}, merge_group: {}}', 'merge_group'):
            workflow = f'on: {triggers}\njobs:\n  CI:\n    runs-on: ubuntu-latest\n'
            self.assertEqual(ruleset(c, github=client)['warnings'], [])
        workflow = 'on: pull_request\njobs:\n  unrelated: {}\n'
        self.assertEqual(ruleset(c, github=client)['warnings'], [])
        def unreadable(method, path, body=None):
            if '/contents/.github/workflows' in path:
                raise APIError(403)
            return original(method, path, body)
        client.request = unreadable
        result = ruleset(c, github=client)
        self.assertEqual(result['warnings'], [])
        self.assertEqual(result['blockers'], [])

    def test_auto_merge_publication_guard_makes_only_live_protection_requests(self):
        self.raw['review_bot']['ruleset']['id'] = 1009
        self.raw['publication'] = {'mode': 'auto_merge', 'review_app': 'project-review'}
        c = self.installed()
        github = self.client(c, self.existing(c), files={})
        with (patch('fleet.review_bot_ruleset.GitHub.owner', return_value=github),
              patch.object(github, 'request', wraps=github.request) as request):
            receipt = publication.guard(c)
        self.assertTrue(receipt['verified'], receipt)
        self.assertEqual(request.call_count, 3)
        self.assertFalse(any('/git/' in call.args[1] for call in request.call_args_list))

    def test_auto_merge_publication_guard_reports_disabled_repository_method(self):
        self.raw['review_bot']['ruleset']['id'] = 1009
        self.raw['publication'] = {'mode': 'auto_merge', 'review_app': 'project-review'}
        c = self.installed()
        github = self.client(c, self.existing(c), merge_flags={'allow_squash_merge': False})
        with patch('fleet.review_bot_ruleset.GitHub.owner', return_value=github):
            receipt = publication.guard(c)
        self.assertFalse(receipt['verified'])
        self.assertRegex(receipt['reason'], r'merge_method=squash.*allow_squash_merge')

    def test_onboarding_rejects_each_missing_or_invalid_trusted_input(self):
        c = self.installed()
        live = self.existing(c)
        document = yaml.safe_load(self.path.read_text())
        document['review_bot']['ruleset']['id'] = live['id']
        self.path.write_text(yaml.safe_dump(document))
        c['review_bot']['ruleset']['id'] = live['id']
        before_publication = document.get('publication')
        invalid = dict(zip(TRUSTED_FILES, ('\ufeff ', 'modelRoles:\n  task: model\n', ' \n', '{}')))
        for path, invalid_text in invalid.items():
            for value, reason in ((None, 'missing'), (invalid_text, 'invalid')):
                with self.subTest(path=path, reason=reason):
                    files = TRUSTED_FILES.copy()
                    if value is None:
                        del files[path]
                    else:
                        files[path] = value
                    github = self.client(c, live, files=files)
                    blocker = f'{path} is {reason} on trusted main'
                    ruleset_plan = ruleset(c, github=github)
                    init_plan = initialize(c, github=github)
                    for plan in (ruleset_plan, init_plan):
                        self.assertEqual(len(plan['blockers']), 1)
                        self.assertIn(blocker, plan['blockers'][0])
                        self.assertIn('land the trusted inputs on main', plan['blockers'][0])
                    with self.assertRaisesRegex(ValueError, 'plan recorded publication blockers'):
                        ruleset(c, apply=True, plan_id=ruleset_plan['plan_id'], github=github)
                    healthy = self.client(c, live)
                    reviewed = initialize(c, github=healthy)
                    with (patch('fleet.review_bot_apps.verify_pin'), patch('fleet.review_bot_apps.app_client'),
                          patch('fleet.review_bot_apps.verify_app'),
                          patch('fleet.review_bot_apps.verify_installation',
                                side_effect=lambda cfg, role, _: cfg['review_bot']['apps'][role]['installation_id'])):
                        blocked_at_plan = initialize(c, apply=True, plan_id=init_plan['plan_id'], github=healthy)
                        blocked_live = initialize(c, apply=True, plan_id=reviewed['plan_id'], github=github)
                    for result in (blocked_at_plan, blocked_live):
                        self.assertIn(blocker, result['blockers'][0])
                        self.assertFalse(result['publication']['applied'])
                    self.assertEqual(yaml.safe_load(self.path.read_text()).get('publication'), before_publication)

    def test_thresholds_use_bot_calibration_fields_and_numeric_ranges(self):
        c = self.installed()
        path = 'bot/verdict-thresholds.json'
        valid = json.loads(TRUSTED_FILES[path])
        for changes in ({'calibratedModel': 'jev-9.9.9'}, {'model': 'jev-١.2.3'},
                        {'priorResolvedMin': -0.1}, {'block': True},
                        {'approveBlockingMax': '0.2'}, {'approveSevereMax': float('nan')},
                        {'block': 1.1}, {'baselineUnchangedMin': 0},
                        {'baselineUnchangedMin': 1}):
            with self.subTest(changes=changes):
                files = {**TRUSTED_FILES, path: json.dumps({**valid, **changes})}
                blockers = ruleset(c, github=self.client(c, None, files=files))['blockers']
                if changes == {'baselineUnchangedMin': 1}:
                    self.assertEqual(blockers, [])
                else:
                    self.assertIn(f'{path} is invalid', blockers[0])

    def test_ruleset_plan_requires_regular_trusted_inputs(self):
        c = self.installed()
        for path in TRUSTED_FILES:
            for mode in ('100644', '100755', '120000', '160000', '040000'):
                with self.subTest(path=path, mode=mode):
                    github = self.client(c, None, modes={path: mode})
                    blockers = ruleset(c, github=github)['blockers']
                    if mode in ('100644', '100755'):
                        self.assertEqual(blockers, [])
                    else:
                        self.assertEqual(len(blockers), 1)
                        self.assertIn(f'{path} is invalid on trusted main', blockers[0])

    def test_removed_trusted_input_during_app_verification_blocks_ruleset_write(self):
        c = self.installed()
        files = TRUSTED_FILES.copy()
        github = self.client(c, None, files=files)
        plan_id = ruleset(c, github=github)['plan_id']
        with (patch('fleet.review_bot_ruleset.verify_pin',
                    side_effect=lambda *_: files.pop('.github/review-policy.md')),
              patch('fleet.review_bot_ruleset.app_client'), patch('fleet.review_bot_ruleset.verify_app'),
              patch('fleet.review_bot_ruleset.verify_installation')):
            with self.assertRaisesRegex(ValueError, 'review-policy.md is missing'):
                ruleset(c, apply=True, plan_id=plan_id, github=github)

    def test_ruleset_apply_checks_trusted_main_at_the_write_boundary(self):
        for drift_before_write in (True, False):
            with self.subTest(drift_before_write=drift_before_write):
                c = self.installed()
                live = self.existing(c)
                base = self.client(c, None)
                writes = []
                moved = False

                class Client:
                    def request(self, method, path, body=None):
                        nonlocal moved
                        if method == 'POST':
                            writes.append(path)
                            moved = True
                            return {'id': live['id']}
                        if path.endswith('/git/ref/heads/main') and moved:
                            ref = trusted_main_request(path)
                            ref['object']['sha'] = 'b' * 40
                            return ref
                        if path.endswith('/git/commits/' + 'b' * 40):
                            raise APIError(404)
                        if path.endswith('/rulesets/1009'):
                            return live
                        response = base.request(method, path, body)
                        if drift_before_write and after_app_verification and '/rulesets?' in path:
                            moved = True
                        return response

                after_app_verification = False
                github = Client()
                plan_id = ruleset(c, github=github)['plan_id']

                def verify_pin(*_):
                    nonlocal after_app_verification
                    after_app_verification = True

                with (patch('fleet.review_bot_ruleset.verify_pin', side_effect=verify_pin),
                      patch('fleet.review_bot_ruleset.app_client'), patch('fleet.review_bot_ruleset.verify_app'),
                      patch('fleet.review_bot_ruleset.verify_installation')):
                    message = 'main changed.*before' if drift_before_write else 'ruleset 1009.*reconcile'
                    with self.assertRaisesRegex(ValueError, message):
                        ruleset(c, apply=True, plan_id=plan_id, github=github)
                self.assertEqual(writes, [] if drift_before_write else ['/repos/owner/project/rulesets'])
                self.assertNotIn('id', yaml.safe_load(self.path.read_text())['review_bot']['ruleset'])

    def test_trusted_config_and_overlay_reject_proven_non_mapping_yaml(self):
        c = self.installed()
        for path, text in (('.omp/unadvised-review.yml', '[]'),
                           ('.omp/config.yml', '|\n  first line\n  more\n')):
            with self.subTest(path=path):
                files = {**TRUSTED_FILES, path: text}
                result = ruleset(c, github=self.client(c, None, files=files))
                self.assertTrue(any(f'{path} is invalid on trusted main' in blocker for blocker in result['blockers']),
                                result['blockers'])

    def test_onboarding_accepts_only_the_bounded_utf8_yaml_subset(self):
        c = self.installed()
        path = '.omp/unadvised-review.yml'
        prefix = b'advisors: off\n#'
        at_limit = prefix + b'a' * (65536 - len(prefix))
        for data, valid in ((at_limit, True), (at_limit + b'a', False),
                            (prefix + b'\xff', False),
                            (b'advisors: &value off', False),
                            (b'advisors: *value', False),
                            (b'advisors: !!str off', False)):
            with self.subTest(valid=valid, sample=data[:25], length=len(data)):
                files = {**TRUSTED_FILES, path: data}
                blockers = ruleset(c, github=self.client(c, None, files=files))['blockers']
                if valid:
                    self.assertEqual(blockers, [])
                else:
                    self.assertTrue(any(f'{path} is invalid on trusted main' in blocker
                                        for blocker in blockers), blockers)

    def test_pre_v025_threshold_pin_ignores_unused_baseline_field(self):
        path = 'bot/verdict-thresholds.json'
        files = {**TRUSTED_FILES, path: json.dumps({
            **json.loads(TRUSTED_FILES[path]), 'baselineUnchangedMin': 0})}
        canonical = 'cswenor/fleet-review-bot'
        old_commit = 'c939afad6640db8fc2f1ed0da35418c859bf37fb'
        for repository, version, commit, blocked in (
                (canonical, 'v0.2.4', old_commit, False),
                (canonical, 'v0.2.3', '87790d2d3573e3b685937e4bdf77966266d69e4a', False),
                (canonical, 'v0.2.4', 'f' * 40, True),
                ('owner/fork', 'v0.2.4', old_commit, True),
                (canonical, 'v0.2.5', '4b9fb164275a5d86c72a19af867530477ef8c727', True)):
            with self.subTest(repository=repository, version=version, commit=commit):
                c = self.installed()
                c['review_bot']['source'].update(repository=repository, version=version, commit=commit)
                result = ruleset(c, github=self.client(c, None, files=files))
                if blocked:
                    self.assertIn(f'{path} is invalid', result['blockers'][0])
                else:
                    self.assertEqual(result['blockers'], [])

    def test_onboarding_rejects_explicitly_uncalibrated_dataset(self):
        self.raw['review_bot']['ruleset']['id'] = 1009
        c = self.installed()
        live = self.existing(c)
        path = 'bot/verdict-thresholds.json'
        starter = {'model': 'jev-1.14.0', 'calibratedModel': 'jev-1.14.0', 'block': 0.5,
                   'approveBlockingMax': 0, 'approveSevereMax': 0, 'priorResolvedMin': 1}
        cases = (
            ('UNCALIBRATED starting example; calibrate per instance before approve mode', True),
            ('Owner-authorized initial jev-1.14.0 stopgap adopted from Fleet calibration '
             '(block=0.5, approveBlockingMax=0.3, approveSevereMax=0.01, priorResolvedMin=0.8, '
             'baselineUnchangedMin=0.7) pending Matters-own PR review history calibration.', False),
            ('TASK-16 real-history sha256:840de5c7337eb231183bad0d61d29278f4ca39cffc6391aa2f233e02126e052b; '
             'jev-1.14.0 533 full requests: clean365approve/1block/14ambiguous; no score-only defects, recall not '
             'validated; prior numeric thresholds retained from TASK-15 Tolkien stopgap. TASK-495 baseline unchanged '
             'calibration, jev-1.14.0 on PR #832 review 684 with the single-clause prompt: F22=0.80, F23=0.77, '
             'handwave negative=0.14; fleet-review-bot v0.2.5 live on 60853bfb: F22=0.71, F23=0.70.', False),
            ('lowercase uncalibrated is prose; NOT_UNCALIBRATED is not the marker', False),
        )
        for dataset, blocked in cases:
            with self.subTest(dataset=dataset):
                files = {**TRUSTED_FILES, path: json.dumps({**starter, 'dataset': dataset})}
                github = self.client(c, live, files=files)
                for plan in (ruleset(c, github=github), initialize(c, github=github)):
                    if blocked:
                        self.assertTrue(any(f'{path} is invalid on trusted main' in b for b in plan['blockers']))
                    else:
                        self.assertEqual(plan['blockers'], [])

    def test_init_creates_only_missing_configured_label_and_does_not_replace_it(self):
        for name, existing in (('hold', None), ('hold', 'hold'), ('hold', 'HOLD'), ('Review Hold', None)):
            with self.subTest(name=name, existing=existing):
                self.raw['publication'] = {'hold_label': name}
                self.raw['review_bot']['ruleset']['id'] = 1009
                c = self.installed()
                labels = {} if existing is None else {'hold': {'name': existing, 'color': '123456'}}
                github = self.client(c, self.existing(c), labels=labels)
                dry = initialize(c, github=github)
                self.assertEqual(dry['publication']['hold_label'], name)
                self.assertEqual(dry['hold_label_action'], 'keep' if existing else 'create')
                self.assertEqual(bool(labels), existing is not None)
                if name != 'hold':
                    self.assertTrue(any("literal 'hold'" in blocker for blocker in dry['publication_blockers']))
                with (patch('fleet.review_bot_apps.verify_pin'), patch('fleet.review_bot_apps.app_client'),
                      patch('fleet.review_bot_apps.verify_app'),
                      patch('fleet.review_bot_apps.verify_installation',
                            side_effect=lambda cfg, role, _: cfg['review_bot']['apps'][role]['installation_id'])):
                    applied = initialize(c, apply=True, plan_id=dry['plan_id'], github=github)
                    c = self.load_fixture(self.path)
                    c['_state'] = str(self.private / 'state')
                    plan_id = initialize(c, github=github)['plan_id']
                    repeated = initialize(c, apply=True, plan_id=plan_id, github=github)
                self.assertEqual(applied['hold_label_action'], 'keep' if existing else 'created')
                self.assertEqual(repeated['hold_label_action'], 'keep')
                self.assertEqual(labels[name.casefold()]['name'], existing or name)
                if existing:
                    self.assertEqual(labels['hold']['color'], '123456')
                persisted = yaml.safe_load(self.path.read_text())['publication']
                self.assertEqual(persisted['hold_label'], name)
                if name == 'hold':
                    self.assertEqual(persisted['mode'], 'auto_merge')
                else:
                    self.assertFalse(applied['publication']['applied'])
                    self.assertEqual(persisted, self.raw['publication'])

    def test_init_dry_run_reports_unknown_label_and_missing_input(self):
        c = self.installed()
        files = TRUSTED_FILES.copy()
        del files['.github/review-policy.md']
        github = self.client(c, None, files=files)
        request = github.request

        def lookup_unavailable(method, path, body=None):
            if method == 'GET' and path.endswith('/labels/hold'):
                raise APIError(503)
            return request(method, path, body)

        with patch.object(github, 'request', side_effect=lookup_unavailable):
            plan = initialize(c, github=github)
        self.assertEqual(plan['hold_label_action'], 'unknown')
        self.assertIn('hold label: unknown (HTTP 503)', plan['bootstrap_blockers'])
        self.assertTrue(any('.github/review-policy.md is missing' in blocker
                            for blocker in plan['publication_blockers']))

    def test_configured_ruleset_status_reports_all_missing_trusted_inputs(self):
        c = self.installed()
        with (patch('fleet.review_bot_status.verify_pin'), patch('fleet.review_bot_status._containers', return_value={}),
              patch('fleet.review_bot_status.health', side_effect=ValueError),
              patch('fleet.review_bot_status.app_client', side_effect=ValueError)):
            result = status(c, github=self.client(c, self.existing(c), files={}))
        self.assertFalse(result['healthy'])
        self.assertEqual([item.split(' is missing')[0] for item in result['blockers'] if 'trusted main' in item],
                         list(TRUSTED_FILES))

    def test_explicit_null_source_does_not_prevent_bootstrap_diagnostics(self):
        live = self.existing(self.installed())
        self.raw['review_bot']['source'] = None
        self.raw['review_bot']['ruleset']['id'] = 1009
        c = self.load()
        c['review_bot']['deployment'] = {'backend': 'compose', 'docker_context': 'fixture',
                                         'health_url': 'https://review.example/health'}
        github = self.client(c, live, files={})
        with (patch('fleet.review_bot_status._containers', return_value={}),
              patch('fleet.review_bot_status.health', return_value=(200, {'ok': True, 'revision': 'a' * 40})),
              patch('fleet.review_bot_status.app_client', side_effect=ValueError)):
            for operation in (ruleset, initialize, status):
                with self.subTest(operation=operation.__name__):
                    result = operation(c, github=github)
                    self.assertTrue(any('pin ' in blocker for blocker in result['blockers']))
                    self.assertTrue(any('.github/review-policy.md is missing' in blocker for blocker in result['blockers']))

    def test_status_refuses_a_nondefault_main_even_when_its_inputs_are_valid(self):
        c = self.installed()
        c['review_bot']['ruleset']['id'] = 1009
        github = self.client(c, self.existing(c))
        request = github.request

        def nondefault_branch(method, path, body=None):
            response = request(method, path, body)
            if path == '/repos/owner/project':
                response['default_branch'] = 'trunk'
            return response

        github.request = nondefault_branch
        with (patch('fleet.review_bot_status.verify_pin'), patch('fleet.review_bot_status._containers', return_value={}),
              patch('fleet.review_bot_status.health', side_effect=ValueError),
              patch('fleet.review_bot_status.app_client', side_effect=ValueError)):
            result = status(c, github=github)
        self.assertIn('The current bot requires the main default branch', result['blockers'])

    def test_status_reports_main_moving_while_reading_trusted_files(self):
        c = self.installed()
        github = self.client(c, self.existing(c))
        request = github.request
        moved = False

        def move_main(method, path, body=None):
            nonlocal moved
            result = request(method, path, body)
            if '/git/blobs/' in path:
                moved = True
            if moved and path.endswith('/git/ref/heads/main'):
                result['object']['sha'] = 'b' * 40
            return result

        github.request = move_main
        with (patch('fleet.review_bot_status.verify_pin'), patch('fleet.review_bot_status._containers', return_value={}),
              patch('fleet.review_bot_status.health', side_effect=ValueError),
              patch('fleet.review_bot_status.app_client', side_effect=ValueError)):
            result = status(c, github=github)
        self.assertIn('Trusted main changed during status; rerun to verify the current inputs', result['blockers'])

    def test_malformed_reviewer_yaml_blocks_ruleset_plan(self):
        c = self.installed()
        path = '.omp/unadvised-review.yml'
        for text in ('advisor: [', 'setting: !!int ""', 'date: !!timestamp ""', 'flag: !!bool invalid',
                     'advisor: null\nadvisor: null\n', 'modelRoles: {review: model-a, review: model-b}'):
            with self.subTest(text=text):
                github = self.client(c, None, files={**TRUSTED_FILES, path: text})
                result = ruleset(c, github=github)
                self.assertTrue(any(f'{path} is invalid on trusted main' in blocker for blocker in result['blockers']),
                                result['blockers'])

    def test_trusted_thresholds_do_not_depend_on_capped_contents_directory(self):
        c = self.installed()
        github = self.client(c, None)
        request = github.request

        def capped_contents(method, path, body=None):
            if '/contents/bot?' in path:
                return [{'name': f'file-{index}', 'type': 'file'} for index in range(1000)]
            return request(method, path, body)

        github.request = capped_contents
        self.assertEqual(ruleset(c, github=github)['blockers'], [])

    def test_owner_protection_edit_during_final_main_check_blocks_overwrite(self):
        self.raw['review_bot']['ruleset']['id'] = 1009
        c = self.installed()
        live = self.existing(c)
        github = self.client(c, live)
        request = github.request
        plan_id = ruleset(c, github=github)['plan_id']
        ref_reads_after_verification = 0
        verified = False

        def verify_pin(*_):
            nonlocal verified
            verified = True

        def concurrent_edit(method, path, body=None):
            nonlocal ref_reads_after_verification
            value = request(method, path, body)
            if verified and path.endswith('/git/ref/heads/main'):
                ref_reads_after_verification += 1
                if ref_reads_after_verification == 2:
                    live['rules'].append({'type': 'required_signatures'})
            return value

        github.request = concurrent_edit
        with (patch('fleet.review_bot_ruleset.verify_pin', side_effect=verify_pin),
              patch('fleet.review_bot_ruleset.app_client'), patch('fleet.review_bot_ruleset.verify_app'),
              patch('fleet.review_bot_ruleset.verify_installation')):
            with self.assertRaisesRegex(ValueError, 'live protection changed'):
                ruleset(c, apply=True, plan_id=plan_id, github=github)


    def test_archived_hold_label_blocks_activation_without_changing_label(self):
        self.raw['review_bot']['ruleset']['id'] = 1009
        c = self.installed()
        archived = {'name': 'HOLD', 'archived_at': '2026-01-01T00:00:00Z'}
        labels = {'hold': archived.copy()}
        github = self.client(c, self.existing(c), labels=labels)
        dry = initialize(c, github=github)
        self.assertEqual(dry['hold_label_action'], 'archived')
        self.assertTrue(any('unarchive' in b for b in dry['publication_blockers']))
        with (patch('fleet.review_bot_apps.verify_pin'), patch('fleet.review_bot_apps.app_client'),
              patch('fleet.review_bot_apps.verify_app'),
              patch('fleet.review_bot_apps.verify_installation',
                    side_effect=lambda cfg, role, _: cfg['review_bot']['apps'][role]['installation_id'])):
            applied = initialize(c, apply=True, plan_id=dry['plan_id'], github=github)
            self.assertFalse(applied['publication']['applied'])
            self.assertEqual(labels, {'hold': archived})
            del labels['hold']['archived_at']
            applied = initialize(c, apply=True, plan_id=dry['plan_id'], github=github)
        self.assertFalse(applied['publication']['applied'])
        self.assertEqual(applied['hold_label_action'], 'keep')
        self.assertTrue(any('unarchive' in b for b in applied['blockers']))
        self.assertEqual(labels, {'hold': {'name': 'HOLD'}})
        self.assertNotEqual(yaml.safe_load(self.path.read_text()).get('publication', {}).get('mode'), 'auto_merge')

    def test_init_rechecks_hold_label_before_publication_activation(self):
        self.raw['review_bot']['ruleset']['id'] = 1009
        c = self.installed()
        for removed in (True, False):
            with self.subTest(removed=removed):
                labels = {'hold': {'name': 'hold'}}
                github = self.client(c, self.existing(c), labels=labels)
                plan_id = initialize(c, github=github)['plan_id']

                def verify(*_):
                    if removed:
                        labels.clear()
                    else:
                        labels['hold']['archived_at'] = '2026-01-01T00:00:00Z'
                    return {'verified': True}

                with (patch('fleet.review_bot_apps.verify_pin'), patch('fleet.review_bot_apps.app_client'),
                      patch('fleet.review_bot_apps.verify_app'), patch('fleet.review_bot_apps.verify_installation',
                            side_effect=lambda cfg, role, _: cfg['review_bot']['apps'][role]['installation_id']),
                      patch('fleet.review_bot_ruleset.verify_live_ruleset', side_effect=verify)):
                    plan = initialize(c, apply=True, plan_id=plan_id, github=github)
                self.assertEqual(plan['hold_label_action'], 'missing' if removed else 'archived')
                self.assertFalse(plan['publication']['applied'])
                self.assertTrue(any('hold label' in b for b in plan['blockers']))
                self.assertEqual('hold' in labels, not removed)
                self.assertNotEqual(yaml.safe_load(self.path.read_text()).get('publication', {}).get('mode'),
                                    'auto_merge')

    def test_empty_yaml_review_role_cannot_borrow_its_siblings_value(self):
        c = self.installed()
        path = '.omp/config.yml'
        github = self.client(c, None, files={
            **TRUSTED_FILES, path: 'modelRoles:\n  review:\n  task: provider/model\n'})
        self.assertTrue(any(f'{path} is invalid on trusted main' in b
                            for b in ruleset(c, github=github)['blockers']))

    def test_apply_refuses_default_branch_change_during_app_verification(self):
        c = self.installed()
        github = self.client(c, None)
        request = github.request
        plan_id = ruleset(c, github=github)['plan_id']
        default = 'main'

        def verify_pin(*_):
            nonlocal default
            default = 'trunk'

        def current_repository(method, path, body=None):
            value = request(method, path, body)
            if path == '/repos/owner/project':
                value['default_branch'] = default
            return value

        github.request = current_repository
        with (patch('fleet.review_bot_ruleset.verify_pin', side_effect=verify_pin),
              patch('fleet.review_bot_ruleset.app_client'), patch('fleet.review_bot_ruleset.verify_app'),
              patch('fleet.review_bot_ruleset.verify_installation')):
            with self.assertRaisesRegex(ValueError, 'default branch changed'):
                ruleset(c, apply=True, plan_id=plan_id, github=github)

    def test_apply_requires_fresh_plan_after_pin_change(self):
        c = self.installed()
        plan_id = ruleset(c, github=self.client(c, None))['plan_id']
        self.raw['review_bot']['source']['commit'] = 'f' * 40
        c = self.load()
        with patch('fleet.review_bot_ruleset.verify_pin', side_effect=AssertionError('stale plan was admitted')):
            with self.assertRaisesRegex(ValueError, 'review its current diff'):
                ruleset(c, apply=True, plan_id=plan_id, github=self.client(c, None))

    def test_apply_requires_fresh_plan_for_replacement_repository(self):
        c = self.installed()
        github = self.client(c, None)
        request = github.request
        plan_id = ruleset(c, github=github)['plan_id']

        def replacement(method, path, body=None):
            result = request(method, path, body)
            if path == '/repos/owner/project':
                result['id'] = 46
            return result

        github.request = replacement
        with patch('fleet.review_bot_ruleset.verify_pin', side_effect=AssertionError('stale plan was admitted')):
            with self.assertRaisesRegex(ValueError, 'review its current diff'):
                ruleset(c, apply=True, plan_id=plan_id, github=github)

    def test_init_rejects_default_branch_change_during_input_verification(self):
        self.raw['review_bot']['ruleset']['id'] = 1009
        c = self.installed()
        github = self.client(c, self.existing(c))
        plan_id = initialize(c, github=github)['plan_id']
        request = github.request
        default = 'main'

        def change_during_verification(method, path, body=None):
            nonlocal default
            result = request(method, path, body)
            if path == '/repos/owner/project':
                result['default_branch'] = default
            elif '/git/blobs/' in path:
                default = 'trunk'
            return result

        github.request = change_during_verification
        with (patch('fleet.review_bot_apps.verify_pin'), patch('fleet.review_bot_apps.app_client'),
              patch('fleet.review_bot_apps.verify_app'), patch('fleet.review_bot_apps.verify_installation',
                    side_effect=lambda cfg, role, _: cfg['review_bot']['apps'][role]['installation_id'])):
            plan = initialize(c, apply=True, plan_id=plan_id, github=github)
        self.assertFalse(plan['publication']['applied'])
        self.assertIn('main default branch', plan['blockers'][0])

if __name__ == '__main__':
    unittest.main()
