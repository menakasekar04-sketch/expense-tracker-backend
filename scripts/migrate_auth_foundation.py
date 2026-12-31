import argparse
import os
from collections import defaultdict
from datetime import datetime, timezone

from dotenv import load_dotenv
from pymongo import MongoClient


def audit_users(users: list[dict]) -> tuple[
    dict[str, list[str]],
    list[str],
    dict[str, list[str]],
    dict[str, list[str]],
    list[str],
    list[str],
]:
    email_owners: dict[str, list[str]] = defaultdict(list)
    username_owners: dict[str, list[str]] = defaultdict(list)
    identity_owners: dict[tuple[str, str], list[str]] = defaultdict(list)
    invalid_email_ids = []
    invalid_username_ids = []
    invalid_identity_ids = []
    for user in users:
        user_id = str(user["_id"])
        email = user.get("email")
        if not isinstance(email, str) or not email.strip():
            invalid_email_ids.append(user_id)
        else:
            email_owners[email.strip().lower()].append(user_id)

        username = user.get("username")
        if isinstance(username, str) and username.strip():
            username_owners[username].append(user_id)
        else:
            invalid_username_ids.append(user_id)

        identities = user.get("auth_identities", [])
        if not isinstance(identities, list):
            invalid_identity_ids.append(user_id)
            continue
        for identity in identities:
            if not isinstance(identity, dict):
                invalid_identity_ids.append(user_id)
                continue
            provider = identity.get("provider")
            provider_subject = identity.get("provider_subject")
            if not isinstance(provider, str) or not provider or not isinstance(provider_subject, str) or not provider_subject:
                invalid_identity_ids.append(user_id)
                continue
            identity_owners[(provider, provider_subject)].append(user_id)

    duplicate_emails = {
        email: user_ids
        for email, user_ids in email_owners.items()
        if len(user_ids) > 1
    }
    duplicate_usernames = {
        username: user_ids
        for username, user_ids in username_owners.items()
        if len(user_ids) > 1
    }
    duplicate_identities = {
        f"{provider}/{subject}": user_ids
        for (provider, subject), user_ids in identity_owners.items()
        if len(set(user_ids)) > 1
    }
    return (
        duplicate_emails,
        invalid_email_ids,
        duplicate_usernames,
        duplicate_identities,
        invalid_identity_ids,
        invalid_username_ids,
    )


def migrate_users(users_collection, users: list[dict]) -> int:
    updates = 0
    for user in users:
        update_fields = {
            "email_normalized": user["email"].strip().lower(),
        }
        defaults = {
            "email_verified": False,
            "email_verified_at": None,
            "auth_identities": [],
            "budget_email_enabled": False,
            "updated_at": user.get("created_at", datetime.now(timezone.utc)),
        }
        for field, value in defaults.items():
            if field not in user:
                update_fields[field] = value
        if update_fields:
            users_collection.update_one(
                {"_id": user["_id"]},
                {"$set": update_fields},
            )
            updates += 1
    return updates


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Audit or migrate user documents for the auth foundation."
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Apply additive field updates and create unique indexes.",
    )
    args = parser.parse_args()
    load_dotenv()

    database_name = os.getenv("DATABASE_NAME")
    users_collection_name = os.getenv("COLLECTION_USERS")
    if not database_name or not users_collection_name:
        parser.error("DATABASE_NAME and COLLECTION_USERS must be configured")

    client_options = {"serverSelectionTimeoutMS": 5000, "connectTimeoutMS": 5000}
    database_url = os.getenv("DATABASE_URL")
    client = MongoClient(database_url, **client_options) if database_url else MongoClient(**client_options)
    try:
        client.admin.command("ping")
        users_collection = client[database_name][users_collection_name]
        users = list(users_collection.find({}))
        (
            duplicate_emails,
            invalid_email_ids,
            duplicate_usernames,
            duplicate_identities,
            invalid_identity_ids,
            invalid_username_ids,
        ) = audit_users(users)

        print(f"Scanned {len(users)} user records.")
        if duplicate_emails:
            print("Normalized email collisions found:")
            for email, user_ids in sorted(duplicate_emails.items()):
                print(f"  {email}: user IDs {', '.join(user_ids)}")
        if duplicate_usernames:
            print("Username collisions found:")
            for username, user_ids in sorted(duplicate_usernames.items()):
                print(f"  {username}: user IDs {', '.join(user_ids)}")
        if duplicate_identities:
            print("Provider identity collisions found:")
            for identity, user_ids in sorted(duplicate_identities.items()):
                print(f"  {identity}: user IDs {', '.join(user_ids)}")
        if invalid_email_ids:
            print("Records with missing or invalid email values:")
            for user_id in invalid_email_ids:
                print(f"  user ID {user_id}")
        if invalid_username_ids:
            print("Records with missing or invalid usernames:")
            for user_id in invalid_username_ids:
                print(f"  user ID {user_id}")
        if invalid_identity_ids:
            print("Records with malformed provider identities:")
            for user_id in sorted(set(invalid_identity_ids)):
                print(f"  user ID {user_id}")
        if (
            duplicate_emails
            or invalid_email_ids
            or invalid_username_ids
            or duplicate_usernames
            or duplicate_identities
            or invalid_identity_ids
        ):
            print("No migration or indexes were applied.")
            return 2

        if not args.apply:
            print("Audit passed. Re-run with --apply to add fields and indexes.")
            return 0

        updated_count = migrate_users(users_collection, users)
        users_collection.create_index(
            [("email_normalized", 1)],
            unique=True,
            name="email_normalized_unique",
        )
        users_collection.create_index(
            [("username", 1)],
            unique=True,
            name="username_1",
        )
        users_collection.create_index(
            [
                ("auth_identities.provider", 1),
                ("auth_identities.provider_subject", 1),
            ],
            unique=True,
            sparse=True,
            name="auth_provider_subject_unique",
        )
        print(
            f"Migration complete: updated {updated_count} user records and ensured "
            "normalized email, username, and provider identity indexes."
        )
        return 0
    finally:
        client.close()


if __name__ == "__main__":
    raise SystemExit(main())
