from __future__ import annotations

import logging
from collections.abc import Iterable
from typing import ClassVar, cast
from django.db.models import Q
from django.db import models, transaction
from django.utils.text import slugify
from django.utils import timezone
from django.apps import apps

from django.contrib.auth.models import User

from namesgenerator import get_random_name

logger = logging.getLogger(__name__)


class Node(models.Model):
    objects: ClassVar[models.Manager]
    reservations: models.Manager

    name = models.CharField(
        max_length=128,
    )
    node_host = models.CharField(
        max_length=128,
    )
    active = models.BooleanField(default=True)
    auth_token = models.CharField(max_length=128, default="")

    arch = models.CharField(
        max_length=16, default="", help_text="Host architecture (e.g., x86_64, aarch64)"
    )
    kvm_available = models.BooleanField(
        default=False, help_text="Whether /dev/kvm is available"
    )
    capacity_vcpus = models.PositiveIntegerField(
        default=1, help_text="Total host vCPUs"
    )
    capacity_mem_mb = models.PositiveIntegerField(
        default=1024, help_text="Total host memory in MB"
    )

    capacity_disk_gib = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text="Optional total provisioned disk budget, including stopped VMs (GiB)",
    )

    healthy = models.BooleanField(
        default=False, help_text="Did the node respond correctly?"
    )
    heartbeat_at = models.DateTimeField(
        null=True, blank=True, help_text="Last heartbeat received"
    )

    def usage(self):
        from .usage import usage_by_node

        return usage_by_node([self])[self.pk]

    def get_node_score(self) -> float:
        return self.usage().score()

    def get_running_containers(self) -> int:
        return int(Container.objects.filter(node=self, desired_state="running").count())

    def get_free_resources(self) -> tuple[int, int]:
        return self.usage().free()

    def get_used_resources(self) -> tuple[int, int]:
        usage = self.usage()
        return usage.vcpus, usage.memory_mb

    @staticmethod
    def get_node_by_name(name: str) -> "Node|None":
        return Node.objects.filter(name=name).last()

    def __str__(self):
        return f"Node {self.name}"


class NodeReservation(models.Model):
    """Capacity held while the remote node creates a new disk/VM."""

    objects: ClassVar[models.Manager]

    node = models.ForeignKey(
        Node, on_delete=models.CASCADE, related_name="reservations"
    )
    vcpus = models.PositiveIntegerField()
    memory_mb = models.PositiveIntegerField()
    disk_gib = models.PositiveIntegerField()
    expires_at = models.DateTimeField(db_index=True)
    # A nonempty operation marks an outbound request, identified by the lease PK.
    # Retain ambiguous outcomes for inspection even after capacity expires.
    operation = models.CharField(max_length=16, null=True, editable=False)
    started_at = models.DateTimeField(null=True, editable=False)
    requested_by_id = models.BigIntegerField(null=True, editable=False)
    plan_id = models.BigIntegerField(null=True, editable=False)
    remote_id = models.CharField(max_length=64, null=True, editable=False)


def _reconcile_quota(ids):
    from django.core.management import call_command

    call_command("reconcile_containers", container_ids=",".join(map(str, ids)))


class ResourceQuota(models.Model):
    objects: ClassVar[models.Manager]
    user_id: int

    user = models.OneToOneField(
        User,
        on_delete=models.CASCADE,
        related_name="quota",
        help_text="Resource quota user",
    )
    ai_use_per_day = models.PositiveIntegerField(
        default=5, help_text="Daily request for the AI"
    )
    credits = models.PositiveIntegerField(
        default=3, help_text="Total credits available to allocate to containers"
    )
    allowed_types = models.ManyToManyField(
        "ContainerType", related_name="quotas", blank=True
    )
    active = models.BooleanField(default=True)

    @transaction.atomic
    def save(self, *args, **kwargs):
        is_new = self._state.adding
        super().save(*args, **kwargs)
        if is_new:
            self.allowed_types.set(ContainerType.objects.filter(private=False))
        fields = kwargs.get("update_fields")
        if self.active or (fields is not None and "active" not in fields):
            return
        containers = Container.objects.filter(
            user_id=self.user_id, desired_state="running"
        )
        ids = list(containers.values_list("pk", flat=True))
        if ids:
            Container.objects.filter(pk__in=ids, user_id=self.user_id).update(
                desired_state="stopped"
            )
            transaction.on_commit(lambda: _reconcile_quota(ids), robust=True)

    def calculate_used_credits(self, user: User) -> int:
        used = 0
        qs = cast(
            Iterable[Container],
            Container.objects.filter(user=user, desired_state="running")
            .select_related("container_type")
            .all(),
        )
        for c in qs:
            if c.container_type_id and c.container_type:
                used += int(c.container_type.credits_cost)
            else:
                # Legacy containers without a type consume 1 credit by default
                used += 1
        return used

    def credits_left(self) -> int:
        user = self.user
        return max(int(self.credits) - self.calculate_used_credits(user), 0)

    def can_create_container(self, container_type: "ContainerType") -> bool:
        if not self.active:
            return False
        if not self.allowed_types.filter(pk=container_type.pk).exists():
            return False
        return self.credits_left() >= int(container_type.credits_cost)

    def ai_uses_left_today(self) -> int:
        """Get the ai uses left for today"""
        today = timezone.now().date()
        used_today = self.user.ai_usage_logs.filter(created_at__date=today).count()
        return max(self.ai_use_per_day - used_today, 0)

    def __str__(self):
        return f"Quota {self.user.username}"

    def get_user_logs(self):
        AuditLogModel = apps.get_model("internal_config", "AuditLog")

        response = []
        audit_logs = (
            AuditLogModel.objects.filter(user=self.user).order_by("-created_at").all()
        )
        for audit_log in audit_logs:
            response.append(
                (
                    audit_log.action,
                    audit_log.message,
                    audit_log.metadata,
                    audit_log.success,
                    audit_log.created_at,
                )
            )

        return response

    def get_user_ai_logs(self):
        AIUsageLogModel = apps.get_model("internal_config", "AIUsageLog")

        response = []
        audit_logs = (
            AIUsageLogModel.objects.filter(user=self.user).order_by("-created_at").all()
        )
        for audit_log in audit_logs:
            response.append(
                (
                    audit_log.query[:100],
                    audit_log.response[:100],
                    audit_log.container,
                    audit_log.created_at,
                )
            )

        return response


class FileTemplate(models.Model):
    objects: ClassVar[models.Manager]

    name = models.CharField(max_length=100, unique=True)
    slug = models.SlugField(max_length=120, unique=True, blank=True)
    description = models.TextField(blank=True)
    public = models.BooleanField(default=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def save(self, *args, **kwargs):
        if not self.slug:
            self.slug = slugify(self.name)[:120]
        super().save(*args, **kwargs)

    def __str__(self):
        return f"Template: {self.name} ({self.pk})"

    @property
    def items_count(self):
        return self.items.count()


class FileTemplateItem(models.Model):
    objects: ClassVar[models.Manager]

    template = models.ForeignKey(
        FileTemplate, on_delete=models.CASCADE, related_name="items"
    )
    path = models.CharField(max_length=512)
    content = models.TextField(blank=True, default="")
    mode = models.PositiveIntegerField(default=0o644)
    order = models.PositiveIntegerField(default=0)

    class Meta:
        unique_together = (("template", "path"),)
        ordering = ("order", "path")

    def __str__(self):
        return f"{self.template.name}:{self.path}"


class ContainerType(models.Model):
    objects: ClassVar[models.Manager]

    container_type_name = models.CharField(max_length=512)
    memory_mb = models.PositiveIntegerField(default=256, help_text="Memory in MB")
    vcpus = models.PositiveIntegerField(default=2, help_text="vCPUs")
    disk_gib = models.PositiveIntegerField(default=10, help_text="Disk size in GiB")
    credits_cost = models.PositiveIntegerField(
        default=1, help_text="Credits required to create/run this container type"
    )
    private = models.BooleanField(
        default=False,
        help_text="If true, do not auto-assign to new user quotas",
    )
    poolable = models.BooleanField(
        default=False,
        help_text="If true, this type may be pre-warmed in the warm pool. "
        "Heavy types should stay false so they are never pre-built.",
    )
    pool_target = models.PositiveIntegerField(
        default=0,
        help_text="Number of warm VMs of this type to keep ready per healthy node "
        "(only when poolable is true).",
    )

    def __str__(self):
        return f"Type {self.vcpus} vCPU / {self.memory_mb} MB / {self.disk_gib} GiB (cost {self.credits_cost})"


class Container(models.Model):
    objects: ClassVar[models.Manager]
    container_type_id: int | None
    node_id: int
    user_id: int

    class Status(models.TextChoices):
        CREATED = "created", "created"
        PROVISIONING = "provisioning", "provisioning"
        RUNNING = "running", "running"
        STOPPED = "stopped", "stopped"
        ERROR = "error", "error"

    class DesirableStatus(models.TextChoices):
        RUNNING = "running", "running"
        STOPPED = "stopped", "stopped"

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="containers")
    allowed_users = models.ManyToManyField(
        User,
        related_name="shared_containers",
        blank=True,
        help_text=(
            "Collaborators granted access to this container. They can use the VM "
            "(IDE, terminal, AI, power on/off, restart, duplicate, files) but "
            "cannot rename it, delete it, or manage this list — only the owner "
            "(``user``) can. Credits always accrue to the owner."
        ),
    )
    node = models.ForeignKey(
        Node, on_delete=models.CASCADE, related_name="container_node"
    )
    NAME_LIMIT = 128
    name = models.CharField(max_length=NAME_LIMIT, default="")
    container_id = models.CharField(max_length=64, unique=True)
    container_type = models.ForeignKey(
        "ContainerType",
        on_delete=models.SET_NULL,
        related_name="containers",
        null=True,
        blank=True,
        help_text="Selected container type; may be null for legacy containers",
    )
    # Short lease for node mutations. Never hold a database lock over HTTP.
    control_until = models.DateTimeField(null=True, editable=False)
    delete_requested_at = models.DateTimeField(null=True, db_index=True, editable=False)
    delete_attempts = models.PositiveIntegerField(null=True, editable=False)
    first_start = models.BooleanField(default=True)
    is_pool = models.BooleanField(
        default=False,
        db_index=True,
        help_text="True while the VM sits in the warm pool, unclaimed by a real user",
    )
    memory_mb = models.PositiveIntegerField(
        default=256, help_text="memory for the container"
    )
    vcpus = models.PositiveIntegerField(default=2, help_text="CPU for the container")
    disk_gib = models.PositiveIntegerField(default=10, help_text="disk in gb")

    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField(
        null=True,
        blank=True,
        db_index=True,
        help_text="When set, the TTL reaper destroys this container after this "
        "time. Null means persistent. Used by ephemeral API runs.",
    )
    status = models.CharField(
        max_length=32,
        default=Status.CREATED,
        choices=Status.choices,
        help_text="Current status",
    )

    desired_state = models.CharField(
        max_length=16,
        default=DesirableStatus.RUNNING,
        choices=DesirableStatus.choices,
        help_text="Desired state for reconciliation",
    )

    class Meta:
        indexes = [
            # Speeds up the warm-pool claim query in vm_manager.pool.
            models.Index(fields=["is_pool", "status", "container_type"]),
        ]

    def save(self, *args, **kwargs):
        if not self.name:
            self.name = get_random_name()

        # Snapshot the plan only on creation. A later edit cannot resize a VM.
        use_plan = kwargs.pop("use_plan", True)
        if self._state.adding and use_plan and self.container_type_id:
            ct = self.container_type
            if ct:
                self.memory_mb = int(ct.memory_mb)
                self.vcpus = int(ct.vcpus)
                self.disk_gib = int(ct.disk_gib)

        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.user.username} - {self.name}"

    @staticmethod
    def unexpired(now):
        return Q(expires_at__isnull=True) | Q(expires_at__gt=now)

    @classmethod
    def workspaces(cls):
        """Rows available to users, including staff, across HTTP and WebSockets."""
        return cls.objects.filter(
            cls.unexpired(timezone.now()),
            is_pool=False,
            delete_requested_at__isnull=True,
        )

    @staticmethod
    def visible_containers_for(user: User):
        """Containers this user may see and use: the ones they own plus the
        ones shared with them as a collaborator (``allowed_users``).

        Owner-only actions (rename, delete, managing the collaborator list) are
        re-checked at the view layer against ``user`` — being able to *see* a
        container here does not grant ownership.
        """
        return (
            Container.workspaces()
            .filter(Q(user=user) | Q(allowed_users=user))
            .distinct()
            .select_related("user")
        )

    @staticmethod
    def can_view_container(
        user: User, container: "Container" | None = None, pk: int | None = None
    ) -> bool:
        if container:
            return (
                Container.visible_containers_for(user).filter(pk=container.pk).exists()
            )

        if pk:
            return Container.visible_containers_for(user).filter(pk=pk).exists()

        logger.warning("can_view_container called without a container or pk")
        return False

    def get_machine_logs(self):
        AuditLogModel = apps.get_model("internal_config", "AuditLog")

        response = []
        audit_logs = (
            AuditLogModel.objects.filter(
                Q(target_type="container"),
                Q(target_id=self.pk) | Q(target_id=self.container_id),
            )
            .order_by("-created_at")
            .all()
        )
        for audit_log in audit_logs:
            response.append(
                (
                    audit_log.action,
                    audit_log.message,
                    audit_log.metadata,
                    audit_log.success,
                    audit_log.created_at,
                )
            )

        return response

    def get_user_ai_logs(self):
        AIUsageLogModel = apps.get_model("internal_config", "AIUsageLog")

        response = []
        audit_logs = (
            AIUsageLogModel.objects.filter(container=self).order_by("-created_at").all()
        )
        for audit_log in audit_logs:
            response.append(
                (
                    audit_log.query[:100],
                    audit_log.response[:100],
                    audit_log.created_at,
                )
            )

        return response
