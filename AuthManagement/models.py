import hashlib
import hmac
from datetime import timedelta

from django.conf import settings
from django.contrib.auth.base_user import AbstractBaseUser, BaseUserManager
from django.contrib.auth.models import PermissionsMixin
from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.utils import timezone

# A requested account deletion takes effect this long after the request; the
# user can cancel it until then.
ACCOUNT_DELETION_GRACE = timedelta(days=60)


class UserManager(BaseUserManager):
    def create_user(self, email, phone, full_name, password=None, **extra_fields):
        user = self.model(
            email=self.normalize_email(email).lower() if email else None,
            phone=phone.strip() if phone else None,
            full_name=full_name,
            **extra_fields,
        )
        user.set_password(password)
        user.save(using=self._db)
        return user

    def create_superuser(self, email, phone, full_name, password=None, **extra_fields):
        extra_fields.setdefault("is_staff", True)
        extra_fields.setdefault("is_superuser", True)
        extra_fields.setdefault("is_active", True)

        if extra_fields.get("is_staff") is not True:
            raise ValueError("A superuser must have is_staff=True.")
        if extra_fields.get("is_superuser") is not True:
            raise ValueError("A superuser must have is_superuser=True.")
        return self.create_user(email, phone, full_name, password, **extra_fields)


class User(AbstractBaseUser, PermissionsMixin):
    full_name = models.CharField(max_length=150)
    # Email is optional at sign-up, but at least one of email/phone is required.
    email = models.EmailField(unique=True, null=True, blank=True)
    phone = models.CharField(max_length=20, unique=True, null=True, blank=True)
    photo = models.ImageField(upload_to="profile_photos/", blank=True, null=True)
    address = models.TextField(blank=True)
    latitude = models.DecimalField(max_digits=10, decimal_places=7, blank=True, null=True)
    longitude = models.DecimalField(max_digits=10, decimal_places=7, blank=True, null=True)
    is_active = models.BooleanField(default=True)
    is_staff = models.BooleanField(default=False)
    # A stub account a manager created with just a name. It can't sign in
    # (no email / phone, unusable password); its meals, deposits and costs
    # move to a real account later — see transfer-records.
    is_temporary = models.BooleanField(default=False)
    # Notification categories this user turned push off for; see
    # `AuthManagement.push.PUSH_CATEGORIES`.
    muted_notifications = models.JSONField(default=list, blank=True)
    date_joined = models.DateTimeField(default=timezone.now)
    # The real membership in the selected season. It is null when mess-level
    # leadership grants access to a season the user never joined.
    current_membership = models.ForeignKey(
        'MessManagement.MessMemberShip', on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
    )
    current_season = models.ForeignKey(
        'MessManagement.MessSeason', on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
    )
    # Account deletion the user asked for; nothing is deleted automatically.
    deletion_requested_at = models.DateTimeField(null=True, blank=True)
    deletion_reason = models.TextField(blank=True)

    objects = UserManager()

    USERNAME_FIELD = "email"
    REQUIRED_FIELDS = ["phone", "full_name"]

    def __str__(self):
        return self.email or self.phone or f"User #{self.pk}"

    class Meta:
        db_table = 'users'

    @property
    def deletion_scheduled_for(self):
        """When the requested deletion takes effect, or None."""
        return self.deletion_requested_at + ACCOUNT_DELETION_GRACE if self.deletion_requested_at else None


class PasswordResetOTP(models.Model):
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="password_reset_otps")
    otp_digest = models.CharField(max_length=64, unique=True, db_index=True)
    expires_at = models.DateTimeField()
    used_at = models.DateTimeField(blank=True, null=True)
    # Wrong codes tried for this account; the code dies at MAX_ATTEMPTS.
    attempts = models.PositiveSmallIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    MAX_ATTEMPTS = 5

    class Meta:
        db_table = 'password_reset_otps'
        ordering = ["-created_at"]

    @staticmethod
    def digest(otp):
        return hmac.new(
            settings.SECRET_KEY.encode(), str(otp).encode(), hashlib.sha256
        ).hexdigest()

    @property
    def is_valid(self):
        return self.used_at is None and self.expires_at > timezone.now()

    def __str__(self):
        return f"Password reset for {self.user}"


class SmsGateway(models.Model):
    """
    An SMS provider account, set up in the Django admin. The one active gateway
    texts password-reset codes; activating a gateway turns the others off.
    """
    SENDMYSMS = 'sendmysms'
    SSL_WIRELESS = 'ssl_wireless'
    PROVIDERS = [(SENDMYSMS, 'SendMySMS'), (SSL_WIRELESS, 'SSL Wireless')]

    provider = models.CharField(max_length=30, choices=PROVIDERS, unique=True)
    is_active = models.BooleanField(default=False, help_text='The gateway that sends SMS now. Activating it turns the others off.')
    username = models.CharField(max_length=150, blank=True, help_text='SendMySMS: API username. SSL Wireless: SID.')
    api_key = models.CharField(max_length=255, blank=True, help_text='SendMySMS: API key. SSL Wireless: API token.')
    api_url = models.URLField(blank=True, help_text="Leave empty to use the provider's standard endpoint.")
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'sms_gateways'
        constraints = [models.UniqueConstraint(fields=['is_active'], condition=models.Q(is_active=True), name='one_active_sms_gateway')]

    def __str__(self):
        return self.get_provider_display()

    def clean(self):
        if self.is_active and not (self.username and self.api_key):
            raise ValidationError('Fill in the username/SID and the API key before activating this gateway.')

    def save(self, *args, **kwargs):
        with transaction.atomic():
            if self.is_active:
                SmsGateway.objects.exclude(pk=self.pk).filter(is_active=True).update(is_active=False)
            super().save(*args, **kwargs)

    @classmethod
    def active(cls):
        return cls.objects.filter(is_active=True).first()


class PushDevice(models.Model):
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='push_devices')
    token = models.CharField(max_length=512, unique=True)
    topics = models.JSONField(default=list)
    updated_at = models.DateTimeField(auto_now=True)


class Notification(models.Model):
    """One in-app notification for one user. `type` says what happened, and
    `entity_type` + `entity_id` say what it is about (the app builds the
    destination from them). `title`/`description` are the push text snapshot."""
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='notifications')
    season = models.ForeignKey('MessManagement.MessSeason', on_delete=models.SET_NULL, null=True)
    mess = models.ForeignKey('MessManagement.Mess', on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    actor = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    type = models.CharField(max_length=40)
    entity_type = models.CharField(max_length=30)
    entity_id = models.PositiveBigIntegerField(null=True, blank=True)
    params = models.JSONField(default=dict, blank=True)
    dedupe_key = models.CharField(max_length=120)
    title = models.CharField(max_length=200)
    description = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)
    read_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-id']
        indexes = [models.Index(fields=['user', '-id'], name='notification_user_id_idx')]
        constraints = [models.UniqueConstraint(fields=['user', 'dedupe_key'], name='notification_user_dedupe_unique')]
