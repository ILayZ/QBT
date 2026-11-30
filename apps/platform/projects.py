import hashlib
import hmac
import os
import re
from dataclasses import dataclass
from typing import Annotated
from uuid import UUID

TOKEN_PBKDF2_ITERATIONS = int(os.environ.get("QBT_TOKEN_PBKDF2_ITERATIONS", "600000"))
TOKEN_PBKDF2_DKLEN = 32
TOKEN_PEPPER = os.environ.get("QBT_TOKEN_PEPPER", "qbt-default-token-pepper").encode("utf-8")

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from fastapi.security import HTTPBasic, HTTPBasicCredentials

from shared import LOCAL_PROJECT_ID, connect

router = APIRouter()
basic = HTTPBasic(realm="QBT", auto_error=False)
Credentials = Annotated[HTTPBasicCredentials | None, Depends(basic)]


def token_digest(token):
    return hashlib.pbkdf2_hmac(
        "sha256",
        token.encode("utf-8"),
        TOKEN_PEPPER,
        TOKEN_PBKDF2_ITERATIONS,
        dklen=TOKEN_PBKDF2_DKLEN,
    )


def access_mode():
    setting = os.environ.get("QBT_SHARED_ACCESS", "0")
    if setting not in {"0", "1"}:
        raise RuntimeError("Set QBT_SHARED_ACCESS to 0 (local) or 1 (shared)")
    with connect() as db:
        row = db.execute("SELECT owner_id FROM qbt_projects WHERE id = %s", (LOCAL_PROJECT_ID,)).fetchone()
    bootstrapped = row["owner_id"] is not None
    if setting == "1" and not bootstrapped:
        raise RuntimeError("Bootstrap the Local project owner before enabling shared access")
    if setting == "0" and bootstrapped:
        raise RuntimeError("The Local project has an owner; set QBT_SHARED_ACCESS=1")
    return setting == "1"


def authenticate(request: Request, credentials: Credentials):
    if not request.app.state.shared_access:
        return None
    unauthorized = HTTPException(401, "Valid QBT account credentials required",
                                 headers={"WWW-Authenticate": 'Basic realm="QBT"'})
    if (credentials is None or len(request.headers.getlist("authorization")) != 1
            or re.fullmatch(r"[a-zA-Z0-9_-]{43}", credentials.password) is None):
        raise unauthorized
    try:
        account_id = UUID(credentials.username)
    except ValueError:
        raise unauthorized from None
    with connect() as db:
        account = db.execute("SELECT token_digest FROM qbt_accounts WHERE id = %s", (account_id,)).fetchone()
    expected = account["token_digest"] if account else bytes(32)
    valid = hmac.compare_digest(token_digest(credentials.password), expected)
    if not valid or account is None:
        raise unauthorized
    return account_id


AccountID = Annotated[UUID | None, Depends(authenticate)]


@dataclass(frozen=True)
class ProjectAccess:
    id: UUID
    role: str


def authorize_project(request: Request, account_id: AccountID, project: Annotated[UUID | None, Query()] = None,
                      x_qbt_request: Annotated[list[str] | None, Header()] = None):
    if len(request.query_params.getlist("project")) > 1:
        raise HTTPException(422, "Select one project")
    if account_id is None:
        if project is not None and project != LOCAL_PROJECT_ID:
            raise HTTPException(404, "Unknown project")
        return ProjectAccess(LOCAL_PROJECT_ID, "local")
    if project is None:
        raise HTTPException(422, "Select a project with the project query parameter")
    with connect() as db:
        row = db.execute("""
            SELECT p.owner_id = %s AS is_owner
            FROM qbt_projects p
            LEFT JOIN qbt_project_members m ON m.project_id = p.id AND m.account_id = %s
            WHERE p.id = %s AND (p.owner_id = %s OR m.account_id IS NOT NULL)
        """, (account_id, account_id, project, account_id)).fetchone()
    if row is None:
        raise HTTPException(404, "Unknown project")
    # A required non-simple header protects mutations made with cached browser credentials.
    if request.method not in {"GET", "HEAD"} and x_qbt_request != ["1"]:
        raise HTTPException(403, "Shared writes require X-QBT-Request: 1")
    return ProjectAccess(project, "owner" if row["is_owner"] else "member")


Access = Annotated[ProjectAccess, Depends(authorize_project)]


def require_project(access: Access):
    return access.id


def require_owner(access: Access):
    if access.role != "owner":
        raise HTTPException(403, "Project owner required")
    return access.id


ProjectID = Annotated[UUID, Depends(require_project)]
OwnerProjectID = Annotated[UUID, Depends(require_owner)]


@router.get("/v1/projects")
def list_projects(account_id: AccountID):
    if account_id is None:
        return {"shared": False, "projects": [{"id": LOCAL_PROJECT_ID, "name": "Local", "role": "local"}]}
    with connect() as db:
        projects = db.execute("""
            SELECT p.id, p.name, CASE WHEN p.owner_id = %s THEN 'owner' ELSE 'member' END AS role
            FROM qbt_projects p
            LEFT JOIN qbt_project_members m ON m.project_id = p.id AND m.account_id = %s
            WHERE p.owner_id = %s OR m.account_id IS NOT NULL
            ORDER BY p.name, p.id
        """, (account_id, account_id, account_id)).fetchall()
    return {"shared": True, "projects": projects}


@router.get("/v1/project/members")
def list_members(project_id: OwnerProjectID):
    with connect() as db:
        rows = db.execute("""
            SELECT owner_id AS account_id, 'owner' AS role FROM qbt_projects WHERE id = %s
            UNION ALL
            SELECT account_id, 'member' AS role FROM qbt_project_members WHERE project_id = %s
            ORDER BY role DESC, account_id
        """, (project_id, project_id)).fetchall()
    return {"members": rows}


@router.put("/v1/project/members/{account_id}", status_code=204, response_class=Response)
def grant_member(project_id: OwnerProjectID, account_id: UUID):
    with connect() as db:
        if db.execute("SELECT 1 FROM qbt_projects WHERE id = %s AND owner_id = %s",
                      (project_id, account_id)).fetchone():
            raise HTTPException(409, "The project owner already has access")
        if not db.execute("SELECT 1 FROM qbt_accounts WHERE id = %s", (account_id,)).fetchone():
            raise HTTPException(404, "Unknown account")
        db.execute("INSERT INTO qbt_project_members VALUES (%s, %s) ON CONFLICT DO NOTHING", (project_id, account_id))
    return Response(status_code=204)


@router.delete("/v1/project/members/{account_id}", status_code=204, response_class=Response)
def revoke_member(project_id: OwnerProjectID, account_id: UUID):
    with connect() as db:
        if db.execute("SELECT 1 FROM qbt_projects WHERE id = %s AND owner_id = %s",
                      (project_id, account_id)).fetchone():
            raise HTTPException(409, "The project owner cannot be removed")
        db.execute("DELETE FROM qbt_project_members WHERE project_id = %s AND account_id = %s", (project_id, account_id))
    return Response(status_code=204)
