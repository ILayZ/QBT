import argparse
import json
from secrets import token_urlsafe
from uuid import UUID, uuid4

from projects import token_digest
from shared import LOCAL_PROJECT_ID, connect, initialize_runtime


def main():
    parser = argparse.ArgumentParser(description="Provision QBT accounts and projects")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("create-account", help="Issue an account ID and a token")
    commands.add_parser("rotate-token", help="Replace an account's token").add_argument("account", type=UUID)
    bootstrap = commands.add_parser(
        "bootstrap-owner", help="Assign an account as the initial owner of the Local project",
    )
    bootstrap.add_argument("account", type=UUID)
    project = commands.add_parser("create-project", help="Create a project with an existing account as its owner")
    project.add_argument("name")
    project.add_argument("account", type=UUID)
    args = parser.parse_args()
    if args.command == "create-project" and not 1 <= len(args.name.strip()) <= 80:
        parser.error("Project name must contain 1–80 characters")

    initialize_runtime("qbt_maintenance")
    with connect() as db:
        if args.command == "create-account":
            account_id, token = uuid4(), token_urlsafe(32)
            db.execute("INSERT INTO qbt_accounts VALUES (%s, %s)", (account_id, token_digest(token)))
            result = {"account_id": str(account_id), "token": token}
        else:
            if not db.execute("SELECT 1 FROM qbt_accounts WHERE id = %s", (args.account,)).fetchone():
                parser.error("Unknown account")
            if args.command == "rotate-token":
                token = token_urlsafe(32)
                db.execute(
                    "UPDATE qbt_accounts SET token_digest = %s WHERE id = %s", (token_digest(token), args.account),
                )
                result = {"account_id": str(args.account), "token": token}
            elif args.command == "bootstrap-owner":
                row = db.execute("""
                    UPDATE qbt_projects SET owner_id = %s
                    WHERE id = %s AND (owner_id IS NULL OR owner_id = %s)
                    RETURNING id
                """, (args.account, LOCAL_PROJECT_ID, args.account)).fetchone()
                if row is None:
                    parser.error("The Local project already has a different owner")
                result = {"project_id": str(row["id"])}
            else:
                project_id = uuid4()
                db.execute("INSERT INTO qbt_projects VALUES (%s, %s, %s)",
                           (project_id, args.name.strip(), args.account))
                result = {"project_id": str(project_id)}
    print(json.dumps(result))


if __name__ == "__main__":
    main()
