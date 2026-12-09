"""
Authentication controller - handles all auth-related endpoints
"""

import asyncio
import logging
from typing import Any, Dict

from jose import jwt

from ..api.models import (
    AuthResponse,
    EmailVerificationRequest,
    ForgotPasswordRequest,
    GeneralApiResponse,
    LoginRequest,
    LoginResponse,
    RefreshTokenRequest,
    ResendVerificationCodeRequest,
    ResetPasswordRequest,
    TokenBundle,
    UserBasic,
    UserRegistrationRequest,
)
from ..core.exceptions import UserNotFoundError
from ..core.log_sanitize import mask_email
from ..services.account_erasure import get_account_erasure_requester
from ..services.cognito_service import get_cognito_service
from ..services.dynamodb_service import get_dynamodb_service
from ..services.echo_service import get_echo_service
from ..services.user_linking_service import UserLinkingService
from ..services.user_service import UserService

logger = logging.getLogger(__name__)


class AuthController:
    """Controller for authentication operations"""

    def __init__(self):
        self.cognito_service = get_cognito_service()
        self.user_service = UserService()
        self.dynamodb_service = get_dynamodb_service()
        self.linking_service = UserLinkingService(self.dynamodb_service)
        self.echo_service = get_echo_service()

    async def register(self, payload: UserRegistrationRequest) -> AuthResponse:
        """Register a new user account"""
        # Split full name into first and last name
        name_parts = payload.fullName.strip().split(" ", 1)
        first_name = name_parts[0]
        last_name = name_parts[1] if len(name_parts) > 1 else ""

        # Register user with Cognito
        signup_result = await self.cognito_service.sign_up_user(
            email=payload.email,
            password=payload.password,
            first_name=first_name,
            last_name=last_name,
            phone_number=payload.phoneNumber,
        )

        # Store anonymousId temporarily for linking after email verification
        # (We'll retrieve it from the registration request during confirm_email)
        if payload.anonymousId:
            # TODO: Store in cache/session for email confirmation flow
            logger.info(f"Registration with anonymousId: {payload.anonymousId}")

        user = UserBasic(
            id=signup_result["userSub"],
            email=payload.email,
            fullName=payload.fullName,
            isVerified=signup_result.get("userConfirmed", False),
        )

        return AuthResponse(
            success=True,
            data={
                "user": user.dict(),
                "message": (
                    "Registration successful. "
                    "Please check your email for verification code."
                ),
            },
        )

    async def login(self, payload: LoginRequest) -> LoginResponse:
        """Authenticate user and return tokens"""
        # Authenticate with Cognito
        auth_result = await self.cognito_service.authenticate_user(
            email=payload.email, password=payload.password
        )

        # Build the user from the ID token we just received instead of a second
        # Cognito GetUser round-trip (~150-250ms saved on a high-volume path).
        # The token is trusted — Cognito issued it in the call above over TLS —
        # so we read its claims directly. `cognito:username` preserves the exact
        # user_id value the previous get_user_by_email().username returned.
        claims = jwt.get_unverified_claims(auth_result["idToken"])
        user_id = claims.get("cognito:username") or claims.get("sub", "")

        user = UserBasic(
            id=user_id,
            email=claims.get("email", payload.email),
            fullName=f"{claims.get('given_name', '')} "
            f"{claims.get('family_name', '')}".strip(),
            isVerified=bool(claims.get("email_verified", False)),
        )

        # Just record login activity - don't create profiles during login
        try:
            await self.user_service.record_login_activity(user_id)
            logger.info(f"Recorded login activity for user: {user_id}")

        except Exception as e:
            # Log the error but don't fail the login
            logger.error(f"Failed to record login activity: {e}")

        tokens = TokenBundle(
            accessToken=auth_result["accessToken"],
            refreshToken=auth_result["refreshToken"],
        )

        return LoginResponse(
            success=True,
            data={
                "user": user.dict(),
                "tokens": tokens.dict(),
                "message": "Login successful",
            },
        )

    async def forgot_password(
        self, payload: ForgotPasswordRequest
    ) -> GeneralApiResponse:
        """Initiate password reset process"""
        await self.cognito_service.forgot_password(payload.email)
        return GeneralApiResponse(
            success=True,
            message=(
                "If an account with this email exists, "
                "you will receive a password reset code."
            ),
        )

    async def reset_password(self, payload: ResetPasswordRequest) -> GeneralApiResponse:
        """Reset password using verification code"""
        # Reset password in Cognito
        await self.cognito_service.confirm_forgot_password(
            email=payload.email,
            confirmation_code=payload.resetCode,
            new_password=payload.newPassword,
        )

        # Update user profile with latest Cognito data (if profile exists)
        try:
            # Get updated user details from Cognito
            user_details = await self.cognito_service.get_user_by_email(payload.email)
            user_id = user_details["username"]

            # Only sync if profile already exists - don't create new ones
            existing_profile = await self.user_service.get_user_profile(user_id)
            if existing_profile:
                # Note: Cognito sync removed for security reasons
                logger.info(
                    f"User profile exists but sync with Cognito "
                    f"not available: {user_id}"
                )
            else:
                logger.info(f"No existing profile to sync for user: {user_id}")

        except Exception as e:
            # Log the error but don't fail the password reset
            logger.error(f"Failed to sync user data after password reset: {e}")

        return GeneralApiResponse(
            success=True,
            message=(
                "Password has been reset successfully. "
                "You can now log in with your new password."
            ),
        )

    async def refresh_token(self, payload: RefreshTokenRequest) -> AuthResponse:
        """Refresh access token using refresh token"""
        # Refresh token with Cognito. Pass the username so SECRET_HASH can be
        # computed when the app client has a secret.
        auth_result = await self.cognito_service.refresh_access_token(
            payload.refreshToken, username=payload.username
        )

        return AuthResponse(
            success=True,
            data={
                "tokens": {
                    "accessToken": auth_result["accessToken"],
                    "refreshToken": auth_result["refreshToken"],
                }
            },
            message="Token refreshed successfully",
        )

    async def confirm_email(
        self, payload: EmailVerificationRequest
    ) -> GeneralApiResponse:
        """
        Confirm email address with verification code
        and create user profile in DynamoDB
        """
        try:
            # Confirm email with Cognito
            await self.cognito_service.confirm_sign_up(
                email=payload.email, confirmation_code=payload.verificationCode
            )

            # After successful email confirmation, create user profile in DynamoDB
            try:
                # Get the full user details from Cognito
                user_details = await self.cognito_service.get_user_by_email(
                    payload.email
                )

                # Create user profile in DynamoDB
                user_profile = await self.user_service.create_user_profile_from_cognito(
                    user_details
                )
                logger.info(
                    f"Created user profile in DynamoDB for user: {user_profile.user_id}"
                )

                # These three post-profile steps are independent — run them
                # concurrently instead of sequentially. Each owns its error
                # handling (a failure must not fail confirmation or the others).
                uid = user_profile.user_id

                async def _apply_terms() -> None:
                    if not payload.termsAcceptedAt:
                        return
                    try:
                        await self.user_service.update_user_profile(
                            uid,
                            {
                                "terms_accepted_at": payload.termsAcceptedAt,
                                "terms_version": "1.0",
                            },
                        )
                        logger.info(f"Applied terms to user profile: {uid}")
                    except Exception as terms_error:
                        logger.error(f"Failed to apply terms for {uid}: {terms_error}")

                async def _link_anonymous() -> None:
                    if not payload.anonymousId:
                        return
                    try:
                        anon_id = f"anon_{payload.anonymousId}"
                        link_results = await self.linking_service.link_anonymous_data(
                            anonymous_id=anon_id, user_id=uid
                        )
                        logger.info(
                            f"Anonymous data linking completed for {uid}: "
                            f"{link_results}"
                        )
                    except Exception as link_error:
                        logger.error(f"Failed to link anonymous data: {link_error}")

                async def _backlink_recipients() -> None:
                    # Back-link recipient rows that other users created with this
                    # email before this user signed up. Without this, their inbox
                    # is silent (recipient row's recipient_user_id is None).
                    try:
                        await self.echo_service.link_user_to_recipients(
                            user_id=uid, email=user_profile.email
                        )
                    except Exception as backlink_error:
                        logger.error(
                            f"Failed to back-link recipients for {uid}: "
                            f"{backlink_error}"
                        )
                        # The offline backfill script recovers
                        # (scripts/backfill_recipient_user_id.py).

                await asyncio.gather(
                    _apply_terms(), _link_anonymous(), _backlink_recipients()
                )

            except Exception as e:
                # Log the error but don't fail the email confirmation
                # The user can still use the system, profile creation can be retried
                logger.error(
                    f"Failed to create user profile in DynamoDB "
                    f"after email confirmation: {e}"
                )
                # In production, you might want to trigger a retry mechanism or alert

            return GeneralApiResponse(
                success=True,
                message="Email verified successfully. Your account is now active.",
            )

        except Exception as e:
            logger.error(f"Email confirmation failed: {e}")
            raise

    async def resend_verification_code(
        self, payload: ResendVerificationCodeRequest
    ) -> GeneralApiResponse:
        """Resend email verification code"""
        await self.cognito_service.resend_confirmation_code(payload.email)
        return GeneralApiResponse(
            success=True,
            message="Verification code has been sent to your email address.",
        )

    async def get_current_user_profile(
        self, current_user: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Get current authenticated user profile"""
        return {"success": True, "data": {"user": current_user}}

    async def logout(self, current_user: Dict[str, Any]) -> GeneralApiResponse:
        """Logout current user and invalidate tokens"""
        try:
            user_id = current_user.get("id") or current_user.get("sub")
            user_email = current_user.get("email")

            # Record logout activity (only if profile exists)
            if user_id:
                try:
                    await self.user_service.record_logout_activity(user_id)
                    logger.info(f"Logout activity recorded for user: {user_id}")
                except Exception as e:
                    logger.warning(f"Failed to record logout activity: {e}")

            # Invalidate tokens by signing out user from all devices
            if user_email:
                try:
                    await self.cognito_service.admin_user_global_sign_out(user_email)
                    logger.info(f"User signed out globally: {mask_email(user_email)}")
                except Exception as e:
                    # Don't fail logout if global sign out fails
                    logger.warning(f"Failed to sign out user globally: {e}")

            logger.info(f"User logout processed successfully: {user_id}")

        except Exception as e:
            # Don't fail logout if any step fails
            logger.warning(f"Error during logout processing: {e}")

        return GeneralApiResponse(success=True, message="Logged out successfully")

    async def delete_account(self, current_user: Dict[str, Any]) -> GeneralApiResponse:
        """Delete current user account from both Cognito and DynamoDB"""
        user_id = current_user.get("id") or current_user.get("sub")
        user_email = current_user.get("email")

        # Cognito ACCESS tokens carry no `email` claim, and the app authenticates
        # with the access token — so `current_user["email"]` is None on this
        # path. The Cognito username IS the email (see sign_up_user), so resolve
        # it from the users table by sub. Without this the previous code hit the
        # `if user_email and user_id` guard as False, SKIPPED the delete, and
        # STILL returned success — the client cleared its tokens while the
        # Cognito account lived on, so the user could log straight back in.
        if not user_email and user_id:
            try:
                profile = await self.user_service.get_user_profile(user_id)
                user_email = getattr(profile, "email", None) if profile else None
            except Exception as e:
                logger.warning(f"Failed to resolve email for account deletion: {e}")

        if not user_id or not user_email:
            # Never report success when nothing was deleted — the client clears
            # tokens on success, which would strand a still-active account.
            logger.error(
                "Account deletion aborted — could not identify user "
                f"(id={'present' if user_id else 'missing'}, "
                f"email={'present' if user_email else 'missing'})"
            )
            return GeneralApiResponse(
                success=False,
                message="Unable to identify account for deletion. Please try again.",
            )

        # Every Reflection Room record (handoff §14), requested BEFORE the
        # login is deleted. Writes the ~erased marker (the data is unreadable
        # from here on) and queues the bulk delete, which can outlast the API
        # Gateway timeout. Requested afterwards, a Lambda that died between
        # the two left no marker and no job, and the client's retry failed on
        # the missing Cognito user, so the erasure was lost. Every step is
        # idempotent, so a retry simply requests it again. Never raises: a
        # failure is retried by SQS or alarmed with the id
        # (services/account_erasure.py), and must not keep the login alive.
        await get_account_erasure_requester().request(user_id)

        # Then Cognito: removing the login is what the user is actually
        # asking for. If this fails the error propagates and the login and
        # profile are left intact for the retry. UserNotFound means an earlier
        # attempt already deleted the login and died before finishing, so
        # carry on with the rest instead of failing the retry forever.
        try:
            await self.cognito_service.admin_delete_user(user_email)
            logger.info(f"Deleted user from Cognito: {mask_email(user_email)}")
        except UserNotFoundError:
            # Not found BY EMAIL does not prove the login is gone: the
            # profile's email can differ from the Cognito username (changed
            # address, case drift). Look the login up by sub; only if that
            # also finds nothing is it really already deleted. A failed
            # lookup propagates, so a live login is never reported deleted.
            username = await self.cognito_service.find_username_by_sub(user_id)
            if username:
                await self.cognito_service.admin_delete_user(username)
                logger.warning(
                    f"Cognito username differed from profile email for "
                    f"user_id={user_id}; deleted the login found by sub"
                )
            else:
                logger.warning(
                    f"Cognito user {mask_email(user_email)} already deleted "
                    f"(retry of user_id={user_id}); finishing the deletion"
                )

        # The profile second. By this point access is already gone, so a
        # failure here must NOT be reported as a failed deletion — the user
        # cannot log in to retry, and the old behaviour invited them to try
        # anyway while the row survived indefinitely. Production accumulated
        # 25 such orphans, and get_user_by_email could resolve a live address
        # to one of them (see _rank_profile_rows).
        try:
            await self.user_service.delete_user_account(user_id)
            logger.info(f"Deleted user profile from DynamoDB: {user_id}")
        except Exception as e:
            logger.error(
                f"Orphaned user profile: Cognito user for {mask_email(user_email)} "
                f"was deleted but its DynamoDB row user_id={user_id} was not "
                f"({e}). The account is inaccessible as intended; the row needs "
                "removing out of band."
            )

        return GeneralApiResponse(success=True, message="Account deleted successfully")
