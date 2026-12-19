"""``/api/v1/runs`` — ephemeral one-shot runs (sync + async).

``POST /runs`` with ``async=false`` runs inline and returns the result.
``POST /runs`` with ``async=true`` returns ``202 {id, status}`` (the run id is the
handle to poll) and the ``run_worker`` command executes it.
``GET /runs/{id}`` returns status + result.
"""

from __future__ import annotations

from django.utils import timezone
from rest_framework import status
from rest_framework.response import Response

from vm_manager import orchestration

from . import idempotency, runs
from .errors import APIError
from .models import APIKey, Run
from .serializers import RunCreateSerializer, RunSerializer
from .views import PlatformViewSet


class RunViewSet(PlatformViewSet):
    def required_scope(self) -> str:
        return APIKey.SCOPE_EXEC if self.action == "create" else APIKey.SCOPE_READ

    def create(self, request):
        cache_key, cached = idempotency.lookup(request, "runs")
        if cached is not None:
            return Response(cached["data"], status=cached["status"])

        # 'async' is a reserved word and can't be a serializer field attribute;
        # normalize it into 'is_async' before validation.
        data = dict(request.data)
        if "async" in data and "is_async" not in data:
            data["is_async"] = data.pop("async")

        ser = RunCreateSerializer(data=data)
        ser.is_valid(raise_exception=True)
        d = ser.validated_data

        quota = orchestration.check_quota(request.user)
        if quota is None:
            raise APIError("quota_exceeded", "No active quota assigned to this user")

        ct = self._resolve_type(quota, d.get("type"))
        if not quota.allowed_types.filter(pk=ct.pk).exists():
            raise APIError(
                "type_not_allowed", "This container type is not allowed for your quota"
            )
        if not quota.can_create_container(container_type=ct):
            raise APIError("quota_exceeded", "Not enough credits to start this run")

        idempotency.claim(cache_key, timeout=d["timeout_seconds"] + 300)
        run = Run.objects.create(
            user=request.user,
            api_key=request.auth if hasattr(request.auth, "pk") else None,
            container_type=ct,
            command=d["command"],
            files=d.get("files") or [],
            timeout_seconds=d["timeout_seconds"],
            is_async=d["is_async"],
            status=Run.Status.PENDING if d["is_async"] else Run.Status.RUNNING,
            started_at=None if d["is_async"] else timezone.now(),
        )

        if run.is_async:
            out = RunSerializer(run).data
            idempotency.store(cache_key, status.HTTP_202_ACCEPTED, out)
            return Response(out, status=status.HTTP_202_ACCEPTED)

        runs.execute_claimed(run)
        out = RunSerializer(run).data
        idempotency.store(cache_key, status.HTTP_200_OK, out)
        return Response(out, status=status.HTTP_200_OK)

    def retrieve(self, request, pk=None):
        try:
            run = Run.objects.get(pk=pk, user=request.user)
        except (Run.DoesNotExist, ValueError, TypeError):
            raise APIError("not_found", "Run not found")
        return Response(RunSerializer(run).data)
