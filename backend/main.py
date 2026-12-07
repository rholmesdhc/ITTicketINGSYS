import os
from dotenv import load_dotenv
load_dotenv()  # must run before entra_auth is imported - it reads ENTRA_* env vars at module load time

import io
import re
import uuid
import secrets
import string
import httpx
from fastapi import FastAPI, Depends, HTTPException, status, BackgroundTasks, UploadFile, File, Query
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session
from sqlalchemy import func
from datetime import timedelta, datetime
from PIL import Image, UnidentifiedImageError
import models, schemas, auth, entra_auth, entra_sync, notifications, triage
from mailer import send_mail
from database import get_db, SessionLocal
from apscheduler.schedulers.background import BackgroundScheduler

# Schema is provisioned by Alembic now (see alembic/ - `alembic upgrade
# head`), not by the app itself at import time. This used to be
# `models.Base.metadata.create_all(bind=engine)`, which is exactly the
# footgun Alembic replaces: once a schema change needs real logic (a
# backfill, a rename, a constraint that can't just be inferred from the
# model diff), create_all() can't express it, and worse, it would keep
# silently "succeeding" (creating nothing, since the table already
# exists) even if the real migration never got run - masking a bad deploy
# instead of failing it.
from fastapi.middleware.cors import CORSMiddleware

app = FastAPI(title="IT Ticketing System API")

# Configure CORS. CORS_ORIGINS is a comma-separated list of allowed
# origins; defaults to the local frontend dev server.
cors_origins = os.getenv("CORS_ORIGINS", "http://localhost:3005").split(",")

# AI ticket-priority triage service (see triage.py) - a colleague's
# separately-hosted classifier, not part of this app's own deployment.
TRIAGE_API_URL = os.getenv("TRIAGE_API_URL", "")
TRIAGE_API_KEY = os.getenv("TRIAGE_API_KEY", "")

# Ticket screenshot attachments - stored on disk (a mounted volume in
# docker-compose.uat.yml), not as DB blobs, same treatment this app already
# gives other large/binary data (the CSV seed file). See
# POST/GET /tickets/{id}/screenshot below.
SCREENSHOT_UPLOAD_DIR = os.getenv("SCREENSHOT_UPLOAD_DIR", os.path.join(os.path.dirname(__file__), "uploads"))
os.makedirs(SCREENSHOT_UPLOAD_DIR, exist_ok=True)
SCREENSHOT_MAX_DIMENSION = 1024
# The pixel-dimension cap above doesn't bound file size on its own (a
# 1024x1024 PNG can still be several MB) - a practical guardrail, not
# something specifically requested.
SCREENSHOT_MAX_BYTES = 5 * 1024 * 1024

# Employee IT Onboarding - domain used for suggested new-hire email
# addresses (see _generate_assigned_email below). The app never actually
# creates the mailbox/AD account - this is a suggestion for the technician
# to use when they do that manually (see docs/employee-onboarding-prd.md's
# non-goal on automating Entra account creation).
ONBOARDING_EMAIL_DOMAIN = os.getenv("ONBOARDING_EMAIL_DOMAIN", "deltahealthcenter.org")
app.add_middleware(
    CORSMiddleware,
    allow_origins=[origin.strip() for origin in cors_origins],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

def _run_entra_sync_job():
    # A scheduled job runs outside any request, so there's no Depends(get_db)
    # to lean on - opens/closes its own session, same as get_db does per-request.
    db = SessionLocal()
    try:
        result = entra_sync.sync_requesters_from_entra(db)
        print(f"[entra_sync] scheduled run: {result}")
    except Exception as e:
        print(f"[entra_sync] scheduled run failed: {e}")
    finally:
        db.close()

_scheduler = BackgroundScheduler()

@app.on_event("startup")
def _start_scheduler():
    if not entra_sync.SYNC_CONFIGURED:
        print("[entra_sync] ENTRA_SYNC_GROUP_ID/Graph app-only credentials not fully set - scheduled sync disabled")
        return
    # First run shortly after startup (not instantly - lets the app finish
    # booting) rather than waiting a full day on a fresh deploy, then every
    # 24h after that.
    _scheduler.add_job(
        _run_entra_sync_job, "interval", hours=24,
        next_run_time=datetime.utcnow() + timedelta(seconds=30),
        id="entra_sync", replace_existing=True,
    )
    _scheduler.start()

@app.on_event("shutdown")
def _stop_scheduler():
    if _scheduler.running:
        _scheduler.shutdown(wait=False)

from fastapi.security import OAuth2PasswordBearer
from typing import Annotated

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="token")

async def get_current_user(token: Annotated[str, Depends(oauth2_scheme)], db: Session = Depends(get_db)):
    payload = auth.decode_access_token(token)
    if payload is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Could not validate credentials",
            headers={"WWW-Authenticate": "Bearer"},
        )
    username: str = payload.get("sub")
    if username is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Could not validate credentials")
    user = db.query(models.User).filter(models.User.username == username).first()
    if user is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="User not found")
    return user

def _issue_local_token(db_user: models.User) -> dict:
    """Shared by every login path (password, Entra human, Entra service) -
    once we know who the user is, issuing our own local JWT is identical."""
    access_token_expires = timedelta(minutes=auth.ACCESS_TOKEN_EXPIRE_MINUTES)
    access_token = auth.create_access_token(
        data={"sub": db_user.username, "role": db_user.role}, expires_delta=access_token_expires
    )
    return {"access_token": access_token, "token_type": "bearer", "role": db_user.role, "id": db_user.id}

@app.post("/token", response_model=dict)
def login_for_access_token(user: schemas.UserLogin, db: Session = Depends(get_db)):
    db_user = db.query(models.User).filter(models.User.username == user.username).first()
    # db_user.hashed_password is None for Entra-provisioned accounts (they
    # never had a local password) - guard so that case 401s cleanly instead
    # of throwing inside verify_password.
    if not db_user or not db_user.hashed_password or not auth.verify_password(user.password, db_user.hashed_password):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect username or password",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return _issue_local_token(db_user)

@app.post("/auth/entra", response_model=dict)
def login_with_entra(payload: schemas.EntraLoginRequest, db: Session = Depends(get_db)):
    """Human login via Entra ID. See entra_auth.py for what validates the
    token (Graph accepting it IS the validation for this delegated path)."""
    try:
        profile = entra_auth.fetch_graph_profile(payload.access_token)
    except httpx.HTTPStatusError:
        raise HTTPException(status_code=401, detail="Invalid or expired Microsoft token")

    entra_id = profile.get("id")
    email = (profile.get("mail") or profile.get("userPrincipalName") or "").lower()
    if not entra_id or not email:
        raise HTTPException(status_code=400, detail="Microsoft profile is missing an id or email")

    try:
        group_ids = entra_auth.fetch_graph_group_ids(payload.access_token)
        role = entra_auth.resolve_role_from_groups(group_ids)
        role_resolved = True
    except httpx.HTTPStatusError as e:
        # A failed lookup must never *downgrade* someone below whatever
        # role they already have - only apply a default of 'requester'
        # below for brand-new accounts, where there's no existing role to
        # protect. Logged (not silently swallowed) so a real permissions
        # problem is actually visible instead of just quietly resetting
        # people to requester with no trace.
        print(f"[entra] Graph group lookup failed for {email}: {e.response.status_code} {e.response.text}")
        role = None
        role_resolved = False

    # Match by entra_object_id first (returning user), then by email -
    # this links the 137 existing seeded accounts to their Entra identity
    # on first login instead of creating duplicates. Case-insensitive, same
    # fix as seed_users.py's existing_user check - a plain == here already
    # let at least one account (the CSV's rholmes@DeltaHealthCenter.org vs
    # Entra's lowercased rholmes@deltahealthcenter.org) get silently
    # duplicated instead of linked, splitting that person's ticket history
    # across two user rows.
    db_user = db.query(models.User).filter(models.User.entra_object_id == entra_id).first()
    if not db_user:
        db_user = db.query(models.User).filter(func.lower(models.User.email) == email).first()

    if db_user:
        db_user.entra_object_id = entra_id
        db_user.email = email
        if role_resolved:
            db_user.role = role  # re-derive every login so a promotion/demotion in Entra takes effect immediately
        db_user.first_name = db_user.first_name or profile.get("givenName")
        db_user.last_name = db_user.last_name or profile.get("surname")
    else:
        db_user = models.User(
            username=email,
            entra_object_id=entra_id,
            email=email,
            first_name=profile.get("givenName"),
            last_name=profile.get("surname"),
            role=role if role_resolved else "requester",  # safe default only for brand-new accounts
            hashed_password=None,
        )
        db.add(db_user)

    db.commit()
    db.refresh(db_user)
    return _issue_local_token(db_user)

@app.post("/auth/entra/service", response_model=dict)
def login_with_entra_service(payload: schemas.EntraLoginRequest, db: Session = Depends(get_db)):
    """Machine login for the MCP server via Entra's client-credentials
    grant. Unlike the human path, the token is verified directly (see
    entra_auth.validate_service_token) since there's no Graph call to
    implicitly prove it against."""
    try:
        entra_auth.validate_service_token(payload.access_token)
    except Exception:
        raise HTTPException(status_code=401, detail="Invalid service token")

    # The MCP server authenticates as this same fixed service account it
    # always has - only *how* it proves that identity changed.
    db_user = db.query(models.User).filter(models.User.username == "claudeclawos").first()
    if not db_user:
        raise HTTPException(status_code=500, detail="MCP service account 'claudeclawos' does not exist - create it via the Users page first")
    return _issue_local_token(db_user)

@app.post("/users/", response_model=schemas.UserResponse)
def create_user(user: schemas.UserCreate, db: Session = Depends(get_db)):
    db_user = db.query(models.User).filter(models.User.username == user.username).first()
    if db_user:
        raise HTTPException(status_code=400, detail="Username already registered")
    hashed_password = auth.get_password_hash(user.password)
    new_user = models.User(
        username=user.username, 
        hashed_password=hashed_password, 
        role=user.role,
        first_name=user.first_name,
        last_name=user.last_name,
        mi=user.mi,
        email=user.email,
        phone_number=user.phone_number,
        clinic_site_id=user.clinic_site_id
    )
    db.add(new_user)
    db.commit()
    db.refresh(new_user)
    return new_user

@app.get("/users/", response_model=list[schemas.UserResponse])
def read_users(skip: int = 0, limit: int = 100, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    if current_user.role != models.RoleEnum.admin:
        raise HTTPException(status_code=403, detail="Not authorized to view users")
    users = db.query(models.User).offset(skip).limit(limit).all()
    return users

@app.get("/users/directory", response_model=list[schemas.UserDirectoryEntry])
def read_user_directory(db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    # Open to any authenticated role (unlike /users/) so requesters can
    # look up an employee by email when filing a ticket. Never returns
    # phone_number - see UserDirectoryEntry's docstring for what is/isn't
    # included and why.
    return db.query(models.User).order_by(models.User.email).all()

@app.get("/users/me/preferences", response_model=schemas.UserPreferences)
def read_my_preferences(current_user: models.User = Depends(get_current_user)):
    # Self-service, any authenticated role - unlike PATCH /users/{user_id}
    # (admin-only), this only ever touches the caller's own row. Doesn't
    # collide with /users/{user_id} - different path depth, so no
    # route-ordering concerns with FastAPI's matcher.
    return {"preferences": current_user.ui_preferences or {}}

@app.patch("/users/me/preferences", response_model=schemas.UserPreferences)
def update_my_preferences(payload: schemas.UserPreferences, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    # Shallow-merge, not overwrite - a PATCH that only sends {"theme":
    # "dark"} shouldn't wipe out previously saved dashboard collapse state.
    # Reassigning the dict (not mutating in place) matters - SQLAlchemy only
    # detects JSON column changes on reassignment.
    current_user.ui_preferences = {**(current_user.ui_preferences or {}), **payload.preferences}
    db.commit()
    db.refresh(current_user)
    return {"preferences": current_user.ui_preferences}

@app.get("/categories", response_model=list[schemas.CategoryResponse])
def read_categories(db: Session = Depends(get_db)):
    # Admin-managed (see models.Category) - open to any caller, same as
    # before, since the ticket-creation form needs this unauthenticated-ish
    # (any logged-in role, not just admin) to populate its dropdown. Returns
    # id+name now (was bare strings) so the admin management UI in Settings
    # can edit/delete specific rows from the same response.
    return db.query(models.Category).order_by(models.Category.name).all()

@app.post("/categories", response_model=schemas.CategoryResponse)
def create_category(category: schemas.CategoryCreate, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    if current_user.role != models.RoleEnum.admin:
        raise HTTPException(status_code=403, detail="Not authorized to manage categories")
    name = category.name.strip()
    existing = db.query(models.Category).filter(func.lower(models.Category.name) == name.lower()).first()
    if existing:
        raise HTTPException(status_code=400, detail=f"A category named '{existing.name}' already exists")
    db_category = models.Category(name=name)
    db.add(db_category)
    db.commit()
    db.refresh(db_category)
    return db_category

@app.patch("/categories/{category_id}", response_model=schemas.CategoryResponse)
def update_category(category_id: int, category_update: schemas.CategoryUpdate, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    if current_user.role != models.RoleEnum.admin:
        raise HTTPException(status_code=403, detail="Not authorized to manage categories")
    db_category = db.query(models.Category).filter(models.Category.id == category_id).first()
    if not db_category:
        raise HTTPException(status_code=404, detail="Category not found")
    name = category_update.name.strip()
    existing = db.query(models.Category).filter(func.lower(models.Category.name) == name.lower(), models.Category.id != category_id).first()
    if existing:
        raise HTTPException(status_code=400, detail=f"A category named '{existing.name}' already exists")
    db_category.name = name
    db.commit()
    db.refresh(db_category)
    return db_category

@app.delete("/categories/{category_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_category(category_id: int, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    if current_user.role != models.RoleEnum.admin:
        raise HTTPException(status_code=403, detail="Not authorized to manage categories")
    db_category = db.query(models.Category).filter(models.Category.id == category_id).first()
    if not db_category:
        raise HTTPException(status_code=404, detail="Category not found")
    # No FK from tickets.category to this table (see plan/models.py comment
    # on Category) - existing tickets keep their point-in-time category
    # text untouched, so deleting a row here is always safe, no
    # "in use" check needed.
    db.delete(db_category)
    db.commit()
    return None

@app.get("/clinic-sites/", response_model=list[schemas.ClinicSiteResponse])
def read_clinic_sites(skip: int = 0, limit: int = 100, db: Session = Depends(get_db)):
    sites = db.query(models.ClinicSite).offset(skip).limit(limit).all()
    return sites

def get_app_settings(db: Session) -> models.AppSettings:
    # The baseline Alembic migration seeds this row, but fall back to an
    # unsaved in-memory default (rather than 500ing) if a fresh DB somehow
    # hasn't been migrated yet - matches this app's general pattern of
    # degrading gracefully instead of hard-failing on missing config.
    settings = db.query(models.AppSettings).first()
    return settings or models.AppSettings(require_resolution_to_resolve=False, dashboard_theme="default")

@app.get("/settings", response_model=schemas.AppSettingsResponse)
def read_settings(db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    # Readable by any authenticated role, not just admin - the ticket
    # detail page needs to know require_resolution_to_resolve to show the
    # right hint to technicians, not just admins.
    return get_app_settings(db)

@app.patch("/settings", response_model=schemas.AppSettingsResponse)
def update_settings(settings_update: schemas.AppSettingsUpdate, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    if current_user.role != models.RoleEnum.admin:
        raise HTTPException(status_code=403, detail="Not authorized to change settings")

    settings = db.query(models.AppSettings).first()
    if not settings:
        settings = models.AppSettings()
        db.add(settings)

    update_data = settings_update.dict(exclude_unset=True)
    for key, value in update_data.items():
        setattr(settings, key, value)

    db.commit()
    db.refresh(settings)
    return settings

@app.patch("/users/{user_id}", response_model=schemas.UserResponse)
def update_user(user_id: int, user_update: schemas.UserUpdate, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    if current_user.role != models.RoleEnum.admin:
        raise HTTPException(status_code=403, detail="Not authorized to update users")
    db_user = db.query(models.User).filter(models.User.id == user_id).first()
    if not db_user:
        raise HTTPException(status_code=404, detail="User not found")
    
    update_data = user_update.dict(exclude_unset=True)
    for key, value in update_data.items():
        setattr(db_user, key, value)
        
    db.commit()
    db.refresh(db_user)
    return db_user

@app.delete("/users/{user_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_user(user_id: int, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    if current_user.role != models.RoleEnum.admin:
        raise HTTPException(status_code=403, detail="Not authorized to delete users")
    db_user = db.query(models.User).filter(models.User.id == user_id).first()
    if not db_user:
        raise HTTPException(status_code=404, detail="User not found")
    
    try:
        db.delete(db_user)
        db.commit()
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=400, detail="Cannot delete user. They may be associated with existing tickets.")

@app.post("/users/sync-from-entra")
def sync_users_from_entra(db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    """On-demand run of the same Entra group sync the scheduled job (see
    main.py's startup event, entra_sync.py) runs automatically every 24h -
    lets an admin verify it works, or force a refresh, without waiting for
    the next scheduled fire."""
    if current_user.role != models.RoleEnum.admin:
        raise HTTPException(status_code=403, detail="Not authorized to run the Entra sync")
    if not entra_sync.SYNC_CONFIGURED:
        raise HTTPException(status_code=400, detail="Entra sync isn't configured - ENTRA_SYNC_GROUP_ID and/or the Graph app-only credentials are missing")
    try:
        return entra_sync.sync_requesters_from_entra(db)
    except httpx.HTTPStatusError as e:
        raise HTTPException(status_code=502, detail=f"Graph request failed: {e.response.status_code} {e.response.text}")
    return None


# Roles that only ever see/triage-as-self, not the full ticket queue - a
# plain requester filing their own issue, and hr (Kim), who files onboarding
# batches on behalf of new hires but isn't IT staff and shouldn't get
# queue-wide ticket visibility any more than a requester does. Wherever
# ticket visibility/triage used to check "is this a requester", it now
# checks membership in this tuple instead - see docs/employee-onboarding-prd.md.
_OWN_TICKETS_ONLY_ROLES = (models.RoleEnum.requester, models.RoleEnum.hr)


def sla_deadline_for_priority(priority: str, from_time: datetime) -> datetime | None:
    """P1-P4 -> SLA response window, offset from from_time. Shared by
    ticket creation and the priority-correction path in update_ticket so
    both compute deadlines the same way."""
    offsets = {"P1": timedelta(hours=1), "P2": timedelta(hours=4), "P3": timedelta(hours=24), "P4": timedelta(hours=48)}
    offset = offsets.get(priority)
    return from_time + offset if offset else None


@app.post("/tickets/", response_model=schemas.TicketResponse)
def create_ticket(ticket: schemas.TicketCreate, background_tasks: BackgroundTasks, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    # Category validity used to be a Pydantic field_validator against a
    # static list - categories are admin-managed now (models.Category), and
    # a field_validator has no DB access, so this check moved here.
    # Case-insensitive match, normalized to the DB's canonical casing, same
    # behavior the old validator had.
    db_category = db.query(models.Category).filter(func.lower(models.Category.name) == ticket.category.strip().lower()).first()
    if not db_category:
        valid_names = [c.name for c in db.query(models.Category).order_by(models.Category.name).all()]
        raise HTTPException(status_code=422, detail=f"category must be one of: {', '.join(valid_names)}")

    now = datetime.utcnow()
    needs_review = False

    if current_user.role in _OWN_TICKETS_ONLY_ROLES:
        # Requesters (and hr, filing an onboarding batch's tickets) don't
        # get to set their own priority - left unchecked,
        # almost everyone picks P1 regardless of actual severity, which
        # defeats the SLA system's purpose (P1 = 1 hour response). Whatever
        # they sent, if anything, is discarded in favor of the triage
        # service's assessment - see triage.py for the fallback behavior
        # when that service is unreachable/wrong.
        priority, needs_review = triage.classify_priority(ticket.title, ticket.description, TRIAGE_API_URL, TRIAGE_API_KEY)
    else:
        # Technicians/admins filing a ticket themselves keep manual control
        # - they already know how to triage and shouldn't be second-guessed
        # by an LLM every time. Still required for this path, same as the
        # MCP tool, which always passes one explicitly.
        if not ticket.priority:
            raise HTTPException(status_code=400, detail="priority is required")
        priority = ticket.priority

    sla = sla_deadline_for_priority(priority, now)

    db_ticket = models.Ticket(
        title=ticket.title,
        description=ticket.description,
        category=db_category.name,
        priority=priority,
        sla_deadline=sla,
        priority_needs_review=needs_review,
        requester_id=current_user.id,
        asset_id=ticket.asset_id,
        affected_user_id=ticket.affected_user_id,
        clinic_site_id=ticket.clinic_site_id
    )
    db.add(db_ticket)
    db.commit()
    db.refresh(db_ticket)

    # Content is built synchronously (cheap, needs current_user/db_ticket
    # while still attached to this request's session) - only the actual
    # network send is deferred, so a slow/unreachable SMTP relay can never
    # add latency to ticket creation, let alone fail the request.
    if current_user.email:
        to, subject, html, text = notifications.build_ticket_created(db_ticket, current_user)
        background_tasks.add_task(send_mail, to, subject, html, text)

    # If this was filed on someone else's behalf (a common workflow here -
    # phone intake, a tech filing for a coworker), the person the ticket is
    # actually about should hear about it too, not just whoever's logged
    # in. Guarded on != current_user.id so self-filed tickets that happen
    # to also set affected_user_id to yourself don't double-send.
    if db_ticket.affected_user_id and db_ticket.affected_user_id != current_user.id:
        affected_user = db.query(models.User).filter(models.User.id == db_ticket.affected_user_id).first()
        if affected_user and affected_user.email:
            to, subject, html, text = notifications.build_ticket_created_for_affected(db_ticket, affected_user, current_user)
            background_tasks.add_task(send_mail, to, subject, html, text)

    return db_ticket

@app.get("/tickets/", response_model=list[schemas.TicketResponse])
def read_tickets(skip: int = 0, limit: int = 100, archived_only: bool = False, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    query = db.query(models.Ticket)

    # Role-based filtering
    if current_user.role in _OWN_TICKETS_ONLY_ROLES:
        query = query.filter(models.Ticket.requester_id == current_user.id)
    # Technicians and Admins see all tickets

    # Default view excludes archived tickets (the grid/dashboard/search
    # case) - archived_only flips to the opposite, a dedicated "show me
    # what's archived" view, rather than a merge-everything toggle. A
    # ticket is never shown in both views at once.
    if archived_only:
        query = query.filter(models.Ticket.archived_at.isnot(None))
    else:
        query = query.filter(models.Ticket.archived_at.is_(None))

    tickets = query.offset(skip).limit(limit).all()
    return tickets

@app.get("/tickets/{ticket_id}", response_model=schemas.TicketResponse)
def read_ticket(ticket_id: int, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    db_ticket = db.query(models.Ticket).filter(models.Ticket.id == ticket_id).first()
    # Same visibility rule as the list endpoint: requesters can only see
    # their own tickets. Returning 404 (not 403) for someone else's ticket
    # avoids confirming to a requester that a ticket id even exists.
    if not db_ticket or (
        current_user.role in _OWN_TICKETS_ONLY_ROLES and db_ticket.requester_id != current_user.id
    ):
        raise HTTPException(status_code=404, detail="Ticket not found")
    return db_ticket

@app.post("/tickets/{ticket_id}/screenshot", response_model=schemas.TicketResponse)
async def upload_ticket_screenshot(ticket_id: int, file: UploadFile = File(...), db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    db_ticket = db.query(models.Ticket).filter(models.Ticket.id == ticket_id).first()
    # Broader than update_ticket's staff-only gate below - the ticket's own
    # requester can attach supplementary evidence to their own ticket
    # without needing a technician to do it on their behalf. Same 404
    # (not 403)/visibility pattern as read_ticket for anyone else's ticket.
    if not db_ticket or (
        current_user.role in _OWN_TICKETS_ONLY_ROLES and db_ticket.requester_id != current_user.id
    ):
        raise HTTPException(status_code=404, detail="Ticket not found")

    raw = await file.read()
    if len(raw) > SCREENSHOT_MAX_BYTES:
        raise HTTPException(status_code=400, detail=f"Image too large - max {SCREENSHOT_MAX_BYTES // (1024*1024)}MB")

    try:
        # verify() confirms it's a real, non-corrupt image (not just an
        # extension/MIME-type claim) but leaves the object unusable
        # afterward, so re-open before actually working with it.
        Image.open(io.BytesIO(raw)).verify()
        img = Image.open(io.BytesIO(raw))
        img.load()
    except (UnidentifiedImageError, OSError):
        raise HTTPException(status_code=400, detail="File is not a valid image")

    # In-place downscale preserving aspect ratio - a no-op if already
    # within bounds, never upscales.
    img.thumbnail((SCREENSHOT_MAX_DIMENSION, SCREENSHOT_MAX_DIMENSION))
    # Normalized to PNG on save regardless of upload format - sidesteps
    # format-specific save quirks (e.g. JPEG not supporting alpha).
    if img.mode not in ("RGB", "RGBA"):
        img = img.convert("RGBA")

    # Replace-not-append (one screenshot per ticket) - remove the old file
    # before writing the new one so a replaced screenshot doesn't leave an
    # orphaned file behind on disk.
    if db_ticket.screenshot_path:
        old_path = os.path.join(SCREENSHOT_UPLOAD_DIR, db_ticket.screenshot_path)
        if os.path.exists(old_path):
            os.remove(old_path)

    filename = f"{uuid.uuid4().hex}.png"
    img.save(os.path.join(SCREENSHOT_UPLOAD_DIR, filename), format="PNG")
    db_ticket.screenshot_path = filename
    db.commit()
    db.refresh(db_ticket)
    return db_ticket

@app.get("/tickets/{ticket_id}/screenshot")
def read_ticket_screenshot(ticket_id: int, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    db_ticket = db.query(models.Ticket).filter(models.Ticket.id == ticket_id).first()
    # Same visibility rule as read_ticket - viewing the attachment follows
    # the same rules as viewing the ticket itself.
    if not db_ticket or (
        current_user.role in _OWN_TICKETS_ONLY_ROLES and db_ticket.requester_id != current_user.id
    ):
        raise HTTPException(status_code=404, detail="Ticket not found")
    if not db_ticket.screenshot_path:
        raise HTTPException(status_code=404, detail="This ticket has no screenshot attached")
    file_path = os.path.join(SCREENSHOT_UPLOAD_DIR, db_ticket.screenshot_path)
    if not os.path.exists(file_path):
        raise HTTPException(status_code=404, detail="Screenshot file is missing")
    return FileResponse(file_path, media_type="image/png")

CONTACT_PHONE_MAX_LENGTH = 30

@app.patch("/tickets/{ticket_id}/contact-phone", response_model=schemas.TicketResponse)
def update_ticket_contact_phone(ticket_id: int, body: schemas.TicketContactPhoneUpdate, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    db_ticket = db.query(models.Ticket).filter(models.Ticket.id == ticket_id).first()
    # Broader than update_ticket's staff-only gate below - same reasoning as
    # the screenshot endpoints: the ticket's own requester needs to be able
    # to set the best number to reach them about THIS issue without going
    # through a technician. Same 404 (not 403)/visibility pattern.
    if not db_ticket or (
        current_user.role in _OWN_TICKETS_ONLY_ROLES and db_ticket.requester_id != current_user.id
    ):
        raise HTTPException(status_code=404, detail="Ticket not found")

    # Deliberately no format/digit-only regex - real values here include
    # extensions ("662-555-1234 x205"), and international/front-desk
    # formats a strict US-style pattern would wrongly reject. Just trim and
    # cap length as a sanity guard, and normalize "" to None like the other
    # optional free-text fields on this ticket (technician_note, resolution).
    phone = (body.contact_phone or "").strip() or None
    if phone and len(phone) > CONTACT_PHONE_MAX_LENGTH:
        raise HTTPException(status_code=400, detail=f"Phone number too long - max {CONTACT_PHONE_MAX_LENGTH} characters")

    db_ticket.contact_phone = phone
    db.commit()
    db.refresh(db_ticket)
    return db_ticket

@app.patch("/tickets/{ticket_id}", response_model=schemas.TicketResponse)
def update_ticket(ticket_id: int, ticket_update: schemas.TicketUpdate, background_tasks: BackgroundTasks, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    # Only Technicians and Admins can update tickets
    if current_user.role not in [models.RoleEnum.technician, models.RoleEnum.admin]:
        raise HTTPException(status_code=403, detail="Not authorized to update tickets")

    db_ticket = db.query(models.Ticket).filter(models.Ticket.id == ticket_id).first()
    if not db_ticket:
        raise HTTPException(status_code=404, detail="Ticket not found")

    # Captured before applying changes so notifications only fire on an
    # actual transition (e.g. status sent but unchanged shouldn't re-notify).
    prev_status = db_ticket.status
    prev_tech_id = db_ticket.tech_id
    prev_note = db_ticket.technician_note
    prev_affected_user_id = db_ticket.affected_user_id

    # exclude_unset (not a plain truthy check) so a client can explicitly
    # send tech_id: null to unassign a ticket - a bare `if ticket_update.tech_id`
    # can never be true for None, so unassignment was previously impossible.
    update_data = ticket_update.dict(exclude_unset=True)

    # Checked against the *effective* resolution - either one arriving in
    # this same request, or one already saved from an earlier autosave -
    # before anything is applied, so a failed check leaves the ticket
    # completely untouched rather than partially updated.
    if update_data.get("status") == "resolved" and get_app_settings(db).require_resolution_to_resolve:
        effective_resolution = update_data.get("resolution", db_ticket.resolution)
        if not (effective_resolution and effective_resolution.strip()):
            raise HTTPException(status_code=400, detail="A resolution is required before marking this ticket resolved.")

    # Priority correction (e.g. fixing a bad AI-triage call): recompute the
    # SLA deadline as if the ticket had had this priority since it was
    # filed, not a fresh window starting now - a ticket misclassified as P4
    # and corrected to P1 ten hours later should immediately show as
    # overdue, not get a brand new hour of grace it doesn't deserve. Also
    # clears priority_needs_review - a human has now set this themselves.
    # Time already spent waiting on parts (finished pauses) is added back, so
    # a priority correction doesn't undo an earlier SLA pause.
    if "priority" in update_data:
        base_deadline = sla_deadline_for_priority(update_data["priority"], db_ticket.created_at)
        db_ticket.sla_deadline = (
            base_deadline + timedelta(seconds=db_ticket.sla_paused_seconds or 0) if base_deadline else None
        )
        db_ticket.priority_needs_review = False

    # SLA pause while waiting on a vendor part: entering awaiting_part starts
    # the pause; leaving it (to any status) pushes the deadline out by the
    # time spent waiting. Runs after the priority block so a request that
    # changes both ends up with both adjustments.
    new_status = update_data.get("status")
    if new_status == models.TicketStatus.awaiting_part and prev_status != models.TicketStatus.awaiting_part:
        db_ticket.sla_paused_at = datetime.utcnow()
    elif (
        prev_status == models.TicketStatus.awaiting_part
        and new_status is not None
        and new_status != models.TicketStatus.awaiting_part
        and db_ticket.sla_paused_at
    ):
        paused_for = datetime.utcnow() - db_ticket.sla_paused_at
        if db_ticket.sla_deadline:
            db_ticket.sla_deadline = db_ticket.sla_deadline + paused_for
        db_ticket.sla_paused_seconds = (db_ticket.sla_paused_seconds or 0) + int(paused_for.total_seconds())
        db_ticket.sla_paused_at = None

    for key, value in update_data.items():
        setattr(db_ticket, key, value)

    db.commit()
    db.refresh(db_ticket)

    # Same pattern as create_ticket: build email content synchronously
    # (while db_ticket/requester/affected_user are still attached to this
    # session), defer only the actual send.
    requester = db.query(models.User).filter(models.User.id == db_ticket.requester_id).first()
    affected_user = None
    if db_ticket.affected_user_id and db_ticket.affected_user_id != db_ticket.requester_id:
        affected_user = db.query(models.User).filter(models.User.id == db_ticket.affected_user_id).first()

    technician = None
    if "tech_id" in update_data and db_ticket.tech_id and db_ticket.tech_id != prev_tech_id:
        technician = db.query(models.User).filter(models.User.id == db_ticket.tech_id).first()

    # Status/assignment/note notifications go to both the requester and
    # the affected employee (if one is set and isn't the same person) -
    # whoever's logged in filed/updated it, but the affected employee is
    # who the ticket is actually about.
    for recipient in (r for r in (requester, affected_user) if r and r.email):
        if "status" in update_data and db_ticket.status != prev_status:
            to, subject, html, text = notifications.build_status_changed(db_ticket, recipient, db_ticket.status)
            background_tasks.add_task(send_mail, to, subject, html, text)

        if technician:
            to, subject, html, text = notifications.build_ticket_assigned(db_ticket, recipient, technician)
            background_tasks.add_task(send_mail, to, subject, html, text)

        if "technician_note" in update_data and db_ticket.technician_note and db_ticket.technician_note != prev_note:
            to, subject, html, text = notifications.build_technician_note(db_ticket, recipient, db_ticket.technician_note)
            background_tasks.add_task(send_mail, to, subject, html, text)

    # Affected-employee-only: they were just newly linked to this ticket
    # (e.g. a tech set/changed the Affected Employee field on an existing
    # ticket) - the same "filed on your behalf" notification create_ticket
    # sends, since from their perspective this is the first they're
    # hearing about it.
    if affected_user and affected_user.email and "affected_user_id" in update_data and db_ticket.affected_user_id != prev_affected_user_id:
        to, subject, html, text = notifications.build_ticket_created_for_affected(db_ticket, affected_user, requester)
        background_tasks.add_task(send_mail, to, subject, html, text)

    # Technician-only: the part they were waiting on has arrived, so the
    # job can go ahead. Only on the awaiting_part -> part_on_hand move.
    if (
        prev_status == models.TicketStatus.awaiting_part
        and db_ticket.status == models.TicketStatus.part_on_hand
        and db_ticket.tech_id
    ):
        assigned_tech = db.query(models.User).filter(models.User.id == db_ticket.tech_id).first()
        if assigned_tech and assigned_tech.email:
            to, subject, html, text = notifications.build_part_on_hand(db_ticket, assigned_tech)
            background_tasks.add_task(send_mail, to, subject, html, text)

    return db_ticket

@app.post("/tickets/{ticket_id}/reopen", response_model=schemas.TicketResponse)
def reopen_ticket(ticket_id: int, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    # Deliberately a separate, narrow endpoint rather than folding into the
    # general PATCH above - that one is tech/admin only, but the whole
    # point of this action is letting the requester who filed it say "this
    # didn't actually fix it" without needing to be a technician. Anyone
    # who can already fully edit tickets (tech/admin) is allowed too.
    db_ticket = db.query(models.Ticket).filter(models.Ticket.id == ticket_id).first()
    if not db_ticket or (
        current_user.role in _OWN_TICKETS_ONLY_ROLES and db_ticket.requester_id != current_user.id
    ):
        raise HTTPException(status_code=404, detail="Ticket not found")

    if db_ticket.status != models.TicketStatus.resolved:
        raise HTTPException(status_code=400, detail="Only a resolved ticket can be reopened")

    # Left assigned to whoever last worked it (if anyone) rather than
    # unassigning - they already have the context, and dropping it back
    # into the unassigned pool would lose that continuity.
    db_ticket.status = models.TicketStatus.open
    db.commit()
    db.refresh(db_ticket)
    return db_ticket

@app.post("/tickets/{ticket_id}/archive", response_model=schemas.TicketResponse)
def archive_ticket(ticket_id: int, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    # Staff-only, like update_ticket - a requester shouldn't be able to pull
    # their own ticket out of the queue. A dedicated endpoint (not a field
    # on the generic PATCH) matches reopen_ticket above, since this is a
    # distinct action with its own semantics, not just another field set.
    if current_user.role not in [models.RoleEnum.technician, models.RoleEnum.admin]:
        raise HTTPException(status_code=403, detail="Not authorized to archive tickets")

    db_ticket = db.query(models.Ticket).filter(models.Ticket.id == ticket_id).first()
    if not db_ticket:
        raise HTTPException(status_code=404, detail="Ticket not found")

    db_ticket.archived_at = datetime.utcnow()
    db_ticket.archived_by_user_id = current_user.id
    db.commit()
    db.refresh(db_ticket)
    return db_ticket

@app.post("/tickets/{ticket_id}/unarchive", response_model=schemas.TicketResponse)
def unarchive_ticket(ticket_id: int, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    if current_user.role not in [models.RoleEnum.technician, models.RoleEnum.admin]:
        raise HTTPException(status_code=403, detail="Not authorized to unarchive tickets")

    db_ticket = db.query(models.Ticket).filter(models.Ticket.id == ticket_id).first()
    if not db_ticket:
        raise HTTPException(status_code=404, detail="Ticket not found")

    db_ticket.archived_at = None
    db_ticket.archived_by_user_id = None
    db.commit()
    db.refresh(db_ticket)
    return db_ticket


# ============================================================================
# Employee IT Onboarding (HR-initiated) - see docs/employee-onboarding-prd.md
# ============================================================================

def _require_roles(current_user: models.User, *roles: models.RoleEnum):
    if current_user.role not in roles:
        allowed = ", ".join(r.value for r in roles)
        raise HTTPException(status_code=403, detail=f"Requires one of these roles: {allowed}")


@app.get("/onboarding/job-titles", response_model=list[schemas.OnboardingJobTitleResponse])
def read_onboarding_job_titles(db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    # Any authenticated role can read (hr needs this to populate the batch
    # submission form's dropdown) - only admin can manage the list itself.
    return db.query(models.OnboardingJobTitle).order_by(models.OnboardingJobTitle.title).all()

@app.post("/onboarding/job-titles", response_model=schemas.OnboardingJobTitleResponse)
def create_onboarding_job_title(payload: schemas.OnboardingJobTitleCreate, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    _require_roles(current_user, models.RoleEnum.admin)
    existing = db.query(models.OnboardingJobTitle).filter(func.lower(models.OnboardingJobTitle.title) == payload.title.strip().lower()).first()
    if existing:
        raise HTTPException(status_code=400, detail=f"A job title named '{existing.title}' already exists")
    row = models.OnboardingJobTitle(title=payload.title.strip(), department=payload.department, default_workstation_type=payload.default_workstation_type)
    db.add(row)
    db.commit()
    db.refresh(row)
    return row

@app.patch("/onboarding/job-titles/{job_title_id}", response_model=schemas.OnboardingJobTitleResponse)
def update_onboarding_job_title(job_title_id: int, payload: schemas.OnboardingJobTitleUpdate, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    _require_roles(current_user, models.RoleEnum.admin)
    row = db.query(models.OnboardingJobTitle).filter(models.OnboardingJobTitle.id == job_title_id).first()
    if not row:
        raise HTTPException(status_code=404, detail="Job title not found")
    row.title = payload.title.strip()
    row.department = payload.department
    row.default_workstation_type = payload.default_workstation_type
    db.commit()
    db.refresh(row)
    return row

@app.delete("/onboarding/job-titles/{job_title_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_onboarding_job_title(job_title_id: int, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    _require_roles(current_user, models.RoleEnum.admin)
    row = db.query(models.OnboardingJobTitle).filter(models.OnboardingJobTitle.id == job_title_id).first()
    if not row:
        raise HTTPException(status_code=404, detail="Job title not found")
    # No FK from OnboardingCandidate.job_title to this table - same
    # point-in-time reasoning as Category, so deleting is always safe.
    db.delete(row)
    db.commit()
    return None


@app.get("/onboarding/notification-recipients", response_model=list[schemas.OnboardingNotificationRecipientResponse])
def read_onboarding_notification_recipients(db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    _require_roles(current_user, models.RoleEnum.admin)
    return db.query(models.OnboardingNotificationRecipient).order_by(models.OnboardingNotificationRecipient.trigger, models.OnboardingNotificationRecipient.recipient_name).all()

@app.post("/onboarding/notification-recipients", response_model=schemas.OnboardingNotificationRecipientResponse)
def create_onboarding_notification_recipient(payload: schemas.OnboardingNotificationRecipientCreate, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    _require_roles(current_user, models.RoleEnum.admin)
    row = models.OnboardingNotificationRecipient(**payload.dict())
    db.add(row)
    db.commit()
    db.refresh(row)
    return row

@app.delete("/onboarding/notification-recipients/{recipient_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_onboarding_notification_recipient(recipient_id: int, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    _require_roles(current_user, models.RoleEnum.admin)
    row = db.query(models.OnboardingNotificationRecipient).filter(models.OnboardingNotificationRecipient.id == recipient_id).first()
    if not row:
        raise HTTPException(status_code=404, detail="Recipient not found")
    db.delete(row)
    db.commit()
    return None


def _get_or_create_onboarding_category(db: Session) -> models.Category:
    # Onboarding child/master tickets need a category (Ticket.category is
    # required) - "Onboarding" is auto-created on first use rather than
    # requiring an admin to remember to add it via Settings first, same
    # defensive-default spirit as get_app_settings falling back to an
    # unsaved default row.
    category = db.query(models.Category).filter(func.lower(models.Category.name) == "onboarding").first()
    if not category:
        category = models.Category(name="Onboarding")
        db.add(category)
        db.flush()
    return category


def _build_default_onboarding_tasks(candidate: models.OnboardingCandidate) -> list[models.OnboardingTask]:
    """Fixed Stage 1/2/2B/3 task set for a new candidate. Not admin-templated
    (unlike the original template-driven onboarding PRD draft) - this
    version's stages are specific, named, and tied to real systems
    (Okta/NextGen/Dexis/FastAttach), so a configurable template isn't worth
    the complexity for v1; see docs/employee-onboarding-prd.md."""
    is_dental = candidate.department == schemas.ONBOARDING_DEPARTMENT_DENTAL

    identity = models.OnboardingTask(
        task_name="Windows Domain, Server Access, Email & Okta Created",
        assigned_role=models.OnboardingAssignedRole.it_infrastructure,
        is_blocked=False,
        triggers_stage1_handoff=True,
    )
    tasks = [identity]

    ehr = models.OnboardingTask(
        task_name="NextGen EHR Account Creation",
        assigned_role=models.OnboardingAssignedRole.ehr_admin,
        is_blocked=True,  # unblocked when Stage 1 completes
    )
    tasks.append(ehr)

    stage2_tasks = [ehr]
    if is_dental and candidate.requires_dexis:
        dexis = models.OnboardingTask(
            task_name="Dexis Imaging Access Setup",
            assigned_role=models.OnboardingAssignedRole.it_infrastructure,
            is_blocked=True,
        )
        tasks.append(dexis)
        stage2_tasks.append(dexis)
    if is_dental and candidate.requires_fastattach:
        fastattach = models.OnboardingTask(
            task_name="FastAttach Access Setup",
            assigned_role=models.OnboardingAssignedRole.it_infrastructure,
            is_blocked=True,
        )
        tasks.append(fastattach)
        stage2_tasks.append(fastattach)

    training = models.OnboardingTask(
        task_name="Dental Clinical Training" if is_dental else "Clinical/Role Training",
        assigned_role=models.OnboardingAssignedRole.dental_trainer if is_dental else models.OnboardingAssignedRole.clinical_trainer,
        is_blocked=True,  # unblocked once every stage2 task above completes
    )
    tasks.append(training)

    return tasks


def _recompute_candidate_stage(candidate: models.OnboardingCandidate) -> None:
    """Derives candidate.stage from its tasks' actual status, rather than a
    hand-set value - see OnboardingStage's docstring for why. Call after any
    task mutation on this candidate."""
    identity_task = next((t for t in candidate.tasks if t.triggers_stage1_handoff), None)
    training_tasks = [t for t in candidate.tasks if t.assigned_role in (models.OnboardingAssignedRole.clinical_trainer, models.OnboardingAssignedRole.dental_trainer)]
    stage2_tasks = [t for t in candidate.tasks if t is not identity_task and t not in training_tasks]

    def _all_done(ts: list[models.OnboardingTask]) -> bool:
        return bool(ts) and all(t.status == models.OnboardingTaskStatus.completed for t in ts)

    if not identity_task or identity_task.status != models.OnboardingTaskStatus.completed:
        candidate.stage = models.OnboardingStage.it_identity
    elif not _all_done(stage2_tasks):
        candidate.stage = models.OnboardingStage.ehr_provisioning
    elif not _all_done(training_tasks):
        candidate.stage = models.OnboardingStage.clinical_training
    else:
        candidate.stage = models.OnboardingStage.ready


def _generate_assigned_email(first_name: str, last_name: str, db: Session) -> str:
    # first-initial + last-name pattern from the spec's own example
    # ("yroach@..."). ASCII-folded/lowercased/non-alnum-stripped so an
    # unusual name can't produce an invalid local-part.
    base = re.sub(r"[^a-z0-9]", "", (first_name[:1] + last_name).lower()) or "newhire"
    existing_emails = {
        e.lower() for (e,) in db.query(models.User.email).filter(models.User.email.isnot(None)).all()
    } | {
        e.lower() for (e,) in db.query(models.OnboardingCandidate.assigned_email).filter(models.OnboardingCandidate.assigned_email.isnot(None)).all()
    }
    candidate_local = base
    suffix = 1
    while f"{candidate_local}@{ONBOARDING_EMAIL_DOMAIN}".lower() in existing_emails:
        suffix += 1
        candidate_local = f"{base}{suffix}"
    return f"{candidate_local}@{ONBOARDING_EMAIL_DOMAIN}"


def _generate_temp_password() -> str:
    # Never persisted (see OnboardingCandidate.assigned_email's docstring) -
    # shown once in the complete-stage1 response for the technician to hand
    # off directly, then it's gone. Random, not a fixed placeholder like the
    # spec's illustrative "Password123" example - IT policy is expected to
    # force a change at first login regardless.
    body = "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(10))
    return f"Dhc-{body}!"


def _send_onboarding_notifications(db: Session, background_tasks: BackgroundTasks, trigger: str, departments: set[str] | None, builder, *builder_args):
    """One call per event - `departments` is every department actually
    involved (a whole batch's worth, or a single candidate's). A recipient
    row with department=None always matches (applies regardless); a row
    with a department set only matches if it's in `departments`. Querying
    once with an IN(...) like this (not once per department) matters - a
    department-agnostic row would otherwise get emailed once per department
    present, duplicating the same notification."""
    query = db.query(models.OnboardingNotificationRecipient).filter(models.OnboardingNotificationRecipient.trigger == trigger)
    if departments:
        query = query.filter(
            (models.OnboardingNotificationRecipient.department.is_(None))
            | (models.OnboardingNotificationRecipient.department.in_(departments))
        )
    else:
        query = query.filter(models.OnboardingNotificationRecipient.department.is_(None))
    for recipient in query.all():
        to, subject, html, text = builder(recipient.recipient_name, recipient.recipient_email, *builder_args)
        background_tasks.add_task(send_mail, to, subject, html, text)


@app.post("/onboarding/batches", response_model=schemas.OnboardingBatchResponse)
def create_onboarding_batch(payload: schemas.OnboardingBatchCreate, background_tasks: BackgroundTasks, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    _require_roles(current_user, models.RoleEnum.hr, models.RoleEnum.admin)

    category = _get_or_create_onboarding_category(db)
    now = datetime.utcnow()
    batch_label = f"[BATCH-{now.strftime('%Y-%m-%d')}]"

    batch = models.OnboardingBatch(submitted_by_user_id=current_user.id, notes=payload.notes)
    db.add(batch)
    db.flush()  # need batch.id for the master ticket title and candidates' FK

    names = ", ".join(f"{c.first_name} {c.last_name}" for c in payload.candidates)
    master_ticket = models.Ticket(
        title=f"{batch_label} New Hire Onboarding - {len(payload.candidates)} candidate(s)",
        description=f"Onboarding batch submitted by {current_user.first_name or current_user.username} {current_user.last_name or ''}".strip() + f". Candidates: {names}.",
        category=category.name,
        priority=models.PriorityTier.P3,
        requester_id=current_user.id,
        sla_deadline=sla_deadline_for_priority("P3", now),
    )
    db.add(master_ticket)
    db.flush()
    batch.master_ticket_id = master_ticket.id

    for c in payload.candidates:
        candidate = models.OnboardingCandidate(
            batch_id=batch.id,
            first_name=c.first_name.strip(),
            middle_name=(c.middle_name or "").strip() or None,
            last_name=c.last_name.strip(),
            job_title=c.job_title,
            department=c.department,
            clinic_site_id=c.clinic_site_id,
            start_date=c.start_date,
            is_rehire=c.is_rehire,
            workstation_type=c.workstation_type,
            requires_dexis=c.requires_dexis if c.department == schemas.ONBOARDING_DEPARTMENT_DENTAL else None,
            requires_fastattach=c.requires_fastattach if c.department == schemas.ONBOARDING_DEPARTMENT_DENTAL else None,
            workstation_suite=c.workstation_suite if c.department == schemas.ONBOARDING_DEPARTMENT_DENTAL else None,
        )
        db.add(candidate)
        db.flush()

        child_ticket = models.Ticket(
            title=f"{batch_label} Onboarding: {c.first_name} {c.last_name} ({c.job_title})",
            description=(
                f"New hire onboarding for {c.first_name} {c.last_name}, {c.job_title} ({c.department}).\n"
                f"Start date: {c.start_date.strftime('%Y-%m-%d')}. Rehire: {'Yes' if c.is_rehire else 'No'}.\n"
                f"Workstation: {c.workstation_type}."
                + (f" Suite/room: {c.workstation_suite}." if c.workstation_suite else "")
            ),
            category=category.name,
            priority=models.PriorityTier.P3,
            requester_id=current_user.id,
            clinic_site_id=c.clinic_site_id,
            sla_deadline=sla_deadline_for_priority("P3", now),
        )
        db.add(child_ticket)
        db.flush()
        candidate.child_ticket_id = child_ticket.id

        for task in _build_default_onboarding_tasks(candidate):
            task.candidate_id = candidate.id
            db.add(task)

    db.commit()
    db.refresh(batch)

    _send_onboarding_notifications(
        db, background_tasks, "batch_submitted", {c.department for c in payload.candidates},
        notifications.build_onboarding_batch_submitted, batch, current_user,
    )

    return batch


@app.get("/onboarding/batches", response_model=list[schemas.OnboardingBatchResponse])
def read_onboarding_batches(db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    query = db.query(models.OnboardingBatch)
    if current_user.role == models.RoleEnum.hr:
        query = query.filter(models.OnboardingBatch.submitted_by_user_id == current_user.id)
    elif current_user.role not in (models.RoleEnum.technician, models.RoleEnum.admin):
        raise HTTPException(status_code=403, detail="Not authorized to view onboarding requests")
    return query.order_by(models.OnboardingBatch.submitted_at.desc()).all()


@app.get("/onboarding/batches/{batch_id}", response_model=schemas.OnboardingBatchResponse)
def read_onboarding_batch(batch_id: int, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    batch = db.query(models.OnboardingBatch).filter(models.OnboardingBatch.id == batch_id).first()
    if not batch or (
        current_user.role == models.RoleEnum.hr and batch.submitted_by_user_id != current_user.id
    ):
        raise HTTPException(status_code=404, detail="Onboarding batch not found")
    if current_user.role not in (models.RoleEnum.hr, models.RoleEnum.technician, models.RoleEnum.admin):
        raise HTTPException(status_code=403, detail="Not authorized to view onboarding requests")
    return batch


@app.get("/onboarding/tasks", response_model=list[schemas.OnboardingTaskResponse])
def read_onboarding_tasks(assigned_role: str | None = None, status_filter: str | None = Query(None, alias="status"), mine: bool = False, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    # A cross-batch work queue for technicians/EHR admins/trainers - "what's
    # left for me to do," not scoped to one batch at a time.
    _require_roles(current_user, models.RoleEnum.technician, models.RoleEnum.admin)
    query = db.query(models.OnboardingTask)
    if assigned_role:
        query = query.filter(models.OnboardingTask.assigned_role == assigned_role)
    if status_filter:
        query = query.filter(models.OnboardingTask.status == status_filter)
    if mine:
        query = query.filter(models.OnboardingTask.assigned_user_id == current_user.id)
    return query.order_by(models.OnboardingTask.id).all()


@app.patch("/onboarding/tasks/{task_id}", response_model=schemas.OnboardingTaskResponse)
def update_onboarding_task(task_id: int, payload: schemas.OnboardingTaskUpdate, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    _require_roles(current_user, models.RoleEnum.technician, models.RoleEnum.admin)
    task = db.query(models.OnboardingTask).filter(models.OnboardingTask.id == task_id).first()
    if not task:
        raise HTTPException(status_code=404, detail="Onboarding task not found")
    if task.is_blocked:
        raise HTTPException(status_code=400, detail="This task is blocked by a prior stage - it isn't actionable yet")
    if task.triggers_stage1_handoff:
        raise HTTPException(status_code=400, detail="Use POST /onboarding/candidates/{id}/complete-stage1 to complete this task - it generates the new hire's identity")

    update_data = payload.dict(exclude_unset=True)
    if "assigned_user_id" in update_data:
        task.assigned_user_id = update_data["assigned_user_id"]
    if "status" in update_data:
        task.status = update_data["status"]
        if update_data["status"] == "completed":
            task.completed_by_user_id = current_user.id
            task.completed_at = datetime.utcnow()
        else:
            task.completed_by_user_id = None
            task.completed_at = None

    db.commit()

    candidate = db.query(models.OnboardingCandidate).filter(models.OnboardingCandidate.id == task.candidate_id).first()
    # Unblock the next stage's tasks once everything gating them is done -
    # mirrors _build_default_onboarding_tasks' stage2/training grouping.
    stage2_tasks = [t for t in candidate.tasks if not t.triggers_stage1_handoff and t.assigned_role not in (models.OnboardingAssignedRole.clinical_trainer, models.OnboardingAssignedRole.dental_trainer)]
    training_tasks = [t for t in candidate.tasks if t.assigned_role in (models.OnboardingAssignedRole.clinical_trainer, models.OnboardingAssignedRole.dental_trainer)]
    if stage2_tasks and all(t.status == models.OnboardingTaskStatus.completed for t in stage2_tasks):
        for t in training_tasks:
            t.is_blocked = False
    _recompute_candidate_stage(candidate)
    if candidate.stage == models.OnboardingStage.ready:
        batch = db.query(models.OnboardingBatch).filter(models.OnboardingBatch.id == candidate.batch_id).first()
        if all(c.stage == models.OnboardingStage.ready for c in batch.candidates):
            batch.status = models.OnboardingBatchStatus.completed
    db.commit()
    db.refresh(task)
    return task


@app.post("/onboarding/candidates/{candidate_id}/complete-stage1", response_model=schemas.OnboardingStage1Result)
def complete_onboarding_stage1(candidate_id: int, background_tasks: BackgroundTasks, db: Session = Depends(get_db), current_user: models.User = Depends(get_current_user)):
    """The portal-side "Complete Stage 1 & Notify Stakeholders" action - a
    technician has already created the Windows Domain/Email/Okta account
    manually (this app doesn't call Graph to do it - see
    docs/employee-onboarding-prd.md's non-goals); this marks that task
    done, generates a suggested email + one-time temp password for the
    technician to actually set, unblocks Stage 2 (EHR/Dexis/FastAttach),
    and notifies the configured downstream teams (Paychex/NextGen)."""
    _require_roles(current_user, models.RoleEnum.technician, models.RoleEnum.admin)
    candidate = db.query(models.OnboardingCandidate).filter(models.OnboardingCandidate.id == candidate_id).first()
    if not candidate:
        raise HTTPException(status_code=404, detail="Candidate not found")
    if candidate.assigned_email:
        raise HTTPException(status_code=400, detail="Stage 1 has already been completed for this candidate")

    identity_task = next((t for t in candidate.tasks if t.triggers_stage1_handoff), None)
    if not identity_task:
        raise HTTPException(status_code=400, detail="This candidate has no Stage 1 identity task")

    identity_task.status = models.OnboardingTaskStatus.completed
    identity_task.completed_by_user_id = current_user.id
    identity_task.completed_at = datetime.utcnow()

    assigned_email = _generate_assigned_email(candidate.first_name, candidate.last_name, db)
    temp_password = _generate_temp_password()
    candidate.assigned_email = assigned_email

    # Give this new hire a requester account now, rather than waiting on
    # their first login or the next scheduled Entra sync (see
    # entra_sync.py) to notice them - they can be filed tickets for/by
    # from day one. entra_object_id stays null here since the real Entra
    # account doesn't necessarily exist the moment this fires (a
    # technician provisions it manually, per this endpoint's docstring) -
    # it links up automatically the same way a CSV-seeded account does,
    # via login_with_entra's case-insensitive email match on first real
    # login. _generate_assigned_email above already dedupes against
    # models.User.email, so this can't collide with an existing row.
    existing_user = db.query(models.User).filter(func.lower(models.User.email) == assigned_email.lower()).first()
    if not existing_user:
        db.add(models.User(
            username=assigned_email,
            email=assigned_email,
            first_name=candidate.first_name,
            last_name=candidate.last_name,
            clinic_site_id=candidate.clinic_site_id,
            role=models.RoleEnum.requester,
            hashed_password=None,
        ))

    for t in candidate.tasks:
        if t is not identity_task and t.assigned_role != models.OnboardingAssignedRole.clinical_trainer and t.assigned_role != models.OnboardingAssignedRole.dental_trainer:
            t.is_blocked = False

    _recompute_candidate_stage(candidate)
    db.commit()
    db.refresh(candidate)

    _send_onboarding_notifications(
        db, background_tasks, "stage1_complete", {candidate.department},
        notifications.build_onboarding_stage1_complete, candidate, current_user,
    )

    return schemas.OnboardingStage1Result(candidate=candidate, temp_password=temp_password)
