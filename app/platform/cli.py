"""Local operator provisioning; passwords never appear in command arguments."""
from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import secrets
from pathlib import Path
from urllib.parse import urlsplit

from sqlalchemy import delete, select

from .app import clean_email, record
from .config import PlatformSettings
from .database import connect, initialize
from .models import Business, Operator, OperatorSession
from .security import digest, hash_password


async def run(args):
    cfg = PlatformSettings()
    if args.command == "local-setup" and (
        urlsplit(cfg.base_url).hostname not in {"localhost", "127.0.0.1", "::1"}
        or not cfg.database_url.startswith("sqlite+aiosqlite:")
    ):
        raise ValueError("Yerel kurulum yalnızca localhost ve ayrı SQLite platform DB'si içindir.")
    engine, sessions = connect(cfg.database_url)
    try:
        await initialize(engine, sessions)
        async with sessions() as session:
            if args.command == "local-setup":
                if await session.scalar(select(Operator.id).limit(1)):
                    print("Platform hesabı zaten var; değiştirilmedi. Giriş: " + cfg.base_url + "/platform")
                    return
                email, password = "admin@isletiyo.local", secrets.token_urlsafe(24)
                access_file = Path("deploy/platform-access.env")
                access_file.parent.mkdir(parents=True, exist_ok=True)
                with access_file.open("x", encoding="utf-8") as handle:
                    handle.write(f"ISLETIYO_LOGIN_URL={cfg.base_url}/platform\nISLETIYO_LOGIN_EMAIL={email}\nISLETIYO_LOGIN_PASSWORD={password}\n")
                session.add(Operator(email=email, name="Platform sahibi", password_hash=hash_password(password)))
                record(session, "local-cli", "operator_created", detail=email)
                await session.commit()
                print("Yerel platform hazır. Giriş bilgileri: " + str(access_file.resolve()))
                print("Giriş: " + cfg.base_url + "/platform")
            elif args.command in {"operator", "reset-password"}:
                email = clean_email(args.email)
                person = await session.scalar(select(Operator).where(Operator.email == email))
                if args.command == "operator" and person:
                    raise ValueError("Bu platform hesabı zaten var.")
                if args.command == "reset-password" and not person:
                    raise ValueError("Platform hesabı bulunamadı.")
                password = getpass.getpass("Yeni şifre (en az 12 karakter): ")
                if password != getpass.getpass("Yeni şifre tekrar: "):
                    raise ValueError("Şifreler eşleşmiyor.")
                hashed = hash_password(password)
                if person:
                    person.password_hash = hashed
                    person.failed_attempts = person.locked_until = 0
                    await session.execute(delete(OperatorSession).where(OperatorSession.operator_id == person.id))
                    record(session, "local-cli", "password_reset", detail=email)
                else:
                    if not args.name or not args.name.strip() or len(args.name) > 128:
                        raise ValueError("Hesap adı gerekli (en fazla 128 karakter).")
                    session.add(Operator(email=email, name=args.name.strip(), password_hash=hashed))
                    record(session, "local-cli", "operator_created", detail=email)
                await session.commit()
                print("Platform hesabı hazır. Giriş: " + cfg.base_url + "/platform")
            elif args.command == "tenant-bundle":
                business = await session.scalar(select(Business).where(Business.slug == args.slug))
                if not business or not business.panel_url:
                    raise ValueError("Önce panelde işletmeyi ve HTTPS panel adresini oluşturun.")
                if business.database_identity:
                    raise ValueError("Bağlı işletmeye yeni veritabanı paketi üretilemez.")
                output = Path(args.output).resolve()
                if output.exists():
                    raise ValueError("Hedef dizin zaten var; mevcut kurulumu değiştirmemek için yeni bir dizin seçin.")
                database_name = "isletiyo_" + business.slug.replace("-", "_")
                db_password, integration_key = secrets.token_urlsafe(32), secrets.token_urlsafe(40)
                values = {
                    "COMPOSE_PROJECT_NAME": "isletiyo-" + business.slug,
                    "POSTGRES_DB": database_name, "POSTGRES_USER": database_name,
                    "POSTGRES_PASSWORD": db_password,
                    "DATABASE_URL": f"postgresql+asyncpg://{database_name}:{db_password}@db:5432/{database_name}",
                    "EXPECTED_DATABASE_NAME": database_name,
                    "BUSINESS_NAME": business.name, "PANEL_BASE_URL": business.panel_url,
                    "PANEL_SESSION_SECRET": secrets.token_urlsafe(48),
                    "PLATFORM_CONTROL_URL": cfg.base_url,
                    "PLATFORM_TENANT_SLUG": business.slug, "PLATFORM_TENANT_KEY": integration_key,
                    "TELEGRAM_BOT_TOKEN": "", "TELEGRAM_BOT_USERNAME": "",
                    "TELEGRAM_WEBHOOK_SECRET": secrets.token_urlsafe(32),
                    "ANTHROPIC_API_KEY": "", "BOOTSTRAP_ADMIN_IDS": "", "PANEL_DEV_PASSWORD": "",
                }
                output.mkdir(parents=True)
                (output / ".env").write_text("\n".join(
                    f"{key}={json.dumps(value, ensure_ascii=False)}" for key, value in values.items()
                ) + "\n", encoding="utf-8")
                (output / "compose.yml").write_text(f"""services:
  db:
    image: postgres:16-alpine
    environment:
      POSTGRES_DB: ${{POSTGRES_DB}}
      POSTGRES_USER: ${{POSTGRES_USER}}
      POSTGRES_PASSWORD: ${{POSTGRES_PASSWORD}}
    volumes:
      - database:/var/lib/postgresql/data
    healthcheck:
      test: [CMD-SHELL, 'pg_isready -U "$${{POSTGRES_USER}}" -d "$${{POSTGRES_DB}}"']
      interval: 5s
      retries: 10
    restart: unless-stopped
  app:
    image: haz-expense-agent:latest
    env_file: .env
    ports:
      - "127.0.0.1:{args.port}:8000"
    volumes:
      - documents:/app/storage
    depends_on:
      db:
        condition: service_healthy
    restart: unless-stopped
volumes:
  database:
  documents:
""", encoding="utf-8")
                (output / "README.md").write_text(
                    f"# {business.name}\n\n"
                    "1. `.env` içinde bu işletmeye ait Telegram bot token/kullanıcı adı ve Anthropic anahtarını doldurun.\n"
                    "2. PLATFORM_CONTROL_URL işletme konteynerinden erişilebilir HTTPS adresi olmalı.\n"
                    f"3. HTTPS reverse proxy: {business.panel_url} → 127.0.0.1:{args.port}.\n"
                    "4. BotFather /setdomain ile işletmenin alan adını tanımlayın.\n"
                    "5. Bu dizinde `docker compose up -d` çalıştırın; ilk açılış kendi veritabanını migrate eder.\n"
                    "6. Platformda Bağlı durumu görününce Sahibini davet et ile davet oluşturun.\n\n"
                    "Bu paket henüz başlatılmadı. .env sır içerir; paylaşmayın. database/documents volume'larını yedekleyin.\n",
                    encoding="utf-8")
                business.integration_hash = digest(integration_key)
                business.last_seen = None
                business.version += 1
                record(session, "local-cli", "tenant_bundle_created", business.id)
                await session.commit()
                print("Kurulum paketi hazır (başlatılmadı): " + str(output))
            else:
                print("Platform veritabanı hazır.")
    finally:
        await engine.dispose()


def main():
    parser = argparse.ArgumentParser(description="İşletiyo platform kurulumu")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init")
    commands.add_parser("local-setup")
    for name in ("operator", "reset-password"):
        command = commands.add_parser(name)
        command.add_argument("--email", required=True)
        if name == "operator":
            command.add_argument("--name", required=True)
    bundle = commands.add_parser("tenant-bundle")
    bundle.add_argument("--slug", required=True)
    bundle.add_argument("--output", required=True)
    bundle.add_argument("--port", type=int, choices=range(1024,65536), metavar="PORT", required=True)
    args = parser.parse_args()
    try:
        asyncio.run(run(args))
    except ValueError as exc:
        parser.exit(1, str(exc) + "\n")


if __name__ == "__main__":
    main()
