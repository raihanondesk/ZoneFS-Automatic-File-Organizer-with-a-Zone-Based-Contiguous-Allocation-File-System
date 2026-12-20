"""ZoneFS launcher.

    python main.py                 open the window
    python main.py --background    start hidden and keep watching (used at log-in)
    python main.py evaluate        run the ZoneFS / first-fit / best-fit comparison
    python main.py --workspace DIR use another folder for the inbox, disk image and history

Only one ZoneFS runs at a time: opening it again brings the running window back.
"""
import argparse
from pathlib import Path

DEFAULT_WORKSPACE = Path(__file__).resolve().parent / "workspace"


def main() -> None:
    parser = argparse.ArgumentParser(description="ZoneFS automatic file organizer")
    parser.add_argument("command", nargs="?", default="gui", choices=["gui", "evaluate"])
    parser.add_argument("--workspace", default=str(DEFAULT_WORKSPACE))
    parser.add_argument("--background", action="store_true",
                        help="start with the window hidden and keep watching")
    args = parser.parse_args()
    if args.command == "gui":
        from zonefs.background import SingleInstance
        instance = SingleInstance()
        if not instance.acquire():
            return  # ZoneFS is already running; it has been asked to show its window
        from zonefs.gui import run
        run(args.workspace, background=args.background, instance=instance,
            main_py=Path(__file__).resolve())
    else:
        from zonefs.evaluate import main as evaluate
        evaluate(Path(args.workspace) / "evaluation")


if __name__ == "__main__":
    main()
