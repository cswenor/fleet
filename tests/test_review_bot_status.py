from datetime import datetime, timezone
from http.client import IncompleteRead
import json
import unittest
from unittest.mock import Mock, call, patch

from fleet.review_bot_api import APIError
from fleet.review_bot_status import _containers, _deliveries, status


class StatusTests(unittest.TestCase):
    def config(self):
        return {'root': '/checkout', 'repo': 'example/project', 'review_bot': {
            'source': {'repository': 'example/review-bot', 'version': 'v1.0.0', 'commit': 'a' * 40,
                       'image': 'ghcr.io/example/review-bot@sha256:' + 'b' * 64},
            'apps': {'review': {'name': 'project-review', 'slug': 'project-review', 'id': 1,
                                'installation_id': 11, 'env_file': '/private/review.env'},
                     'builder': {'name': 'project-builder', 'slug': 'project-builder', 'id': 2,
                                 'installation_id': 12, 'env_file': '/private/builder.env'}},
            'deployment': {'backend': 'compose', 'docker_context': 'owned-context',
                           'health_url': 'https://review.example/health'},
            'webhook_url': 'https://review.example/github'}}

    def daemon(self, *, revision=None, image=None, duplicate=False, missing=False, state='running', health='healthy'):
        c = self.config()
        services = ['control', 'runner', 'broker', 'gateway']
        if missing:
            services.pop()
        if duplicate:
            services.append('control')
        ids = {str(index + 1) * 12: role for index, role in enumerate(services)}
        def request(context, args, **kwargs):
            if args[:2] == ['container', 'ls']:
                return '\n'.join(ids)
            if args[:2] == ['container', 'inspect']:
                return ' '.join(json.dumps(value) for value in
                                (ids[args[-1]], 'sha256:' + 'c' * 64, state,
                                 c['review_bot']['source']['image'], health))
            return json.dumps({'digests': [image or c['review_bot']['source']['image']],
                               'revision': revision or 'a' * 40})
        return request

    def test_observed_digest_and_revision_both_must_match(self):
        c = self.config()
        for options, expected in (({}, True), ({'revision': 'd' * 40}, False),
                                  ({'image': 'ghcr.io/example/review-bot@sha256:' + 'e' * 64}, False),
                                  ({'duplicate': True}, False), ({'missing': True}, False),
                                  ({'state': 'exited'}, False), ({'health': 'starting'}, False),
                                  ({'health': 'unhealthy'}, False), ({'health': None}, False)):
            with self.subTest(options=options), patch('fleet.review_bot_status.docker', self.daemon(**options)):
                observed = _containers(c)
            self.assertEqual(all(item['healthy'] for item in observed.values()), expected)
        with patch('fleet.review_bot_status.docker', self.daemon(revision='d' * 40)):
            observed = _containers(c)
        self.assertEqual(observed['runner']['instances'][0]['revision'], 'd' * 40)
        self.assertEqual(observed['runner']['instances'][0]['digests'], [c['review_bot']['source']['image']])

    def test_delivery_metadata_never_exposes_payload_or_free_text(self):
        class Client:
            def request(self, method, path):
                if method != 'GET' or path != '/app/hook/deliveries?per_page=10':
                    raise AssertionError('payload endpoint is forbidden')
                return [{'id': 1, 'event': 'pull_request', 'status_code': 200,
                         'delivered_at': '2026-11-12T00:00:00Z', 'request': {'payload': 'secret'},
                         'response': {'body': 'secret'}, 'status': 'secret', 'duration': 'secret'}]
        result = _deliveries(Client())
        self.assertEqual(result[0]['id'], 1)
        self.assertNotIn('secret', json.dumps(result))
        self.assertEqual(result[0]['event'], 'pull_request')

    def test_unknown_runtime_never_inferred_from_configured_pin(self):
        with patch('fleet.review_bot_status.verify_pin'), \
                patch('fleet.review_bot_status.GitHub.owner', side_effect=ValueError), \
                patch('fleet.review_bot_status.docker', side_effect=ValueError('secret daemon failure')), \
                patch('fleet.review_bot_status.health', side_effect=ValueError('secret health failure')), \
                patch('fleet.review_bot_status.app_client', side_effect=ValueError('secret credential failure')):
            result = status(self.config())
        self.assertFalse(result['healthy'])
        self.assertIsNone(result['containers'])
        self.assertIsNone(result['health'])
        self.assertNotIn('secret', json.dumps(result))
        self.assertFalse(result['installations']['review']['verified'])

    def test_explicit_null_pin_reports_observed_unverified_containers(self):
        c = self.config()
        c['review_bot']['source'] = None
        with (patch('fleet.review_bot_status.docker', self.daemon()),
              patch('fleet.review_bot_status.health', side_effect=ValueError),
              patch('fleet.review_bot_status.app_client', side_effect=ValueError),
              patch('fleet.review_bot_status.GitHub.owner', side_effect=ValueError)):
            result = status(c)
        self.assertIn('immutable release pin is missing, unverifiable or mismatched', result['blockers'])
        self.assertFalse(result['healthy'])
        runner = result['containers']['runner']['instances'][0]
        self.assertTrue(runner['running'])
        self.assertFalse(runner['digest_matches_pin'])

    def test_healthy_requires_live_all_service_and_advisory_health_evidence(self):
        c = self.config()
        class Client:
            def request(self, method, path):
                if path.startswith('/repos/'):
                    return {'id': 45, 'full_name': 'example/project'}
                return [{'id': 1, 'repository_id': 45, 'installation_id': 11,
                         'status_code': 200, 'delivered_at': '2026-11-12T18:00:00Z'}]
        valid = {'ok': True, 'revision': 'a' * 40, 'mode': 'advisory', 'mode_degraded': None,
                 'mergeLaneEnabled': False, 'runner': 'up', 'gateway': 'up'}
        cases = [('advisory', 200, valid, True), ('approve', 200, {**valid, 'mode': 'approve'}, True),
                 ('approve', 503, {**valid, 'ok': False, 'mode_degraded': 'approve→advisory'}, False),
                 ('advisory', 503, {**valid, 'ok': False}, False),
                 ('advisory', 200, {**valid, 'revision': 'f' * 40}, False),
                 ('advisory', 200, {**valid, 'mode': 'approve'}, False),
                 ('advisory', 200, {**valid, 'mergeLaneEnabled': True}, False),
                 ('advisory', 200, {key: value for key, value in valid.items() if key != 'mode_degraded'}, False),
                 ('advisory', 200, {key: value for key, value in valid.items() if key != 'runner'}, False)]
        for requested, code, value, healthy in cases:
            c['review_bot']['deployment']['mode'] = requested
            with self.subTest(value=value, requested=requested), \
                    patch('fleet.review_bot_status.verify_pin'), \
                    patch('fleet.review_bot_status.GitHub.owner', return_value=Client()), \
                    patch('fleet.review_bot_status.docker', self.daemon()), \
                    patch('fleet.review_bot_status.health', return_value=(code, value)), \
                    patch('fleet.review_bot_status.app_client', return_value=Client()), \
                    patch('fleet.review_bot_status.verify_app'), \
                    patch('fleet.review_bot_status.verify_installation', return_value=11):
                result = status(c)
            self.assertEqual(result['healthy'], healthy)
            self.assertEqual(result['health']['requested_mode'], requested)
            self.assertEqual(result['health']['mode'], value['mode'])
            self.assertEqual(result['health']['mode_mismatch'], requested != value['mode'])
            self.assertEqual(result['health']['mode_degraded'], value.get('mode_degraded', 'unknown'))

    def test_healthy_requires_latest_success_for_verified_repository_and_installation(self):
        c = self.config()
        good = {'id': 1, 'repository_id': 45, 'installation_id': 11,
                'status_code': 200, 'delivered_at': '2026-11-12T18:00:00Z'}
        cases = [([good], True), ([], False), ([{**good, 'status_code': 500}], False),
                 ([{**good, 'repository_id': 46}], False),
                 ([{**good, 'installation_id': 12}], False),
                 ([{**good, 'delivered_at': None}], False),
                 ([{**good, 'status_code': 500}, {**good, 'id': 2,
                     'delivered_at': '2026-11-12T18:01:00Z'}], True),
                 ([good, {**good, 'id': 2, 'status_code': 500,
                     'delivered_at': '2026-11-12T18:01:00Z'}], False)]
        valid = {'ok': True, 'revision': 'a' * 40, 'mode': 'advisory', 'mode_degraded': None,
                 'mergeLaneEnabled': False, 'runner': 'up', 'gateway': 'up'}
        class Owner:
            def request(self, method, path):
                return {'id': 45, 'full_name': 'example/project'}
        for rows, expected in cases:
            with self.subTest(rows=rows), patch('fleet.review_bot_status.verify_pin'), \
                    patch('fleet.review_bot_status.GitHub.owner', return_value=Owner()), \
                    patch('fleet.review_bot_status.docker', self.daemon()), \
                    patch('fleet.review_bot_status.health', return_value=(200, valid)), \
                    patch('fleet.review_bot_status.app_client'), \
                    patch('fleet.review_bot_status.verify_app'), \
                    patch('fleet.review_bot_status.verify_installation', return_value=11), \
                    patch('fleet.review_bot_status._deliveries', return_value=rows):
                result = status(c)
            self.assertEqual(result['healthy'], expected)

    def test_healthy_status_requires_repository_identity_and_default_to_hold(self):
        c = self.config()
        c['review_bot']['ruleset'] = {'id': 1009}
        valid = {'ok': True, 'revision': 'a' * 40, 'mode': 'advisory', 'mode_degraded': None,
                 'mergeLaneEnabled': False, 'runner': 'up', 'gateway': 'up'}
        delivered = [{'id': 1, 'repository_id': 45, 'installation_id': 11,
                      'status_code': 200, 'delivered_at': '2026-11-12T18:00:00Z'}]
        original = {'id': 45, 'full_name': 'example/project', 'default_branch': 'main'}

        for change in ({}, {'default_branch': 'trunk'}, {'id': 46}):
            with self.subTest(change=change):
                reads = iter((original, {**original, **change}))

                class Owner:
                    def request(self, method, path):
                        if path.endswith('/git/ref/heads/main'):
                            return {'ref': 'refs/heads/main', 'object': {'type': 'commit', 'sha': 'a' * 40}}
                        if path.endswith('/labels/hold'):
                            return {'name': 'hold'}
                        return next(reads)

                with (patch('fleet.review_bot_status.verify_pin'), patch('fleet.review_bot_status.docker', self.daemon()),
                      patch('fleet.review_bot_status.inspect_trusted_inputs', return_value=('a' * 40, [])),
                      patch('fleet.review_bot_status.health', return_value=(200, valid)),
                      patch('fleet.review_bot_status.app_client'), patch('fleet.review_bot_status.verify_app'),
                      patch('fleet.review_bot_status.verify_installation', return_value=11),
                      patch('fleet.review_bot_status._deliveries', return_value=delivered)):
                    result = status(c, github=Owner())
                self.assertEqual(result['healthy'], not change)

    def test_configured_hold_label_status_distinguishes_missing_from_unknown(self):
        c = self.config()
        c['publication'] = {'hold_label': 'do not merge'}
        valid = {'ok': True, 'revision': 'a' * 40, 'mode': 'advisory', 'mode_degraded': None,
                 'mergeLaneEnabled': False, 'runner': 'up', 'gateway': 'up'}
        delivered = [{'id': 1, 'repository_id': 45, 'installation_id': 11,
                      'status_code': 200, 'delivered_at': '2026-11-12T18:00:00Z'}]

        repository = {'id': 45, 'full_name': 'example/project'}
        target = {'id': 'R_example', 'nameWithOwner': 'Example/Project', 'label': None}
        absent = {'data': {'repository': target}}
        for label, graphql, state in (
            ({'name': 'Do Not Merge'}, None, 'present'),
            ({'name': 'Do Not Merge', 'archived_at': '2026-11-11T00:00:00Z'}, None, 'archived'),
            (APIError(503), None, 'unknown'),
            (IncompleteRead(b'partial'), None, 'unknown'),
            (APIError(404), absent, 'missing'),
            (APIError(404), APIError(403), 'unknown'),
            (APIError(404), IncompleteRead(b'partial'), 'unknown'),
            (APIError(404), {**absent, 'errors': [{'message': 'denied'}]}, 'unknown'),
            (APIError(404), {'data': {'repository': None}}, 'unknown'),
            (APIError(404), {'data': {'repository': {'id': 'R_example', 'nameWithOwner': 'example/project'}}}, 'unknown'),
            (APIError(404), {'data': {'repository': {**target, 'nameWithOwner': 'example/other'}}}, 'unknown'),
            (APIError(404), {'data': {'repository': {**target, 'label': {'name': 'Do Not Merge'}}}}, 'unknown'),
        ):
            with self.subTest(state=state, label=label, graphql=graphql):
                owner = Mock()
                owner.request.side_effect = [repository, label] + ([graphql] if graphql is not None else [])
                with (patch('fleet.review_bot_status.verify_pin'), patch('fleet.review_bot_status.docker', self.daemon()),
                      patch('fleet.review_bot_status.health', return_value=(200, valid)),
                      patch('fleet.review_bot_status.app_client'), patch('fleet.review_bot_status.verify_app'),
                      patch('fleet.review_bot_status.verify_installation', return_value=11),
                      patch('fleet.review_bot_status._deliveries', return_value=delivered)):
                    result = status(c, github=owner)
                label_status = result['hold_label']
                self.assertEqual(label_status['name'], 'do not merge')
                self.assertEqual(label_status['state'], state)
                self.assertEqual(datetime.fromisoformat(label_status['observed_at']).tzinfo, timezone.utc)
                blockers = ([f"configured hold label 'do not merge' is {state}"]
                            if state in ('missing', 'archived') else [])
                self.assertEqual(result['healthy'], not blockers)
                self.assertEqual(result['blockers'], blockers)
                reads = owner.request.call_args_list
                self.assertEqual(reads[:2], [
                    call('GET', '/repos/example/project'),
                    call('GET', '/repos/example/project/labels/do%20not%20merge'),
                ])
                self.assertEqual(len(reads), 2 if graphql is None else 3)
                if graphql is not None:
                    method, path, body = reads[-1].args
                    self.assertEqual((method, path), ('POST', '/graphql'))
                    self.assertEqual(body['variables'], {'owner': 'example', 'repo': 'project', 'label': 'do not merge'})

    def test_missing_hold_label_is_reported_without_app_or_delivery_evidence(self):
        c = self.config()
        owner = Mock()
        owner.request.side_effect = [
            APIError(404),
            {'data': {'repository': {'id': 'R_example', 'nameWithOwner': 'example/project', 'label': None}}},
        ]
        with (patch('fleet.review_bot_status.verify_pin'), patch('fleet.review_bot_status._containers', side_effect=ValueError),
              patch('fleet.review_bot_status.health', side_effect=ValueError),
              patch('fleet.review_bot_status.app_client', side_effect=ValueError)):
            result = status(c, github=owner)
        self.assertEqual(result['hold_label']['state'], 'missing')
        self.assertIn("configured hold label 'hold' is missing", result['blockers'])

    def test_unconfigured_status_has_no_external_effects(self):
        with patch('fleet.review_bot_status.docker', side_effect=AssertionError('Docker access')):
            result = status({'root': '/checkout', 'repo': 'example/project'})
        self.assertFalse(result['healthy'])
