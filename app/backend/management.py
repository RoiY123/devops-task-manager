"""Endpoints for the management page; each works only in the caller's own business."""
from dataclasses import asdict

from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.backend.accounts import (
    UserListing,
    add_user,
    change_own_password,
    grant_task_edit,
    grant_task_view,
    list_task_grants,
    list_users,
    reassign_all_tasks,
    reassign_tasks,
    remove_user,
    reset_password,
    revoke_task_edit,
    revoke_task_view,
    set_role,
    set_task_editing,
    set_task_visibility,
    transfer_leadership,
)
from app.backend.database import get_db
from app.backend.models import PERMISSION_EDIT, PERMISSION_VIEW, Task, User
from app.backend.permissions import (
    can_manage,
    check_add_user,
    check_can_view_management,
    check_grant,
    check_reassign_tasks,
    check_remove_user,
    check_reset_password,
    check_revoke,
    check_set_editing,
    check_set_role,
    check_set_visibility,
    check_transfer_leadership,
)
from app.backend.schemas import (
    AddedUser,
    GrantSummary,
    LeadershipTransfer,
    LevelChange,
    Me,
    NewUser,
    PasswordChange,
    Reassigned,
    Removed,
    RoleChange,
    TaskReassignment,
    TasksReceiver,
    TemporaryPassword,
    Token,
    UserSummary,
)
from app.backend.security import (
    create_access_token,
    generate_temporary_password,
    get_current_user,
    get_token_user,
)
from app.backend.visibility import visible_tasks


router = APIRouter()


def summary(row: UserListing) -> UserSummary:
    return UserSummary(
        id=row.user_id,
        email=row.email,
        role="leader" if row.is_leader else row.role,
        sees=row.view_level,
        edits=row.edit_level,
    )


def users_of(db: Session, user: User) -> list[UserListing]:
    # The business comes from the caller's login, never from the request.
    return list_users(db, user.business.slug)


def user_in_business(db: Session, actor: User, user_id: int) -> User:
    user = db.get(User, user_id)
    # Another business's user is reported as missing, revealing nothing.
    if user is None or user.business_id != actor.business_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    return user


def summary_of(db: Session, user: User) -> UserSummary:
    # Read back after the change, so the page shows what was actually saved.
    return summary(next(row for row in users_of(db, user) if row.user_id == user.id))


def lock_for_change(db: Session, actor: User, *users: User) -> None:
    """Re-read the business and users under lock, so a change saved at this moment is seen."""
    # Business first, then users by id: the order other changes lock in, so none deadlock.
    db.refresh(actor.business, with_for_update=True)
    for user in sorted({actor, *users}, key=lambda user: user.id):
        db.refresh(user, with_for_update=True)


# The caller's own role and access, and whether they must change their password.
@router.get("/me", response_model=Me)
def get_me(
    db: Session = Depends(get_db),
    # Reachable with a temporary password, so the page learns it must be changed.
    current_user: User = Depends(get_token_user),
):
    return Me(
        **summary_of(db, current_user).model_dump(),
        business_slug=current_user.business.slug,
        can_manage=can_manage(current_user),
        must_change_password=current_user.must_change_password,
    )


# The caller changes their own password with the current one; ends their other logins.
@router.put("/me/password", response_model=Token)
def change_my_password(
    change: PasswordChange,
    db: Session = Depends(get_db),
    # Reachable with a temporary password: this is how it gets changed.
    current_user: User = Depends(get_token_user),
):
    change_own_password(
        db,
        user=current_user,
        current_password=change.current_password,
        new_password=change.new_password,
    )
    # Every earlier token is now refused, this device's too; this one replaces it.
    return Token(
        access_token=create_access_token(user_id=current_user.id),
        token_type="bearer",
        must_change_password=current_user.must_change_password,
    )


# The leader or an admin adds a user, who gets a temporary password.
@router.post("/business/users", response_model=AddedUser, status_code=status.HTTP_201_CREATED)
def add_business_user(
    new: NewUser,
    response: Response,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    lock_for_change(db, current_user)
    check_add_user(current_user)
    password = generate_temporary_password()
    user = add_user(
        db,
        business_slug=current_user.business.slug,
        email=new.email,
        role=new.role,
        password=password,
        actor=current_user,
    )
    # The only copy of the password: no browser or proxy may keep this answer.
    response.headers["Cache-Control"] = "no-store"
    return AddedUser(user=summary_of(db, user), temporary_password=password)


# Gives a user a new temporary password; the leader, or an admin who edits all.
@router.post("/business/users/{user_id}/password-reset", response_model=TemporaryPassword)
def reset_business_user_password(
    user_id: int,
    response: Response,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    target = user_in_business(db, current_user, user_id)
    lock_for_change(db, current_user, target)
    check_reset_password(current_user, target)
    password = generate_temporary_password()
    reset_password(
        db,
        business_slug=current_user.business.slug,
        email=target.email,
        password=password,
        actor=current_user,
    )
    # The only copy of the password: no browser or proxy may keep this answer.
    response.headers["Cache-Control"] = "no-store"
    return TemporaryPassword(temporary_password=password)


# Removes a user from the business, reassigning or deleting their tasks.
@router.delete("/business/users/{user_id}", response_model=Removed)
def remove_business_user(
    user_id: int,
    reassign_to: int | None = None,
    delete_tasks: bool = False,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    target = user_in_business(db, current_user, user_id)
    receiver = user_in_business(db, current_user, reassign_to) if reassign_to is not None else None
    # Locked before counting: no task can be added to the user from here on.
    lock_for_change(db, current_user, target, *([receiver] if receiver else []))
    task_count = db.scalar(
        select(func.count()).select_from(Task).where(Task.owner_id == target.id)
    )
    check_remove_user(
        db,
        current_user,
        target,
        task_count=task_count,
        delete_tasks=delete_tasks,
        receiver=receiver,
    )
    result = remove_user(
        db,
        business_slug=current_user.business.slug,
        email=target.email,
        actor=current_user,
        reassign_to=receiver.email if receiver else None,
    )
    return Removed(**asdict(result))


# Moves every task of one user to another user in the business.
@router.post("/business/users/{user_id}/reassign-tasks", response_model=Reassigned)
def reassign_user_tasks(
    user_id: int,
    change: TasksReceiver,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    source = user_in_business(db, current_user, user_id)
    receiver = user_in_business(db, current_user, change.to_user_id)
    lock_for_change(db, current_user, source, receiver)
    check_reassign_tasks(db, current_user, [source], receiver)
    result = reassign_all_tasks(
        db,
        business_slug=current_user.business.slug,
        from_email=source.email,
        to_email=receiver.email,
        actor=current_user,
    )
    return Reassigned(**asdict(result))


# Moves chosen tasks (1 to 500) to another user in the business, all or nothing.
@router.post("/business/tasks/reassign", response_model=Reassigned)
def reassign_chosen_tasks(
    change: TaskReassignment,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    receiver = user_in_business(db, current_user, change.to_user_id)
    ids = set(change.task_ids)
    chosen = select(Task).where(Task.id.in_(ids), visible_tasks(current_user))
    first_read = db.scalars(chosen).all()
    # A task the caller cannot see is reported like a missing one, revealing nothing.
    if len(first_read) != len(ids):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Task not found")
    owner_ids = {task.owner_id for task in first_read}
    owners = [db.get(User, owner_id) for owner_id in owner_ids]

    # Business, then users, then tasks: the order removal locks in, so neither deadlocks.
    lock_for_change(db, current_user, receiver, *owners)
    tasks = db.scalars(
        chosen.with_for_update().execution_options(populate_existing=True)
    ).all()
    if len(tasks) != len(ids) or {task.owner_id for task in tasks} != owner_ids:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="The tasks changed meanwhile; try again",
        )

    check_reassign_tasks(db, current_user, owners, receiver)
    result = reassign_tasks(db, tasks=tasks, receiver=receiver, actor=current_user)
    return Reassigned(**asdict(result))


# The management page's list of users, with their roles and access levels.
@router.get("/business/users", response_model=list[UserSummary])
def get_business_users(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    check_can_view_management(current_user)
    return [summary(row) for row in users_of(db, current_user)]


# The management page's list of who may see or change whose tasks.
@router.get("/business/grants", response_model=list[GrantSummary])
def get_business_grants(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    check_can_view_management(current_user)
    return [
        GrantSummary(**asdict(row))
        for row in list_task_grants(db, current_user.business.slug)
    ]


# Promotes or demotes a user; admins may only promote members.
@router.put("/business/users/{user_id}/role", response_model=UserSummary)
def change_role(
    user_id: int,
    change: RoleChange,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    target = user_in_business(db, current_user, user_id)
    check_set_role(current_user, target)
    set_role(
        db,
        business_slug=current_user.business.slug,
        email=target.email,
        role=change.role,
        actor=current_user,
    )
    return summary_of(db, target)


# Sets whether a user sees all tasks or only their own (plus grants).
@router.put("/business/users/{user_id}/task-visibility", response_model=UserSummary)
def change_task_visibility(
    user_id: int,
    change: LevelChange,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    target = user_in_business(db, current_user, user_id)
    check_set_visibility(current_user, target)
    set_task_visibility(
        db,
        business_slug=current_user.business.slug,
        email=target.email,
        sees_all=change.level == "all",
        actor=current_user,
    )
    return summary_of(db, target)


# Sets whether a user may change all tasks or only their own (plus grants).
@router.put("/business/users/{user_id}/task-editing", response_model=UserSummary)
def change_task_editing(
    user_id: int,
    change: LevelChange,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    target = user_in_business(db, current_user, user_id)
    edits_all = change.level == "all"
    check_set_editing(current_user, target, edits_all=edits_all)
    set_task_editing(
        db,
        business_slug=current_user.business.slug,
        email=target.email,
        edits_all=edits_all,
        actor=current_user,
    )
    return summary_of(db, target)


def grant_pair(db: Session, actor: User, user_id: int, owner_id: int) -> tuple[User, User]:
    return user_in_business(db, actor, user_id), user_in_business(db, actor, owner_id)


def grant_arguments(actor: User, viewer: User, owner: User) -> dict:
    return {
        "business_slug": actor.business.slug,
        "viewer_email": viewer.email,
        "owner_email": owner.email,
        "actor": actor,
    }


# Lets a user see every task of one owner.
@router.post("/business/users/{user_id}/view-grants/{owner_id}", response_model=UserSummary)
def add_view_grant(
    user_id: int,
    owner_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    viewer, owner = grant_pair(db, current_user, user_id, owner_id)
    check_grant(db, current_user, viewer, owner, permission=PERMISSION_VIEW)
    grant_task_view(db, **grant_arguments(current_user, viewer, owner))
    return summary_of(db, viewer)


# Lets a user see and change every task of one owner.
@router.post("/business/users/{user_id}/edit-grants/{owner_id}", response_model=UserSummary)
def add_edit_grant(
    user_id: int,
    owner_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    viewer, owner = grant_pair(db, current_user, user_id, owner_id)
    check_grant(db, current_user, viewer, owner, permission=PERMISSION_EDIT)
    grant_task_edit(db, **grant_arguments(current_user, viewer, owner))
    return summary_of(db, viewer)


# Takes away a user's sight of one owner's tasks.
@router.delete("/business/users/{user_id}/view-grants/{owner_id}", response_model=UserSummary)
def remove_view_grant(
    user_id: int,
    owner_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    viewer, owner = grant_pair(db, current_user, user_id, owner_id)
    check_revoke(current_user, viewer, owner)
    revoke_task_view(db, **grant_arguments(current_user, viewer, owner))
    return summary_of(db, viewer)


# Takes away changing one owner's tasks; seeing them stays.
@router.delete("/business/users/{user_id}/edit-grants/{owner_id}", response_model=UserSummary)
def remove_edit_grant(
    user_id: int,
    owner_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    viewer, owner = grant_pair(db, current_user, user_id, owner_id)
    check_revoke(current_user, viewer, owner)
    revoke_task_edit(db, **grant_arguments(current_user, viewer, owner))
    return summary_of(db, viewer)


# The leader hands leadership to an admin and becomes an admin.
@router.post("/business/leadership", response_model=list[UserSummary])
def change_leadership(
    transfer: LeadershipTransfer,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    new_leader = user_in_business(db, current_user, transfer.user_id)
    check_transfer_leadership(current_user, new_leader)
    transfer_leadership(
        db,
        business_slug=current_user.business.slug,
        email=new_leader.email,
        actor=current_user,
    )
    # The caller was the leader (the check ensures it) and is now an admin.
    return [summary_of(db, new_leader), summary_of(db, current_user)]
