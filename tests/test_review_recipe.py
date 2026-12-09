import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SKILL = Path('.omp/skills/fleet')
RUNBOOK = SKILL / 'references/review-and-publication.md'
REPO = 'github.com/example/project'


class ReviewRecipeTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.scratch = Path(scratch.name)
        self.consumer = self.scratch / 'consumer'
        self.consumer.mkdir()
        self.output = self.scratch / 'reviews'
        self.output.mkdir()
        bin_dir = self.scratch / 'bin'
        bin_dir.mkdir()
        self.env = {
            'PATH': f'{bin_dir}{os.pathsep}{os.environ["PATH"]}',
            'HOME': scratch.name,
            'TMPDIR': str(self.output),
            'FIXTURE': scratch.name,
            'GIT_CONFIG_NOSYSTEM': '1',
            'GIT_AUTHOR_NAME': 'Review fixture',
            'GIT_AUTHOR_EMAIL': 'fixture@example.com',
            'GIT_COMMITTER_NAME': 'Review fixture',
            'GIT_COMMITTER_EMAIL': 'fixture@example.com',
            'GIT_SSH_VARIANT': 'ssh',
            'GIT_SSH_COMMAND': 'fixture-ssh',
        }
        scripts = {
            'fixture-ssh': '''port=22
while [ "$#" -gt 2 ]; do
    case "$1 $2" in
        '-o SendEnv=GIT_PROTOCOL') ;;
        '-p 22') ;;
        '-p 443') port=443 ;;
        *) exit 90 ;;
    esac
    shift 2
done
case "$port:$1:$2" in
    "22:git@github.com:git-upload-pack 'example/project.git'") ;;
    "22:git@github.com:git-upload-pack '/example/project.git'") ;;
    "443:git@ssh.github.com:git-upload-pack '/example/project.git'") ;;
    *) exit 90 ;;
esac
exec git upload-pack "$FIXTURE/origin.git"''',
            'gh': f'''[ "$*" = 'pr view 42 --repo {REPO} --json url,id,baseRefName,headRefOid' ] || exit 91
[ "${{GH_REPO:-}}" != other/project ] || exit 92
if [ -n "${{FIXTURE_TARGET_ADVANCE:-}}" ]; then
    git --git-dir="$FIXTURE/origin.git" update-ref refs/heads/main "$FIXTURE_TARGET_ADVANCE" || exit
fi
cat "$FIXTURE/pr.json" || exit
exit "${{FIXTURE_GH_EXIT:-0}}"''',
            'omp': '''[ -f target-policy.md ] && [ -f review.yml ] && [ -f diff.patch ] &&
[ -f tree/change.txt ] && [ ! -e tree/docs/MAIN.md ] &&
printf 'reviewer reached with consumer inputs\\n' ''',
        }
        for name, body in scripts.items():
            script = bin_dir / name
            script.write_text(f'#!/bin/sh\n{body}\n')
            script.chmod(0o755)

        shutil.copytree(ROOT / SKILL, self.consumer / SKILL)
        shutil.copyfile(ROOT / '.omp/unadvised-review.yml', self.consumer / '.omp/unadvised-review.yml')
        self.git('init', '-q', '-b', 'main')
        self.git('add', '.omp')
        self.git('commit', '-qm', 'Vendored skill and overlay')
        self.target = self.git('rev-parse', 'HEAD')
        self.git('branch', 'other-base')
        self.git('clone', '--quiet', '--bare', '.', str(self.scratch / 'origin.git'))
        self.git('remote', 'add', 'origin', 'git@github.com:example/project.git')
        (self.consumer / 'change.txt').write_text('consumer change\n')
        self.git('add', 'change.txt')
        self.git('commit', '-qm', 'PR head')
        self.head = self.git('rev-parse', 'HEAD')
        self.pr()

    def run_in_consumer(self, *args, **env):
        return subprocess.run(args, cwd=self.consumer, env={**self.env, **env},
                              capture_output=True, text=True, timeout=10)

    def git(self, *args):
        result = self.run_in_consumer('git', *args)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def pr(self, *, repo=REPO, target='main', head=None, pr_id='reviewed-pr-id'):
        (self.scratch / 'pr.json').write_text(json.dumps({
            'url': f'https://{repo}/pull/42', 'baseRefName': target,
            'headRefOid': head or self.head, 'id': pr_id,
        }))

    def run_recipe(self, *, nested=False, runbook=RUNBOOK, **env):
        runbook = self.git('--no-replace-objects', 'show', f'{self.target}:{runbook}')
        recipe = runbook.split('```sh\n', 1)[1].split('\n```', 1)[0]
        if nested:
            recipe = 'cd .omp || exit 1\n' + recipe
        return self.run_in_consumer('bash', '-c', recipe, PR_NUMBER='42',
                                    REVIEW_RECIPE_COMMIT=self.target, **env)

    def recheck(self, **env):
        review_dir, = self.output.iterdir()
        return self.run_in_consumer('bash', str(review_dir / 'binding.sh'),
                                    'recheck', str(review_dir), **env)

    def assert_refuses(self, result, detail):
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f'Review withheld: {detail}', result.stderr)
        self.assertNotIn('reviewer reached', result.stdout)

    def assert_review_started(self, result):
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('reviewer reached with consumer inputs', result.stdout)

    def test_explicit_repository_pins_and_rechecks_in_consumer(self):
        self.assert_review_started(self.run_recipe(GH_REPO='example/project', GH_HOST='other.example'))
        result = self.recheck()
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_conflicting_environment_repository_refuses(self):
        self.assert_refuses(self.run_recipe(GH_REPO='other/project'), 'GH_REPO disagrees with origin')

    def test_resolved_repository_mismatch_refuses_even_at_same_head(self):
        self.pr(repo='github.com/other/project')
        self.assert_refuses(self.run_recipe(), 'cannot verify PR and repository identity')

    def test_retarget_refuses_even_at_same_target_commit(self):
        self.assert_review_started(self.run_recipe())
        self.pr(target='other-base')
        self.assert_refuses(self.recheck(), 'PR identity, base branch or head changed')

    def test_target_advance_refuses_even_at_same_pr_head(self):
        self.assert_review_started(self.run_recipe())
        advance = self.git('commit-tree', f'{self.target}^{{tree}}', '-p', self.target, '-m', 'Base advance')
        self.git('push', '--quiet', str(self.scratch / 'origin.git'), f'{advance}:refs/heads/main')
        self.assert_refuses(self.recheck(), 'reviewed target commit moved')

    def test_origin_change_refuses_on_recheck(self):
        self.assert_review_started(self.run_recipe())
        self.git('remote', 'set-url', 'origin', 'https://github.com/other/project.git')
        self.assert_refuses(self.recheck(), 'origin repository changed')

    def test_api_error_cannot_revalidate_even_with_matching_json(self):
        self.assert_review_started(self.run_recipe())
        self.assert_refuses(self.recheck(FIXTURE_GH_EXIT='93'), 'cannot verify PR and repository identity')

    def test_target_advance_during_pr_lookup_refuses(self):
        self.assert_review_started(self.run_recipe())
        advance = self.git('commit-tree', f'{self.target}^{{tree}}', '-p', self.target, '-m', 'Base advance')
        self.git('push', '--quiet', str(self.scratch / 'origin.git'), f'{advance}:refs/heads/advance')
        self.assert_refuses(self.recheck(FIXTURE_TARGET_ADVANCE=advance), 'reviewed target commit moved')

    def test_stale_recipe_refuses_from_subdirectory(self):
        runbook = self.consumer / RUNBOOK
        runbook.write_text(runbook.read_text() + '\nChanged on target.\n')
        self.git('commit', '-qam', 'Update target recipe')
        self.git('push', '--quiet', str(self.scratch / 'origin.git'), 'HEAD:refs/heads/main')
        self.git('switch', '-q', '--detach', self.head)
        result = self.run_recipe(nested=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Target review recipe changed', result.stderr)

    def test_unrelated_branch_with_same_ref_suffix_does_not_block_recheck(self):
        self.assert_review_started(self.run_recipe())
        self.git('push', '--quiet', str(self.scratch / 'origin.git'),
                 'HEAD:refs/heads/archive/refs/heads/main')
        result = self.recheck()
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_documented_ssh_over_443_origin(self):
        self.git('remote', 'set-url', 'origin', 'ssh://git@ssh.github.com:443/example/project.git')
        self.assert_review_started(self.run_recipe())
        result = self.recheck()
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_explicit_ssh_default_port(self):
        self.git('remote', 'set-url', 'origin', 'ssh://git@github.com:22/example/project.git')
        self.assert_review_started(self.run_recipe())
        result = self.recheck()
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_git_url_rewrite_refuses(self):
        self.git('config', 'url.git@github.com:other/project.git.insteadOf', 'git@github.com:example/project.git')
        self.assert_refuses(self.run_recipe(), 'origin changed or uses a URL rewrite')

    def test_missing_target_does_not_fall_back_to_suffix_match(self):
        remote = str(self.scratch / 'origin.git')
        self.git('push', '--quiet', remote, 'HEAD:refs/heads/refs/heads/main')
        self.git('--git-dir', remote, 'update-ref', '-d', 'refs/heads/main')
        self.assert_refuses(self.run_recipe(), 'cannot verify exact target ref')

    def test_replacement_pr_with_same_number_base_and_head_refuses(self):
        self.assert_review_started(self.run_recipe())
        self.pr(pr_id='replacement-pr-id')
        self.assert_refuses(self.recheck(), 'PR identity, base branch or head changed')

    def test_unbound_helper_never_executes(self):
        helper = self.consumer / SKILL / 'references/review-binding.sh'
        marker = self.scratch / 'helper-ran'
        helper.write_text('touch "$FIXTURE/helper-ran"\nexit 1\n')
        self.git('commit', '-qam', 'Replace helper without changing the recipe')
        self.target = self.git('rev-parse', 'HEAD')
        result = self.run_recipe()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Review helper does not match the extracted recipe', result.stderr)
        self.assertFalse(marker.exists())

    def test_fleet_recipe_with_matching_helper(self):
        fleet_runbook = Path('docs/main/independent-review.md')
        (self.consumer / fleet_runbook.parent).mkdir(parents=True)
        shutil.copyfile(ROOT / fleet_runbook, self.consumer / fleet_runbook)
        self.git('add', str(fleet_runbook))
        self.git('commit', '-qm', 'Add Fleet recipe')
        self.head = self.target = self.git('rev-parse', 'HEAD')
        self.git('push', '--quiet', str(self.scratch / 'origin.git'), 'HEAD:refs/heads/main')
        self.pr()
        self.assert_review_started(self.run_recipe(runbook=fleet_runbook))
