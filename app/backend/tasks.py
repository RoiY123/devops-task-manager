from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.backend.database import get_db
from app.backend.models import Task as TaskModel, User
from app.backend.schemas import Task, TaskCreate, TaskUpdate
from app.backend.security import get_current_user
from app.backend.visibility import ensure_can_change, get_visible_task, visible_tasks


router = APIRouter()


# Lists the tasks the caller may see, optionally only done or only open ones.
@router.get("/tasks", response_model=list[Task])
def get_tasks(
    completed: bool | None = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    statement = select(TaskModel).where(visible_tasks(current_user))

    if completed is not None:
        statement = statement.where(
            TaskModel.completed == completed
        )

    statement = statement.order_by(TaskModel.id)

    return db.scalars(statement).all()


# One task the caller may see; any other is reported as not found.
@router.get("/tasks/{task_id}", response_model=Task)
def get_task(
    task_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    return get_visible_task(db, current_user, task_id)


# Creates a task owned by the caller, in the caller's business.
@router.post("/tasks", response_model=Task, status_code=201)
def create_task(
    task: TaskCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    new_task = TaskModel(
        title=task.title,
        completed=False,
        owner_id=current_user.id,
        business_id=current_user.business_id,
    )

    db.add(new_task)
    db.commit()
    db.refresh(new_task)

    return new_task


# Changes a task's title or done state; needs the right to change it.
@router.patch("/tasks/{task_id}", response_model=Task)
def update_task(
    task_id: int,
    updated_task: TaskUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    task = get_visible_task(db, current_user, task_id)
    ensure_can_change(db, current_user, task)

    if updated_task.title is not None:
        task.title = updated_task.title
    
    if updated_task.completed is not None:
        task.completed = updated_task.completed

    db.commit()
    db.refresh(task)

    return task


# Deletes a task; needs the right to change it.
@router.delete("/tasks/{task_id}", status_code=204)
def delete_task(
    task_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    task = get_visible_task(db, current_user, task_id)
    ensure_can_change(db, current_user, task)

    db.delete(task)
    db.commit()
