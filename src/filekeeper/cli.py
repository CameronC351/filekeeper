"""Command line entry point."""

from __future__ import annotations

import argparse
import logging
import os
import shutil
import subprocess
import sys

from . import __version__, config, doctor, paths, scheduler, secrets, wizard
from .config import ConfigError

log = logging.getLogger("filekeeper")


def _load():
    try:
        cfg, warnings = config.load()
    except ConfigError as exc:
        print(f"Config problem: {exc}", file=sys.stderr)
        raise SystemExit(2) from None
    for w in warnings:
        log.warning(w)
    return cfg


def cmd_run(args) -> int:
    from .runtime import AlreadyRunning, notify, setup_logging, single_instance
    from .state import State

    setup_logging(verbose=args.verbose, scheduled=args.scheduled)
    try:
        cfg, warnings = config.load()
    except ConfigError as exc:
        log.error("Config problem: %s", exc)
        if args.scheduled:
            notify("FileKeeper: settings problem", str(exc))
        return 2
    for w in warnings:
        log.warning(w)
    tasks = ["mail", "backup"] if args.task == "all" else [args.task]
    failed = False
    for task in tasks:
        try:
            with single_instance(task):
                state = State()
                try:
                    if task == "mail":
                        from .mail.runner import run_mail

                        results = run_mail(cfg, state, accounts=args.account, dry_run=args.dry_run,
                                           use_ai=not args.no_ai, interactive=not args.scheduled,
                                           limit=args.limit, rescan=args.rescan)
                        failed |= any(r.error or r.errors for r in results.values())
                        if cfg.uploads:
                            from .uploads import run_uploads

                            sent = run_uploads(cfg, state, scheduled=args.scheduled, dry_run=args.dry_run,
                                               progress=sys.stdout.isatty() and not args.scheduled, settle=0)
                            failed |= any(r.status in ("error", "partial") for r in sent)
                    elif task == "upload":
                        from .uploads import run_uploads

                        sent = run_uploads(cfg, state, names=args.upload, scheduled=args.scheduled,
                                           dry_run=args.dry_run, progress=sys.stdout.isatty() and not args.scheduled)
                        if not sent:
                            log.info("No upload destinations yet. Add one with `filekeeper add-upload`.")
                        failed |= any(r.status in ("error", "partial") for r in sent)
                    else:
                        from .backup import run_backups

                        results = run_backups(cfg, state, jobs=args.backup, scheduled=args.scheduled,
                                              dry_run=args.dry_run,
                                              progress=sys.stdout.isatty() and not args.scheduled)
                        failed |= any(r.status in ("error", "partial") for r in results)
                finally:
                    state.close()
        except AlreadyRunning:
            log.info("%s is already running; skipping this time", task)
        except Exception as exc:  # noqa: BLE001 - last line of defence for background runs
            log.exception("%s crashed", task)
            if args.scheduled and cfg.notify_on_error:
                notify("FileKeeper crashed", f"{task}: {exc}")
            failed = True
    if args.scheduled and not args.dry_run and cfg.updates.mode != "off":
        try:
            from . import updater
            from .ui.server import existing_instance

            state = State()
            try:
                line = updater.background(cfg, state, window_open=bool(existing_instance()))
            finally:
                state.close()
            if line:
                log.info(line)
        except Exception:  # noqa: BLE001 - looking for an update must never disturb the real work
            log.debug("update check failed", exc_info=True)
    return 1 if failed else 0


def cmd_setup(_args) -> int:
    try:
        return wizard.setup()
    except (KeyboardInterrupt, wizard.Cancelled):
        print("\nSetup stopped. Run `filekeeper setup` again any time.")
        return 130


def _interactive(fn) -> int:
    try:
        cfg = wizard.load_or_none()
        if cfg is None:
            print("No working config yet. Run `filekeeper setup` first.")
            return 1
        fn(cfg)
        if any(v != "not installed" for v in scheduler.status().values()):
            scheduler.install(cfg)  # pick up new accounts/backups
        return 0
    except (KeyboardInterrupt, wizard.Cancelled):
        print("\nStopped.")
        return 130


def cmd_reconnect(args) -> int:
    cfg = _load()
    account = cfg.account(args.name)
    if account:
        try:
            return 0 if wizard.reconnect_account(account) else 1
        except (KeyboardInterrupt, wizard.Cancelled):
            return 130
    job = cfg.backup(args.name)
    if job:
        from .backup import find_rclone, reconnect_remote

        rclone = find_rclone(cfg)
        if not rclone:
            print("rclone is not installed.")
            return 1
        print("A browser window will open; sign in again.")
        return reconnect_remote(rclone, job.remote)
    target = cfg.upload(args.name)
    if target:
        try:
            return 0 if wizard.reconnect_upload(cfg, target) else 1
        except (KeyboardInterrupt, wizard.Cancelled):
            return 130
    names = [a.name for a in cfg.mail.accounts] + [b.name for b in cfg.backups] + [u.name for u in cfg.uploads]
    print(f"No account, backup or upload destination called {args.name!r}. Known: {', '.join(names) or 'none'}")
    return 1


def cmd_schedule(args) -> int:
    problem = scheduler.supported()
    if args.action == "status":
        for task, text in scheduler.status().items():
            print(f"{task}: {text}")
        return 0
    if args.action == "remove":
        for path in scheduler.remove():
            print(f"Removed {path}")
        print("Background runs are off.")
        return 0
    if problem:
        print(problem)
        return 1
    cfg = _load()
    for line in scheduler.install(cfg):
        print(f"Scheduled {line}")
    if args.action == "install" and sys.platform == "darwin":
        print(f"\nRemember: give Full Disk Access to {os.path.realpath(sys.executable)} "
              "(`filekeeper doctor --open-settings`).")
    return 0


def cmd_safety_check(args) -> int:
    """Run files through the same safety checks as incoming mail (nothing is opened or run)."""
    from pathlib import Path

    from .safety import SAFE, SafetySettings, Scanner

    try:
        settings = config.load()[0].safety
    except ConfigError:
        settings = SafetySettings()
    scanner = Scanner(settings)
    unsafe = 0
    for name in args.files:
        path = Path(name).expanduser()
        try:
            data = path.read_bytes()
        except OSError as exc:
            print(f"{'ERROR':<11} {name}: {exc.strerror or exc}")
            unsafe += 1
            continue
        verdict = scanner.scan(path.name.removesuffix(".unsafe"), data)  # a held file is judged by its real name
        print(f"{verdict.status.upper():<11} {name}")
        for finding in verdict.findings:
            print(f"    - {finding.detail}  [{finding.code}]")
        unsafe += verdict.status != SAFE
    return 1 if unsafe else 0


def cmd_gui(args) -> int:
    from .ui.server import serve

    return serve(open_window=not args.no_window)


def cmd_ai(args) -> int:
    cfg = _load()
    word = "on" if cfg.ai.enabled else "off"
    who = {"codex": f"ChatGPT {cfg.ai.codex_model} through Codex", "anthropic": f"Claude {cfg.ai.model}"}[cfg.ai.provider]
    if args.action == "status":
        print(f"AI sorting is {word} ({who}).")
        return 0
    if args.action == "off":
        config.set_value(cfg.path, "ai", "enabled", False)
        print("AI sorting is off. Files go by your rules, sender folders and file type.")
        return 0
    if cfg.ai.provider == "codex":
        from .mail.ai import check_codex

        error = check_codex(cfg.ai)
        if error:
            print(error)
            return 1
    elif not secrets.anthropic_key():
        print("No Anthropic API key is stored; run `filekeeper setup-ai`.")
        return 1
    config.set_value(cfg.path, "ai", "enabled", True)
    print(f"AI sorting is on ({who}).")
    return 0


def cmd_folders(_args) -> int:
    from .mail.folders import FolderIndex

    cfg = _load()
    index = FolderIndex(cfg.mail.root, cfg.safety.quarantine_folder)
    modes = {"existing_and_new": "use my existing folders and make new ones when nothing fits",
             "existing_only": "only use folders that already exist",
             "classic": "ignore my folders (built-in folders only)"}
    print(f"Sorting: {modes[cfg.sorting.mode]}")
    print(f"Looking in: {cfg.mail.root}")
    if not index.paths:
        print("No folders there yet; FileKeeper will create them as files arrive.")
    for path in index.paths:
        print("  " + path)
    if index.truncated:
        print("  … (only the first folders are shown and used)")
    return 0


def cmd_update(args) -> int:
    from . import updater
    from .state import State

    cfg = _load()
    state = State()
    try:
        info = updater.check(cfg, state, force=True)
        if info["error"]:
            print(info["error"])
            return 1
        if not info["available"]:
            print(f"FileKeeper {info['current']} is the newest version." if info["latest"] else
                  "No update has been published yet.")
            return 0
        print(f"FileKeeper {info['latest']} is available (you have {info['current']}).")
        notes = [line for line in info["notes"].splitlines() if line.strip()][:8]
        if notes:
            print("\n".join("  " + line for line in notes))
        if args.check:
            return 0
        if not info["can_install"]:
            print(info["install_problem"] or "There's no download for this computer in that release.")
            if info["url"]:
                print(f"Download it from: {info['url']}")
            return 1
        if not args.yes and not wizard.ask_yes("Install it now?"):
            return 0
        shown = [0]

        def progress(got: int, total: int) -> None:
            if total and got * 10 // total > shown[0]:
                shown[0] = got * 10 // total
                print(f"  downloading… {shown[0] * 10}%", flush=True)

        print(updater.apply(cfg, state, relaunch=False, progress=progress))
        return 0
    except updater.UpdateError as exc:
        print(exc)
        return 1
    finally:
        state.close()


def cmd_config(args) -> int:
    path = paths.config_file()
    if args.action == "path":
        print(path)
        return 0
    if not path.exists():
        print("No config yet. Run `filekeeper setup`.")
        return 1
    if args.action == "show":
        print(path.read_text(encoding="utf-8"))
        return 0
    editor = os.environ.get("VISUAL") or os.environ.get("EDITOR")
    if editor:
        subprocess.run([*editor.split(), str(path)], check=False)
    elif sys.platform == "win32":
        subprocess.run(["notepad", str(path)], check=False)
    elif sys.platform == "darwin":
        subprocess.run(["open", "-t", str(path)], check=False)
    else:
        subprocess.run([shutil.which("nano") or "vi", str(path)], check=False)
    try:
        config.load()
        print("Config OK.")
    except ConfigError as exc:
        print(f"Config problem: {exc}")
        return 1
    return 0


def cmd_uninstall(args) -> int:
    for path in scheduler.remove():
        print(f"Removed {path}")
    if args.purge:
        for folder in doctor.purge():
            print(f"Deleted {folder}")
        print("Stored passwords and keys removed. Your saved attachments and backups were not touched.")
    else:
        print("Background runs removed. Settings were kept (use --purge to delete them).")
    if not os.environ.get("FILEKEEPER_UNINSTALLING"):
        print("To remove the program itself, run uninstall.sh from the FileKeeper folder.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="filekeeper",
        description="Safely saves email attachments into folders and backs up OneDrive (or other clouds) to external drives.",
    )
    p.add_argument("--version", action="version", version=f"filekeeper {__version__}")
    sub = p.add_subparsers(dest="command", required=True, metavar="command")

    g = sub.add_parser("gui", help="open the FileKeeper app window (this is what double-clicking the app does)")
    g.add_argument("--no-window", action="store_true", help="just print the address instead of opening a window")
    g.set_defaults(fn=cmd_gui)
    ai = sub.add_parser("ai", help="turn AI sorting on or off (or show its state)")
    ai.add_argument("action", choices=["on", "off", "status"], nargs="?", default="status")
    ai.set_defaults(fn=cmd_ai)
    sub.add_parser("folders", help="show the folders FileKeeper can sort into").set_defaults(fn=cmd_folders)
    up = sub.add_parser("update", help="check for a newer version and install it")
    up.add_argument("--check", action="store_true", help="only say whether a newer version exists")
    up.add_argument("-y", "--yes", action="store_true", help="install without asking")
    up.set_defaults(fn=cmd_update)
    sub.add_parser("setup", help="guided setup in the terminal").set_defaults(fn=cmd_setup)
    sub.add_parser("add-account", help="add an email account").set_defaults(
        fn=lambda a: _interactive(wizard.add_account))
    sub.add_parser("add-upload", help="send saved files to Google Drive, OneDrive, Dropbox, MediaFire, a folder…"
                   ).set_defaults(fn=lambda a: _interactive(wizard.add_upload))
    sub.add_parser("add-backup", help="add a OneDrive / cloud backup").set_defaults(
        fn=lambda a: _interactive(wizard.add_backup))
    sub.add_parser("setup-ai", help="set up AI sorting (ChatGPT through Codex)").set_defaults(
        fn=lambda a: _interactive(wizard.setup_ai))

    r = sub.add_parser("reconnect", help="re-enter a password or sign in again")
    r.add_argument("name", help="account or backup name")
    r.set_defaults(fn=cmd_reconnect)

    run = sub.add_parser("run", help="run now")
    run.add_argument("task", choices=["mail", "backup", "upload", "all"])
    run.add_argument("--dry-run", action="store_true", help="show what would happen; change nothing")
    run.add_argument("--limit", type=int, help="mail: stop after this many emails per account")
    run.add_argument("--account", action="append", help="mail: only this account (repeatable)")
    run.add_argument("--backup", action="append", help="backup: only this backup (repeatable)")
    run.add_argument("--upload", action="append", help="upload: only this destination (repeatable)")
    run.add_argument("--rescan", action="store_true",
                     help="mail: forget progress and rescan lookback_days (duplicates are not re-saved)")
    run.add_argument("--no-ai", action="store_true", help="mail: don't use AI sorting this run")
    run.add_argument("--scheduled", action="store_true", help=argparse.SUPPRESS)
    run.add_argument("-v", "--verbose", action="store_true")
    run.set_defaults(fn=cmd_run)

    sub.add_parser("status", help="what happened recently").set_defaults(fn=lambda a: doctor.status())
    d = sub.add_parser("doctor", help="check that everything works")
    d.add_argument("--open-settings", action="store_true", help="macOS: open the Full Disk Access settings")
    d.set_defaults(fn=lambda a: doctor.doctor(a.open_settings))
    lg = sub.add_parser("logs", help="show the recent log")
    lg.add_argument("-n", type=int, default=60)
    lg.set_defaults(fn=lambda a: doctor.tail_log(a.n))

    s = sub.add_parser("schedule", help="turn background runs on/off")
    s.add_argument("action", choices=["install", "remove", "status"])
    s.set_defaults(fn=cmd_schedule)

    sc = sub.add_parser("safety-check", help="check files the way incoming attachments are checked")
    sc.add_argument("files", nargs="+", metavar="FILE")
    sc.set_defaults(fn=cmd_safety_check)

    c = sub.add_parser("config", help="show, edit or locate the config file")
    c.add_argument("action", choices=["path", "show", "edit"])
    c.set_defaults(fn=cmd_config)

    u = sub.add_parser("uninstall", help="stop background runs (and optionally delete settings)")
    u.add_argument("--purge", action="store_true", help="also delete config, state, logs and stored passwords")
    u.set_defaults(fn=cmd_uninstall)
    return p


def _attach_console() -> None:
    """The Windows app has no console of its own; use the one it was started from so --help and results show."""
    if sys.platform != "win32":
        return
    import ctypes

    if ctypes.windll.kernel32.AttachConsole(-1):  # ATTACH_PARENT_PROCESS
        sys.stdout = open("CONOUT$", "w", encoding="utf-8", buffering=1)
        sys.stderr = open("CONOUT$", "w", encoding="utf-8", buffering=1)
    else:
        sys.stdout = sys.stderr = open(os.devnull, "w")


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    for stream in (sys.stdout, sys.stderr):  # the Windows console's legacy code page can't show ✓ or →
        if stream is not None and hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    if getattr(sys, "frozen", False) and (sys.stdout is None or sys.stderr is None):
        _attach_console()
    argv = [a for a in argv if not a.startswith("-psn_")]  # old macOS Finder adds this when launching an app
    if not argv:  # double-clicking the app
        argv = ["gui"]
    args = build_parser().parse_args(argv)
    if args.command not in ("run",):
        logging.basicConfig(level=logging.WARNING, format="%(message)s")
    return args.fn(args) or 0
