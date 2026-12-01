"""Unattended entry point for Windows Task Scheduler: python run_weekly.py [--set-telegram]"""
import argparse
import getpass
import logging
import os
from pathlib import Path

from aic_page.automation import run_cycle
from aic_page.credentials import save_secret
from aic_page.keepawake import keep_awake
from aic_page.storage import Store

ROOT = Path(__file__).resolve().parent


def main():
    parser = argparse.ArgumentParser(description="Run one collect/draft/build/approve/schedule cycle.")
    parser.add_argument("--set-telegram", action="store_true", help="store BOT_TOKEN:CHAT_ID in Windows Credential Manager")
    args = parser.parse_args()
    if args.set_telegram:
        save_secret("telegram", getpass.getpass("BOT_TOKEN:CHAT_ID (hidden): "))
        print("Saved.")
        return
    store = Store(Path(os.environ.get("AUTOMATIONFACE_DATA_DIR", str(ROOT / "data"))))
    logging.basicConfig(filename=store.root / "automation.log", level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s", encoding="utf-8")
    with keep_awake():        # the task wakes the laptop; do not let it fall asleep again mid-run
        print(run_cycle(store))


if __name__ == "__main__":
    main()
