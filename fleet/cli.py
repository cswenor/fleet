import argparse
import json
import os
import sys


def main():
    parser = argparse.ArgumentParser(prog='fleet')
    parser.add_argument('--config', default='fleet.yml')
    sub = parser.add_subparsers(dest='command', required=True)
    for cmd in ('status', 'may-start'):
        p = sub.add_parser(cmd)
        p.add_argument('--json', action='store_true')
        p.add_argument('--lane-log', action='store_true', help='preview lane-log state; never authorizes launch')
        p.add_argument('--drill-usage-file', help='test-only quota fixture; disables central push')
        p.add_argument('--debug', action='store_true', help='report GitHub request and 304 counts')
    p = sub.add_parser('serve')
    p.add_argument('--once', action='store_true')
    p.add_argument('--no-deliver', action='store_true', help='required: disables legacy supervisor inbox delivery')
    p.add_argument('--notify-orphan-prs', action='store_true',
                   help='opt in to deduplicated idle, unowned PR status to Main (requires --no-deliver)')
    p.add_argument('--require-log-mode', action='store_true',
                   help='refuse to serve if the config is not in disposable log mode')
    p.add_argument('--state-home', help='pin XDG_STATE_HOME before loading the supervisor config')
    p.add_argument('--push-status', action='store_true',
                   help='opt in to configured Central pushes in log mode (requires --no-deliver)')
    p.add_argument('--drill-usage-file', help='test-only quota fixture; disables central push')
    p.add_argument('--debug', action='store_true', help='report GitHub request and 304 counts per cycle')
    p = sub.add_parser('next', help='propose a ready task and verified slot; never launches')
    p.add_argument('--json', action='store_true')
    p = sub.add_parser('launch')
    p.add_argument('ref')
    p.add_argument('--slot')
    successor = p.add_mutually_exclusive_group()
    successor.add_argument('--resume-parked', action='store_true',
                           help='log mode only: resume the same ref after PARK retirement in the explicit --slot')
    successor.add_argument('--continue-merged', action='store_true',
                           help='log mode only: start the next piece after same-ref FRESH-READY and retire --pr')
    p.add_argument('--drill-usage-file', help='test-only additional launch withhold, never bypasses real quota')
    p.add_argument('--model', help='one-shot resolved provider/model; requires --thinking and an allowed pair')
    p.add_argument('--thinking', help='one-shot thinking level; requires --model')
    p = sub.add_parser('orca-restart', help='restart Orca from the initiating Main and verify preservation',
                       description='Journal one restart, preserve terminals/Run mail, and enqueue owner questions. '
                                   'Exit 0 only for verified completion or an unblocked read-only dry-run; otherwise 2.')
    p.add_argument('--plan', required=True, help='absolute path to private version-2 restart plan')
    p.add_argument('--dry-run', action='store_true', help='read-only preflight, exact actions and BEFORE capture')
    p = sub.add_parser('retire', help='Main retires one disposable log-mode launch')
    p.add_argument('--slot', required=True)
    p.add_argument('--launch', required=True, dest='launch_id')
    pr = p.add_mutually_exclusive_group()
    pr.add_argument('--pr', type=int,
                    help='known merged project PR; omit for an external merge recorded by thread result, '
                         'Pad-done investigation, completed PARK or historical startup probe')
    pr.add_argument('--attest-pr', type=int, help='Run-bound Main attests the exact merged PR; requires --evidence')
    pr.add_argument('--attest-no-pr', action='store_true',
                    help='Run-bound Main attests a settled Pad-done attempt without a merge; requires --evidence')
    pr.add_argument('--error-ended', action='store_true',
                    help='Run-bound Main retires a proven terminal error; requires --resume-note and --evidence')
    pr.add_argument('--abandon-unpublished', action='store_true',
                    help='Run-bound Main retires an idle unpublished launch under an owner hold; requires --evidence')
    p.add_argument('--resume-note', help='exact Pad resume comment ID for --error-ended')
    p.add_argument('--evidence', help='non-secret evidence for attested, error-ended or unpublished retirement')
    p = sub.add_parser('restart', description='A merge-based same-ref restart requires a Pad comment '
                       'starting with "TASK-N handoff: Next-Action: <action>" after the merge.')
    p.add_argument('ref')
    p.add_argument('--slot', required=True)
    p.add_argument('--finished-ref', required=True)
    p.add_argument('--no-pr-evidence', help='Main authorizes completed investigation without a PR; requires Pad done and settled result')
    p.add_argument('--model', help='one-shot next builder model; requires --thinking and an allowed pair')
    p.add_argument('--thinking', help='one-shot next builder thinking level; requires --model')
    p = sub.add_parser('relaunch', help='Main replaces an idle unfinished session of the same task')
    p.add_argument('ref')
    p.add_argument('--slot', required=True)
    p.add_argument('--reason', required=True)
    p.add_argument('--keep-uncommitted', action='store_true',
                   help='preserve tracked/staged WIP and identify it in the fresh builder prompt')
    p.add_argument('--model', help='one-shot replacement builder model; requires --thinking and an allowed pair')
    p.add_argument('--thinking', help='one-shot replacement builder thinking level; requires --model')
    p = sub.add_parser('reconcile', help='Main records evidence resolving an exact launch or unresolved dispatch')
    p.add_argument('--slot', required=True)
    p.add_argument('--launch', required=True, dest='launch_id', help='launch ID or reported unresolved dispatch ID')
    p.add_argument('--evidence', help='legacy only: non-secret proof of exit or impossible dispatch')
    p.add_argument('--seq', type=int, help='log mode only: exact committed sequence to reconcile')
    p.add_argument('--clear-fresh-plan', action='store_true',
                   help='legacy only: abandon an exact fresh-piece plan with a PARK conflict or no Pad identity')
    p = sub.add_parser('reattach', help='Main reattaches a resumed builder to its exact log-mode launch')
    p.add_argument('--slot', required=True)
    p.add_argument('--launch', required=True, dest='launch_id')
    p = sub.add_parser('lane-cutover', help='Main records final legacy lane dispositions before migration')
    action = p.add_subparsers(dest='cutover_command', required=True)
    claims = action.add_parser('claims', help='show the exact legacy claim summary and digest to review')
    p = action.add_parser('attest', help='record evidence for an exact, vacant legacy claim set')
    for command in (claims, p):
        command.add_argument('--pad-ref', required=True, metavar='TASK-N',
                             help='Pad task with the recorded claims and dispositions')
    p.add_argument('--digest', required=True, help='SHA-256 shown by lane-cutover claims')
    p.add_argument('--evidence', required=True, help='one-line disposition with exact STOP/PARK IDs and former receipt digests')
    p = sub.add_parser('carry', help='Main approves a prerequisite ref on an exact live launch')
    p.add_argument('--slot', required=True)
    p.add_argument('--launch', required=True, dest='launch_id')
    p.add_argument('--ref', required=True)
    p.add_argument('--evidence', required=True, help='non-secret explicit Main approval')
    p = sub.add_parser('critical-path', help='Main manages the local list of critical-path PRs')
    critical_commands = p.add_subparsers(dest='critical_command', required=True)
    for name in ('add', 'remove'):
        critical_commands.add_parser(name).add_argument('pr', type=int)
    critical_commands.add_parser('list')
    p = sub.add_parser('watch-pr')
    p.add_argument('number', type=int)
    p.add_argument('--repo', metavar='OWNER/REPO', help='watch a GitHub.com repository instead of the configured one')
    p.add_argument('--timeout', type=int, default=14400)
    p.add_argument('--interval', type=int, default=60)
    p.add_argument('--terminal', help='caller identity when ORCA_TERMINAL_HANDLE is unavailable')
    p.add_argument('--include-seen', action='store_true', help='re-emit an already returned initial event')
    p.add_argument('--debug', action='store_true', help='report GitHub request and 304 counts per poll')
    p = sub.add_parser('relays', help='read-only stale relay assessment; never consumes mail')
    relay_commands = p.add_subparsers(dest='relay_command', required=True)
    p = relay_commands.add_parser('clear-stale', help='assess a configured lane; cleanup is unavailable')
    p.add_argument('--terminal', required=True)
    p.add_argument('--dry-run', action='store_true', required=True)
    p = sub.add_parser('wait', help='wait for Run mail; recover read-only API outages for up to 30s',
                       description='Exit 0: messages; 3: timeout; 4: runtime recovered, rearm without replaying an ambiguous ack; 2: error/runtime_unavailable. Recovery is bounded to 30s; consuming checks are never retried.')
    p.add_argument('--timeout', type=int, default=900, help='checkpoint after 1–1800 seconds')
    p.add_argument('--wake-on', default='all',
                   help='comma-separated question,escalation,urgent,builder,status,all; builder holds relay-only deliveries until selected mail or timeout; deliveries stay whole')
    p.add_argument('--ack-run', help='acknowledge a processed Run delivery before waiting')
    p.add_argument('--terminal', help='caller identity when ORCA_TERMINAL_HANDLE is unavailable')
    p.add_argument('--interval', type=float, default=3, help='builder peek cadence, 1–30 seconds')
    p.add_argument('--loop', action='store_true', help='rearm internally on timeout/recovery; never repeat an ack')
    p.add_argument('--save', metavar='PATH', help='atomically save the full JSON result with mode 0600')
    p.add_argument('--summary', action='store_true', help='print delivery blocks with full bodies by default instead of JSON')
    p.add_argument('--bodies', action=argparse.BooleanOptionalAction, default=None,
                   help='print every full message body (default on with --summary)')
    p.add_argument('--legacy-history', action='store_true',
                   help='include read-only terminal history in body output (always retained in saved JSON)')
    p.add_argument('--auto-ack', action='store_true',
                   help='ack the previous fully printed/saved delivery on the next invocation')
    p = sub.add_parser('thread', help='Pad-backed terminal-builder task threads')
    commands = p.add_subparsers(dest='thread_command', required=True)
    t = commands.add_parser('open')
    t.add_argument('ref')
    t.add_argument('--slot')
    t = commands.add_parser('reopen', help='continue a settled attempt with recorded Main authorization')
    t.add_argument('ref')
    t.add_argument('--authorized-by', required=True, help='Main authorization message ID')
    t.add_argument('--reason', default='')
    t = commands.add_parser('question')
    t.add_argument('ref')
    t.add_argument('--body', required=True)
    t.add_argument('--subject')
    t = commands.add_parser(
        'report',
        help='send a typed action request; await Main via thread wait',
        description='Report text: one line per acceptance point—number or name, done with proof, or not done with reason, command tried and error; add one line for anything replaced, removed or repeated (tests/review runs).',
    )
    t.add_argument('ref')
    t.add_argument('--kind', required=True,
                   choices=('release_ready', 'review_request', 'ci_failed', 'result'))
    t.add_argument('--pr', type=int, required=True)
    t.add_argument('--head', required=True, help='full commit SHA')
    t.add_argument('--repo', metavar='OWNER/REPO', help='verify the head of a PR in another GitHub.com repository')
    t.add_argument('text')
    t = commands.add_parser('wait')
    t.add_argument('ref')
    t.add_argument('--timeout', type=int, default=900)
    t = commands.add_parser(
        'result',
        description='Result body: one line per acceptance point—number or name, done with proof, or not done with reason, command tried and error; add one line for anything replaced, removed or repeated (tests/review runs).',
    )
    t.add_argument('ref')
    t.add_argument('--body', required=True)
    t.add_argument('--repo', metavar='OWNER/REPO', help='attribute a merged external PR to this manual log-mode launch')
    t.add_argument('--pr', type=int, help='external PR number (requires --repo, --branch and --head)')
    t.add_argument('--branch', help='exact external source branch')
    t.add_argument('--head', help='full final external PR head SHA')
    t = commands.add_parser('reconcile-result', help='Main settles an unfinished log-mode result without sending')
    t.add_argument('ref', help='primary Pad reference of the launch')
    t.add_argument('--slot', required=True)
    t.add_argument('--launch', required=True, help='exact current launch ID')
    t = commands.add_parser('ready', help='report the next handoff after settling the current attempt')
    t.add_argument('ref', help='next Pad reference')
    t.add_argument('--body', default='')
    t.add_argument('--pr', type=int, help='log mode only: known merged PR; omit for a Pad-done investigation')
    t = commands.add_parser('needs-next', help='request a next ref after completed task settlement')
    t.add_argument('ref')
    t.add_argument('--pr', type=int, help='log mode only: known merged PR, or closed PR with a Pad-done No-PR result')
    t = commands.add_parser('parked', help='record PARK with a durable Pad resume note')
    t.add_argument('ref')
    t.add_argument('--resume-note', required=True, help='Pad resume comment ID on this task')
    t.add_argument('--repo-checkout', help='manual log mode only: private cross-repo Git checkout root')
    t = commands.add_parser('send', help='Main sends durable steering without terminal input')
    t.add_argument('ref')
    t.add_argument('--body', required=True)
    t.add_argument('--priority', action='store_true', help='refused until safe stock steering is available')
    t = commands.add_parser('check', help='show unacknowledged task steering, one JSON line per message')
    t.add_argument('ref')
    t.add_argument('--ack', help='acknowledge a steering token only after processing it')
    commands.add_parser('pending', help='Main lists unacknowledged and ambiguous steering per lane')
    t = commands.add_parser('stop', help='Main interrupts one proven OMP lane; never blindly retry')
    t.add_argument('ref')
    t.add_argument('--reason', required=True)
    t.add_argument('--timeout', type=int, default=120, help='bounded idle wait, 1–600 seconds')
    p = sub.add_parser('install-service')
    p.add_argument('--deliver', action='store_true', help=argparse.SUPPRESS)
    p.add_argument('--environment-file', help='private service token file (macOS: literal KEY=value)')
    sub.add_parser('central-serve')
    p = sub.add_parser('central-install-service')
    p.add_argument('--environment-file', required=True, help='private service token file (macOS: literal KEY=value)')
    p = sub.add_parser('review-bot', help='plan or explicitly apply a pinned per-project Review Bot installation')
    bot_commands = p.add_subparsers(dest='review_bot_command', required=True)
    for name in ('init', 'ruleset', 'deploy'):
        p = bot_commands.add_parser(name)
        p.add_argument('--config', default=argparse.SUPPRESS, help='private project config (also accepted globally)')
        action = p.add_mutually_exclusive_group()
        action.add_argument('--apply', action='store_true', help='explicitly perform the reviewed owner-authorized mutation')
        action.add_argument('--dry-run', action='store_true', help='show the read-only plan/diff (default)')
        if name in ('init', 'ruleset'):
            p.add_argument('--plan', metavar='PLAN_ID', help='required with --apply; use the ID of the exact dry-run you reviewed')
        if name == 'init':
            p.add_argument('--release', choices=('main', 'none'), default='main')
            p.add_argument('--timeout', type=int, default=600, help='owner-step timeout in seconds, 1–600')
    p = bot_commands.add_parser('arm', help='reverify live protection and arm native auto-merge as the Builder App')
    p.add_argument('--config', default=argparse.SUPPRESS, help='private project config (also accepted globally)')
    p.add_argument('pr', type=int)
    p.add_argument('--head', required=True, help='independently reviewed full current commit SHA')
    p = bot_commands.add_parser('status', help='observe exact deployed image, HTTPS health, Apps and webhook delivery metadata')
    p.add_argument('--config', default=argparse.SUPPRESS, help='private project config (also accepted globally)')
    args = parser.parse_args()
    if getattr(args, 'plan', None) is not None and args.command == 'review-bot' and not args.apply:
        parser.error('review-bot --plan requires --apply')
    # Sample the source checkout before loading any Fleet service modules.
    if args.command == 'serve' and args.no_deliver:
        from .deployment import capture
        deployment = capture()

    from .config import ProjectYamlError, load
    from .commands import CommandError
    from . import snapshot, state

    usage_token = None
    try:
        if args.command == 'serve' and not args.no_deliver:
            raise ValueError('legacy supervisor inbox delivery is retired; serve requires --no-deliver')
        if args.command == 'install-service' and args.deliver:
            raise ValueError('supervisor inbox delivery is retired; install-service does not allow --deliver')
        if args.command == 'wait' and args.summary and not args.save:
            raise ValueError('--summary requires --save to preserve complete mail payloads')
        if args.command in ('central-serve', 'central-install-service'):
            from . import central
            c = central.load(args.config, require_tokens=args.command == 'central-serve')
            if args.command == 'central-serve':
                central.serve(c)
            else:
                from .service import install_central
                print(json.dumps(install_central(c, args.environment_file)))
            return 0
        if getattr(args, 'lane_log', False):
            from . import lane_preview
            result = lane_preview.collect(load(args.config, require_orca=False))
            print(json.dumps(result, indent=2) if args.json else lane_preview.render(result, args.command))
            if args.command == 'may-start':
                return 0 if result['lane_capacity_available'] else 1
            return 1 if result['lane_log']['errors'] else 0
        if args.command == 'serve' and args.state_home is not None:
            if not os.path.isabs(args.state_home):
                raise ValueError('serve --state-home requires an absolute path')
            os.environ['XDG_STATE_HOME'] = args.state_home
        c = load(args.config)
        if args.command == 'serve' and args.require_log_mode and c.get('lane_log') != 'log':
            raise ValueError('serve --require-log-mode requires lane_log: log')
        if args.command == 'reattach':
            if c.get('lane_log') != 'log':
                raise ValueError('reattach is available only in disposable log mode')
            from .lane_reattach import reattach
            print(json.dumps(reattach(c, args.slot, args.launch_id)))
            return 0
        if c.get('lane_log') == 'log':
            if args.command == 'thread':
                from . import lane_threads
                try:
                    result = lane_threads.execute(c, args)
                except lane_threads.QuestionNotSent as e:
                    print(e, file=sys.stderr)
                    return 2
                if args.thread_command == 'check':
                    for message in result['messages']:
                        print(json.dumps(message))
                else:
                    print(json.dumps(result))
                return 3 if result.get('event') == 'timeout' else 0
            if args.command not in ('launch', 'retire', 'reconcile', 'serve', 'watch-pr',
                                    'status', 'wait', 'may-start', 'next', 'orca-restart',
                                    'relays', 'critical-path', 'review-bot', 'install-service'):
                raise ValueError('command unavailable in disposable log mode until full cutover')
        elif args.command == 'thread' and args.thread_command == 'reconcile-result':
            raise ValueError('thread reconcile-result is available only in disposable log mode')
        elif args.command == 'thread' and args.thread_command in ('ready', 'needs-next') and args.pr is not None:
            raise ValueError('thread ready/needs-next --pr is available only in disposable log mode')
        elif (args.command == 'thread' and args.thread_command == 'result'
              and any(v is not None for v in (args.repo, args.pr, args.branch, args.head))):
            raise ValueError('external merge attribution requires manual disposable log mode')
        elif args.command == 'thread' and args.thread_command == 'parked' and args.repo_checkout is not None:
            raise ValueError('thread parked --repo-checkout is available only in manual disposable log mode')
        from . import github_usage
        kind = ('supervisor' if args.command == 'serve' else
                getattr(args, 'review_bot_command', None) or args.command)
        usage_token = github_usage.configure(
            c, kind, pr=getattr(args, 'number', None) or getattr(args, 'pr', None) or getattr(args, 'attest_pr', None),
            ref=getattr(args, 'ref', None))
        if args.command == 'lane-cutover':
            from . import lane_cutover
            result = (lane_cutover.claims(c, pad_ref=args.pad_ref) if args.cutover_command == 'claims'
                      else lane_cutover.attest(c, args.digest, args.evidence, pad_ref=args.pad_ref))
            print(json.dumps(result, indent=2))
            return 0
        if args.command == 'retire':
            from .lane_retirement import retire
            print(json.dumps(retire(c, args.slot, args.launch_id, pr=args.pr,
                                    attest_pr=args.attest_pr, attest_no_pr=args.attest_no_pr,
                                    error_ended=args.error_ended, resume_note=args.resume_note,
                                    abandon_unpublished=args.abandon_unpublished, evidence=args.evidence), indent=2))
            return 0
        if args.command == 'review-bot':
            if args.review_bot_command == 'init':
                from .review_bot_apps import initialize
                result = initialize(c, apply=args.apply, plan_id=args.plan, release=args.release, timeout=args.timeout)
            elif args.review_bot_command == 'ruleset':
                from .review_bot_ruleset import ruleset
                result = ruleset(c, apply=args.apply, plan_id=args.plan)
            elif args.review_bot_command == 'deploy':
                from .review_bot_deploy import deploy
                result = deploy(c, apply=args.apply)
            elif args.review_bot_command == 'status':
                from .review_bot_status import status
                result = status(c)
            else:
                from .publication import arm
                result = arm(c, args.pr, args.head)
            print(json.dumps(result, indent=2))
            return 2 if result.get('blockers') else 0
        if getattr(args, 'debug', False):
            c['_github_debug'] = True
        if args.command == 'orca-restart':
            from .orca_restart import conduct
            result = conduct(c, args.plan, args.dry_run)
            print(json.dumps(result, indent=2))
            return 0 if result['event'] == 'complete' or (
                result['event'] == 'dry-run' and not result['blockers']) else 2
        if getattr(args, 'drill_usage_file', None):
            c['_drill_usage_file'] = args.drill_usage_file
        if args.command == 'relays':
            from .relays import clear_stale
            print(json.dumps(clear_stale(c, args.terminal, dry_run=args.dry_run)))
            return 0
        if args.command == 'thread':
            from . import threads
            if args.thread_command == 'stop':
                from .stop import stop
                print(json.dumps(stop(c, args.ref, args.reason, args.timeout)))
                return 0
            if args.thread_command in ('send', 'check', 'pending'):
                from . import steering
                if args.thread_command == 'send':
                    result = steering.send(c, args.ref, args.body, args.priority)
                elif args.thread_command == 'pending':
                    result = steering.pending(c)
                else:
                    result = steering.check(c, args.ref, args.ack)
                    for message in result['messages']:
                        print(json.dumps(message))
                    return 0
                print(json.dumps(result))
                return 0
            if args.thread_command == 'open':
                result = threads.open_thread(c, args.ref, args.slot)
            elif args.thread_command == 'reopen':
                result = threads.reopen(c, args.ref, args.authorized_by, args.reason)
            elif args.thread_command == 'question':
                result = threads.question(c, args.ref, args.body, args.subject)
                result = {**result, 'sent': True,
                          'notice': 'Question sent to the configured Run; no separate direct send '
                                    'is needed. Use fleet thread wait for the reply; follow up '
                                    'with reply/status in this same native subthread, not a new question.'}
            elif args.thread_command == 'report':
                if args.repo is not None:
                    raise ValueError('external reports require a disposable log-mode task thread')
                result = threads.report(c, args.ref, args.kind, args.pr, args.head, args.text)
            elif args.thread_command == 'wait':
                result = threads.wait(c, args.ref, args.timeout)
            elif args.thread_command == 'ready':
                result = threads.ready(c, args.ref, args.body)
            elif args.thread_command == 'needs-next':
                result = threads.needs_next(c, args.ref)
            elif args.thread_command == 'parked':
                from . import parking
                result = parking.parked(c, args.ref, args.resume_note)
            else:
                result = threads.result(c, args.ref, args.body)
            print(json.dumps(result))
            return 3 if result.get('event') == 'timeout' else 0
        if args.command == 'wait':
            from .mailbox import run_wait
            return run_wait(c, args)
        if args.command == 'serve':
            if args.push_status and c.get('lane_log') != 'log':
                raise ValueError('--push-status is only needed in log mode')
            from .supervisor import serve
            serve(c, once=args.once, deployment=deployment, push_status=args.push_status,
                  notify_orphan_prs=args.notify_orphan_prs)
            return 0
        if args.command == 'next':
            from .dispatcher import propose, render
            result = propose(c)
            print(json.dumps(result, indent=2) if args.json else render(result))
            return 0 if result['proposal'] else 1
        if args.command == 'reconcile':
            if c.get('lane_log') == 'log':
                if args.clear_fresh_plan:
                    raise ValueError('--clear-fresh-plan is available only in legacy mode')
                if args.seq is None or args.evidence is not None:
                    raise ValueError('log-mode reconcile requires --seq and does not accept --evidence')
                from .lane_reconcile import reconcile
                result = reconcile(c, args.slot, args.launch_id, args.seq)
            else:
                if args.evidence is None or args.seq is not None:
                    parser.error('legacy reconcile requires --evidence and does not accept --seq')
                from .dispatcher import reconcile
                result = reconcile(c, args.slot, args.launch_id, args.evidence, clear_fresh_plan=args.clear_fresh_plan)
            print(json.dumps(result, indent=2))
            return 0
        if args.command == 'carry':
            from .dispatcher import carry
            print(json.dumps(carry(c, args.slot, args.launch_id, args.ref, args.evidence), indent=2))
            return 0
        if args.command == 'critical-path':
            from .critical_path import manage
            print(json.dumps(manage(c, args.critical_command, getattr(args, 'pr', None))))
            return 0
        if args.command == 'launch':
            from .launcher import launch
            print(json.dumps(launch(c, args.ref, args.slot, model=args.model, thinking=args.thinking,
                                    resume_parked=args.resume_parked,
                                    continue_merged=args.continue_merged), indent=2))
            return 0
        if args.command == 'restart':
            from .restart import restart
            print(json.dumps(restart(c, args.ref, args.slot, args.finished_ref,
                                     model=args.model, thinking=args.thinking,
                                     no_pr_evidence=args.no_pr_evidence), indent=2))
            return 0
        if args.command == 'relaunch':
            from .restart import relaunch
            print(json.dumps(relaunch(c, args.ref, args.slot, args.reason,
                                      keep_uncommitted=args.keep_uncommitted,
                                      model=args.model, thinking=args.thinking), indent=2))
            return 0
        if args.command == 'watch-pr':
            if args.timeout < 1 or args.interval < 1 or args.number < 1:
                raise ValueError('watch-pr arguments must be positive')
            from .watcher import watch
            result = watch(c, args.number, args.timeout, args.interval,
                           terminal=args.terminal, include_seen=args.include_seen, repo=args.repo)
            print(json.dumps(result))
            return {'github_budget_deferred': 5, 'snapshot_unavailable': 6}.get(result.get('event'), 0)
        if args.command == 'install-service':
            from .service import install
            print(json.dumps(install(c, environment_file=args.environment_file)))
            return 0
        if c.get('lane_log') == 'log':
            if args.command == 'may-start':
                from .launcher import log_may_start
                result, requests = log_may_start(c)
                if c.get('_github_debug'):
                    print(json.dumps({'github_requests': requests}), file=sys.stderr)
                print(json.dumps(result))
                return 0 if result['may_start'] else 1
            s = snapshot.collect(c, shared_github=True, lane_projection=True)
        else:
            s = snapshot.collect(c, shared_github=True) if args.command == 'status' else snapshot.collect(c)
        if args.command == 'status':
            s['github_usage'] = github_usage.consumers(c)
        if c.get('_github_debug'):
            print(json.dumps({'github_requests': s.get('github_requests', {})}), file=sys.stderr)
        if args.command == 'may-start':
            result = snapshot.may_start(c, s)
            print(json.dumps(result))
            return 0 if result['may_start'] else 1
        print(json.dumps(s, indent=2) if args.json else snapshot.render(s))
        return 0 if not s['errors'] else 1
    except (ValueError, OSError, CommandError, ProjectYamlError) as e:
        if args.command == 'watch-pr':
            print(json.dumps({'pr': args.number, 'event': 'error', 'error': str(e),
                              'endpoint': getattr(e, 'endpoint', None)}))
            return 2
        prefix = 'DRILL ' if getattr(args, 'drill_usage_file', None) else ''
        print(f'{prefix}fleet: {e}', file=sys.stderr)
        return 4 if isinstance(e, state.LauncherBusy) else 2
    finally:
        if usage_token is not None:
            github_usage.reset(usage_token)


if __name__ == '__main__':
    sys.exit(main())
