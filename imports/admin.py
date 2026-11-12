from django.contrib import admin

from .models import ImportJob


@admin.register(ImportJob)
class ImportJobAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "organization",
        "kind",
        "status",
        "row_count",
        "valid_row_count",
        "invalid_row_count",
        "created_by",
        "created_at",
    )
    list_filter = ("kind", "status", "created_at")
    search_fields = ("file_name", "organization__name", "created_by__username")
    readonly_fields = ("id", "created_at", "started_at", "completed_at")
