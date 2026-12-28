import argparse
import asyncio
import sys

from .dataset import prepare
from .reporting import report
from .runner import run


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m evals")
    commands = parser.add_subparsers(dest="action", required=True)
    for action in ("validate", "plan", "run"):
        sub = commands.add_parser(action)
        sub.add_argument("--config", required=True)
        if action == "run":
            mode = sub.add_mutually_exclusive_group(required=True)
            mode.add_argument("--mock", action="store_true")
            mode.add_argument("--live", action="store_true")
            sub.add_argument("--resume")
            sub.add_argument("--reliable", action="store_true")
    commands.add_parser("status").add_argument("folder")
    commands.add_parser("report").add_argument("--input", required=True)
    args = parser.parse_args(argv)
    try:
        from pathlib import Path

        from . import reliable

        if args.action == "status":
            path = Path(args.folder)
            print(
                reliable.status(path if path.is_dir() else Path("eval_results") / path)
            )
            return 0
        if args.action == "report":
            stats = (
                reliable.rebuild(args.input)
                if (Path(args.input) / "attempts").exists()
                else report(args.input)
            )
            print("已重建报告，试验数", stats["overall"]["executed"])
            return 0
        plan = prepare(args.config)
        print(
            "评测模式",
            plan.config.mode,
            "任务",
            len(plan.cases),
            "试验",
            len(plan.trials),
        )
        if args.action == "plan":
            for trial in plan.trials:
                print(trial.trial_id, trial.case_id, trial.profile, trial.repetition)
        if args.action == "run":
            if args.reliable or args.resume or args.live:
                folder = asyncio.run(
                    reliable.run(plan, live=args.live, resume=args.resume)
                )
            else:
                folder = asyncio.run(run(plan, live=args.live))
            print("结果目录", folder)
            import json

            g = json.loads((folder / "metrics.json").read_text("utf8"))["overall"]
            print(
                "成功",
                g["successful"],
                "任务失败",
                g["failed"],
                "基础设施异常",
                g["infrastructure"],
            )
            if g["infrastructure"] or g["interrupted"]:
                return 1
        return 0
    except (KeyboardInterrupt, asyncio.CancelledError):
        return 130
    except Exception as exc:
        print(
            "评测失败，请检查配置、数据及输出目录。",
            type(exc).__name__,
            file=sys.stderr,
        )
        return 2
