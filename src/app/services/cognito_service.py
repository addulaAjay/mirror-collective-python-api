"""
AWS Cognito service for user authentication and management
"""

import asyncio
import base64
import hashlib
import hmac
import logging
import os
from functools import lru_cache
from typing import Any, Dict, NoReturn, Optional

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

from ..core.exceptions import (
    AuthenticationError,
    CognitoServiceError,
    UserAlreadyExistsError,
    UserNotFoundError,
    ValidationError,
)
from ..core.log_sanitize import mask_email

logger = logging.getLogger(__name__)


class CognitoService:
    """Service for AWS Cognito user pool operations"""

    def __init__(self):
        self.region = os.getenv("AWS_REGION", "us-east-1")
        user_pool_id = os.getenv("COGNITO_USER_POOL_ID")
        client_id = os.getenv("COGNITO_CLIENT_ID")
        self.client_secret = os.getenv("COGNITO_CLIENT_SECRET")

        if not all([user_pool_id, client_id]):
            raise ValueError("Missing required Cognito configuration")

        # Runtime checks instead of assert statements for security
        if user_pool_id is None:
            raise ValueError("COGNITO_USER_POOL_ID environment variable is required")
        if client_id is None:
            raise ValueError("COGNITO_CLIENT_ID environment variable is required")

        self.user_pool_id: str = user_pool_id
        self.client_id: str = client_id

        # Tune boto3 client for high-concurrency FastAPI/Lambda:
        # - max_pool_connections=50 prevents saturating the default 10-connection
        #   pool under burst auth load (login spikes, token refresh waves).
        # - retries=adaptive backs off intelligently on Cognito throttling.
        self.client = boto3.client(
            "cognito-idp",
            region_name=self.region,
            config=Config(
                max_pool_connections=50,
                retries={"max_attempts": 5, "mode": "adaptive"},
            ),
        )

        logger.info(f"Initialized CognitoService for pool {self.user_pool_id}")

    def _get_secret_hash(self, username: str) -> Optional[str]:
        """Generate secret hash for Cognito client"""
        if not self.client_secret:
            return None

        message = username + self.client_id
        dig = hmac.new(
            str(self.client_secret).encode("utf-8"),
            msg=str(message).encode("utf-8"),
            digestmod=hashlib.sha256,
        ).digest()
        return base64.b64encode(dig).decode()

    def _handle_cognito_error(self, error: ClientError, operation: str) -> NoReturn:
        """Handle and transform Cognito errors to our custom exceptions"""
        error_code = error.response["Error"]["Code"]
        error_message = error.response["Error"]["Message"]

        # Log only the (safe) error code at ERROR for alerting. The raw Cognito
        # message can echo identifiers, so keep it at DEBUG.
        logger.error(f"Cognito {operation} error: {error_code}")
        logger.debug(f"Cognito {operation} error detail: {error_message}")

        error_mappings = {
            "UsernameExistsException": UserAlreadyExistsError(
                "An account with this email already exists"
            ),
            "UserNotFoundException": UserNotFoundError("User not found"),
            "NotAuthorizedException": AuthenticationError("Invalid email or password"),
            "InvalidPasswordException": ValidationError(
                "Password does not meet requirements",
                [{"field": "password", "message": error_message}],
            ),
            "InvalidParameterException": ValidationError(
                "Invalid parameters provided",
                [{"field": "general", "message": error_message}],
            ),
            "CodeMismatchException": ValidationError(
                "Invalid verification code",
                [{"field": "verificationCode", "message": "Invalid verification code"}],
            ),
            "ExpiredCodeException": ValidationError(
                "Verification code has expired",
                [
                    {
                        "field": "verificationCode",
                        "message": "Verification code has expired",
                    }
                ],
            ),
            "LimitExceededException": ValidationError(
                "Too many attempts. Please try again later.",
                [{"field": "general", "message": "Rate limit exceeded"}],
            ),
            "TooManyRequestsException": ValidationError(
                "Too many requests. Please try again later.",
                [{"field": "general", "message": "Rate limit exceeded"}],
            ),
            "UserNotConfirmedException": AuthenticationError(
                "Account not verified. Please check your email for verification code."
            ),
            "PasswordResetRequiredException": AuthenticationError(
                "Password reset required. Please reset your password."
            ),
        }

        if error_code in error_mappings:
            raise error_mappings[error_code]
        else:
            raise CognitoServiceError(
                f"Cognito operation failed: {error_message}", error_code
            )

    async def sign_up_user(
        self,
        email: str,
        password: str,
        first_name: str,
        last_name: str,
        phone_number: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Register a new user in Cognito using SignUpCommand (self-registration)"""
        try:
            user_attributes = [
                {"Name": "email", "Value": email},
                {"Name": "given_name", "Value": first_name},
                {"Name": "family_name", "Value": last_name},
            ]
            if phone_number:
                user_attributes.append(
                    {"Name": "phone_number", "Value": phone_number.strip()}
                )

            params = {
                "ClientId": self.client_id,
                "Username": email,  # Use email as username for self-registration
                "Password": password,
                "UserAttributes": user_attributes,
            }

            if self.client_secret:
                secret_hash = self._get_secret_hash(email)
                if secret_hash:
                    params["SecretHash"] = secret_hash

            response = await asyncio.to_thread(self.client.sign_up, **params)

            logger.info(f"User registered successfully: {mask_email(email)}")

            return {
                "userSub": response["UserSub"],
                "codeDeliveryDetails": response.get("CodeDeliveryDetails", {}),
                "userConfirmed": response.get("UserConfirmed", False),
            }

        except ClientError as e:
            self._handle_cognito_error(e, "sign_up")
        except Exception as e:
            logger.exception(f"Unexpected error during sign up: {str(e)}")
            raise CognitoServiceError(f"Sign up failed: {str(e)}")

    async def authenticate_user(self, email: str, password: str) -> Dict[str, Any]:
        """Authenticate user with email and password using ADMIN_NO_SRP_AUTH"""
        try:
            params: Dict[str, Any] = {
                "UserPoolId": self.user_pool_id,
                "ClientId": self.client_id,
                "AuthFlow": "ADMIN_NO_SRP_AUTH",
                "AuthParameters": {"USERNAME": email, "PASSWORD": password},
            }

            if self.client_secret:
                secret_hash = self._get_secret_hash(email)
                if secret_hash:
                    params["AuthParameters"]["SECRET_HASH"] = secret_hash

            response = await asyncio.to_thread(
                self.client.admin_initiate_auth, **params
            )

            if not response.get("AuthenticationResult"):
                raise AuthenticationError("Authentication failed - no tokens returned")

            auth_result = response["AuthenticationResult"]
            access_token = auth_result.get("AccessToken")
            refresh_token = auth_result.get("RefreshToken")
            id_token = auth_result.get("IdToken")

            if not all([access_token, refresh_token, id_token]):
                raise AuthenticationError(
                    "Authentication failed - incomplete token response"
                )

            logger.info(f"User authenticated successfully: {mask_email(email)}")

            return {
                "accessToken": access_token,
                "refreshToken": refresh_token,
                "idToken": id_token,
            }

        except ClientError as e:
            self._handle_cognito_error(e, "authentication")
        except Exception as e:
            logger.exception(f"Unexpected error during authentication: {str(e)}")
            raise CognitoServiceError(f"Authentication failed: {str(e)}")

    async def forgot_password(self, email: str) -> Dict[str, Any]:
        """Initiate password reset flow"""
        try:
            params = {"ClientId": self.client_id, "Username": email}

            if self.client_secret:
                secret_hash = self._get_secret_hash(email)
                if secret_hash:
                    params["SecretHash"] = secret_hash

            response = await asyncio.to_thread(self.client.forgot_password, **params)

            logger.info(f"Password reset initiated for: {mask_email(email)}")

            return response

        except ClientError as e:
            self._handle_cognito_error(e, "forgot_password")
        except Exception as e:
            logger.exception(f"Unexpected error during forgot password: {str(e)}")
            raise CognitoServiceError(f"Forgot password failed: {str(e)}")

    async def confirm_forgot_password(
        self, email: str, confirmation_code: str, new_password: str
    ) -> Dict[str, Any]:
        """Confirm password reset with verification code"""
        try:
            params = {
                "ClientId": self.client_id,
                "Username": email,
                "ConfirmationCode": confirmation_code,
                "Password": new_password,
            }

            if self.client_secret:
                secret_hash = self._get_secret_hash(email)
                if secret_hash:
                    params["SecretHash"] = secret_hash

            response = await asyncio.to_thread(
                self.client.confirm_forgot_password, **params
            )

            logger.info(f"Password reset confirmed for: {mask_email(email)}")

            return response

        except ClientError as e:
            self._handle_cognito_error(e, "confirm_forgot_password")
        except Exception as e:
            logger.exception(
                f"Unexpected error during password reset confirmation: {str(e)}"
            )
            raise CognitoServiceError(f"Password reset confirmation failed: {str(e)}")

    async def confirm_sign_up(
        self, email: str, confirmation_code: str
    ) -> Dict[str, Any]:
        """Confirm user email with verification code"""
        try:
            params = {
                "ClientId": self.client_id,
                "Username": email,
                "ConfirmationCode": confirmation_code,
            }

            if self.client_secret:
                secret_hash = self._get_secret_hash(email)
                if secret_hash:
                    params["SecretHash"] = secret_hash

            response = await asyncio.to_thread(self.client.confirm_sign_up, **params)

            logger.info(f"Email confirmed for: {mask_email(email)}")

            return response

        except ClientError as e:
            self._handle_cognito_error(e, "confirm_sign_up")
        except Exception as e:
            logger.exception(f"Unexpected error during email confirmation: {str(e)}")
            raise CognitoServiceError(f"Email confirmation failed: {str(e)}")

    async def resend_confirmation_code(self, email: str) -> Dict[str, Any]:
        """Resend email verification code"""
        try:
            params = {"ClientId": self.client_id, "Username": email}

            if self.client_secret:
                secret_hash = self._get_secret_hash(email)
                if secret_hash:
                    params["SecretHash"] = secret_hash

            response = await asyncio.to_thread(
                self.client.resend_confirmation_code, **params
            )

            logger.info(f"Confirmation code resent for: {mask_email(email)}")

            return response

        except ClientError as e:
            self._handle_cognito_error(e, "resend_confirmation_code")
        except Exception as e:
            logger.exception(f"Unexpected error during resend confirmation: {str(e)}")
            raise CognitoServiceError(f"Resend confirmation failed: {str(e)}")

    async def refresh_access_token(
        self, refresh_token: str, username: Optional[str] = None
    ) -> Dict[str, Any]:
        """Refresh access token using refresh token.

        Args:
            refresh_token: The Cognito refresh token (the validated credential).
            username: The user's Cognito username (the token's ``username``
                claim). When the app client has a secret, Cognito requires
                SECRET_HASH on REFRESH_TOKEN_AUTH, computed from this username.
                It is untrusted input used solely to derive the HMAC — never for
                authorization. A wrong value only yields a Cognito rejection.
        """
        try:
            logger.info("Starting refresh token operation")

            params: Dict[str, Any] = {
                "ClientId": self.client_id,
                "AuthFlow": "REFRESH_TOKEN_AUTH",
                "AuthParameters": {
                    "REFRESH_TOKEN": refresh_token,
                },
            }

            # Cognito requires SECRET_HASH for REFRESH_TOKEN_AUTH when the app
            # client is configured with a secret. Without a username we cannot
            # compute it; the caller is expected to supply one in that case.
            if self.client_secret and username:
                secret_hash = self._get_secret_hash(username)
                if secret_hash:
                    params["AuthParameters"]["SECRET_HASH"] = secret_hash
            elif self.client_secret and not username:
                # Cognito will reject this with "SECRET_HASH was not received".
                # Log (without any PII) so the cause is obvious in CloudWatch.
                logger.warning(
                    "Refresh called without a username but the app client has a "
                    "secret; SECRET_HASH cannot be computed and Cognito will "
                    "reject the request."
                )

            msg = (
                "Refresh token params: "
                f"ClientId={self.client_id}, AuthFlow=REFRESH_TOKEN_AUTH"
            )
            logger.debug(msg)

            response = await asyncio.to_thread(self.client.initiate_auth, **params)
            logger.info("Successfully called initiate_auth for refresh token")

            if not response.get("AuthenticationResult"):
                raise AuthenticationError("Token refresh failed")

            auth_result = response["AuthenticationResult"]
            access_token = auth_result.get("AccessToken")
            new_refresh_token = auth_result.get("RefreshToken")
            id_token = auth_result.get("IdToken")

            if not access_token or not id_token:
                raise AuthenticationError("Token refresh returned incomplete result")

            logger.info("Token refreshed successfully")

            return {
                "accessToken": access_token,
                "refreshToken": new_refresh_token or refresh_token,
                "idToken": id_token,
            }

        except ClientError as e:
            # Custom error handling for refresh token operations
            error_code = e.response["Error"]["Code"]

            logger.error(f"Cognito refresh_token ClientError: {error_code}")
            # The raw message and full response can carry user identifiers and
            # Cognito-internal request IDs — keep at DEBUG so they don't leak
            # into prod CloudWatch by default. Operators can raise the log level
            # when diagnosing a specific incident.
            logger.debug(f"Cognito refresh_token error detail: {e.response}")

            # Specific error mappings for refresh token flow
            if error_code == "NotAuthorizedException":
                logger.warning("Refresh token is invalid or expired")
                raise AuthenticationError("Invalid or expired refresh token")
            elif error_code == "InvalidParameterException":
                logger.warning("Invalid refresh token format provided")
                raise ValidationError("Invalid refresh token format")
            else:
                logger.error(f"Unexpected Cognito error code: {error_code}")
                # Fall back to general error handling
                self._handle_cognito_error(e, "refresh_token")
        except Exception as e:
            logger.exception(f"Unexpected error during token refresh: {str(e)}")
            logger.error(f"Error type: {type(e).__name__}")
            raise CognitoServiceError(f"Token refresh failed: {str(e)}")

    async def get_user(self, access_token: str) -> Dict[str, Any]:
        """Get user details using access token"""
        try:
            response = await asyncio.to_thread(
                self.client.get_user, AccessToken=access_token
            )

            # Convert user attributes to a more usable format
            user_attributes = {}
            for attr in response.get("UserAttributes", []):
                user_attributes[attr["Name"]] = attr["Value"]

            return {
                "username": response["Username"],
                "userAttributes": user_attributes,
                "enabled": response.get("Enabled", True),
                "userStatus": response.get("UserStatus", "UNKNOWN"),
            }

        except ClientError as e:
            self._handle_cognito_error(e, "get_user")
        except Exception as e:
            logger.exception(f"Unexpected error during get user: {str(e)}")
            raise CognitoServiceError(f"Get user failed: {str(e)}")

    async def delete_user(self, access_token: str) -> Dict[str, Any]:
        """Delete user account using access token"""
        try:
            response = await asyncio.to_thread(
                self.client.delete_user, AccessToken=access_token
            )

            logger.info("User account deleted successfully")

            return response

        except ClientError as e:
            self._handle_cognito_error(e, "delete_user")
        except Exception as e:
            logger.exception(f"Unexpected error during account deletion: {str(e)}")
            raise CognitoServiceError(f"Account deletion failed: {str(e)}")

    async def admin_delete_user(self, email: str) -> Dict[str, Any]:
        """Delete user account using admin privileges"""
        try:
            response = await asyncio.to_thread(
                self.client.admin_delete_user,
                UserPoolId=self.user_pool_id,
                Username=email,
            )

            logger.info(f"User account deleted successfully: {mask_email(email)}")

            return response

        except ClientError as e:
            self._handle_cognito_error(e, "admin_delete_user")
        except Exception as e:
            logger.exception(
                f"Unexpected error during admin account deletion: {str(e)}"
            )
            raise CognitoServiceError(f"Admin account deletion failed: {str(e)}")

    async def find_username_by_sub(self, sub: str) -> Optional[str]:
        """Return the Cognito username whose ``sub`` is ``sub``, or None.

        ``sub`` is a searchable ListUsers attribute; ``=`` is an exact match.
        Used when a delete by email says "not found" but the login may still
        exist under a different username. Errors propagate: the caller must
        not treat a failed lookup as "already deleted".
        """
        if not sub or '"' in sub or "\\" in sub:
            raise ValueError("invalid sub")
        try:
            response = await asyncio.to_thread(
                self.client.list_users,
                UserPoolId=self.user_pool_id,
                Filter=f'sub = "{sub}"',
                Limit=1,
            )
        except ClientError as e:
            self._handle_cognito_error(e, "find_username_by_sub")
        users = response.get("Users") or []
        return users[0].get("Username") if users else None

    async def soft_delete_user(self, username: str) -> Dict[str, Any]:
        """Soft delete user by disabling account instead of deleting"""
        try:
            # Disable the user account
            response = await asyncio.to_thread(
                self.client.admin_disable_user,
                UserPoolId=self.user_pool_id,
                Username=username,
            )

            logger.info(f"User account soft deleted (disabled): {username}")

            # Add custom attributes to mark as deleted with timestamp
            import time

            try:
                await asyncio.to_thread(
                    self.client.admin_update_user_attributes,
                    UserPoolId=self.user_pool_id,
                    Username=username,
                    UserAttributes=[
                        {"Name": "custom:deleted_at", "Value": str(int(time.time()))},
                        {"Name": "custom:account_status", "Value": "SOFT_DELETED"},
                    ],
                )
                logger.info(f"Added soft delete attributes for user: {username}")
            except Exception as attr_error:
                # Don't fail if custom attributes can't be set
                logger.warning(f"Failed to set soft delete attributes: {attr_error}")

            return response

        except ClientError as e:
            self._handle_cognito_error(e, "soft_delete_user")
        except Exception as e:
            logger.exception(f"Unexpected error during soft delete: {str(e)}")
            raise CognitoServiceError(f"Soft delete failed: {str(e)}")

    async def get_user_by_email(self, email: str) -> Dict[str, Any]:
        """Get user details using admin privileges"""
        try:
            response = await asyncio.to_thread(
                self.client.admin_get_user,
                UserPoolId=self.user_pool_id,
                Username=email,
            )

            # Convert user attributes to a more usable format
            user_attributes = {}
            for attr in response.get("UserAttributes", []):
                user_attributes[attr["Name"]] = attr["Value"]

            return {
                "username": response["Username"],
                "userAttributes": user_attributes,
                "enabled": response.get("Enabled", True),
                "userStatus": response.get("UserStatus", "UNKNOWN"),
                "userCreateDate": response.get("UserCreateDate"),
                "userLastModifiedDate": response.get("UserLastModifiedDate"),
            }

        except ClientError as e:
            self._handle_cognito_error(e, "get_user_by_email")
        except Exception as e:
            logger.exception(f"Unexpected error during get user by email: {str(e)}")
            raise CognitoServiceError(f"Get user by email failed: {str(e)}")

    async def global_sign_out(self, access_token: str) -> Dict[str, Any]:
        """Sign out user from all devices"""
        try:
            response = await asyncio.to_thread(
                self.client.global_sign_out, AccessToken=access_token
            )

            logger.info("User signed out globally")

            return response

        except ClientError as e:
            self._handle_cognito_error(e, "global_sign_out")
        except Exception as e:
            logger.exception(f"Unexpected error during global sign out: {str(e)}")
            raise CognitoServiceError(f"Global sign out failed: {str(e)}")

    async def admin_user_global_sign_out(self, username: str) -> Dict[str, Any]:
        """Admin-level global sign out for a user (signs out from all devices)"""
        try:
            response = await asyncio.to_thread(
                self.client.admin_user_global_sign_out,
                UserPoolId=self.user_pool_id,
                Username=username,
            )

            logger.info(f"User signed out globally by admin: {username}")

            return response

        except ClientError as e:
            self._handle_cognito_error(e, "admin_user_global_sign_out")
        except Exception as e:
            logger.exception(f"Unexpected error during admin global sign out: {str(e)}")
            raise CognitoServiceError(f"Admin global sign out failed: {str(e)}")

    # Note: get_user_by_id method removed for security reasons
    # Use get_user_by_email or get_user with access tokens instead

    async def get_user_by_id_secure(
        self, user_id: str, requesting_user_id: str
    ) -> Dict[str, Any]:
        """
        SECURE: Get user details by Cognito user ID with proper access control

        Args:
            user_id: The target user's Cognito sub
            requesting_user_id: The authenticated user making the request

        Returns:
            User data if authorized

        Raises:
            AuthenticationError: If user cannot access this data
            UserNotFoundError: If user doesn't exist
        """
        try:
            # SECURITY: Only allow users to access their own data
            if user_id != requesting_user_id:
                logger.warning(
                    f"Unauthorized access attempt: {requesting_user_id} "
                    f"tried to access {user_id}"
                )
                raise AuthenticationError("You can only access your own user data")

            # SECURITY: Log the access attempt
            logger.info(f"Secure user lookup: {requesting_user_id} accessing own data")

            # Implementation would need AWS Cognito admin permissions
            # For now, this is a security-first placeholder that fails safely
            raise CognitoServiceError(
                "get_user_by_id not implemented - use get_user with "
                "access token instead"
            )

        except Exception as e:
            logger.exception(f"Error in secure user lookup: {str(e)}")
            raise


@lru_cache(maxsize=1)
def get_cognito_service() -> CognitoService:
    """Process-wide CognitoService singleton.

    The underlying boto3 client (constructed in CognitoService.__init__) is
    thread-safe and meant to be reused. Previously CognitoService was
    re-instantiated per request via Depends(lambda: CognitoService()) in
    enhanced_auth.py, paying the boto3 client construction cost (~30-80 ms)
    on every authenticated request. This factory caches a single instance
    for the lifetime of the Lambda container.
    """
    return CognitoService()
