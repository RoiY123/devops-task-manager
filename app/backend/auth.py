"""Authentication endpoints: how a user of a business gets a login token."""
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.backend.database import get_db
from app.backend.models import Business, User
from app.backend.schemas import Token, UserLogin
from app.backend.security import (
    create_access_token,
    temporary_password_expired,
    verify_login_password,
)


router = APIRouter()


# Logs a user of the named business in and returns a login token.
# Accounts are created by the operator (app/backend/cli.py);
# there is deliberately no public registration endpoint.
@router.post(
    "/businesses/{slug}/login",
    response_model=Token,
    status_code=status.HTTP_200_OK
)
def login_user(
    slug: str,
    user_data: UserLogin,
    db: Session = Depends(get_db),
):
    # Only users of the named business match, ignoring capitals;
    # an unknown business simply matches nobody.
    users = db.scalars(
        select(User)
        .join(User.business)
        .where(
            Business.slug == slug,
            func.lower(User.email) == user_data.email.strip().lower(),
        )
    ).all()

    # Two matches can only be accounts differing in capitals;
    # refuse rather than guess which one is meant.
    user = users[0] if len(users) == 1 else None

    if not verify_login_password(
        user_data.password,
        user.hashed_password if user else None,
    ):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect email or password",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # Only after the password check, so only someone who knows it learns this.
    if temporary_password_expired(user):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Your temporary password has expired; ask for a new one",
        )

    access_token = create_access_token(user_id=user.id)

    return Token(
        access_token=access_token,
        token_type="bearer",
        must_change_password=user.must_change_password,
    )
