from __future__ import annotations

import logging
import time
from collections.abc import Iterable
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone
from django.db import close_old_connections

from vm_manager.observations import current_snapshot, record_state
from vm_manager.capacity import policy_allows
from vm_manager.models import Container, Node
from vm_manager.vm_client import VMServiceClient
from vm_manager.mixin import VMSyncMixin
from vm_manager import lifecycle

from internal_config.models import AuditLog


class Reconciler(VMSyncMixin):
    """
    Single-pass reconciler enforcing desired_state for containers.

    Steps per batch:
      1) Sync real 'status' from vm-service (bulk)
      2) For each container:
           - If desired_state == 'running' and status in (stopped, error) -> start
           - If desired_state == 'stopped' and status == 'running' -> stop
      3) Persist any status hints set locally (e.g., provisioning after start)
    """

    def __init__(self, stdout, stderr, *, dry_run=False) -> None:
        self.dry_run = dry_run
        self.stdout = stdout
        self.stderr = stderr

    def _get_service_by_node(self, node):
        return VMServiceClient(node, blocking=not self.dry_run)

    def _service_for(self, c: Container) -> VMServiceClient | None:
        try:
            node: Node = c.node  # type: ignore
        except Node.DoesNotExist:
            return None
        if not node or not node.active:
            return None
        return VMServiceClient(node)

    def _audit(
        self, action: str, c: Container, message: str, success: bool, metadata=None
    ):
        try:
            _ = AuditLog.objects.create(
                user=c.user,
                action=action,
                target_type="container",
                target_id=str(c.pk),
                message=message,
                metadata=metadata or {},
                ip=None,
                user_agent="reconciler/cron",
                success=success,
            )
        except Exception:
            logging.getLogger(__name__).exception(
                "Could not audit %s for VM %s", action, c.pk
            )

    def _iter_batches(self, batch_size: int = 200) -> Iterable[list[Container]]:
        qs = (
            Container.objects.select_related("node", "user")
            .filter(delete_requested_at__isnull=True)
            .order_by("pk")
        )
        batch: list[Container] = []
        for obj in qs.iterator(chunk_size=batch_size):
            batch.append(obj)
            if len(batch) >= batch_size:
                yield batch
                batch = []
        if batch:
            yield batch

    def reconcile_batch(self, objs: list[Container]) -> tuple[int, int]:
        """Apply only confirmed observations that still match the user's intent."""
        actions = updated = 0
        now = timezone.now()
        objs = [
            c
            for c in objs
            if not c.delete_requested_at
            and c.node.active
            and (not c.expires_at or c.expires_at > now)
            and (not c.control_until or c.control_until <= now)
        ]
        states = self._observations(objs, confirm_missing=True)
        for c in objs:
            key = str(c.container_id)
            if key not in states:
                continue
            observed = states[key]
            if not self.dry_run:
                record_state(c, observed)
            if c.desired_state == "running" and observed in (
                None,
                "stopped",
                "error",
                "created",
                "creating",
            ):
                action = "start"
            elif c.desired_state == "stopped" and (
                observed in ("running", "provisioning")
                or (observed is None and c.status in ("running", "provisioning"))
            ):
                action = "stop"
            else:
                continue
            if action == "start" and not policy_allows(c.node):
                continue
            if not current_snapshot(c).exists():
                continue
            if self.dry_run:
                actions += 1
                continue
            client = self._service_for(c)
            if client is None:
                continue
            try:
                if not lifecycle.power(
                    c, client, action, reconcile=True, missing=observed is None
                ):
                    continue
            except Exception as exc:
                self._audit(
                    "container.real_status",
                    c,
                    f"Action failed: {type(exc).__name__}",
                    False,
                    {
                        "container_id": key,
                        "desired": c.desired_state,
                        "status": c.status,
                    },
                )
                continue
            actions += 1
            updated += 1
            self._audit(
                "container.power_on" if action == "start" else "container.power_off",
                c,
                f"Reconciler requested {action}",
                True,
                {"container_id": key},
            )
        return actions, updated

    def reconcile_once(self) -> tuple[int, int, int]:
        """
        Run one full pass over all containers.

        Returns tuple: (batches, actions_sent, rows_updated)
        """
        batches = 0
        actions_total = 0
        updated_total = 0

        for batch in self._iter_batches():
            batches += 1
            actions, updates = self.reconcile_batch(batch)
            actions_total += actions
            updated_total += updates

        return batches, actions_total, updated_total


class Command(BaseCommand):
    help = "Reconcile containers' desired state with actual state by talking to vm-service."

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Only compute and print plan; do not send actions or update DB.",
        )
        parser.add_argument(
            "--container-ids",
            dest="container_ids",
            help="Only reconcile these comma-separated container primary keys",
        )
        parser.add_argument(
            "--loop",
            action="store_true",
            help="Run continuously as a control loop, reconciling every --interval seconds.",
        )
        parser.add_argument(
            "--interval",
            type=int,
            default=30,
            help="Seconds to wait between passes when --loop is set (default: 30).",
        )

    def _run_loop(self, reconciler: "Reconciler", interval: int) -> None:
        """
        Run reconcile passes forever, sleeping ``interval`` seconds between them.

        A single failing pass (e.g. vm-service not ready yet at startup) must not
        kill the loop: it is logged and retried on the next tick. DB connections
        are refreshed each pass to avoid stale/closed connections in a long-lived
        process.
        """
        self.stdout.write(
            self.style.SUCCESS(f"[reconciler] loop mode started, interval={interval}s")
        )
        while True:
            close_old_connections()
            try:
                batches, actions_total, updated_total = reconciler.reconcile_once()
                self.stdout.write(
                    self.style.SUCCESS(
                        f"[reconciler] batches={batches} actions={actions_total} local_updates={updated_total}"
                    )
                )
            except Exception as e:  # pylint: disable=broad-except
                self.stderr.write(self.style.ERROR(f"[reconciler] pass failed: {e}"))
            time.sleep(interval)

    def handle(self, *args, **options):
        dry_run = bool(options.get("dry_run"))
        reconciler = Reconciler(self.stdout, self.stderr, dry_run=dry_run)
        ids = [
            i.strip()
            for i in (options.get("container_ids") or "").split(",")
            if i.strip()
        ]
        if options.get("container_ids") is not None and not ids:
            raise CommandError(
                "--container-ids requires at least one container primary key"
            )
        if ids:
            # NOTE: filter(), not get(pk__in=...): get() raises MultipleObjectsReturned
            # for more than one id, and this command is invoked with ALL of a user's
            # container pks at once (e.g. ResourceQuota.save on deactivation), so get()
            # crashed whenever a user owned 2+ containers.
            objs = list(
                Container.objects.select_related("node", "user").filter(pk__in=ids)
            )
            if not objs:
                self.stderr.write(
                    self.style.ERROR(f"[reconciler] container {ids} not found")
                )
                return
            actions_total, updated_total = reconciler.reconcile_batch(objs)
            batches = 1
            self.stdout.write(
                self.style.SUCCESS(
                    f"[reconciler] container_ids={ids} batches={batches} actions={actions_total} local_updates={updated_total}"
                )
            )
            return

        if bool(options.get("loop")):
            self._run_loop(reconciler, int(options.get("interval") or 30))
            return

        batches, actions_total, updated_total = reconciler.reconcile_once()

        self.stdout.write(
            self.style.SUCCESS(
                f"[reconciler] batches={batches} actions={actions_total} local_updates={updated_total}"
            )
        )
