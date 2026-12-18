"""Write a backup result only after the backup job has verified its own output."""
import argparse
import json
import os
import time
from pathlib import Path


def write_result(storage_dir, *, status, label, offsite=False):
    from .extensions import BackupInput
    result=BackupInput(status=status,label=label,offsite=offsite,completed_at=int(time.time()))
    root=Path(storage_dir).resolve()
    root.mkdir(parents=True,exist_ok=True)
    target=root/".platform-backup.json"
    temporary=root/".platform-backup.tmp"
    temporary.write_text(result.model_dump_json(),encoding="utf-8")
    os.replace(temporary,target)


def main():
    from app.config import settings
    parser=argparse.ArgumentParser(description="Report a verified business backup result")
    parser.add_argument("--status",choices=["success","failed"],required=True)
    parser.add_argument("--label",required=True)
    parser.add_argument("--offsite",action="store_true")
    args=parser.parse_args()
    if not settings.platform_control_url:return
    write_result(settings.storage_dir,status=args.status,label=args.label,offsite=args.offsite)


if __name__=="__main__":main()
