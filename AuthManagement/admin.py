from django import forms
from django.contrib import admin
from django.contrib.auth.admin import UserAdmin as BaseUserAdmin

from .models import PasswordResetOTP, SmsGateway, User


@admin.register(User)
class UserAdmin(BaseUserAdmin):
    ordering = ["email"]
    list_display = ["email", "phone", "full_name", "is_staff", "is_active", "deletion_requested_at"]
    list_filter = ["is_staff", "is_active", ("deletion_requested_at", admin.EmptyFieldListFilter)]
    search_fields = ["email", "phone", "full_name"]
    fieldsets = (
        (None, {"fields": ("email", "password")}),
        ("Profile", {"fields": ("full_name", "phone", "photo", "address", "latitude", "longitude")}),
        ("Permissions", {"fields": ("is_active", "is_staff", "is_superuser", "groups", "user_permissions")}),
        ("Important dates", {"fields": ("last_login", "date_joined")}),
        # Requested by the user in the app; nothing is deleted automatically.
        ("Account deletion", {"fields": ("deletion_requested_at", "deletion_reason")}),
    )
    add_fieldsets = (
        (None, {"classes": ("wide",), "fields": ("email", "phone", "full_name", "password1", "password2")}),
    )


@admin.register(PasswordResetOTP)
class PasswordResetOTPAdmin(admin.ModelAdmin):
    list_display = ["user", "expires_at", "used_at", "created_at"]
    readonly_fields = ["otp_digest", "created_at"]


@admin.register(SmsGateway)
class SmsGatewayAdmin(admin.ModelAdmin):
    """SMS providers for password-reset codes: fill in one, tick "Is active"."""
    list_display = ["provider", "is_active", "username", "updated_at"]
    list_editable = ["is_active"]
    fields = ["provider", "is_active", "username", "api_key", "api_url"]

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        # Mask the key on screen; render_value keeps it when the form is saved unchanged.
        if db_field.name == "api_key":
            kwargs["widget"] = forms.PasswordInput(render_value=True)
        return super().formfield_for_dbfield(db_field, request, **kwargs)

