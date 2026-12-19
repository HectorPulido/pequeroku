import logging

from django.contrib import admin
from django.db import models
from django.utils import timezone
from django.utils.html import format_html, format_html_join
from django.forms import Textarea
from .models import (
    Container,
    ResourceQuota,
    FileTemplate,
    FileTemplateItem,
    Node,
    NodeReservation,
    ContainerType,
)

logger = logging.getLogger(__name__)


@admin.register(ContainerType)
class ContainerTypeAdmin(admin.ModelAdmin):
    list_display = (
        "container_type_name",
        "memory_mb",
        "vcpus",
        "disk_gib",
        "credits_cost",
        "poolable",
        "pool_target",
    )
    list_filter = ("poolable",)


@admin.register(Node)
class NodeAdmin(admin.ModelAdmin):
    list_display = ("name", "node_host", "active")
    readonly_fields = ("extra_details",)

    @admin.display(description="Resources")
    def extra_details(self, obj):
        if not obj:
            return "-"

        usage = obj.usage()
        node_score = usage.score()
        running_containers = usage.running
        free_vcpus, free_vram = usage.free()
        used_vcpus, used_vram = usage.vcpus, usage.memory_mb

        rows = [
            ("Running containers", running_containers),
            ("Node score", node_score),
            ("Used vCPUs", f"{used_vcpus} / {obj.capacity_vcpus}"),
            ("Used VRAM", f"{used_vram}mb / {obj.capacity_mem_mb}mb"),
            ("Free vCPUs", f"{free_vcpus}"),
            ("Free VRAM", f"{free_vram} mb"),
        ]
        return format_html(
            '<table style="width:auto" class="adminlist">{}</table>',
            format_html_join(
                "",
                "<tr><th style='text-align:left;padding-right:12px'>{}</th><td>{}</td></tr>",
                ((label, value) for label, value in rows),
            ),
        )


@admin.register(NodeReservation)
class NodeReservationAdmin(admin.ModelAdmin):
    """Inspect uncertain requests. Removing a reviewed record sends no node commands."""

    list_display = (
        "id",
        "node",
        "operation",
        "started_at",
        "expires_at",
        "remote_id",
        "requested_by_id",
        "plan_id",
    )
    list_filter = ("operation", "node")
    search_fields = ("=id", "remote_id")
    readonly_fields = (
        "operation",
        "started_at",
        "requested_by_id",
        "plan_id",
        "remote_id",
    )
    actions = None

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return (
            obj is not None
            and obj.expires_at <= timezone.now()
            and super().has_delete_permission(request, obj)
        )


@admin.register(Container)
class ContainerAdmin(admin.ModelAdmin):
    list_display = (
        "name",
        "node",
        "user",
        "status",
        "is_pool",
        "created_at",
        "delete_requested_at",
        "delete_attempts",
    )
    list_filter = (
        "is_pool",
        "status",
        ("delete_requested_at", admin.EmptyFieldListFilter),
    )

    def save_model(self, request, obj, form, change):
        if not change:
            return super().save_model(request, obj, form, change)
        # Only write edited columns. Lifecycle fields can change during an edit.
        columns = {field.name for field in obj._meta.concrete_fields if field.editable}
        obj.save(update_fields=columns.intersection(form.changed_data))

    def has_change_permission(self, request, obj=None):
        if obj and obj.delete_requested_at:
            return False
        return super().has_change_permission(request, obj)

    readonly_fields = (
        "ai_logs",
        "extra_details",
        "delete_requested_at",
        "delete_attempts",
        "control_until",
    )

    @admin.display(description="AI Logs")
    def ai_logs(self, obj):
        if not obj:
            return "-"

        logs = []
        logs = obj.get_user_ai_logs()

        logs.insert(
            0,
            (
                "query",
                "response",
                "created_at",
            ),
        )
        return format_html(
            '<table style="width:auto" class="adminlist">{}</table>',
            format_html_join(
                "",
                "<tr><th>{}</th><td>{}</td><td>{}</td></tr>",
                ((query, response, created_at) for query, response, created_at in logs),
            ),
        )

    @admin.display(description="Logs")
    def extra_details(self, obj):
        if not obj:
            return "-"

        logs = obj.get_machine_logs()
        logs.insert(
            0,
            (
                "action",
                "message",
                "metadata",
                "success",
                "created_at",
            ),
        )
        return format_html(
            '<table style="width:auto" class="adminlist">{}</table>',
            format_html_join(
                "",
                "<tr><th>{}</th><th>{}</th><td>{}</td><td>{}</td><td>{}</td></tr>",
                (
                    (action, message, metadata, success, created_at)
                    for action, message, metadata, success, created_at in logs
                ),
            ),
        )


@admin.register(ResourceQuota)
class ResourceQuotaAdmin(admin.ModelAdmin):
    list_display = ("user", "ai_use_per_day", "credits", "active")
    readonly_fields = ("logs", "ai_logs")

    @admin.display(description="Logs")
    def logs(self, obj):
        if not obj:
            return "-"

        logs = []
        try:
            logs = obj.get_user_logs()
        except Exception:
            logger.exception("Failed to load user logs")

        logs.insert(
            0,
            (
                "action",
                "message",
                "metadata",
                "success",
                "created_at",
            ),
        )
        return format_html(
            '<table style="width:auto" class="adminlist">{}</table>',
            format_html_join(
                "",
                "<tr><th>{}</th>,<th>{}</th><td>{}</td><td>{}</td><td>{}</td></tr>",
                (
                    (action, message, metadata, success, created_at)
                    for action, message, metadata, success, created_at in logs
                ),
            ),
        )

    @admin.display(description="AI Logs")
    def ai_logs(self, obj):
        if not obj:
            return "-"

        logs = []
        logs = obj.get_user_ai_logs()

        logs.insert(
            0,
            (
                "query",
                "response",
                "container",
                "created_at",
            ),
        )
        return format_html(
            '<table style="width:auto" class="adminlist">{}</table>',
            format_html_join(
                "",
                "<tr><th>{}</th><td>{}</td><td>{}</td><td>{}</td></tr>",
                (
                    (query, response, container, created_at)
                    for query, response, container, created_at in logs
                ),
            ),
        )


class FileTemplateItemInline(admin.TabularInline):
    model = FileTemplateItem
    extra = 1
    fields = ("order", "path", "mode", "content")
    formfield_overrides = {
        models.TextField: {
            "widget": Textarea(attrs={"rows": 18, "style": "font-family: monospace;"})
        }
    }


@admin.register(FileTemplate)
class FileTemplateAdmin(admin.ModelAdmin):
    list_display = ("name", "items_count", "updated_at", "public", "created_at")
    search_fields = ("name", "slug", "description", "items__path")
    inlines = [FileTemplateItemInline]
