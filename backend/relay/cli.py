import argparse
import json

from dotenv import load_dotenv

from .fixture import REPO, prepare
from .calibration import calibrate


def main():
    parser = argparse.ArgumentParser(prog="relay")
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("prepare").add_argument("--fixture", choices=["relay-shop"], default="relay-shop")
    commands.add_parser("calibrate")
    commands.add_parser("record-calibration")
    commands.add_parser("author")
    commands.add_parser("freeze").add_argument("--author-run", required=True)
    trial = commands.add_parser("run")
    trial.add_argument("--scenario", choices=["stale","fresh","readme"], required=True)
    trial.add_argument("--policy", choices=["baseline","validated","exclude_one","team_aware"], required=True)
    team_add = commands.add_parser("team-add")
    team_add.add_argument("--author", required=True)
    team_add.add_argument("--role", default="developer")
    team_add.add_argument("--topic", default="auth.logout")
    team_add.add_argument("--commit", default="A")
    team_add.add_argument("--files", required=True, help="Comma-separated fixture paths")
    team_add.add_argument("--summary", required=True)
    team_add.add_argument("--parent")
    team_sync = commands.add_parser("team-sync")
    team_sync.add_argument("--commit", default="B")
    team_sync.add_argument("--topic")
    replay_cmd = commands.add_parser("replay")
    replay_cmd.add_argument("--run", required=True)
    replay_cmd.add_argument("--exclude", choices=["M1"], default="M1")
    bench = commands.add_parser("benchmark")
    bench.add_argument("--plan", choices=["core","exploratory"], default="core")
    bench.add_argument("--seed", type=int, default=20261220)
    commands.add_parser("report")
    commands.add_parser("audit")
    commands.add_parser("dry-run")
    rp = commands.add_parser("replay-preview")
    rp.add_argument("--run", required=True)
    rp.add_argument("--policy", choices=["baseline","validated","exclude_one","team_aware"], default="exclude_one")
    rp.add_argument("--exclude", choices=["M1"], default="M1")
    er = commands.add_parser("export-run")
    er.add_argument("--run", required=True)
    er.add_argument("--format", choices=["json","md"], default="json")
    export = commands.add_parser("export")
    export.add_argument("--group", required=True)
    export.add_argument("--format", choices=["json","csv"], default="json")
    commands.add_parser("smoke").add_argument("--live", action="store_true", required=True)
    args = parser.parse_args()
    load_dotenv(".env")
    try:
        if args.action == "smoke":
            from .smoke import live
            result = live()
        elif args.action == "prepare":
            result = prepare()
        elif args.action=="calibrate":
            result = calibrate(REPO)
        else:
            from .ledger import Ledger
            from . import runner, experiment
            ledger=Ledger()
            if args.action=="record-calibration":
                result=experiment.calibration_recordings(ledger)
            elif args.action=="author":
                result=runner.author(ledger)
            elif args.action=="freeze":
                result=runner.freeze(ledger,args.author_run)
            elif args.action=="benchmark":
                result=experiment.benchmark(ledger,args.plan,args.seed)
            elif args.action=="report":
                result=experiment.report(ledger)
            elif args.action=="audit":
                result={"charges":experiment.reconcile_charges(ledger),"series":experiment.audit_report(ledger)}
            elif args.action=="dry-run":
                result=experiment.dry_run_plan(ledger)
            elif args.action=="replay-preview":
                result=runner.replay_preview(ledger,args.run,args.policy,args.exclude if args.policy=="exclude_one" else None)
            elif args.action=="export-run":
                result=experiment.export_sanitized(ledger,args.run,args.format)
                if args.format=="md":
                    print(result,end="")
                    return
            elif args.action=="export":
                result=experiment.compare(ledger,args.group)
                if args.format=="csv":
                    print(experiment.export_csv(result),end="")
                    return
            elif args.action=="team-add":
                from .memory import team_checkpoint
                prepare()
                files=[f.strip() for f in args.files.split(",") if f.strip()]
                entry=team_checkpoint(REPO,args.commit,args.author,args.role,args.topic,args.summary,files,args.parent)
                ledger.save_team_memory(entry)
                result=entry
            elif args.action=="team-sync":
                from .memory import sync_team_memory
                prepare()
                result=sync_team_memory(REPO,args.commit,ledger.list_team_memory(args.topic),args.topic)
            else:
                if args.action=="replay":
                    run,_=runner.replay(ledger,args.run,excluded=args.exclude)
                else:
                    excluded="M1" if args.policy=="exclude_one" else None
                    frozen=runner.preflight(ledger,args.scenario,args.policy,excluded)
                    run,_=ledger.create(frozen,args.policy,excluded)
                result=runner.run_trial(ledger,run)
        print(json.dumps(result, indent=2))
    except (ValueError, RuntimeError) as exc:
        parser.exit(2, str(exc) + "\n")


if __name__ == "__main__":
    main()
