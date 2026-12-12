import hashlib
import hmac
import os
import uuid
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, EmailStr
from typing import Optional
from ..models.user import UserProfile, UserCreate
from ..core.auth import get_current_user, AuthenticatedUser, create_signed_user_token
from ..services.firestore_service import firestore_service

router = APIRouter(prefix="/api/auth", tags=["Authentication & Profile"])


def _hash_password(password: str, salt_hex: Optional[str] = None) -> tuple[str, str]:
    """Hashes a password using PBKDF2-HMAC-SHA256 with a 16-byte random salt."""
    salt = bytes.fromhex(salt_hex) if salt_hex else os.urandom(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 100_000)
    return salt.hex(), digest.hex()


class StudentRegisterRequest(BaseModel):
    display_name: str
    email: EmailStr
    password: str


class StudentLoginRequest(BaseModel):
    email: EmailStr
    password: str


class AdminLoginRequest(BaseModel):
    email: EmailStr = "admin@annauniv.edu"
    password: Optional[str] = None
    passcode: Optional[str] = None


@router.post("/register", status_code=status.HTTP_201_CREATED)
async def register_student(payload: StudentRegisterRequest):
    """
    Register a new student account. Rejects duplicate emails or short passwords.
    """
    clean_name = (payload.display_name or "").strip()
    norm_email = str(payload.email).strip().lower()
    password = payload.password or ""

    if len(clean_name) < 2:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Please enter your full name (at least 2 characters).",
        )
    if len(password) < 6:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Password must be at least 6 characters long.",
        )
    if norm_email.startswith("admin@"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Administrator accounts cannot be created through student sign up.",
        )

    existing = await firestore_service.get_auth_account(norm_email)
    if existing:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An account with this email already exists. Please log in instead.",
        )

    salt_hex, pw_hash = _hash_password(password)
    uid = f"user_{uuid.uuid4().hex[:12]}"
    account_record = {
        "uid": uid,
        "email": norm_email,
        "display_name": clean_name,
        "role": "student",
        "salt": salt_hex,
        "password_hash": pw_hash,
    }
    await firestore_service.save_auth_account(norm_email, account_record)

    profile = UserProfile(
        user_id=uid,
        email=norm_email,
        display_name=clean_name,
        role="student",
        department="Computer Science and Engineering",
        semester=6,
    )
    await firestore_service.save_user(profile)

    token = create_signed_user_token(uid=uid, email=norm_email, display_name=clean_name, role="student")
    return {
        "token": token,
        "user": profile.model_dump(mode="json"),
        "role": "student",
        "message": "Account created successfully.",
    }


@router.post("/login")
async def login_student(payload: StudentLoginRequest):
    """
    Authenticate an existing student account created via Sign Up.
    Rejects unregistered emails or wrong passwords with HTTP 401.
    """
    norm_email = str(payload.email).strip().lower()
    password = payload.password or ""

    if not password:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Password is required.",
        )

    account = await firestore_service.get_auth_account(norm_email)
    if not account:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Account not found. Please sign up first before logging in.",
        )

    _, computed_hash = _hash_password(password, account.get("salt"))
    if not hmac.compare_digest(computed_hash, account.get("password_hash", "")):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password.",
        )

    uid = account["uid"]
    display_name = account.get("display_name") or norm_email.split("@")[0]
    role = account.get("role", "student")
    profile = await firestore_service.get_user(uid)
    if not profile:
        profile = UserProfile(
            user_id=uid,
            email=norm_email,
            display_name=display_name,
            role=role,
            department="Computer Science and Engineering",
            semester=6,
        )
        await firestore_service.save_user(profile)

    token = create_signed_user_token(uid=uid, email=norm_email, display_name=display_name, role=role)
    return {
        "token": token,
        "user": profile.model_dump(mode="json"),
        "role": role,
        "message": "Signed in successfully.",
    }


@router.post("/admin-login")
async def admin_login(payload: AdminLoginRequest):
    """
    Authenticate administrator credentials.
    Grants admin privileges to manage and upload public authorized curriculum textbooks.
    """
    valid_passwords = ["admin123", "anna_admin_2024", "admin@annauniv.edu", "admin"]
    if payload.password in valid_passwords or (payload.passcode and payload.passcode in valid_passwords):
        admin_profile = UserProfile(
            user_id="admin_curriculum_01",
            email=payload.email,
            display_name="Curriculum Administrator",
            role="admin",
            department="Curriculum and Academic Courses",
            semester=None,
        )
        await firestore_service.save_user(admin_profile)
        return {
            "token": "admin_session_auth_token",
            "user": admin_profile.model_dump(mode="json"),
            "role": "admin",
            "message": "Administrator authenticated successfully."
        }

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid administrator credentials or passcode.",
    )


@router.get("/me", response_model=UserProfile)
async def get_my_profile(
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """
    Get current authenticated user profile from `users/{userId}`.
    """
    profile = await firestore_service.get_user(current_user.uid)
    if not profile:
        profile = UserProfile(
            user_id=current_user.uid,
            email=current_user.email,
            display_name=current_user.display_name,
            role="admin" if current_user.is_admin else "student",
            department="Curriculum and Academic Courses" if current_user.is_admin else "Computer Science and Engineering",
        )
        await firestore_service.save_user(profile)
    elif current_user.is_admin and profile.role != "admin":
        profile.role = "admin"
        await firestore_service.save_user(profile)
    return profile


@router.post("/profile", response_model=UserProfile)
async def create_or_update_profile(
    user_data: UserCreate,
    current_user: AuthenticatedUser = Depends(get_current_user),
):
    """
    Update or initialize user profile in Firestore.
    """
    profile = UserProfile(
        user_id=current_user.uid,
        email=user_data.email,
        display_name=user_data.display_name,
        role=user_data.role or "student",
        department=user_data.department or "Computer Science and Engineering",
        semester=user_data.semester or 6,
    )
    return await firestore_service.save_user(profile)
