import hmac
import secrets
from smtplib import SMTPException
from datetime import timedelta
from zoneinfo import ZoneInfo

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.mail import get_connection, send_mail
from django.db import IntegrityError, transaction
from django.http import HttpResponse
from django.utils import timezone
from rest_framework import generics, permissions, status
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from .authentication import (
    REFRESH_TOKEN,
    create_access_token,
    create_refresh_token,
    resolve_token_user,
)
from .google_auth import verify_google_id_token
from .models import PasswordResetOTP
from .sms import SmsUnavailable, send_sms
from .serializers import (
    ChangePasswordSerializer,
    ForgotPasswordSerializer,
    GoogleSignInSerializer,
    RefreshTokenSerializer,
    SignInSerializer,
    SignUpSerializer,
    UserProfileSerializer,
)

User = get_user_model()


def testfunc(request):
    return HttpResponse("this is a test api")

def find_user_by_identifier(validated_data):
    """The active user matching the serializer's ``type`` + email/phone, or ``None``."""
    users = User.objects.filter(is_active=True)
    if validated_data["type"] == "phone":
        return users.filter(phone__in=phone_candidates(validated_data["phone"])).first()
    return users.filter(email__iexact=validated_data["email"]).first()


def phone_candidates(phone):
    """
    ``phone`` (E.164, e.g. ``+8801712345678``) plus the forms older app builds
    saved at sign-up with the trunk zero kept after the dial code
    (``+88001712345678``), for dial codes of 1-3 digits.
    """
    candidates = {phone}
    if phone.startswith("+"):
        candidates.update(f"{phone[:1 + size]}0{phone[1 + size:]}" for size in (1, 2, 3))
    return candidates


def authentication_response(user, message):
    return {
        "message": message,
        "access_token": create_access_token(user),
        "refresh_token": create_refresh_token(user),
        "token_type": "Bearer",
        "expires_in": int(settings.JWT_ACCESS_TOKEN_LIFETIME.total_seconds()),
        "refresh_expires_in": int(settings.JWT_REFRESH_TOKEN_LIFETIME.total_seconds()),
        "user": UserProfileSerializer(user).data,
    }


class LogoutView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        # JWTs are stateless; the client clears its tokens after this response.
        return Response({"message": "Logged out successfully."}, status=status.HTTP_200_OK)


class SignUpView(generics.CreateAPIView):
    serializer_class = SignUpSerializer
    permission_classes = [permissions.AllowAny]

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user = serializer.save()
        return Response(
            authentication_response(user, "Account created successfully."),
            status=status.HTTP_201_CREATED,
        )


class SignInView(APIView):
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        serializer = SignInSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user = serializer.validated_data["user"]
        return Response(authentication_response(user, "Signed in successfully."))


def _google_full_name(claims, email):
    """Best-effort display name from the Google token."""
    name = (claims.get("name") or "").strip()
    if not name:
        parts = [claims.get("given_name"), claims.get("family_name")]
        name = " ".join(part.strip() for part in parts if part and part.strip())
    if not name:
        name = email.split("@")[0]
    return name[:150] or "Google User"


def _create_google_user(claims):
    email = claims["email"]
    try:
        with transaction.atomic():
            user = User.objects.create_user(
                email=email,
                phone=None,
                full_name=_google_full_name(claims, email),
            )
        return user, True
    except IntegrityError:
        # Another request may have created the same email between the lookup
        # and the insert; fall back to that account.
        user = User.objects.filter(email__iexact=email).first()
        if user is None:
            raise
        return user, False


class GoogleSignInView(APIView):
    """Sign in with a Google OAuth ID token, creating the account if needed.

    The Google token only proves who the user is; membership and role still
    come from the user record. New emails get an account without a phone
    number, which the user can add from the profile.
    """

    permission_classes = [permissions.AllowAny]
    authentication_classes = []

    def post(self, request):
        serializer = GoogleSignInSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        claims = verify_google_id_token(serializer.validated_data["id_token"])
        email = claims["email"]
        user = User.objects.filter(email__iexact=email).first()
        if user is None:
            user, created = _create_google_user(claims)
            if created:
                return Response(
                    authentication_response(user, "Account created and signed in with Google successfully."),
                    status=status.HTTP_201_CREATED,
                )
        if not user.is_active:
            raise ValidationError({"detail": "This account is inactive."})
        return Response(authentication_response(user, "Signed in with Google successfully."))


class RefreshTokenView(APIView):
    """
    POST /api/v1/auth/refresh-token

    Body: {"refresh_token": "..."}

    Swaps a valid refresh token for a fresh access token.  A new refresh
    token is issued alongside it, so an app in daily use never has to make
    the user sign in again.  Expired, tampered-with, or access tokens sent
    here are rejected with 401.
    """
    permission_classes = [permissions.AllowAny]
    # No authenticator: a client refreshing usually still carries its expired
    # access token in the Authorization header, and that must not fail the
    # request before the refresh token is even read.
    authentication_classes = []

    def get_authenticate_header(self, request):
        # Without this, DRF would render token failures raised inside the
        # view as 403 instead of 401, since there is no authenticator to
        # supply the WWW-Authenticate header.
        return "Bearer"

    def post(self, request):
        serializer = RefreshTokenSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user, _ = resolve_token_user(
            serializer.validated_data["refresh_token"], REFRESH_TOKEN
        )
        return Response(authentication_response(user, "Token refreshed successfully."))


class ForgotPasswordView(APIView):
    """
    POST /api/v1/auth/forgot-password  {type: "email", email} | {type: "phone", phone}

    Sends a 6-digit reset code: by email for ``type: email``, by SMS
    (the active ``SmsGateway``) for ``type: phone``. The answer is the same whether or not the
    account exists.
    """
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        serializer = ForgotPasswordSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user = find_user_by_identifier(serializer.validated_data)
        if serializer.validated_data["type"] == "phone":
            return self._send_by_sms(user, serializer.validated_data["phone"])
        return self._send_by_email(user)

    def _send_by_email(self, user):
        # Open the mail connection for every request, so transport failures do
        # not reveal whether the requested account exists.
        try:
            with get_connection() as connection:
                if user and user.email:
                    with transaction.atomic():
                        otp = self._replace_code(user)
                        sent = send_mail(
                            subject="Your password reset code",
                            message=self._message(otp),
                            from_email=settings.DEFAULT_FROM_EMAIL,
                            recipient_list=[user.email],
                            fail_silently=False,
                            connection=connection,
                        )
                        if sent != 1:
                            raise SMTPException("Message was not accepted.")
        except (SMTPException, OSError):
            return Response(
                {"message": "Password reset email is temporarily unavailable. Please try again later."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        return Response({"message": "If the email is registered, a reset code has been sent."})

    def _send_by_sms(self, user, phone):
        # SMS costs money: a quiet no-op past the per-account limits, so the
        # answer still doesn't reveal whether the account exists.
        if user and self._may_text(user):
            try:
                with transaction.atomic():
                    send_sms(phone, self._message(self._replace_code(user)))
            except SmsUnavailable:
                return Response(
                    {"message": "Password reset SMS is temporarily unavailable. Please try again later."},
                    status=status.HTTP_503_SERVICE_UNAVAILABLE,
                )
        return Response({"message": "If the phone number is registered, a reset code has been sent."})

    @staticmethod
    def _may_text(user):
        now = timezone.now()
        recent = PasswordResetOTP.objects.filter(user=user, created_at__gte=now - timedelta(days=1))
        if recent.count() >= settings.PASSWORD_RESET_SMS_DAILY_LIMIT:
            return False
        return not recent.filter(created_at__gte=now - timedelta(seconds=settings.PASSWORD_RESET_SMS_COOLDOWN_SECONDS)).exists()

    @staticmethod
    def _message(otp):
        return f"Your Mess Pilot password reset code is {otp}. It expires in {settings.PASSWORD_RESET_OTP_LIFETIME_MINUTES} minutes."

    @classmethod
    def _replace_code(cls, user):
        """Retires the account's open codes and returns a new one (call inside a transaction)."""
        PasswordResetOTP.objects.filter(user=user, used_at__isnull=True).update(used_at=timezone.now())
        return cls._create_unique_otp(user)

    @staticmethod
    def _create_unique_otp(user):
        while True:
            otp = f"{secrets.randbelow(1_000_000):06d}"
            digest = PasswordResetOTP.digest(otp)
            if not PasswordResetOTP.objects.filter(otp_digest=digest).exists():
                PasswordResetOTP.objects.create(
                    user=user,
                    otp_digest=digest,
                    expires_at=timezone.now()
                    + timedelta(minutes=settings.PASSWORD_RESET_OTP_LIFETIME_MINUTES),
                )
                return otp


class ChangePasswordView(APIView):
    """
    POST /api/v1/auth/change-password
         {type: "email"|"phone", email|phone, otp, password}

    The code only works for the account it was sent for, and dies after
    ``PasswordResetOTP.MAX_ATTEMPTS`` wrong guesses.
    """
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        serializer = ChangePasswordSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user = find_user_by_identifier(serializer.validated_data)

        with transaction.atomic():
            # Forgot-password retires older codes, so an account has at most one live code.
            reset = (
                PasswordResetOTP.objects.select_for_update()
                .filter(user=user, used_at__isnull=True, expires_at__gt=timezone.now())
                .first()
            ) if user else None
            if not reset:
                return Response(
                    {"otp": ["The reset code is invalid or has expired."]},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if not hmac.compare_digest(reset.otp_digest, PasswordResetOTP.digest(serializer.validated_data["otp"])):
                reset.attempts += 1
                if reset.attempts >= PasswordResetOTP.MAX_ATTEMPTS:
                    reset.used_at = timezone.now()
                reset.save(update_fields=["attempts", "used_at"])
                message = (
                    "Too many wrong codes. Request a new reset code."
                    if reset.used_at else
                    "The reset code is incorrect."
                )
                return Response({"otp": [message]}, status=status.HTTP_400_BAD_REQUEST)

            user.set_password(serializer.validated_data["password"])
            user.save(update_fields=["password"])
            reset.used_at = timezone.now()
            reset.save(update_fields=["used_at"])

        return Response({"message": "Password changed successfully."})


class ProfileView(generics.RetrieveAPIView):
    """
    GET /api/v1/auth/profile

    Returns the signed-in user's profile.
    """
    serializer_class = UserProfileSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_object(self):
        return self.request.user


class UpdateProfileView(generics.RetrieveUpdateAPIView):
    serializer_class = UserProfileSerializer
    permission_classes = [permissions.IsAuthenticated]
    http_method_names = ["get", "put", "patch", "options"]

    def get_object(self):
        return self.request.user

    def update(self, request, *args, **kwargs):
        response = super().update(request, *args, **kwargs)
        response.data = {
            "message": "Profile updated successfully.",
            "user": response.data,
        }
        return response


class AccountDeletionView(APIView):
    """
    POST   /api/v1/user/account/delete  {password, reason?}  request deletion
    DELETE /api/v1/user/account/delete                      keep the account (cancel)

    The account is scheduled for deletion ``ACCOUNT_DELETION_GRACE`` (60 days)
    after the request; until then the user can sign in and cancel. The primary
    manager of a mess must hand over the role first.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        user = request.user
        if user.deletion_requested_at:
            raise ValidationError({"detail": f"Your account is already scheduled for deletion on {_local_date(user.deletion_scheduled_for)}."})
        password = str(request.data.get("password") or "")
        if not password:
            raise ValidationError({"password": "Enter your password to confirm."})
        if not user.check_password(password):
            raise ValidationError({"password": "Password is incorrect."})
        managed = user.managed_messes.first()
        if managed:
            raise ValidationError({"detail": f"You're the manager of {managed.name}. Make another member the manager before deleting your account."})

        user.deletion_requested_at = timezone.now()
        user.deletion_reason = str(request.data.get("reason") or "").strip()[:1000]
        user.save(update_fields=["deletion_requested_at", "deletion_reason"])
        return Response({
            "message": f"Your account will be deleted on {_local_date(user.deletion_scheduled_for)}. Sign in before then to keep it.",
            "deletion_scheduled_for": user.deletion_scheduled_for,
        })

    def delete(self, request):
        user = request.user
        if not user.deletion_requested_at:
            raise ValidationError({"detail": "Your account isn't scheduled for deletion."})
        user.deletion_requested_at = None
        user.deletion_reason = ""
        user.save(update_fields=["deletion_requested_at", "deletion_reason"])
        return Response({"message": "Deletion cancelled. Your account stays."})


def _local_date(value):
    """A datetime as the messes' local date, e.g. `03-12-2026`."""
    return timezone.localtime(value, ZoneInfo(settings.MESS_TIME_ZONE)).strftime("%d-%m-%Y")
