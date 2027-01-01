#!/usr/bin/env python3
"""Offline owner-password recovery for a local GraphSieve installation.

Run from the backend directory:
    python -m scripts.reset_owner_password

This intentionally has no HTTP/API entry point. Anyone able to run it already has
local filesystem access to the GraphSieve database and application environment.
"""
from __future__ import annotations

import getpass
import sys
from datetime import datetime

from app.db.database import SessionLocal
from app.db.models import User, AuthSession, AdultUnlock, AdultMediaUnlock, AdultSettingsUnlock
from app.security.auth import password_hasher


def main() -> int:
    with SessionLocal() as db:
        owners = db.query(User).filter(User.role == "owner").order_by(User.id).all()
        if not owners:
            print("В базе не найден аккаунт владельца.")
            return 1
        if len(owners) == 1:
            owner = owners[0]
        else:
            print("Найдено несколько владельцев:")
            for index, owner_row in enumerate(owners, 1):
                print(f"  {index}. {owner_row.username} (ID {owner_row.id})")
            choice = input("Номер аккаунта: ").strip()
            if not choice.isdigit() or not 1 <= int(choice) <= len(owners):
                print("Некорректный выбор.")
                return 1
            owner = owners[int(choice) - 1]

        print(f"Сброс пароля владельца: {owner.username}")
        first = getpass.getpass("Новый пароль (минимум 12 символов): ")
        if len(first) < 12 or len(first) > 256:
            print("Пароль должен содержать от 12 до 256 символов.")
            return 1
        second = getpass.getpass("Повтори новый пароль: ")
        if first != second:
            print("Пароли не совпадают.")
            return 1

        owner.password_hash = password_hasher.hash(first)
        now = datetime.utcnow()
        db.query(AuthSession).filter(AuthSession.user_id == owner.id).update(
            {AuthSession.revoked_at: now}, synchronize_session=False
        )
        db.query(AdultUnlock).filter(AdultUnlock.user_id == owner.id).delete(synchronize_session=False)
        db.query(AdultMediaUnlock).filter(AdultMediaUnlock.user_id == owner.id).delete(synchronize_session=False)
        db.query(AdultSettingsUnlock).filter(AdultSettingsUnlock.user_id == owner.id).delete(synchronize_session=False)
        db.commit()

    print("Пароль владельца изменён. Все прежние сессии и разрешения 18+ отозваны.")
    print("Войди в GraphSieve с новым паролем, затем при необходимости задай новый PIN 18+.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
