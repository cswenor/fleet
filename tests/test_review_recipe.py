import base64
import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest


PORTABLE_RECIPE = Path('.omp/skills/fleet/references/review-and-publication.md')
RUN_REVIEW = PORTABLE_RECIPE.with_name('run-review.sh')
CHECK_REVIEW = PORTABLE_RECIPE.with_name('check-review.sh')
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
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.scratch = Path(scratch.name)
        self.consumer = self.scratch / 'consumer'
        self.consumer.mkdir()
        (self.scratch / 'reviews').mkdir()
        home = self.scratch / 'home'
        home.mkdir()
        self.env = {
            **os.environ, 'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': os.devnull,
            'GIT_LITERAL_PATHSPECS': '1', 'TMPDIR': str(self.scratch / 'reviews'),
            'HOME': str(home), 'PATH': f'{self.scratch}{os.pathsep}{os.environ["PATH"]}',
            'GIT_AUTHOR_NAME': 'Review Test', 'GIT_COMMITTER_NAME': 'Review Test',
            'GIT_AUTHOR_EMAIL': 'test@example.com', 'GIT_COMMITTER_EMAIL': 'test@example.com',
            'GH_HOST': 'elsewhere.invalid',
        }
        shutil.copytree(FLEET_ROOT / '.omp/skills/fleet', self.consumer / '.omp/skills/fleet')
        shutil.copyfile(FLEET_ROOT / '.omp/unadvised-review.yml', self.consumer / '.omp/unadvised-review.yml')
        self.git('init', '-q', '--initial-branch=main')
        self.git('config', 'grep.patternType', 'fixed')
        self.origin = 'ssh://git@github.com/owner/project.git'
        self.git('remote', 'add', 'origin', self.origin)
        self.executable('ssh', '''
test "$1" = git@github.com && test "$2" = "git-upload-pack '/owner/project.git'" || exit 99
: > "$REVIEW_FETCH_LOG"
unset GIT_OBJECT_DIRECTORY GIT_ALTERNATE_OBJECT_DIRECTORIES
exec git upload-pack "$REVIEW_SOURCE"
''')
        self.executable('gh', '''
case "$GH_HOST/$*" in
  'github.com/pr view 1 --repo github.com/'[oO][wW][nN][eE][rR]/[pP][rR][oO][jJ][eE][cC][tT]' --json url,baseRefName,headRefOid') ;;
  *) exit 99 ;;
esac
if [ -n "$RETARGET_ORIGIN" ]; then git remote set-url origin "$RETARGET_ORIGIN"; fi
printf '%s\n' "$LIVE_PR"
''')
        # Fixtures exercise the stock JSONL fields the gate uses, not reviewer prose.
        self.executable('omp', r'''
test "$*" != '' && test -f review.yml && test -f review-input.json || exit 99
for arg do :; done
file=
case $arg in
  --print) prompt=/dev/stdin ;;
  @*) file=${arg#@}; prompt=$file ;;
  *) exit 99 ;;
esac
{
  echo '{"type":"session","id":"accepted-review"}'
  echo '{"type":"model_change","model":"openai-codex/gpt-6.2-sol","resolvedModelIsFallback":false}'
  echo '{"type":"thinking_level_change","thinkingLevel":"medium"}'
  jq -nc --arg file "$file" --rawfile prompt "$prompt" '
    (if $file == "" then $prompt else "<file name=\"\($file)\">\n\($prompt)\n</file>\n" end)
    | {type:"message",message:{role:"user",content:[{type:"text",text:.}]}}'
  for file in diff.patch "${FAKE_HEAD_FILE:-tree/change.txt}"; do
    test "$file" != diff.patch || test "${OMIT_PATCH_READ:-}" != yes || continue
    test "$file" != "${FAKE_HEAD_FILE:-tree/change.txt}" || test "${OMIT_HEAD_READ:-}" != yes || continue
    count=$(awk 'END {print NR}' "$file")
    jq -nc --arg path "$PWD/$file" --arg id "$file" --argjson raw "${FAKE_READ_RAW:-true}" '
      {type:"message",message:{role:"assistant",content:[{type:"toolCall",id:$id,name:"read",
        arguments:{path:($path + if $raw then ":raw" else "" end)}}]}}'
    jq -nc --arg path "$PWD/$file" --arg id "$file" --argjson count "$count" \
      --argjson raw "${FAKE_READ_RAW:-true}" --rawfile shown "$file" '
      {type:"message",message:{role:"toolResult",toolName:"read",toolCallId:$id,isError:false,
        content:[{type:"text",text:$shown}],
        details:{raw:$raw,totalLines:$count,meta:{source:{type:"path",value:$path}},
          displayContent:{text:$shown,lineNumbers:[range(1;$count+1)]}}}}'
  done
  echo '{"type":"message","message":{"role":"assistant","stopReason":"stop","content":[{"type":"text","text":"PASS"}]}}'
} > session/reviewer.jsonl
exit "${FAKE_REVIEW_EXIT:-0}"
''')
        self.env.update(GIT_SSH_COMMAND=shlex.quote(str(self.scratch / 'ssh')), GIT_SSH_VARIANT='simple',
                        REVIEW_SOURCE=str(self.consumer), REVIEW_FETCH_LOG=str(self.scratch / 'fetched'),
                        RETARGET_ORIGIN='')

    def executable(self, name, body):
        path = self.scratch / name
        path.write_text('#!/bin/sh\nset -e\n' + body)
        path.chmod(0o700)

    def git(self, *args):
        return subprocess.check_output(['git', *args], cwd=self.consumer, env=self.env,
                                       stderr=subprocess.PIPE, text=True).strip()

    def commit(self, files):
        for name, value in files.items():
            path = self.consumer / name
            path.parent.mkdir(parents=True, exist_ok=True)
            if value is None:
                path.unlink()
            else:
                path.write_bytes(value if isinstance(value, bytes) else value.encode())
        self.git('add', '.')
        self.git('commit', '-qm', 'change')
        return self.git('rev-parse', 'HEAD')

    def prepare(self, target_changes=None, head_changes=None, *, source_only=False):
        target_files = {
            '.gitattributes': 'late.bin -diff\n',
            'late.bin': b'payload\n' * 1024 + b'\0before\n',
            '.omp/review-policy-paths': '# additional\nproject-rules.md\n',
            'project-rules.md': 'Project policy.\n',
        }
        self.target = self.commit(target_files | (target_changes or {}))
        self.git('switch', '-qc', 'change')
        if source_only:
            changed = {'app.py': 'print("candidate change")\n'}
            self.env['FAKE_HEAD_FILE'] = 'tree/app.py'
        else:
            changed = {
                '.gitattributes': '* -diff\n',
                'late.bin': b'payload\n' * 1024 + b'\0after\n',
                'change.txt': 'candidate change\n',
            }
        self.head = self.commit(changed | (head_changes or {}))
        self.pr = {'url': 'https://github.com/owner/project/pull/1', 'baseRefName': 'main',
                   'baseRefOid': self.target, 'headRefOid': self.head}
        self.env['LIVE_PR'] = json.dumps(self.pr)
        self.context = self.scratch / 'brief.txt'
        self.context.write_text('Project invariants and non-goals.\n\n')

    def invoke(self, script, *args, **changes):
        return subprocess.run(['bash', str(script), *map(str, args)], cwd=self.consumer,
                              env=self.env | changes, capture_output=True, text=True)

    def run_review(self, branch='main', *, repo='owner/project', **changes):
        return self.invoke(self.consumer / RUN_REVIEW, '1', repo, branch, self.context, **changes)

    def packet(self, result=None, exit_code=0, repo_slug='owner+project'):
        result = self.run_review() if result is None else result
        self.assertEqual(result.returncode, exit_code, result.stderr)
        line = result.stdout.splitlines()[0]
        self.assertTrue(line.startswith('Review directory: '), result.stdout)
        directory = Path(line.removeprefix('Review directory: '))
        self.assertTrue(directory.name.startswith(f'fleet-review-{repo_slug}-pr1-{self.head}.'), directory.name)
        return directory

    def check(self, directory, number='1', repo='owner/project', branch='main', **changes):
        return self.invoke(self.consumer / CHECK_REVIEW, directory, number, repo, branch, **changes)

    def assert_refused(self, result, reason):
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertFalse({'PASS', 'BASELINE-ONLY', 'WITHHOLD'}.intersection(result.stdout.splitlines()), result.stdout)
        self.assertIn(reason, result.stderr)

    def read_ranges(self, content):
        path = self.scratch / 'range-input'
        path.write_bytes(content)
        result = subprocess.run(
            ['bash', '-c', f'source {shlex.quote(str(self.consumer / RUN_REVIEW))}; review_read_ranges "$1"',
             'bash', str(path)],
            cwd=self.consumer, env=self.env, capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.splitlines()

    def test_read_ranges_cover_line_and_byte_boundaries(self):
        for count in (1, 300, 301, 2113):
            with self.subTest(count=count):
                ranges = self.read_ranges(('x\n' * count).encode())
                self.assertEqual(ranges, [
                    f'{start}-{min(start + 299, count)}:raw'
                    for start in range(1, count + 1, 300)
                ])
        ranges = self.read_ranges(('a' * 39990 + '\n' + 'b' * 20 + '\n').encode())
        self.assertEqual(ranges, ['1-1:raw', '2-2:raw'])
        self.assertEqual(self.read_ranges(('z' * 40001 + '\nq\n').encode()), ['1-1:raw', '2-2:raw'])

    def test_review_scripts_avoid_bash4_only_syntax(self):
        for script in (RUN_REVIEW, CHECK_REVIEW):
            with self.subTest(script=script):
                self.assertNotRegex(
                    (FLEET_ROOT / script).read_text(),
                    r'\$\{[^}\n]*(?:,,|\^\^)|\b(?:mapfile|readarray)\b|\bdeclare[ \t]+-A\b',
                )

    def test_prompt_embeds_policy_and_lists_exact_patch_and_skill_reads(self):
        self.prepare(head_changes={'change.txt': '\n'.join(f'candidate {i}' for i in range(301)) + '\n'})
        code, contract = self.host_skills()
        directory = self.packet()
        prompt = (directory / 'prompt.txt').read_text()
        policy_start = prompt.index('--- Begin full target policy ---')
        policy_end = prompt.index('--- End full target policy ---')
        brief_start = prompt.index('--- Begin brief context ---')
        self.assertIn('Project policy.', prompt[policy_start:policy_end])
        self.assertLess(policy_end, brief_start)
        self.assertNotIn('candidate 300', prompt)
        reads = prompt.split('Read every line of this list before the verdict, using read with :raw exactly as shown:\n', 1)[1]
        reads = reads.split('Follow the bundled Fleet policy', 1)[0].splitlines()
        expected = []
        for path in (directory / 'diff.patch', code, contract):
            lines = path.read_text().splitlines()
            start = 1
            while start <= len(lines):
                end = min(start + 299, len(lines))
                expected.append(f'{path}:{start}-{end}:raw')
                start = end + 1
        self.assertEqual(reads, expected)

    def test_large_policy_is_prompt_input_not_a_required_read(self):
        policy = ('policy line\n' * 15000).encode()
        self.prepare(target_changes={'.omp/skills/fleet/references/review-policy.md': policy})
        directory = self.packet()
        checked = self.check(directory)
        self.assertEqual(checked.returncode, 0, checked.stderr)
        session = (directory / 'session/reviewer.jsonl').read_text()
        self.assertNotIn('target-policy.md', session)
        prompt = directory / 'prompt.txt'
        prompt.write_text(prompt.read_text().replace('policy line', 'changed policy line', 1))
        review_input = json.loads((directory / 'review-input.json').read_text())
        review_input['sha256']['prompt.txt'] = hashlib.sha256(prompt.read_bytes()).hexdigest()
        (directory / 'review-input.json').write_text(json.dumps(review_input))
        self.assert_refused(self.check(directory), 'prompt differs from the pinned template')

    def test_checker_requires_main_supplied_coordinates(self):
        self.prepare()
        directory = self.packet()
        for args, reason in (
            ((), 'usage: bash check-review.sh DIR PR_NUMBER OWNER/REPO TARGET_BRANCH'),
            (('2', 'owner/project', 'main'), 'review packet PR number differs'),
            (('1', 'other/project', 'main'), 'review packet repository differs'),
            (('1', 'owner/project', 'release'), 'review packet target branch differs'),
        ):
            with self.subTest(args=args):
                result = self.invoke(self.consumer / CHECK_REVIEW, directory, *args)
                self.assert_refused(result, reason)

    def test_checker_rejects_packet_selected_branch_before_sourcing_target_runner(self):
        marker_old = self.scratch / 'old-runner-marker'
        marker_new = self.scratch / 'new-runner-marker'
        runner = self.consumer / RUN_REVIEW
        runner.write_text(runner.read_text() + '\ntest -z "${MARKER_OLD:-}" || : > "$MARKER_OLD"\n')
        self.prepare()
        self.git('switch', '-q', 'main')
        self.git('switch', '-qc', 'release')
        runner.write_text(runner.read_text() + '\ntest -z "${MARKER_NEW:-}" || : > "$MARKER_NEW"\n')
        self.git('add', str(RUN_REVIEW))
        self.git('commit', '-qm', 'changed target runner')
        self.git('switch', '-q', 'change')
        env = {'MARKER_OLD': str(marker_old), 'MARKER_NEW': str(marker_new)}
        refused = self.check(self.packet(), branch='release', **env)
        self.assert_refused(refused, 'review packet target branch differs')
        self.assertFalse(marker_old.exists())
        self.assertFalse(marker_new.exists())
        checked = self.check(self.packet(), **env)
        self.assertEqual(checked.returncode, 0, checked.stderr)
        self.assertTrue(marker_old.exists())
        self.assertFalse(marker_new.exists())

    def test_exact_run_in_consumer_and_stale_target(self):
        self.prepare()
        retarget = 'ssh://git@retarget.invalid/fork/project.git'
        directory = self.packet(self.run_review(RETARGET_ORIGIN=retarget))
        self.assertEqual((directory / 'origin-url').read_text().strip(), self.origin)
        self.assertEqual((directory / 'tree/change.txt').read_text(), 'candidate change\n')
        self.assertIn('Binary files a/late.bin and b/late.bin differ\n', (directory / 'diff.patch').read_text())
        self.assertIn('Project policy.', (directory / 'target-policy.md').read_text())
        checked = self.check(directory)
        self.assertEqual(checked.returncode, 0, checked.stderr)
        self.assertTrue(checked.stdout.startswith('Builder context:\n| Project invariants and non-goals.\n| \n'))
        self.assertIn('Pinned head files opened with read:\nchange.txt\n\n'
                      'Pinned head files matched only by grep (0; first 10):\n(none)\n', checked.stdout)
        self.assertIn('(no host skills listed)', checked.stdout)
        self.assertIn('Other review runs of this head on this host:\n(none)\n', checked.stdout)
        self.assertIn('Main still checks by hand:', checked.stdout)
        self.assertEqual(checked.stdout.splitlines()[-1], 'PASS')
        review_input = json.loads((directory / 'review-input.json').read_text())

        self.git('switch', '-q', 'main')
        newer = self.commit({'target-only.txt': 'target advanced\n'})
        self.git('switch', '-q', 'change')
        self.assert_refused(self.check(directory), 'live target tip moved')
        self.git('remote', 'set-url', 'origin', self.origin)
        self.assert_refused(self.run_review(), 'review head must contain the pinned target tip')
        self.check_publication(self.consumer, self.env, directory, review_input, newer)
        self.check_fleet_publication(self.consumer, self.env, directory, review_input, newer)

    def test_packet_round_trips_between_default_and_nondefault_diff_settings(self):
        old = 'before\n\n' + ''.join(f'context {i}\n' for i in range(12)) + 'end\n'
        new = old.replace('before', 'after').replace('end', 'finish')
        moved = 'Original content to recognize the rename.\n' * 10
        self.prepare(
            target_changes={'.gitattributes': 'change.txt diff=example\nlate.bin -diff\n',
                            'change.txt': old, 'old name.txt': moved, 'café.txt': 'before\n'},
            head_changes={'change.txt': new, 'old name.txt': None, 'new name.txt': moved + 'edited\n',
                          'café.txt': 'after\n'},
        )
        standard = self.packet()
        ordering = self.scratch / 'order'
        ordering.write_text('change.txt\ncafé.txt\n')
        attributes = self.scratch / 'attributes'
        attributes.write_text('change.txt -diff\n')
        xdg_config = self.scratch / 'xdg-config'
        default_attributes = xdg_config / 'git/attributes'
        default_attributes.parent.mkdir(parents=True)
        default_attributes.write_text('café.txt -diff\n')
        settings = {
            'diff.context': '0', 'diff.interHunkContext': '30', 'diff.noprefix': 'true',
            'diff.mnemonicPrefix': 'true', 'diff.algorithm': 'histogram', 'diff.renames': 'false',
            'diff.renameLimit': '1', 'diff.indentHeuristic': 'false', 'diff.orderFile': str(ordering),
            'core.abbrev': '5', 'core.quotePath': 'false', 'diff.suppressBlankEmpty': 'true',
            'diff.wsErrorHighlight': 'all', 'diff.statGraphWidth': '4', 'core.bigFileThreshold': '1',
            'core.attributesFile': str(attributes), 'diff.example.binary': 'true',
        }
        for key, value in settings.items():
            self.git('config', key, value)
        changed = {'GIT_DIFF_OPTS': '--unified=1', 'COLUMNS': '32', 'XDG_CONFIG_HOME': str(xdg_config)}
        with self.subTest(direction='default runner, configured checker'):
            checked = self.check(standard, **changed)
            self.assertEqual(0, checked.returncode, checked.stderr)
            self.assertEqual('PASS', checked.stdout.splitlines()[-1])
        configured = self.packet(self.run_review(**changed))
        for key in settings:
            self.git('config', '--unset', key)
        with self.subTest(direction='configured runner, default checker'):
            checked = self.check(configured)
            self.assertEqual(0, checked.returncode, checked.stderr)
            self.assertEqual('PASS', checked.stdout.splitlines()[-1])

    def test_packet_from_blobless_clone_reads_missing_base_blob(self):
        self.prepare(target_changes={'change.txt': 'before change\n'})
        upstream = self.consumer
        old_blob = self.git('rev-parse', 'main:change.txt')
        self.git('config', 'uploadpack.allowFilter', 'true')
        self.git('config', 'uploadpack.allowAnySHA1InWant', 'true')
        self.consumer = self.scratch / 'blobless'
        subprocess.run(
            ['git', 'clone', '-q', '--filter=blob:none', '--no-local', '--branch', 'change',
             upstream.as_uri(), str(self.consumer)], env=self.env, check=True, capture_output=True,
        )
        self.git('remote', 'set-url', 'origin', self.origin)
        self.assertIn(f'?{old_blob}', self.git(
            'rev-list', '--objects', '--missing=print', self.target).splitlines())

        directory = self.packet()
        self.assertIn('-before change\n+candidate change\n', (directory / 'diff.patch').read_text())
        checked = self.check(directory)
        self.assertEqual(0, checked.returncode, checked.stderr)
        self.assertEqual('PASS', checked.stdout.splitlines()[-1])

    def test_binary_summaries_print_both_paths_without_refusing(self):
        deleted = 'ancien résumé.md'
        added = 'new café.png'
        renamed_from = 'avant été.bin'
        renamed_to = 'après été.bin'
        binary = b'\0row\n' * 100
        picture = base64.b64decode(
            'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jR5sAAAAASUVORK5CYII=')
        self.prepare(
            target_changes={deleted: '# Old guide\n'.encode('utf-16'), renamed_from: binary},
            head_changes={deleted: None, added: picture, renamed_from: None, renamed_to: binary + b'\0new\n',
                          'change.txt': 'Binary files a/pretend and b/pretend differ\n'})
        directory = self.packet()
        patch = (directory / 'diff.patch').read_text()
        self.assertIn('rename from ', patch)
        self.assertIn('+Binary files a/pretend and b/pretend differ\n', patch)
        checked = self.check(directory)
        self.assertEqual(checked.returncode, 0, checked.stderr)
        self.assertEqual(checked.stdout.splitlines()[-1], 'PASS')
        heading = 'Binary summaries in diff.patch (old and new paths):\n'
        self.assertIn(heading, checked.stdout)
        listing = checked.stdout.split(heading)[1].split('\n\n')[0]
        self.assertCountEqual(listing.splitlines(), [
            f'"a/{deleted}" and /dev/null',
            f'/dev/null and "b/{added}"',
            f'"a/{renamed_from}" and "b/{renamed_to}"',
            'a/late.bin and b/late.bin',
        ])

    def test_no_binary_summaries_when_only_hunk_text_matches(self):
        self.prepare(head_changes={'late.bin': b'payload\n' * 1024 + b'\0before\n',
                                   'change.txt': 'Binary files a/pretend and b/pretend differ\n'})
        checked = self.check(self.packet())
        self.assertEqual(checked.returncode, 0, checked.stderr)
        self.assertIn('Binary summaries in diff.patch (old and new paths):\n(none)\n', checked.stdout)
        self.assertEqual(checked.stdout.splitlines()[-1], 'PASS')

    def test_sibling_runs_report_exit_and_verdict_without_overriding_selected_pass(self):
        self.prepare()
        directory = self.packet()
        prefix = directory.name.rsplit('.', 1)[0]
        session = (directory / 'session/reviewer.jsonl').read_text()
        for name, exit_code, log in (
            (f'{prefix}.unfinished', None, None),
            (f'{prefix}.withhold', '0\n', session.replace('"text":"PASS"', '"text":"WITHHOLD"')),
            (f'{prefix}.damaged', '17\n', session + '{\n'),
            (f'{prefix.replace("-pr1-", "-pr2-")}.other-pr', '0\n', session),
            (f'{prefix.replace(self.head, self.target)}.other-head', '0\n', session),
        ):
            other = directory.with_name(name)
            other.mkdir()
            if exit_code is not None:
                (other / 'reviewer-exit').write_text(exit_code)
            if log is not None:
                (other / 'session').mkdir()
                (other / 'session/reviewer.jsonl').write_text(log)
            os.utime(other, (1735689600, 1735689600))
        checked = self.check(directory)
        self.assertEqual(0, checked.returncode, checked.stderr)
        self.assertEqual('PASS', checked.stdout.splitlines()[-1])
        heading = 'Other review runs of this head on this host:\n'
        self.assertIn(heading, checked.stdout)
        rows = [line.split(' | ', 3) for line in checked.stdout.split(heading)[1].split('\n\n')[0].splitlines()]
        self.assertCountEqual(
            [(path, state, verdict) for path, _, state, verdict in rows],
            [(f'| {prefix}.{suffix}', state, verdict) for suffix, state, verdict in (
                ('unfinished', 'unfinished', 'no verdict'),
                ('withhold', 'exit 0', 'WITHHOLD'),
                ('damaged', 'exit 17', 'verdict not readable'),
            )],
        )
        for _, stamp, _, _ in rows:
            self.assertTrue(stamp.startswith('2025-01-01 00:00:00'), stamp)

    def test_review_runs_use_github_spelling_and_find_case_variant_siblings(self):
        self.prepare()
        first = self.packet()
        canonical = 'https://github.com/Owner/Project/pull/1'
        other_env = {'LIVE_PR': json.dumps(self.pr | {'url': canonical})}
        second = self.packet(self.run_review(repo='Owner/Project', **other_env), repo_slug='Owner+Project')
        log = second / 'session/reviewer.jsonl'
        self.write_session(log, log.read_text().splitlines(), verdict='WITHHOLD')

        for packet, sibling, code, verdict, sibling_verdict in (
            (first, second, 0, 'PASS', 'WITHHOLD'),
            (second, first, 3, 'WITHHOLD', 'PASS'),
        ):
            with self.subTest(verdict=verdict):
                checked = self.check(packet, **other_env)
                self.assertEqual(code, checked.returncode, checked.stderr)
                self.assertEqual(verdict, checked.stdout.splitlines()[-1])
                row, = [line.split(' | ', 3) for line in checked.stdout.splitlines()
                        if line.startswith(f'| {sibling.name} | ')]
                self.assertEqual(row[2:], ['exit 0', sibling_verdict])

        self.packet(self.run_review(repo='OWNER/pRoJeCt'))

    def test_wrong_origin_rewrite_or_unauthorized_pr_stops_before_fetch(self):
        self.prepare()
        for pr_changes, branch, reason in (
            ({'baseRefName': 'release'}, 'main', 'base does not match'),
            ({'url': 'https://github.com/other/project/pull/1'}, 'main', 'different PR'),
            ({'headRefOid': self.target}, 'main', 'HEAD does not match'),
            ({}, '', 'invalid target branch'),
        ):
            with self.subTest(reason=reason):
                self.assert_refused(self.run_review(branch, LIVE_PR=json.dumps(self.pr | pr_changes)), reason)
                self.assertFalse((self.scratch / 'fetched').exists())
        self.git('remote', 'set-url', 'origin', 'https://github.com/fork/project.git')
        self.assert_refused(self.run_review(), 'origin does not match')
        self.git('remote', 'set-url', 'origin', 'shortcut:project')
        self.git('config', f'url.{self.origin}.insteadOf', 'shortcut:project')
        self.git('config', 'url.ssh://git@retarget.invalid/fork/project.git.insteadOf', self.origin)
        self.assert_refused(self.run_review(), 'Git rewrites the verified review URL')
        self.assertFalse((self.scratch / 'fetched').exists())

    def test_requires_git_attr_source(self):
        self.prepare()
        git = shlex.quote(shutil.which('git'))
        self.executable('git', f'for arg do case \"$arg\" in --attr-source=*) exit 129;; esac; done\nexec {git} \"$@\"\n')
        self.assert_refused(self.run_review(), 'requires Git 2.41+ with --attr-source')

    def test_target_attributes_are_pinned_and_bom_objects_stay_private(self):
        self.prepare(target_changes={
            '.gitattributes': '\ufeff* -diff\n',
            'nested/.gitattributes': '\ufeffencoded.txt diff\n',
            'nested/encoded.txt': b'\0before\n',
        }, head_changes={'nested/.gitattributes': None, 'nested/encoded.txt': b'\0after\n'})
        objects = self.git('count-objects', '-v')
        directory = self.packet()
        patch = (directory / 'diff.patch').read_bytes()
        self.assertIn(b'-\xef\xbb\xbfencoded.txt diff\n', patch)
        self.assertIn(b'-\0before\n+\0after\n', patch)
        self.assertEqual(self.check(directory).returncode, 0)
        self.assertEqual(self.git('count-objects', '-v'), objects)
        self.assertEqual(self.git('status', '--porcelain'), '')

    def test_refuses_candidate_bom_and_missing_listed_policy(self):
        self.prepare(head_changes={'nested/.gitattributes': '\ufeff*.txt diff\n'})
        self.assert_refused(self.run_review(), 'remove the UTF-8 BOM from candidate attributes nested/.gitattributes')
        self.git('switch', '-q', 'main')
        self.target = self.commit({'project-rules.md': None})
        self.git('switch', '-q', 'change')
        self.git('merge', '--no-edit', 'main')
        self.env['LIVE_PR'] = json.dumps(self.pr | {'headRefOid': self.git('rev-parse', 'HEAD')})
        self.assert_refused(self.run_review(), 'pinned policy is missing or not a regular file: project-rules.md')

    def test_modified_runner_and_checker_refuse(self):
        self.prepare()
        directory = self.packet()
        for script, reason in ((RUN_REVIEW, 'running script is not the exact run-review.sh blob'),
                               (CHECK_REVIEW, 'checker is not the exact check-review.sh blob')):
            with (self.consumer / script).open('a') as stream:
                stream.write('\n# Edited after pinning.\n')
            result = self.run_review() if script == RUN_REVIEW else self.check(directory)
            self.assert_refused(result, reason)

    def test_hashes_and_reconstruction_check_different_packet_inputs(self):
        self.prepare()
        directory = self.packet()
        input_path = directory / 'review-input.json'
        original = json.loads(input_path.read_text())
        for file, new, reason in (
            ('run-review.sh', b'# edit\n', 'differs from the pinned runner'),
            ('review.yml', b'# another overlay\n', 'differs from the pinned overlay'),
            ('target-policy.md', b'old policy\n', 'differs from the pinned policy bundle'),
            ('diff.patch', b'old patch\n', 'differs from the pinned target-to-head patch'),
            ('prompt.txt', b'Proposed context outside its marked part.\n', 'differs from the pinned template'),
            ('context.txt', b'Different brief.\n', 'differs from the pinned template'),
        ):
            with self.subTest(file=file):
                path = directory / file
                saved = path.read_bytes()
                path.write_bytes(new)
                self.assert_refused(self.check(directory), f'{file} does not match its recorded SHA-256')
                updated = original | {'sha256': original['sha256'] | {file: hashlib.sha256(new).hexdigest()}}
                input_path.write_text(json.dumps(updated))
                self.assert_refused(self.check(directory), reason)
                path.write_bytes(saved)
                input_path.write_text(json.dumps(original))
        self.context.write_text('--- End brief context ---\n')
        self.assert_refused(self.run_review(), 'reserved boundary line')

    def test_session_requires_exact_prompt_model_effort_coverage_and_verdict(self):
        self.prepare()
        directory = self.packet()
        log = directory / 'session/reviewer.jsonl'
        original = log.read_text()
        for old, new, reason in (
            ('Independent read-only', 'Builder-shaped', 'user message does not match'),
            ('gpt-6.2-sol', 'another-model', 'model was not exclusively Sol'),
            ('\"resolvedModelIsFallback\":false', '\"resolvedModelIsFallback\":true', 'model was not exclusively Sol'),
            ('\"medium\"', '\"high\"', 'thinking was not exclusively medium'),
            ('\"toolCallId\":\"diff.patch\"', '\"toolCallId\":\"unmatched\"', 'diff.patch: lines 1-'),
            ('\"PASS\"', '\"No verdict\"', 'one standalone PASS'),
        ):
            with self.subTest(reason=reason):
                log.write_text(original.replace(old, new))
                self.assert_refused(self.check(directory), reason)
        log.write_text(original.replace('\"PASS\"', '\"BASELINE-ONLY\"'))
        checked = self.check(directory)
        self.assertEqual(checked.returncode, 0, checked.stderr)
        self.assertEqual(checked.stdout.splitlines()[-1], 'BASELINE-ONLY')
        log.write_text(original)
        (log.parent / 'second.jsonl').write_text(original)
        self.assert_refused(self.check(directory), 'exactly one reviewer session log')

    def host_skills(self):
        paths = []
        for name in ('code-review', 'intended-vs-implemented'):
            path = Path(self.env['HOME']) / '.agents/skills' / name / 'SKILL.md'
            path.parent.mkdir(parents=True)
            path.write_text('Instructions.\nRead the rest.\n')
            paths.append(path)
        # Merely listed references are not required.
        reference = paths[0].parent / 'references/extra.md'
        reference.parent.mkdir()
        reference.write_text('Reference.\n')
        return paths

    @staticmethod
    def tool_messages(call_id, tool, target, details=None, error=None, shown=None):
        call = {'type': 'toolCall', 'id': call_id, 'name': tool, 'arguments': {'path': str(target)}}
        result = {'role': 'toolResult', 'toolCallId': call_id, 'toolName': tool, 'isError': error is not None}
        if details is not None:
            result['details'] = details
        if error is not None or shown is not None:
            result['content'] = [{'type': 'text', 'text': error if error is not None else shown}]
        return [{'type': 'message', 'message': m} for m in ({'role': 'assistant', 'content': [call]}, result)]

    def file_read(self, path, numbers, *, raw=False, error=None, displayed=None, delivered=None):
        lines = path.read_text().removesuffix('\n').split('\n')
        text = '\n'.join(lines[n - 1] for n in numbers) if displayed is None else displayed
        return self.tool_messages(f'{path}:{numbers}', 'read', f'{path}:raw' if raw else path, {
            'raw': raw, 'totalLines': len(lines), 'meta': {'source': {'type': 'path', 'value': str(path)}},
            'displayContent': {'lineNumbers': list(numbers), 'text': text},
        }, error=error, shown=text if delivered is None else delivered)

    @staticmethod
    def write_session(log, original, *calls, verdict='PASS'):
        final = json.loads(original[-1])
        final['message']['content'][0]['text'] = verdict
        log.write_text('\n'.join([*original[:-1], *(json.dumps(event) for call in calls for event in call),
                                  json.dumps(final)]) + '\n')

    def test_content_coverage_accepts_overlapping_ordinary_reads_but_not_shortened_lines(self):
        long_line = 'first ' + 'x' * 6000 + ' last'
        self.prepare(head_changes={'change.txt': long_line + '\n'})
        directory = self.packet(self.run_review(OMIT_PATCH_READ='yes', FAKE_READ_RAW='false'))
        patch = directory / 'diff.patch'
        lines = patch.read_text().removesuffix('\n').split('\n')
        long_n = lines.index('+' + long_line) + 1
        log = directory / 'session/reviewer.jsonl'
        original = log.read_text().splitlines()
        first = self.file_read(patch, range(1, long_n))
        last = self.file_read(patch, range(long_n + 1, len(lines) + 1))
        complete = self.file_read(patch, range(long_n - 1, len(lines) + 1))
        self.write_session(log, original, first, complete)
        checked = self.check(directory)
        self.assertEqual(0, checked.returncode, checked.stderr)
        self.assertEqual('PASS', checked.stdout.splitlines()[-1])

        self.write_session(log, original, first, last)
        self.assert_refused(self.check(directory), f'diff.patch: lines {long_n} not proved')

        shortened = '+' + long_line[:768] + '…'
        for raw, displayed_short in ((False, True), (True, True), (False, False)):
            with self.subTest(raw=raw, displayed_short=displayed_short):
                cut = self.file_read(patch, [long_n], raw=raw,
                                     displayed=shortened if displayed_short else None, delivered=shortened)
                self.write_session(log, original, first, cut, last)
                self.assert_refused(self.check(directory), f'diff.patch: lines {long_n} not proved')

    def test_content_coverage_refuses_same_length_skill_change_after_read(self):
        self.prepare()
        skill, contract = self.host_skills()
        skill.write_bytes(b'Instructions.\r\nRead the rest.\r\n')
        directory = self.packet()
        log = directory / 'session/reviewer.jsonl'
        original = log.read_text().splitlines()
        shown = self.file_read(skill, [1, 2], raw=True, displayed='Instructions.\r\nRead the rest.\r\n',
                               delivered='Instructions.\nRead the rest.\n')
        self.write_session(log, original, shown, self.file_read(contract, [1, 2]))
        self.assertEqual(0, self.check(directory).returncode)
        skill.write_bytes(b'Instructions.\r\nRead the next.\r\n')
        self.assert_refused(self.check(directory), f'{skill}: lines 2 not proved')

    def test_source_only_change_requires_both_listed_skills(self):
        self.prepare(source_only=True)
        code, contract = self.host_skills()
        directory = self.packet()
        log = directory / 'session/reviewer.jsonl'
        original = log.read_text().splitlines()
        self.assertIn(f'code-review reference: {code.parent}/references/extra.md\n',
                      (directory / 'prompt.txt').read_text())
        for case, calls in (
            ('missing', ()),
            ('partial', (self.file_read(code, [1]),)),
            ('failed', (self.file_read(code, [1, 2], error='Access denied\nDetails'),)),
        ):
            with self.subTest(case=case):
                self.write_session(log, original, *calls)
                self.assert_refused(self.check(directory), f'{code}: lines')
        code_reads = (self.file_read(code, [1]), self.file_read(code, [2]))
        self.write_session(log, original, *code_reads)
        self.assert_refused(self.check(directory), f'{contract}: lines 1-2 not proved')
        self.write_session(log, original, *code_reads, self.file_read(contract, [1]))
        self.assert_refused(self.check(directory), f'{contract}: lines 2 not proved')
        self.write_session(log, original, *code_reads, self.file_read(contract, [1, 2]))
        checked = self.check(directory)
        self.assertEqual(checked.returncode, 0, checked.stderr)
        self.assertEqual(checked.stdout.splitlines()[-1], 'PASS')

        contract.unlink()
        directory = self.packet()
        log = directory / 'session/reviewer.jsonl'
        self.write_session(log, log.read_text().splitlines(), *code_reads)
        checked = self.check(directory)
        self.assertEqual(checked.returncode, 0, checked.stderr)
        self.assertEqual(checked.stdout.splitlines()[-1], 'PASS')

    def test_listed_contract_skill_removed_after_prompt_check_still_refuses(self):
        self.prepare(source_only=True)
        code, contract = self.host_skills()
        directory = self.packet()
        log = directory / 'session/reviewer.jsonl'
        self.write_session(log, log.read_text().splitlines(), self.file_read(code, [1, 2]))
        real_cmp = shlex.quote(shutil.which('cmp'))
        self.executable('cmp', f'''
{real_cmp} "$@" || exit $?
if [ "$#" = 3 ] && [ "${{2##*/}}" = prompt.txt ] && [ "${{3##*/}}" = prompt.txt ]; then
  rm -- {shlex.quote(str(contract))}
fi
''')
        checked = self.check(directory)
        self.assertFalse(contract.exists(), 'fixture must remove the skill after prompt comparison')
        self.assert_refused(checked, f'could not compare shown lines of {contract}')

    def test_docs_change_requires_both_listed_skills(self):
        self.prepare(head_changes={'docs/guide.md': 'Changed contract.\n'})
        code, contract = self.host_skills()
        directory = self.packet()
        log = directory / 'session/reviewer.jsonl'
        original = log.read_text().splitlines()
        self.write_session(log, original, self.file_read(code, [1, 2]))
        self.assert_refused(self.check(directory), f'{contract}: lines 1-2 not proved')
        self.write_session(log, original, self.file_read(code, [1, 2]), self.file_read(contract, [1, 2]))
        checked = self.check(directory)
        self.assertEqual(checked.returncode, 0, checked.stderr)
        self.assertEqual(checked.stdout.splitlines()[-1], 'PASS')

    def test_only_successful_head_file_results_count_and_failed_calls_are_listed(self):
        self.prepare()
        directory = self.packet(self.run_review(OMIT_HEAD_READ='yes'))
        log = directory / 'session/reviewer.jsonl'
        original = log.read_text().splitlines()
        def source(relative, **kwargs):
            return {'meta': {'source': {'type': 'path', 'value': str(directory / relative)}}, **kwargs}
        ignored = (
            self.tool_messages('directory', 'read', 'tree/dir', source('tree/dir', isDirectory=True)),
            self.tool_messages('outside', 'read', 'tree-copy/a.txt', source('tree-copy/a.txt')),
            self.tool_messages('failed-read', 'read', 'tree/change.txt',
                               source('tree/change.txt'), 'Read failed\nread error detail'),
        )
        self.write_session(log, original, *ignored)
        self.assert_refused(self.check(directory), 'successful file read or grep match below tree/')
        grep = self.tool_messages('grep-match', 'grep', 'tree', {
            'cwd': str(directory), 'files': ['tree/late.bin', 'tree/change.txt', 'tree/late.bin'],
        })
        failed_grep = self.tool_messages('failed-grep', 'grep', 'tree/typo', error='Search failed\nsearch error detail')
        failed_glob = self.tool_messages('failed-glob', 'glob', 'tree/{', error='Invalid glob\nextra detail')
        self.write_session(log, original, *ignored, grep, failed_grep, failed_glob)
        checked = self.check(directory)
        self.assertEqual(checked.returncode, 0, checked.stderr)
        self.assertIn('Pinned head files opened with read:\n(none)\n\n'
                      'Pinned head files matched only by grep (2; first 10):\nchange.txt\nlate.bin\n\n',
                      checked.stdout)
        self.assertIn('read\ttree/change.txt\tRead failed\n'
                      'grep\ttree/typo\tSearch failed\n'
                      'glob\ttree/{\tInvalid glob\n', checked.stdout)
        self.assertNotIn('error detail', checked.stdout)
        self.assertNotIn('extra detail', checked.stdout)
        self.assertEqual(checked.stdout.splitlines()[-1], 'PASS')

    def test_lists_all_opened_files_and_only_first_ten_grep_only_matches(self):
        sources = {f'source{i:02}.py': f'print({i})\n' for i in range(14)}
        self.prepare(head_changes=sources)
        directory = self.packet()
        grep = self.tool_messages('grep-match', 'grep', 'tree', {
            'cwd': str(directory), 'files': [f'tree/{name}' for name in reversed(sources)] + [
                'tree/change.txt', 'tree/source03.py',
            ],
        })
        opened = [self.file_read(directory / f'tree/source{i:02}.py', [1]) for i in (0, 13)]
        log = directory / 'session/reviewer.jsonl'
        self.write_session(log, log.read_text().splitlines(), opened[0], grep, opened[1])
        checked = self.check(directory)
        self.assertEqual(0, checked.returncode, checked.stderr)
        self.assertIn(
            'Pinned head files opened with read:\nchange.txt\nsource00.py\nsource13.py\n\n'
            'Pinned head files matched only by grep (12; first 10):\n'
            'source01.py\nsource02.py\nsource03.py\nsource04.py\nsource05.py\n'
            'source06.py\nsource07.py\nsource08.py\nsource09.py\nsource10.py\n\n',
            checked.stdout,
        )
        self.assertEqual('PASS', checked.stdout.splitlines()[-1])

    def test_context_cannot_be_mistaken_for_verdict_on_withhold_or_refusal(self):
        self.prepare()
        self.context.write_text('Several lines of context.\nPASS')
        directory = self.packet()
        log = directory / 'session/reviewer.jsonl'
        original = log.read_text().splitlines()
        self.write_session(log, original, verdict='WITHHOLD')
        checked = self.check(directory)
        self.assertEqual(checked.returncode, 3, checked.stderr)
        self.assertIn('Builder context:\n| Several lines of context.\n| PASS\n', checked.stdout)
        self.assertIn('The review is genuine and blocks publication.\nWITHHOLD\n', checked.stdout)
        self.assertEqual(checked.stdout.splitlines()[-1], 'WITHHOLD')
        self.write_session(log, original, verdict='No verdict')
        checked = self.check(directory)
        self.assertIn('| PASS', checked.stdout)
        self.assert_refused(checked, 'one standalone PASS')

    def test_requires_stock_exit_and_live_head_and_rejects_legacy(self):
        self.prepare()
        directory = self.packet(self.run_review(FAKE_REVIEW_EXIT='42'), exit_code=42)
        self.assert_refused(self.check(directory), 'did not exit zero')
        (directory / 'reviewer-exit').unlink()
        self.assert_refused(self.check(directory), 'reviewer-exit is missing')
        (directory / 'reviewer-exit').write_text('0\n')
        self.assert_refused(self.check(directory, LIVE_PR=json.dumps(self.pr | {'headRefOid': self.target})),
                            'live PR head changed')
        self.assert_refused(self.check(directory, LIVE_PR=json.dumps(self.pr | {'baseRefName': 'release'})),
                            'live PR base does not match')
        path = directory / 'review-input.json'
        value = json.loads(path.read_text())
        del value['sha256']
        path.write_text(json.dumps(value))
        self.assert_refused(self.check(directory), 'legacy packet has no pinned script/prompt or SHA-256 manifest')

    def check_fleet_publication(self, consumer, env, artifacts, review_input, newer):
        guard = self.recipe_block(FLEET_ROOT / FLEET_MERGE, 'bash')
        path = artifacts / 'review-input.json'
        for session, tip, expected in (('accepted-review', review_input['target_sha'], 0),
                                       ('wrong-session', review_input['target_sha'], 1),
                                       ('accepted-review', newer, 1)):
            with self.subTest(fleet_publication_tip=tip, session=session):
                path.write_text(json.dumps(review_input | {
                    'target_repo': 'cswenor/fleet', 'target_sha': tip, 'base_sha': tip,
                }))
                live = {'headRefOid': review_input['head_sha'],
                        'baseRef': {'name': 'main', 'target': {'oid': tip}}}
                result = subprocess.run(
                    ['bash', '-c', 'gh() { printf "%s\n" "$LIVE_PR"; }\n' + guard + '\ncheck_manual_pr'],
                    cwd=consumer, env=env | {'GATED_HEAD': review_input['head_sha'], 'GATED_BASE': tip,
                                             'GATED_SESSION': session, 'LIVE_PR': json.dumps(live),
                                             'PR_NUMBER': '1', 'REVIEW_DIR': str(artifacts)},
                    capture_output=True, text=True)
                self.assertEqual(result.returncode, expected, result.stderr)
                if expected:
                    self.assertIn('Withhold publication', result.stderr)
        path.write_text(json.dumps(review_input))

    def check_publication(self, consumer, env, artifacts, review_input, newer):
        recipe = consumer / MANUAL_MERGE
        guard = self.recipe_block(recipe, 'bash')
        target = review_input['target_sha']
        head = review_input['head_sha']
        env = env | {'REVIEW_DIR': str(artifacts), 'GATED_HEAD': head, 'GATED_BASE': target,
                     'GATED_TARGET': 'main', 'GATED_SESSION': 'accepted-review',
                     'REVIEW_REPO': 'owner/project', 'PR_NUMBER': '1'}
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

