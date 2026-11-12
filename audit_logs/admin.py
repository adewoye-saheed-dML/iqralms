from django.contrib import admin

from .models import AuditLog


@admin.register(AuditLog)
class AuditLogAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "organization",
        "action",
        "actor",
        "actor_type",
        "object_type",
        "object_id",
        "created_at",
    )
    list_filter = ("action", "actor_type", "organization")
    search_fields = ("actor_id_snapshot", "object_type", "object_id", "request_id")
    readonly_fields = (
        "organization",
        "actor",
        "actor_type",
        "actor_id_snapshot",
        "action",
        "object_type",
        "object_id",
        "metadata",
        "request_id",
        "created_at",
    )

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

