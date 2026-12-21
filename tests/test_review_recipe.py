import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest


PORTABLE_RECIPE = Path('.omp/skills/fleet/references/review-and-publication.md')
MANUAL_RECIPE = Path('docs/main/independent-review.md')
ATTR_HELPER = PORTABLE_RECIPE.with_name('review-attr-source.sh')
MANUAL_MERGE = PORTABLE_RECIPE.with_name('manual-publication.md')
FLEET_MERGE = Path('docs/main/auto-merge.md')
FLEET_ROOT = Path(__file__).resolve().parents[1]
SYNC_VERIFIER = MANUAL_MERGE.with_name('verify-review-sync.py')


class ReviewSyncTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.repo = Path(scratch.name)
        self.env = {
            **os.environ, 'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': os.devnull,
            'GIT_AUTHOR_NAME': 'Review Test', 'GIT_COMMITTER_NAME': 'Review Test',
            'GIT_AUTHOR_EMAIL': 'test@example.com', 'GIT_COMMITTER_EMAIL': 'test@example.com',
        }
        self.git('init', '-q', '-b', 'main')
        (self.repo / SYNC_VERIFIER.parent).mkdir(parents=True)
        shutil.copyfile(FLEET_ROOT / SYNC_VERIFIER, self.repo / SYNC_VERIFIER)
        self.t1 = self.commit_files({'app.py': 'old\n', 'docs/guide.md': 'old\n'})
        self.git('switch', '-qc', 'change')
        self.h1 = self.commit_files({'app.py': 'reviewed\n'})
        self.git('switch', '-q', 'main')

    def git(self, *args, input=None):
        return subprocess.check_output(['git', *args], cwd=self.repo, env=self.env, input=input,
                                       stderr=subprocess.PIPE, text=True).strip()

    def commit_files(self, files):
        for name, content in files.items():
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
        self.git('add', '.')
        self.git('commit', '-qm', 'change')
        return self.git('rev-parse', 'HEAD')

    def merge_target(self, *args):
        self.git('switch', '-q', 'change')
        self.git('merge', '--no-edit', *args, 'main')
        return self.git('rev-parse', 'HEAD')

    def verify(self, t2, h2, *args):
        return subprocess.run(
            [sys.executable, '-I', str(SYNC_VERIFIER), self.h1, self.t1, h2, t2, *args],
            cwd=self.repo, env=self.env, capture_output=True, text=True,
        )

    def assert_refused(self, result, reason):
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, '')
        self.assertIn(reason, result.stderr)

    def test_docs_only_merge_and_custom_policy_path(self):
        t2 = self.commit_files({'docs/guide.md': 'expanded\n', 'README.md': 'new\n'})
        h2 = self.merge_target()
        result = self.verify(t2, h2)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {
            'reviewed_head': self.h1, 'reviewed_target': self.t1,
            'final_head': h2, 'final_target': t2, 'target_docs': ['README.md', 'docs/guide.md'],
        })
        self.assert_refused(self.verify(t2, h2, '--policy-path', 'docs'), 'docs/guide.md')

    def test_refuses_protected_paths_even_when_pr_delta_is_unchanged(self):
        for path in ('.github/review.md', '.omp/notes.md', 'docs/AGENTS.md', 'docs/fleet/notes.md',
                     'docs/review-rules.md', 'docs/policy.md', 'tests/data.md', 'docs/example.py',
                     'docs/config.md', '.github/workflows/ci.yml', 'docs/main/notes.md'):
            with self.subTest(path=path):
                self.git('switch', '-qC', 'main', self.t1)
                self.git('branch', '-f', 'change', self.h1)
                t2 = self.commit_files({path: 'not eligible\n'})
                h2 = self.merge_target()
                self.assert_refused(self.verify(t2, h2, '--policy-path', 'docs/main'), path)

    def test_refuses_reverted_code_on_target(self):
        self.commit_files({'app.py': 'unreviewed\n'})
        t2 = self.commit_files({'app.py': 'old\n', 'docs/guide.md': 'expanded\n'})
        h2 = self.merge_target()
        self.assert_refused(self.verify(t2, h2), 'app.py')

    def test_refuses_code_revert_hidden_on_a_target_merges_second_parent(self):
        older_main = self.t1
        self.t1 = self.commit_files({'app.py': 'new target code\n'})
        self.git('switch', '-qC', 'change', self.t1)
        self.h1 = self.commit_files({'feature.py': 'reviewed\n'})

        self.git('switch', '-qc', 'docs-side', older_main)
        self.commit_files({'docs/guide.md': 'expanded\n'})
        # The side branch retains older code while merging in the target.
        self.git('merge', '--no-edit', '-s', 'ours', 'main')
        side = self.git('rev-parse', 'HEAD')
        self.git('switch', '-q', 'main')
        self.commit_files({'docs/guide.md': 'expanded\n'})
        t2 = self.git('commit-tree', 'HEAD^{tree}', '-p', self.t1, '-p', side, '-m', 'restore code')
        self.git('reset', '--hard', t2)
        h2 = self.merge_target()
        self.assert_refused(self.verify(t2, h2), 'app.py')

    def test_refuses_unrelated_root_even_with_identical_merge_tree(self):
        self.commit_files({'docs/guide.md': 'expanded\n'})
        # The independent snapshot includes code; comparing the target merge
        # only to its two parents would report just the guide change.
        root = self.git('commit-tree', 'HEAD^{tree}', '-m', 'independent snapshot')
        t2 = self.git('commit-tree', 'HEAD^{tree}', '-p', self.t1, '-p', root, '-m', 'target merge')
        self.git('switch', '-qC', 'main', t2)
        h2 = self.merge_target()
        self.assert_refused(self.verify(t2, h2), 'target introduced an unrelated root')

    def test_allows_docs_only_target_merge_with_fully_reverted_delta(self):
        self.git('switch', '-qc', 'docs-side')
        self.commit_files({'docs/guide.md': 'expanded\n'})
        self.commit_files({'docs/guide.md': 'old\n'})
        self.git('switch', '-q', 'main')
        self.git('merge', '--no-ff', '--no-edit', 'docs-side')
        t2 = self.git('rev-parse', 'HEAD')
        h2 = self.merge_target()
        result = self.verify(t2, h2)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)['target_docs'], ['docs/guide.md'])

    def test_refuses_conflict_resolution(self):
        # Both sides edit the same document. Even a resolution that preserves
        # reviewed code is not an unchanged before/after delta.
        t2 = self.commit_files({'docs/guide.md': 'target edit\n'})
        self.git('switch', '-q', 'change')
        self.h1 = self.commit_files({'docs/guide.md': 'PR edit\n'})
        h2 = self.merge_target('-s', 'ours')
        self.assert_refused(self.verify(t2, h2), 'sync changed')

    def test_refuses_directory_rename_conflict_with_unchanged_raw_deltas(self):
        self.git('mv', 'docs', 'guides')
        self.git('commit', '-qm', 'move the docs directory')
        t2 = self.git('rev-parse', 'HEAD')
        self.git('switch', '-q', 'change')
        self.h1 = self.commit_files({'docs/example.md': 'new reviewed doc\n'})
        # Keeping the addition in its original directory preserves both raw
        # deltas, but stock Git reports a file-location conflict instead.
        self.git('config', 'merge.directoryRenames', 'false')
        h2 = self.merge_target()
        self.assert_refused(self.verify(t2, h2), 'stock remerge of the reviewed head and new target conflicts')

    def test_refuses_directory_rename_conflict_with_low_local_rename_limit(self):
        guide = 'Installation instructions and examples.\n' * 10
        details = 'Reference material for advanced configuration.\n' * 10
        self.t1 = self.commit_files({'docs/guide.md': guide, 'docs/details.md': details})
        self.git('switch', '-qC', 'change', self.t1)
        self.h1 = self.commit_files({'docs/example.md': 'new reviewed doc\n'})
        self.git('switch', '-q', 'main')
        self.git('rm', '-r', 'docs')
        t2 = self.commit_files({'guides/start.md': guide + 'Updated.\n',
                                'guides/reference.md': details + 'Updated.\n'})
        # Different basenames and edited blobs force the similarity search.
        self.git('config', 'merge.renameLimit', '1')
        h2 = self.merge_target()
        self.assert_refused(self.verify(t2, h2), 'stock remerge of the reviewed head and new target conflicts')

    def test_refuses_matching_raw_deltas_with_different_tree(self):
        t2 = self.commit_files({'docs/guide.md': 'expanded\n'})
        h2 = self.merge_target()
        # Recursive raw diffs don't report an empty subtree.
        empty_tree = self.git('mktree', input='')
        entries = self.git('ls-tree', h2)
        tree = self.git('mktree', input=f'{entries}\n040000 tree {empty_tree}\tempty\n')
        edited = self.git('commit-tree', tree, '-p', self.h1, '-p', t2, '-m', 'add empty subtree')
        self.assert_refused(self.verify(t2, edited), 'stock remerge tree does not match')

    def test_refuses_extra_edits_in_otherwise_clean_merge(self):
        t2 = self.commit_files({'docs/guide.md': 'target edit\n'})
        self.merge_target()
        self.commit_files({'app.py': 'extra edit\n'})
        edited = self.git('commit-tree', 'HEAD^{tree}', '-p', self.h1, '-p', t2, '-m', 'edited merge')
        self.assert_refused(self.verify(t2, edited), 'sync changed')

    def test_refuses_rebase_missing_object_and_no_target_advance(self):
        t2 = self.commit_files({'docs/guide.md': 'expanded\n'})
        self.git('cherry-pick', self.h1)
        rebased = self.git('rev-parse', 'HEAD')
        self.assert_refused(self.verify(t2, rebased), 'not a two-parent target merge')
        self.assert_refused(self.verify('a' * 40, rebased), 'Withhold review carry')
        self.assert_refused(self.verify(self.t1, rebased), 'both head and target must advance')

    def test_carry_guard_binds_prior_session_and_current_pr_in_consumer(self):
        t2 = self.commit_files({'docs/guide.md': 'expanded\n'})
        h2 = self.merge_target()
        guard = ReviewOriginTests.recipe_block(FLEET_ROOT / MANUAL_MERGE, 'bash')
        with tempfile.TemporaryDirectory() as directory:
            review = Path(directory)
            (review / 'session').mkdir()
            (review / 'session/reviewer.jsonl').write_text('{"type":"session","id":"accepted-review"}\n')
            (review / 'review-input.json').write_text(json.dumps({
                'target_repo': 'owner/project', 'pr_number': 9, 'target_branch': 'main',
                'target_sha': self.t1, 'base_sha': self.t1, 'head_sha': self.h1,
            }))
            live = {'url': 'https://github.com/owner/project/pull/9', 'headRefOid': h2,
                    'baseRef': {'name': 'main', 'target': {'oid': t2}}}
            env = self.env | {
                'REVIEW_DIR': directory, 'REVIEW_REPO': 'owner/project', 'PR_NUMBER': '9',
                'GATED_TARGET': 'main', 'GATED_HEAD': h2, 'GATED_BASE': t2,
                'REVIEWED_HEAD': self.h1, 'REVIEWED_BASE': self.t1, 'GATED_SESSION': 'accepted-review',
                'LIVE_PR': json.dumps(live), 'GH_EXIT': '0', 'SYNC_ARGS': '',
            }
            block = ('gh() { printf "%s\\n" "$LIVE_PR"; return "$GH_EXIT"; }\n'
                     + guard + '\ncheck_carried_manual_pr $SYNC_ARGS')
            for changes in ({}, {'PR_NUMBER': '10'}, {'GATED_SESSION': 'wrong'},
                            {'REVIEWED_HEAD': h2}, {'GH_EXIT': '1'}, {'SYNC_ARGS': '--help'},
                            {'LIVE_PR': json.dumps(live | {'headRefOid': self.h1})},
                            {'LIVE_PR': json.dumps(live | {'baseRef': {'name': 'release', 'target': {'oid': t2}}})},
                            {'LIVE_PR': json.dumps(live | {'baseRef': {'name': 'main', 'target': {'oid': self.t1}}})}):
                with self.subTest(changes=changes):
                    result = subprocess.run(['bash', '-c', block], cwd=self.repo, env=env | changes,
                                            capture_output=True, text=True)
                    if changes:
                        self.assert_refused(result, 'Withhold publication')
                    else:
                        self.assertEqual(result.returncode, 0, result.stderr)
                        self.assertEqual(json.loads(result.stdout)['final_head'], h2)


class ReviewOriginTests(unittest.TestCase):
    def test_documented_pr_lookups_and_fetches(self):
        required_fields = {'url', 'baseRefName', 'baseRefOid', 'headRefOid'}
        recipes = sorted((FLEET_ROOT / PORTABLE_RECIPE.parent).glob('*.md'))
        for path in (*recipes, FLEET_ROOT / MANUAL_RECIPE):
            text = path.read_text().replace('\\\n', ' ')
            for lookup in re.findall(r'\bgh\s+pr\s+view\b[^`\n;&)]*', text):
                with self.subTest(path=path.name, lookup=lookup):
                    fields = re.search(r'\s--json[ =]+["\']?([\w,]+)', lookup)
                    self.assertIsNotNone(fields, 'PR lookup must expose review evidence')
                    self.assertLessEqual(required_fields, set(fields[1].split(',')))
            for fetch in re.findall(r'\b(?:git|review_git)(?:\s+--no-replace-objects)?\s+fetch'
                                    r'(?:\s+--?[\w=-]+)*\s+(["\']?[\w$./-]+)', text):
                with self.subTest(path=path.name, remote=fetch):
                    self.assertNotEqual(fetch.strip('"\'`'), 'origin')

    def test_portable_origin_guard_in_bash_and_zsh(self):
        with tempfile.TemporaryDirectory() as directory:
            consumer = Path(directory)
            shutil.copytree(FLEET_ROOT / '.omp/skills/fleet', consumer / '.omp/skills/fleet')
            block = self.recipe_block(consumer / PORTABLE_RECIPE, 'sh')
            self.check_origin_guard(consumer, block, ('bash', 'zsh'))

    def test_manual_recipe_in_bash(self):
        block = self.recipe_block(FLEET_ROOT / MANUAL_RECIPE, 'bash')
        syntax = subprocess.run(['bash', '-n'], input=block, capture_output=True, text=True)
        self.assertEqual(syntax.returncode, 0, syntax.stderr)
        with tempfile.TemporaryDirectory() as directory:
            self.check_origin_guard(Path(directory), block, ('bash',))

    def test_fetch_and_acceptance_use_verified_url_after_origin_retarget(self):
        for recipe, language in ((PORTABLE_RECIPE, 'sh'), (MANUAL_RECIPE, 'bash')):
            with self.subTest(recipe=recipe), tempfile.TemporaryDirectory() as directory:
                self.check_fetch(Path(directory), recipe, language)

    def test_broad_target_rule_does_not_hide_its_own_correction(self):
        for recipe, language in ((PORTABLE_RECIPE, 'sh'), (MANUAL_RECIPE, 'bash')):
            with self.subTest(recipe=recipe), tempfile.TemporaryDirectory() as directory:
                self.check_fetch(Path(directory), recipe, language, narrow_attributes=True)

    def test_review_recovers_target_attributes_starting_with_bom(self):
        for recipe, language in ((PORTABLE_RECIPE, 'sh'), (MANUAL_RECIPE, 'bash')):
            with self.subTest(recipe=recipe), tempfile.TemporaryDirectory() as directory:
                self.check_fetch(Path(directory), recipe, language, target_bom=True)

    def test_review_refuses_candidate_attributes_starting_with_bom(self):
        for recipe, language in ((PORTABLE_RECIPE, 'sh'), (MANUAL_RECIPE, 'bash')):
            for path in ('.gitattributes', 'nested/.gitattributes'):
                with self.subTest(recipe=recipe, path=path), tempfile.TemporaryDirectory() as directory:
                    self.check_fetch(Path(directory), recipe, language, candidate_bom=path)

    def test_review_refuses_unapproved_or_unspecified_target_before_fetch(self):
        for recipe, language in ((PORTABLE_RECIPE, 'sh'), (MANUAL_RECIPE, 'bash')):
            for authorized in ('main', ''):
                with self.subTest(recipe=recipe, authorized=authorized), tempfile.TemporaryDirectory() as directory:
                    self.check_fetch(Path(directory), recipe, language,
                                     authorized=authorized, pr_target='change' if authorized else 'main')

    def test_review_refuses_changed_target_helper(self):
        for recipe, language in ((PORTABLE_RECIPE, 'sh'), (MANUAL_RECIPE, 'bash')):
            with self.subTest(recipe=recipe), tempfile.TemporaryDirectory() as directory:
                self.check_fetch(Path(directory), recipe, language, helper_changed=True)

    def test_fetch_refuses_second_url_rewrite(self):
        for recipe, language in ((PORTABLE_RECIPE, 'sh'), (MANUAL_RECIPE, 'bash')):
            with self.subTest(recipe=recipe), tempfile.TemporaryDirectory() as directory:
                self.check_fetch(Path(directory), recipe, language, rewrite=True)

    def test_review_refuses_git_without_attr_source(self):
        with tempfile.TemporaryDirectory() as directory:
            scratch = Path(directory)
            git = scratch / 'git'
            git.write_text(
                '#!/bin/sh\n'
                'for arg do case "$arg" in --attr-source=*) exit 129;; esac; done\n'
                f'exec {shlex.quote(shutil.which("git"))} "$@"\n'
            )
            git.chmod(0o700)
            env = os.environ | {'PATH': f'{scratch}{os.pathsep}{os.environ["PATH"]}'}
            for recipe, language in ((PORTABLE_RECIPE, 'sh'), (MANUAL_RECIPE, 'bash')):
                with self.subTest(recipe=recipe):
                    result = subprocess.run(
                        ['bash', '-c', self.recipe_block(FLEET_ROOT / recipe, language)],
                        cwd=scratch, env=env, capture_output=True, text=True,
                    )
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn('Review diff requires Git 2.41+ with --attr-source', result.stderr)

    def check_fetch(self, scratch, recipe, language, *, rewrite=False,
                    narrow_attributes=False, target_bom=False, candidate_bom=None,
                    authorized='main', pr_target='main', helper_changed=False):
        consumer = scratch / 'consumer'
        consumer.mkdir()
        (scratch / 'reviews').mkdir()
        env = {**os.environ, 'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': os.devnull,
               'TMPDIR': str(scratch / 'reviews'), 'REVIEW_REPO': 'owner/project',
               'PR_NUMBER': '1', 'GIT_LITERAL_PATHSPECS': '1',
               'REVIEW_TARGET_BRANCH': authorized}

        def git(*args):
            return subprocess.run(['git', *args], cwd=consumer, env=env, check=True,
                                  capture_output=True, text=True).stdout.strip()

        if recipe == PORTABLE_RECIPE:
            shutil.copytree(FLEET_ROOT / '.omp/skills/fleet', consumer / '.omp/skills/fleet')
        for path in (recipe, PORTABLE_RECIPE.parent / 'review-policy.md',
                     ATTR_HELPER, Path('.omp/unadvised-review.yml')):
            dest = consumer / path
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(FLEET_ROOT / path, dest)
        if recipe == MANUAL_RECIPE:
            receipt_writer = Path('scripts/write_review_receipt.py')
            (consumer / receipt_writer.parent).mkdir()
            shutil.copyfile(FLEET_ROOT / receipt_writer, consumer / receipt_writer)

        git('init', '-q', '--initial-branch=main')
        git('config', 'grep.patternType', 'fixed')
        broad_rule, binary_rule = '* -diff\n', 'late.bin -diff\n'
        target_rule, candidate_rule = (broad_rule, binary_rule) if narrow_attributes else (binary_rule, broad_rule)
        (consumer / '.gitattributes').write_text(target_rule)
        if narrow_attributes:
            (consumer / 'change.txt').write_text('candidate change\n')
            (consumer / 'nested').mkdir()
            (consumer / 'nested/.gitattributes').write_text('*.txt -diff\n')
        if target_bom:
            (consumer / '.gitattributes').write_text('\ufeff' + target_rule)
            (consumer / 'nested').mkdir()
            (consumer / 'nested/.gitattributes').write_text('\ufeffencoded.txt diff\n')
            # Without the nested first rule Git reports only a binary summary.
            (consumer / 'nested/encoded.txt').write_bytes(b'\0before\n')
        (consumer / 'later').mkdir()
        (consumer / 'later/.gitattributes').write_text('# comment\n\ufeff# later line\n')
        # Git's default binary sniff only checks the first 8,000 bytes.
        late_nul = b'payload\n' * 1024 + b'\0'
        (consumer / 'late.bin').write_bytes(late_nul + b'before\n')
        git('add', '.')
        git('-c', 'user.name=Review Test', '-c', 'user.email=test@example.com',
            'commit', '-qm', 'Target policy')
        env['REVIEW_RECIPE_COMMIT'] = git('rev-parse', 'HEAD')
        if helper_changed:
            with (consumer / ATTR_HELPER).open('a') as helper:
                helper.write('\n# Helper revision changed after recipe extraction.\n')
            git('-c', 'user.name=Review Test', '-c', 'user.email=test@example.com',
                'commit', '-qam', 'Update only the target helper')
        git('switch', '-qc', 'change')
        (consumer / 'change.txt').write_text('candidate change\n')
        (consumer / '.gitattributes').write_text(candidate_rule)
        (consumer / 'late.bin').write_bytes(late_nul + b'after\n')
        if target_bom:
            (consumer / 'nested/.gitattributes').unlink()
            (consumer / 'nested/encoded.txt').write_bytes(b'\0after\n')
        if narrow_attributes:
            (consumer / 'nested/.gitattributes').write_text('*.txt diff\n')
        if candidate_bom:
            path = consumer / candidate_bom
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('\ufeff' + candidate_rule)
        git('add', '.')
        git('-c', 'user.name=Review Test', '-c', 'user.email=test@example.com',
            'commit', '-qm', 'Proposed change')
        verified = 'ssh://git@github.com/owner/project.git'
        retargeted = 'ssh://git@retarget.invalid/fork/project.git'
        git('remote', 'add', 'origin', 'shortcut:project' if rewrite else verified)
        if rewrite:
            git('config', f'url.{verified}.insteadOf', 'shortcut:project')
            git('config', f'url.{retargeted}.insteadOf', verified)

        # Serve Git's real upload-pack locally without changing how Git resolves URLs.
        ssh = scratch / 'ssh'
        ssh.write_text(
            '#!/bin/sh\n'
            'test "$1" = git@github.com && test "$2" = "git-upload-pack \'/owner/project.git\'" '
            '|| { echo "unexpected SSH destination" >&2; exit 1; }\n'
            ': > "$REVIEW_FETCH_LOG"\n'
            'exec git upload-pack "$REVIEW_SOURCE"\n'
        )
        ssh.chmod(0o700)
        env.update(GIT_SSH_COMMAND=shlex.quote(str(ssh)), GIT_SSH_VARIANT='simple',
                   REVIEW_SOURCE=str(consumer), REVIEW_FETCH_LOG=str(scratch / 'fetched'))

        # In the success case, change origin at the PR lookup after validation.
        head = git('rev-parse', 'HEAD')
        pr = {'url': 'https://github.com/owner/project/pull/1', 'baseRefName': pr_target,
              'baseRefOid': git('rev-parse', pr_target), 'headRefOid': head}
        retarget = '' if rewrite else f'  git remote set-url origin {retargeted} &&\n'
        lookup = '''gh() {
  test "$GH_HOST/$*" = 'github.com/pr view 1 --repo github.com/owner/project --json url,baseRefName,baseRefOid,headRefOid' ||
    return 99
''' + retarget + '  printf "%s\\n" "$LIVE_PR"\n}\n'
        env.update(GH_HOST='elsewhere.invalid', LIVE_PR=json.dumps(pr))
        block = self.recipe_block(consumer / recipe, language)
        prepare = block.split('\n(\n  cd "$REVIEW_DIR"', 1)[0]
 
        def prepare_review():
            report = '\nprintf "%s\\n" "$REVIEW_DIR" "${REVIEW_FILE_COUNT:-}"'
            return subprocess.run(['bash', '-c', lookup + prepare + report],
                                  cwd=consumer, env=env, capture_output=True, text=True)

        result = prepare_review()
        if not authorized or authorized != pr_target:
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertIn('PR base must match the authorized REVIEW_TARGET_BRANCH', result.stderr)
            self.assertFalse((scratch / 'fetched').exists())
            return
        if helper_changed:
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertIn('Target attribute helper changed', result.stderr)
            self.assertFalse(any((scratch / 'reviews').glob('*/review-attr-source.sh')))
            return
        if rewrite:
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertIn('Git rewrites the verified review URL', result.stderr)
            self.assertNotIn('unexpected SSH destination', result.stderr)
            return
        if candidate_bom:
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertIn('remove the UTF-8 BOM from candidate attributes', result.stderr)
            self.assertIn(candidate_bom, result.stderr)
            self.assertFalse(any((scratch / 'reviews').glob('*/diff.patch')))
            return
        self.assertEqual(result.returncode, 0, result.stderr)
        directory, count = result.stdout.splitlines()
        artifacts = Path(directory)
        self.assertEqual((artifacts / 'origin-url').read_text().strip(), verified)
        patch = (artifacts / 'diff.patch').read_text()
        if not narrow_attributes:
            self.assertIn('+candidate change\n', patch)
        self.assertIn('-' + ('\ufeff' if target_bom else '') + target_rule, patch)
        self.assertIn('+' + candidate_rule, patch)
        if narrow_attributes:
            self.assertIn('diff --git a/nested/.gitattributes b/nested/.gitattributes\n', patch)
            self.assertIn('-*.txt -diff\n+*.txt diff\n', patch)
        if target_bom:
            self.assertIn('stripping the UTF-8 BOM from target attributes .gitattributes', result.stderr)
            self.assertIn('stripping the UTF-8 BOM from target attributes nested/.gitattributes', result.stderr)
            self.assertIn('-\ufeffencoded.txt diff\n', patch)
            self.assertIn('-\0before\n+\0after\n', patch)
            self.assertEqual(git('status', '--porcelain'), '')
            self.assertEqual(git('write-tree'), git('rev-parse', 'HEAD^{tree}'))
        self.assertIn('Binary files a/late.bin and b/late.bin differ\n', patch)
        if recipe == MANUAL_RECIPE:
            self.assertEqual(int(count), 5 if target_bom else 3)
        self.assertEqual((artifacts / 'tree/change.txt').read_text(), 'candidate change\n')
        self.assertTrue(artifacts.name.startswith(f'fleet-review-owner+project-pr1-{head}.'))
        target = env['REVIEW_RECIPE_COMMIT']
        review_input = {'target_repo': 'owner/project', 'pr_number': 1, 'head_sha': head,
                        'target_branch': 'main', 'target_sha': target, 'base_sha': target,
                        'target_is_ancestor_of_head': True}
        self.assertEqual(json.loads((artifacts / 'review-input.json').read_text()), review_input)

        acceptance = self.recipe_block(consumer / recipe, language, index=2)
        env['REVIEW_DIR'] = str(artifacts)
        shells = ('bash', 'zsh') if recipe == PORTABLE_RECIPE else ('bash',)
        for shell in shells:
            if shell == 'zsh' and not shutil.which(shell):
                continue
            with self.subTest(shell=shell, target='unchanged'):
                result = subprocess.run([shell, '-c', acceptance], cwd=consumer, env=env,
                                        capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)

        git('switch', '-q', 'main')
        (consumer / 'target-only.txt').write_text('target advanced\n')
        git('add', 'target-only.txt')
        git('-c', 'user.name=Review Test', '-c', 'user.email=test@example.com',
            'commit', '-qm', 'Unrelated target change')
        newer = git('rev-parse', 'HEAD')
        git('switch', '-q', 'change')
        self.assertEqual(git('merge-base', newer, head), target)
        self.assertEqual(git('diff', '--name-only', target, newer), 'target-only.txt')
        # GitHub's PR baseRefOid still describes the old tip; Git sees the advance.
        for shell in shells:
            if shell == 'zsh' and not shutil.which(shell):
                continue
            with self.subTest(shell=shell, target='advanced'):
                result = subprocess.run([shell, '-c', acceptance], cwd=consumer, env=env,
                                        capture_output=True, text=True)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn('Withhold review acceptance', result.stderr)

        # A fresh attempt sees the actual advanced tip, despite the stale PR baseRefOid.
        git('remote', 'set-url', 'origin', verified)
        with self.subTest(target='diverged at review start'):
            inputs = set((scratch / 'reviews').glob('*/review-input.json'))
            stale = prepare_review()
            self.assertEqual(stale.returncode, 1, stale.stderr)
            self.assertIn('Review head must contain the pinned target tip', stale.stderr)
            self.assertEqual(set((scratch / 'reviews').glob('*/review-input.json')), inputs)

        # Even with a recorded true result and matching live tip, acceptance
        # must independently detect that the tree lacks the target-only caller.
        record = artifacts / 'review-input.json'
        record.write_text(json.dumps(review_input | {'target_sha': newer, 'base_sha': newer}))
        for shell in shells:
            if shell == 'zsh' and not shutil.which(shell):
                continue
            with self.subTest(shell=shell, target='divergent review input'):
                result = subprocess.run([shell, '-c', acceptance], cwd=consumer, env=env,
                                        capture_output=True, text=True)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn('Withhold review acceptance', result.stderr)
        record.write_text(json.dumps(review_input))

        if recipe == PORTABLE_RECIPE:
            self.check_publication(consumer, env, artifacts, review_input, newer)
        else:
            self.check_fleet_publication(consumer, env, artifacts, review_input, newer)

        git('-c', 'user.name=Review Test', '-c', 'user.email=test@example.com',
            'merge', '--no-edit', 'main')
        env['LIVE_PR'] = json.dumps(pr | {'headRefOid': git('rev-parse', 'HEAD')})
        git('remote', 'set-url', 'origin', verified)
        updated = prepare_review()
        self.assertEqual(updated.returncode, 0, updated.stderr)
        updated_artifacts = Path(updated.stdout.splitlines()[0])
        self.assertEqual((updated_artifacts / 'tree/target-only.txt').read_text(), 'target advanced\n')
        self.assertNotIn('target-only.txt', (updated_artifacts / 'diff.patch').read_text())
        result = subprocess.run(['bash', '-c', acceptance], cwd=consumer,
                                env=env | {'REVIEW_DIR': str(updated_artifacts)},
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def check_fleet_publication(self, consumer, env, artifacts, review_input, newer):
        guard = self.recipe_block(FLEET_ROOT / FLEET_MERGE, 'bash')
        receipt = artifacts / 'review-receipt.json'
        for tip, expected in ((review_input['target_sha'], 0), (newer, 1)):
            with self.subTest(fleet_publication_tip=tip):
                receipt_fields = review_input | {
                    'target_repo': 'cswenor/fleet', 'target_sha': tip, 'base_sha': tip,
                    'session_id': 'accepted-review',
                }
                del receipt_fields['target_is_ancestor_of_head']
                receipt.write_text(json.dumps(receipt_fields))
                live = {'headRefOid': review_input['head_sha'],
                        'baseRef': {'name': 'main', 'target': {'oid': tip}}}
                result = subprocess.run(
                    ['bash', '-c', 'gh() { printf "%s\\n" "$LIVE_PR"; }\n' + guard + '\ncheck_manual_pr'],
                    cwd=consumer, env=env | {'GATED_HEAD': review_input['head_sha'], 'GATED_BASE': tip,
                                             'GATED_SESSION': 'accepted-review', 'LIVE_PR': json.dumps(live),
                                             'REVIEW_RECEIPT': str(receipt)},
                    capture_output=True, text=True)
                self.assertEqual(result.returncode, expected, result.stderr)
                if expected:
                    self.assertIn('Withhold publication', result.stderr)

    def check_publication(self, consumer, env, artifacts, review_input, newer):
        recipe = consumer / MANUAL_MERGE
        guard = self.recipe_block(recipe, 'bash')
        target = review_input['target_sha']
        head = review_input['head_sha']
        env.update(REVIEW_DIR=str(artifacts), GATED_HEAD=head, GATED_BASE=target,
                   GATED_TARGET='main', GATED_SESSION='accepted-review')
        journal = artifacts / 'session/reviewer.jsonl'
        journal.write_text('{"type":"title"}\n{"type":"session","id":"accepted-review"}\n')
        # Observe the final command without sending a GitHub mutation.
        cli = r'''gh() {
  case "$1 $2" in
    'api --hostname')
      case "$GH_HOST/$*" in
        'github.com/api --hostname github.com repos/owner/project/pulls/1 --jq .base.ref')
          test -f "$PREFLIGHT_SEEN" || return 99
          printf '%s\n' "$WAIVER_TARGET"
          return "$WAIVER_LOOKUP_EXIT" ;;
        "github.com/api --hostname github.com --method PUT repos/owner/project/pulls/1/merge -f sha=$GATED_HEAD -f merge_method=squash")
          : > "$MERGE_ATTEMPT" || return 99
          printf '%s\n' "$MERGE_RESPONSE"
          return "$MERGE_EXIT" ;;
        *) return 99 ;;
      esac ;;
    'api graphql')
      test "$GH_HOST/$1 $2 $3 $4 $5 $6 $7 $8 $9 ${10}" = \
        'github.com/api graphql --hostname github.com -f owner=owner -f name=project -F pr=1' ||
        return 99
      : > "$PREFLIGHT_SEEN" || return 99
      printf '%s\n' "$LIVE_PR" ;;
    *) return 99 ;;
  esac
}
'''
        merge_attempt = artifacts / 'merge-attempt'
        preflight_seen = artifacts / 'preflight-seen'
        env.update(MERGE_ATTEMPT=str(merge_attempt), PREFLIGHT_SEEN=str(preflight_seen))
        block = cli + guard + '\n' + self.recipe_block(recipe, 'bash', 2)
        pr = {'url': 'https://github.com/owner/project/pull/1', 'headRefOid': head,
              'baseRef': {'name': 'main', 'target': {'oid': target}}}
        cases = (
            ('unchanged', {}, {}, {}, True),
            ('retarget at same tip', {'baseRef': pr['baseRef'] | {'name': 'release'}}, {}, {}, False),
            ('new head', {'headRefOid': target}, {}, {}, False),
            ('wrong live PR', {'url': pr['url'] + '0'}, {}, {}, False),
            ('overlapping receipt from another repo', {}, {'target_repo': 'other/project'}, {}, False),
            ('other PR and review at the same head', {'url': pr['url'][:-1] + '2'},
             {'pr_number': 2}, {}, False),
            ('GO from another session for the same PR and head', {}, {},
             {'GATED_SESSION': 'other-review'}, False),
            ('wrong merge base', {}, {'base_sha': head}, {}, False),
            ('target advanced with unchanged policy and merge base',
             {'baseRef': {'name': 'main', 'target': {'oid': newer}}}, {}, {}, False),
            ('divergent review matching current target',
             {'baseRef': {'name': 'main', 'target': {'oid': newer}}},
             {'target_sha': newer, 'base_sha': newer}, {'GATED_BASE': newer}, False),
        )
        for name, live_changes, receipt_changes, go_changes, merges in cases:
            with self.subTest(case=name):
                (artifacts / 'review-input.json').write_text(json.dumps(review_input | receipt_changes))
                result = subprocess.run(['bash', '-c', block], cwd=consumer,
                                        env={**env, **go_changes, 'LIVE_PR': json.dumps(pr | live_changes),
                                             'MERGE_RESPONSE': '{"merged":true}', 'MERGE_EXIT': '0'},
                                        capture_output=True, text=True)
                if merges:
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(json.loads(result.stdout), {'merged': True})
                else:
                    self.assertEqual(result.returncode, 1, result.stderr)
                    self.assertIn('Withhold publication', result.stderr)
                    self.assertEqual(result.stdout, '')

        (artifacts / 'review-input.json').write_text(json.dumps(review_input))
        for response, api_exit in (('{"merged":false,"message":"Refused by GitHub"}', '0'),
                                   ('{"merged":true}', '1')):
            with self.subTest(response=response, api_exit=api_exit):
                result = subprocess.run(['bash', '-c', block], cwd=consumer,
                                        env={**env, 'LIVE_PR': json.dumps(pr),
                                             'MERGE_RESPONSE': response, 'MERGE_EXIT': api_exit},
                                        capture_output=True, text=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, '')

        waiver = cli + guard + '\n' + self.recipe_block(recipe, 'bash', 3)
        for live_base, lookup_exit, merges in (('main', '0', True), ('release', '0', False),
                                               ('main', '1', False)):
            with self.subTest(waiver_target=live_base, lookup_exit=lookup_exit):
                merge_attempt.unlink(missing_ok=True)
                preflight_seen.unlink(missing_ok=True)
                # The preflight still sees main at the approved tip; only the later branch read changes.
                result = subprocess.run(
                    ['bash', '-c', waiver], cwd=consumer,
                    env=env | {'LIVE_PR': json.dumps(pr), 'WAIVER_TARGET': live_base,
                               'WAIVER_LOOKUP_EXIT': lookup_exit,
                               'MERGE_RESPONSE': '{"merged":true}', 'MERGE_EXIT': '0'},
                    capture_output=True, text=True)
                self.assertEqual(result.returncode, 0 if merges else 1, result.stderr)
                self.assertEqual(merge_attempt.exists(), merges)
                if not merges:
                    self.assertIn('Withhold waiver', result.stderr)

    @staticmethod
    def recipe_block(path, language, index=1):
        block = path.read_text().split(f'```{language}\n')[index]
        return block.split('\n```', 1)[0]

    def check_origin_guard(self, consumer, block, shells):
        cases = {
            'https://github.com/Owner/Project.git': True,
            'git@github.com:Owner/Project': True,
            'ssh://git@github.com/Owner/Project.git': True,
            'ssh://git@ssh.github.com:443/Owner/Project.git': True,
            'https://github.com/Fork/Project.git': False,
            'https://other.example/Owner/Project.git': False,
            'https://github.com/Owner/Project/extra.git': False,
        }
        guard = block.split('\nREVIEW_PR=', 1)[0] + '\n:'
        env = {**os.environ, 'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': os.devnull,
               'REVIEW_REPO': 'owner/project'}

        def git(*args):
            subprocess.run(['git', *args], cwd=consumer, env=env, check=True,
                           capture_output=True)

        git('init', '-q')
        git('remote', 'add', 'origin', next(iter(cases)))
        for shell in shells:
            with self.subTest(shell=shell):
                if shell == 'zsh' and sys.platform != 'darwin' and not shutil.which(shell):
                    self.skipTest('zsh is required on macOS CI, optional off macOS')
                for origin, match in cases.items():
                    with self.subTest(origin=origin):
                        git('remote', 'set-url', 'origin', origin)
                        result = subprocess.run([shell, '-c', guard], cwd=consumer, env=env,
                                                capture_output=True, text=True)
                        self.assertEqual(result.returncode, 0 if match else 1, result.stderr)
                        if not match:
                            self.assertIn('Review origin does not match', result.stderr)
