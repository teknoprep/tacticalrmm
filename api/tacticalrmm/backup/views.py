import base64
import json
import logging
import re
from datetime import timedelta
from types import SimpleNamespace

from django.db import transaction
from django.db.models import Q
from django.http import Http404, HttpResponse, StreamingHttpResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from agents.models import Agent
from clients.models import Client
from tacticalrmm.permissions import _has_perm_on_agent

from . import ai_validation, imagebrowse, livelog, logic, notify, report, serverrestore, stream, validation, winimgmounter
from .models import (
    AiValidationTemplate,
    BackupNotify,
    BackupPolicy,
    BackupPolicyHostOverride,
    BackupRepoKey,
    BackupRun,
    BrowseRequest,
    CloudAccount,
    ImageSession,
    IsolationRule,
    MediaScan,
    RestoreJob,
    RestoreTarget,
    StorageBackend,
    ValidationHost,
    ValidationRun,
    ValidationSchedule,
    ValidationTemplate,
)

from .permissions import BackupBrowsePerms, BackupPerms, SuperuserOnly, ValidationHostPerms
from .serializers import (
    AiValidationTemplateSerializer,
    BackupNotifySerializer,
    BackupPolicyHostOverrideSerializer,
    BackupPolicySerializer,
    BackupRunSerializer,
    CloudAccountSerializer,
    RestoreJobSerializer,
    StorageBackendSerializer,
    IsolationRuleSerializer,
    ValidationHostSerializer,
    ValidationRunSerializer,
    ValidationScheduleSerializer,
    ValidationTemplateSerializer,
    _is_superuser,
)

logger = logging.getLogger("trmm")

STALE_HOURS = report.STALE_HOURS


# --------------------------------------------------------------------------- scoping helpers

def _allowed_clients(request):
    return Client.objects.filter_by_role(request.user)


def _qint(request, name, default=None):
    """A numeric query parameter, or ValidationError (400) — never a 500 on ?site=abc."""
    v = request.query_params.get(name)
    if v in (None, ""):
        return default
    try:
        return int(v)
    except (TypeError, ValueError):
        raise ValidationError({name: "must be a number"})


def _scope_filter(qs, request, client_field="client", site_field="site"):
    site = _qint(request, "site")
    client = _qint(request, "client")
    if site:
        return qs.filter(**{f"{site_field}_id": site})
    if client:
        return qs.filter(**{f"{client_field}_id": client})
    return qs


def _scoped_runs(request):
    """Every query is filtered by what the user may see, never by permission alone."""
    runs = BackupRun.objects.select_related("client", "site", "policy", "backend").filter(
        client__in=_allowed_clients(request)
    )
    runs = _scope_filter(runs, request)
    if request.query_params.get("agent_id"):
        runs = runs.filter(agent_id=request.query_params["agent_id"])
    policy = _qint(request, "policy")
    if policy:
        runs = runs.filter(policy_id=policy)
    status = request.query_params.get("status")
    if status == "running":
        runs = runs.filter(status__in=["dispatched", "running"])
    elif status:
        runs = runs.filter(status=status)
    return runs


def _scoped_jobs(request):
    jobs = BackupPolicy.objects.select_related("client", "site", "backend").filter(
        Q(client__in=_allowed_clients(request)) | Q(client__isnull=True)
    )
    client = _qint(request, "client")
    site = _qint(request, "site")
    if site:
        jobs = jobs.filter(Q(site_id=site) | Q(site__isnull=True)).filter(
            Q(client__sites__id=site) | Q(client__isnull=True)
        )
    elif client:
        jobs = jobs.filter(Q(client_id=client) | Q(client__isnull=True))
    return jobs.distinct()


def _scoped_agents(request):
    agents = (
        Agent.objects.filter_by_role(request.user)
        .select_related("site", "site__client")
        .defer("wmi_detail", "services")
        .filter(plat__in=["linux", "windows"])
    )
    agents = _scope_filter(agents, request, client_field="site__client", site_field="site")
    return agents


def _latest_runs(agent_ids):
    latest = {}
    for run in (
        BackupRun.objects.select_related("policy", "backend")
        .filter(agent_id__in=agent_ids)
        .exclude(status__in=["pending"])
        .order_by("agent_id", "-created_time")
        .distinct("agent_id")
    ):
        latest[run.agent_id] = run
    return latest


# --------------------------------------------------------------------------- summary + runs

class GetBackupSummary(APIView):
    permission_classes = [IsAuthenticated, BackupPerms]

    def get(self, request):
        jobs = [j for j in _scoped_jobs(request) if j.enabled]
        agents = [a for a in _scoped_agents(request) if logic.jobs_for_agent(a, jobs)]
        latest = report.latest_by_pair([a.agent_id for a in agents])
        counts = report.empty_counts()
        last_run = None
        for a in agents:
            counts[report.worst(r["health"] for r in report.host_jobs(a, jobs, latest))] += 1
        for run in latest.values():
            if run.finished_at and (last_run is None or run.finished_at > last_run):
                last_run = run.finished_at
        return Response(
            {
                "hosts": len(agents),
                "protected": counts["ok"] + counts["warn"],
                "stale": counts["stale"] + counts["never"],
                "never": counts["never"],
                "failing": counts["failing"],
                "running": counts["running"],
                "stale_after_hours": STALE_HOURS,
                "last_run": last_run,
                "jobs": len(jobs),
                "locations": StorageBackend.objects.filter(
                    Q(client__in=_allowed_clients(request)) | Q(client__isnull=True), enabled=True
                ).count(),
            }
        )


class GetRunBackupRuns(APIView):
    permission_classes = [IsAuthenticated, BackupPerms]

    def get(self, request):
        limit = max(1, min(_qint(request, "limit", 500), 2000))
        runs = _scoped_runs(request)[:limit]
        return Response(BackupRunSerializer(runs, many=True).data)

    def post(self, request):
        """Run now: {"policy": id, "agent_ids": [...]} — each host must be covered by the job."""
        try:
            job_id = int(request.data.get("policy"))
        except (TypeError, ValueError):
            raise ValidationError({"policy": "must be a job id"})
        job = get_object_or_404(_scoped_jobs(request), pk=job_id)
        if not job.backend:
            return Response({"detail": "This job has no location."}, status=400)
        ids = request.data.get("agent_ids") or []
        if not isinstance(ids, list) or not ids:
            return Response({"detail": "agent_ids is required."}, status=400)
        results = []
        for agent in _scoped_agents(request).filter(agent_id__in=ids):
            if not _has_perm_on_agent(request.user, agent.agent_id):
                continue
            if not logic.job_covers(job, agent):
                results.append({"host": agent.hostname, "result": "not covered by this job"})
                continue
            if BackupRun.objects.filter(
                policy=job, agent_id=agent.agent_id, status__in=["pending", "dispatched", "running"]
            ).exists():
                results.append({"host": agent.hostname, "result": "already queued or running"})
                continue
            busy = logic.host_busy_run(agent.agent_id)
            if busy is not None:
                logic.logger.info("host %s already has run %s in progress, skipped", agent.hostname, busy.pk)
                results.append({"host": agent.hostname, "result": f"host already has run {busy.pk} in progress, skipped"})
                continue
            run = logic.new_run(job, agent, "manual")
            sent = logic.dispatch(run, agent)
            run.refresh_from_db()
            results.append(
                {
                    "host": agent.hostname,
                    "run": run.id,
                    "result": "sent" if sent else (
                        run.message if run.status == "error" else "agent offline — queued until it is back"
                    ),
                }
            )
        return Response(results)


# --------------------------------------------------------------------------- locations

class GetAddStorage(APIView):
    permission_classes = [IsAuthenticated, BackupPerms]

    def _qs(self, request):
        qs = StorageBackend.objects.select_related("client").filter(
            Q(client__in=_allowed_clients(request)) | Q(client__isnull=True)
        )
        client = _qint(request, "client")
        if client:
            qs = qs.filter(Q(client_id=client) | Q(client__isnull=True))
        return qs

    def get(self, request):
        return Response(StorageBackendSerializer(self._qs(request), many=True).data)

    def post(self, request):
        s = StorageBackendSerializer(data=request.data, context={"request": request})
        s.is_valid(raise_exception=True)
        obj = s.save()
        return Response(StorageBackendSerializer(obj).data)


class GetUpdateDeleteStorage(GetAddStorage):
    def get(self, request, pk):
        return Response(StorageBackendSerializer(get_object_or_404(self._qs(request), pk=pk)).data)

    def put(self, request, pk):
        obj = get_object_or_404(self._qs(request), pk=pk)
        s = StorageBackendSerializer(obj, data=request.data, partial=True, context={"request": request})
        s.is_valid(raise_exception=True)
        return Response(StorageBackendSerializer(s.save()).data)

    def delete(self, request, pk):
        obj = get_object_or_404(self._qs(request), pk=pk)
        used = list(obj.policies.values_list("name", flat=True))
        if used:
            return Response(
                {"detail": f"Still used by job(s): {', '.join(used)}. Move them to another location first."},
                status=400,
            )
        if obj.repo_keys.exists():
            return Response(
                {"detail": "Hosts have repositories on this location. Disable it instead — deleting it "
                           "would delete the only copy of their repository passwords."},
                status=400,
            )
        obj.delete()
        return Response("ok")


# --------------------------------------------------------------------------- jobs

class GetAddJobs(APIView):
    permission_classes = [IsAuthenticated, BackupPerms]

    def get(self, request):
        jobs = list(_scoped_jobs(request))
        agents = list(_scoped_agents(request))
        latest = report.latest_by_pair([a.agent_id for a in agents])
        data = BackupPolicySerializer(jobs, many=True).data
        for row, job in zip(data, jobs):
            covered = [a for a in agents if logic.job_covers(job, a)]
            health = report.empty_counts()
            for a in covered:
                health[report.health(latest.get((a.agent_id, job.id)))] += 1
            row["covered"] = len(covered)
            row["health"] = health
        return Response(data)

    def post(self, request):
        s = BackupPolicySerializer(data=request.data, context={"request": request})
        s.is_valid(raise_exception=True)
        return Response(BackupPolicySerializer(s.save()).data)


class GetUpdateDeleteJob(APIView):
    permission_classes = [IsAuthenticated, BackupPerms]

    def get(self, request, pk):
        return Response(BackupPolicySerializer(get_object_or_404(_scoped_jobs(request), pk=pk)).data)

    def put(self, request, pk):
        job = get_object_or_404(_scoped_jobs(request), pk=pk)
        s = BackupPolicySerializer(job, data=request.data, partial=True, context={"request": request})
        s.is_valid(raise_exception=True)
        return Response(BackupPolicySerializer(s.save()).data)

    def delete(self, request, pk):
        job = get_object_or_404(_scoped_jobs(request), pk=pk)
        # runs keep their history (policy FK is SET_NULL); repositories are untouched
        job.delete()
        return Response("ok")


# --------------------------------------------------------------------------- per-host overrides

class HostJobOverride(APIView):
    """GET / PUT / DELETE /backup/policies/<id>/hosts/<agent_id>/override/

    A null field of the override means "inherit the job's value". Every answer carries `effective`
    (the merged values the runner would get, logic.effective_settings) and `inherited` (the job's
    own values for this host's OS) so the UI can show where each value comes from.
    Writes follow BackupPerms (manage permission); reads need the list permission.
    """

    permission_classes = [IsAuthenticated, BackupPerms]

    def _objs(self, request, pk, agent_id):
        job = get_object_or_404(_scoped_jobs(request), pk=pk)
        agent = get_object_or_404(_scoped_agents(request), agent_id=agent_id)
        if not logic.job_in_scope_for(job, agent):
            raise Http404()
        return job, agent

    def _payload(self, job, agent, ov):
        os_ = logic.agent_os(agent)
        eff = logic.effective_settings(job, agent.agent_id, os_=os_, override=ov, validate=False)
        problem = ""
        try:
            logic.validate_effective(eff, job, os_)
        except logic.EffectiveSettingsError as e:
            problem = str(e)
        data = BackupPolicyHostOverrideSerializer(ov).data if ov else {
            f: None for f in BackupPolicyHostOverrideSerializer.Meta.fields
        }
        last = (
            BackupRun.objects.filter(agent_id=agent.agent_id, policy=job).exclude(volumes_seen=[])
            .order_by("-created_time").only("volumes_seen").first()
        ) or (
            BackupRun.objects.filter(agent_id=agent.agent_id).exclude(volumes_seen=[])
            .order_by("-created_time").only("volumes_seen").first()
        )
        disks = [
            {k: d.get(k) for k in ("device", "fstype", "total", "free", "percent")}
            for d in (agent.disks or []) if isinstance(d, dict)
        ]
        return {
            **data,
            "exists": ov is not None,
            "job": job.id,
            "agent_id": agent.agent_id,
            "host": agent.hostname,
            "os": os_,
            "effective": eff,
            "inherited": logic.policy_settings(job, os_),
            "problem": problem,
            "volumes_seen": last.volumes_seen if last else [],
            "disks": disks,
        }

    def get(self, request, pk, agent_id):
        job, agent = self._objs(request, pk, agent_id)
        ov = BackupPolicyHostOverride.objects.filter(policy=job, agent_id=agent.agent_id).first()
        return Response(self._payload(job, agent, ov))

    def put(self, request, pk, agent_id):
        job, agent = self._objs(request, pk, agent_id)
        ov = BackupPolicyHostOverride.objects.filter(policy=job, agent_id=agent.agent_id).first()
        s = BackupPolicyHostOverrideSerializer(ov, data=request.data, partial=True, context={"os_target": job.os_target})
        s.is_valid(raise_exception=True)
        fields = {f: s.validated_data.get(f) for f in logic.OVERRIDE_FIELDS if f in s.validated_data}
        # PUT replaces the whole override: a field that is not sent goes back to inherit
        values = {f: fields.get(f) for f in logic.OVERRIDE_FIELDS}
        # media_paths belongs to include_media: no include_media of its own (inherit) means no list of its own either
        if values.get("include_media") is None or not values.get("media_paths"):
            values["media_paths"] = None
        probe = BackupPolicyHostOverride(policy=job, agent_id=agent.agent_id, **values)
        eff = logic.effective_settings(job, agent.agent_id, os_=logic.agent_os(agent), override=probe, validate=False)
        try:
            logic.validate_effective(eff, job, logic.agent_os(agent))
        except logic.EffectiveSettingsError as e:
            raise ValidationError({"detail": str(e)})
        if all(v is None for v in values.values()):
            BackupPolicyHostOverride.objects.filter(policy=job, agent_id=agent.agent_id).delete()
            return Response(self._payload(job, agent, None))
        values["media_paths"] = values["media_paths"] or []   # the column is not nullable; [] with a null include_media = inherit
        ov, _ = BackupPolicyHostOverride.objects.update_or_create(
            policy=job, agent_id=agent.agent_id,
            defaults={**values, "modified_by": request.user.username},
        )
        return Response(self._payload(job, agent, ov))

    def delete(self, request, pk, agent_id):
        job, agent = self._objs(request, pk, agent_id)
        BackupPolicyHostOverride.objects.filter(policy=job, agent_id=agent.agent_id).delete()
        return Response("ok")


# --------------------------------------------------------------------------- hosts

class GetBackupHosts(APIView):
    """Every Linux/Windows agent in scope, with the jobs that cover it and its last result."""

    permission_classes = [IsAuthenticated, BackupPerms]

    def get(self, request):
        show_all = request.query_params.get("all") == "1"
        jobs = list(_scoped_jobs(request))
        agents = list(_scoped_agents(request))
        latest = _latest_runs([a.agent_id for a in agents])
        pairs = report.latest_by_pair([a.agent_id for a in agents])
        docker = {}   # newest report per agent that has ever seen Docker (docker_seen_at set)
        for r in (
            BackupRun.objects.filter(agent_id__in=[a.agent_id for a in agents], docker_seen_at__isnull=False)
            .order_by("-docker_seen_at")
            .only("agent_id", "docker_detected", "docker_seen_at", "docker_containers", "docker_projects")
        ):
            docker.setdefault(r.agent_id, r)
        wbadmin = {}   # newest reported wbadmin.exe presence per agent (Windows runner); absent = never reported
        for r in (
            BackupRun.objects.filter(agent_id__in=[a.agent_id for a in agents], wbadmin_available__isnull=False)
            .order_by("-created_time")
            .only("agent_id", "wbadmin_available")
        ):
            wbadmin.setdefault(r.agent_id, r.wbadmin_available)
        overrides = report.override_policies([a.agent_id for a in agents])
        rows = []
        for a in agents:
            dk = docker.get(a.agent_id)
            covering = logic.jobs_for_agent(a, jobs)
            per_job = {r["id"]: r["health"] for r in report.host_jobs(a, covering, pairs)}
            if not covering and not show_all and a.monitoring_type != "server":
                continue
            run = latest.get(a.agent_id)
            rows.append(
                {
                    "agent_id": a.agent_id,
                    "host": a.hostname,
                    "os": a.plat,
                    "monitoring_type": a.monitoring_type,
                    "client": a.site.client_id,
                    "client_name": a.site.client.name,
                    "site": a.site_id,
                    "site_name": a.site.name,
                    "agent_status": a.status,
                    "jobs": [
                        {"id": j.id, "name": j.name, "enabled": j.enabled, "health": per_job.get(j.id, "disabled")}
                        for j in covering
                    ],
                    "health": report.worst(per_job.values()) if per_job else (
                        "disabled" if covering else "unprotected"
                    ),
                    "protected": report.is_protected(a, jobs, overrides.get(a.agent_id, ())),
                    "last_run": BackupRunSerializer(run).data if run else None,
                    "docker_detected": bool(dk and dk.docker_detected),
                    "docker_seen_at": dk.docker_seen_at if dk else None,
                    "docker_containers": dk.docker_containers if dk else 0,
                    "docker_projects": dk.docker_projects if dk else [],
                    "wbadmin_available": wbadmin.get(a.agent_id),
                }
            )
        rows.sort(key=lambda r: (r["client_name"].lower(), r["host"].lower()))
        return Response(rows)


class UpdateBackupHost(APIView):
    """PUT {"jobs": [ids]} — the full set of jobs this host should be in (of the ones in scope)."""

    permission_classes = [IsAuthenticated, BackupPerms]

    def put(self, request, agent_id):
        agent = get_object_or_404(_scoped_agents(request), agent_id=agent_id)
        try:
            wanted = {int(i) for i in request.data.get("jobs", [])}
        except (TypeError, ValueError):
            raise ValidationError({"jobs": "must be a list of job ids"})
        todo = []
        for job in _scoped_jobs(request):
            if not logic.job_in_scope_for(job, agent):
                continue
            include = job.id in wanted
            if logic.job_covers(job, agent) == include:
                continue
            if include and job.os_target not in ("any", logic.agent_os(agent)):
                return Response(
                    {"detail": f"'{job.name}' is {job.os_target}-only; {agent.hostname} is {agent.plat}."},
                    status=400,
                )
            todo.append((job, include))
        changed = []
        with transaction.atomic():
            for job, include in todo:
                if logic.set_host_membership(job, agent.agent_id, agent, include):
                    job.save(update_fields=["target_agents", "exclude_agents", "modified_time"])
                    changed.append(job.name)
        return Response({"changed": changed})


# --------------------------------------------------------------------------- reporting

class GetBackupReport(APIView):
    """GET ?client=&site=&days=7[&as=csv] — per-client rollup, problem list, host+job rows."""

    permission_classes = [IsAuthenticated, BackupPerms]

    def get(self, request):
        days = max(1, min(_qint(request, "days", 7), 90))
        rep = report.build(_scoped_agents(request), _scoped_jobs(request), days=days)
        if request.query_params.get("as") == "csv":
            resp = HttpResponse(report.to_csv(rep), content_type="text/csv")
            resp["Content-Disposition"] = f'attachment; filename="backup-report-{timezone.now():%Y%m%d}.csv"'
            return resp
        return Response(rep)


class GetAddNotify(APIView):
    permission_classes = [IsAuthenticated, BackupPerms]

    def _qs(self, request):
        qs = BackupNotify.objects.select_related("client").filter(
            Q(client__in=_allowed_clients(request)) | Q(client__isnull=True)
        )
        client = _qint(request, "client")
        if client:
            qs = qs.filter(Q(client_id=client) | Q(client__isnull=True))
        return qs.order_by("client__name", "name")

    def get(self, request):
        return Response(BackupNotifySerializer(self._qs(request), many=True).data)

    def post(self, request):
        s = BackupNotifySerializer(data=request.data, context={"request": request})
        s.is_valid(raise_exception=True)
        return Response(BackupNotifySerializer(s.save()).data)


class GetUpdateDeleteNotify(GetAddNotify):
    def get(self, request, pk):
        return Response(BackupNotifySerializer(get_object_or_404(self._qs(request), pk=pk)).data)

    def put(self, request, pk):
        obj = get_object_or_404(self._qs(request), pk=pk)
        s = BackupNotifySerializer(obj, data=request.data, partial=True, context={"request": request})
        s.is_valid(raise_exception=True)
        return Response(BackupNotifySerializer(s.save()).data)

    def delete(self, request, pk):
        get_object_or_404(self._qs(request), pk=pk).delete()
        return Response("ok")


class SendNotify(GetAddNotify):
    """POST — send this rule's digest now (ignores only_problems), to its recipients."""

    def post(self, request, pk):
        n = get_object_or_404(self._qs(request), pk=pk)
        if n.client_id is None and not _is_superuser(request.user):
            return Response({"detail": "Only a superuser can send the all-clients report."}, status=403)
        only = n.only_problems
        n.only_problems = False
        out = []
        ok, res = notify.send_digest(n, log=out.append)
        n.only_problems = only
        BackupNotify.objects.filter(pk=n.pk).update(
            last_result=res[:500], **({"last_sent": timezone.now()} if res.startswith(("sent", "dry run")) else {})
        )
        return Response({"ok": ok, "result": res, "preview": "\n".join(out)[:20000]}, status=200 if ok else 400)


# --------------------------------------------------------------------------- agent side

def _token(request) -> str:
    token = request.headers.get("X-Backup-Token", "") or getattr(request, "_body_token", "")
    return token if len(token) == 64 else ""


def _run_for_token(request):
    token = _token(request)
    if not token:
        return None
    return (
        BackupRun.objects.select_related("policy", "backend")
        .filter(token=token, token_expires__gt=timezone.now())
        .first()
    )


def _obj_for_token(request):
    """The BackupRun, RestoreJob or BrowseRequest that holds this one-time token (tokens are 256-bit random)."""
    token = _token(request)
    if not token:
        return None
    now = timezone.now()
    run = _run_for_token(request)
    if run is not None:
        return run
    return (
        RestoreJob.objects.select_related("backend").filter(token=token, token_expires__gt=now).first()
        or BrowseRequest.objects.select_related("backend").filter(token=token, token_expires__gt=now).first()
        or MediaScan.objects.select_related("host", "host__site").filter(token=token, token_expires__gt=now).first()
    )


def _env_doc(doc: dict) -> str:
    """KEY=base64(value) lines, so a POSIX shell runner needs no JSON parser."""
    flat = {}
    for k, v in doc.items():
        if k == "dest":
            for dk, dv in v.items():
                flat[f"D_{dk}"] = dv
        elif k == "tools":
            flat["RESTIC_VERSION"] = v["restic_version"]
            flat["RCLONE_VERSION"] = v["rclone_version"]
            for tool in ("restic", "rclone"):
                for arch, sha in v[tool].items():
                    flat[f"SHA_{tool}_{arch}".replace("-", "_")] = sha
        else:
            flat[k] = v
    lines = []
    for k, v in flat.items():
        if isinstance(v, bool):
            v = "1" if v else "0"
        elif isinstance(v, list):
            v = "\n".join(v)
        elif v is None:
            v = ""
        lines.append(f"{k.upper()}={base64.b64encode(str(v).encode()).decode()}")
    return "\n".join(lines) + "\n"


class AgentJob(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]

    def get(self, request):
        run = _obj_for_token(request)
        if run is None or run.status not in ("dispatched", "running"):
            return Response({"detail": "invalid or expired token"}, status=403)
        if isinstance(run, MediaScan):   # nothing but "who and what OS": no repository, no password
            doc = logic.media_scan_document(run, run.host)
            if request.query_params.get("as") == "env":
                return HttpResponse(_env_doc(doc), content_type="text/plain")
            return Response(doc)
        exec_id = serverrestore.exec_agent_id(run) if isinstance(run, RestoreJob) else run.agent_id
        agent = Agent.objects.select_related("site", "site__client").filter(agent_id=exec_id).first()
        if not isinstance(run, BackupRun):
            doc = logic.read_document(run, agent) if agent else None
            if doc is None:
                if isinstance(run, BrowseRequest):
                    logic.finish_browse(run, "error", "agent or repository no longer exists")
                else:
                    logic.finish_restore(run, "error", "agent or repository no longer exists")
                return Response({"detail": "gone"}, status=410)
        elif run.policy and logic.is_winimg(run.policy):
            # the winimg runner needs nothing from here; never serve repository secrets for it
            return Response({"detail": "this run has no job document (engine winimg)"}, status=410)
        elif agent is None or not run.policy or not run.backend:
            logic.finish(run, "error", "agent, job or location no longer exists")
            return Response({"detail": "gone"}, status=410)
        else:
            try:
                doc = logic.job_document(run, agent)
            except logic.EffectiveSettingsError as e:
                logic.finish(run, "error", f"invalid settings for this host: {e}")
                return Response({"detail": "invalid settings for this host"}, status=410)
        # not "?format=": DRF reserves that for renderer negotiation and answers 404
        if request.query_params.get("as") == "env":
            return HttpResponse(_env_doc(doc), content_type="text/plain")
        return Response(doc)


class AgentReport(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]

    INT_FIELDS = ("bytes_added", "total_bytes", "files_new", "snapshots", "duration_seconds")
    CONSISTENCY_VALUES = ("none", "crash", "app", "inconsistent")
    SNAPSHOT_BACKENDS = ("lvm", "btrfs", "zfs", "unsupported", "none")

    @staticmethod
    def _choice(value, allowed) -> str:
        return value if isinstance(value, str) and value in allowed else ""

    @staticmethod
    def _freeze_ms(value):
        if isinstance(value, bool) or value is None:
            return None
        try:
            return min(max(0, int(value)), 2_000_000_000)
        except (TypeError, ValueError, OverflowError):
            return None

    @staticmethod
    def _hook_results(value) -> dict:
        if not isinstance(value, dict):
            return {}
        out = {}
        for name, res in list(value.items())[:50]:
            if isinstance(res, str) and res in ("ok", "failed"):
                out[str(name)[:100]] = res
        return out

    @staticmethod
    def _volumes_seen(value) -> list:
        """The local drives the runner found: path, filesystem, size. Whitelisted and capped."""
        if not isinstance(value, list):
            return []
        out = []
        for v in value[:64]:
            if not isinstance(v, dict) or not isinstance(v.get("path"), str) or not v["path"]:
                continue
            size = v.get("size")
            out.append(
                {
                    "path": v["path"][:500],
                    "fstype": str(v.get("fstype") or "")[:20],
                    "size": size if isinstance(size, int) and not isinstance(size, bool) and size >= 0 else 0,
                }
            )
        return out

    @staticmethod
    def _nullable_count(value):
        """A count the runner measured, or None (unknown). Never defaults to 0."""
        if isinstance(value, bool) or value is None:
            return None
        try:
            return min(max(0, int(value)), 2**62)
        except (TypeError, ValueError, OverflowError):
            return None

    @staticmethod
    def _warnings(value) -> list:
        if not isinstance(value, list):
            return []
        return [x.strip()[:500] for x in value if isinstance(x, str) and x.strip()][:50]

    @staticmethod
    def _skipped(value) -> list:
        if not isinstance(value, list):
            return []
        out = []
        for v in value:
            if len(out) >= 200:
                break
            if isinstance(v, dict) and isinstance(v.get("path"), str) and v["path"].strip():
                reason = v.get("reason")
                out.append({"path": v["path"].strip()[:500], "reason": reason.strip()[:200] if isinstance(reason, str) else ""})
        return out

    @staticmethod
    def _docker_projects(value) -> list:
        if not isinstance(value, list):
            return []
        return [str(x)[:500] for x in value if isinstance(x, str) and x][:50]

    @staticmethod
    def _docker_containers(value) -> int:
        if isinstance(value, bool):
            return 0
        try:
            return min(max(0, int(value)), 1_000_000)
        except (TypeError, ValueError, OverflowError):
            return 0

    def _post_browse(self, br, d):
        if br.status != "dispatched":
            return Response({"detail": "this request is no longer open"}, status=403)
        phase = d.get("phase")
        if phase == "start":
            return Response("ok")
        if phase != "done":
            return Response({"detail": "phase must be start or done"}, status=400)
        message = str(d.get("message", ""))
        if d.get("status") != "ok":
            logic.finish_browse(br, "error", message or "the agent could not list the repository")
            return Response("ok")
        data = d.get("entries") if br.op == "ls" else d.get("snapshots")
        if not isinstance(data, list):
            logic.finish_browse(br, "error", "the agent sent no listing")
            return Response("ok")
        result, truncated = logic.clean_listing(br.op, data, skip_path=br.path, sizes=d.get("sizes") if br.op == "snapshots" else None)
        logic.finish_browse(br, "done", result=result, truncated=truncated or d.get("truncated") is True)
        return Response("ok")

    @staticmethod
    def _count(value, top=2**62):
        if isinstance(value, bool):
            return 0
        try:
            return min(max(0, int(value)), top)
        except (TypeError, ValueError, OverflowError):
            return 0

    def _post_restore(self, job, d):
        phase = d.get("phase")
        if phase == "start":
            job.status = "running"
            job.started_at = timezone.now()
            job.message = str(d.get("message", "running"))[:2000]
            job.save(update_fields=["status", "started_at", "message"])
            if job.kind == "server":
                RestoreTarget.objects.filter(restore=job, status="pending").update(status="running", started_at=timezone.now())
            return Response("ok")
        if phase != "done":
            return Response({"detail": "phase must be start or done"}, status=400)
        status = d.get("status")
        if status not in ("ok", "warn", "error", "cancelled"):
            status = "error"
        if status == "cancelled" and not job.cancel_requested:
            status = "error"
        job.files_restored = self._count(d.get("files_restored"), 2_000_000_000)
        job.bytes_restored = self._count(d.get("bytes_restored"))
        livelog.apply_final(job, livelog.mask(str(d.get("log", ""))[-65536:], job))
        job.save(update_fields=["files_restored", "bytes_restored", "log", "log_bytes"])
        logic.finish_restore(job, status, str(d.get("message", "")))
        return Response("ok")

    def _post_media(self, scan, d):
        """The runner's answer to a media scan: {phase: start} or {phase: done, status, message, media: [...]}."""
        if scan.status not in ("dispatched", "running"):
            return Response({"detail": "this scan is already finished"}, status=409)
        if d.get("phase") == "start":
            return Response("ok")
        if d.get("phase") != "done":
            return Response({"detail": "phase must be start or done"}, status=400)
        if d.get("status") == "ok" and isinstance(d.get("media"), list):
            logic.finish_media_scan(scan, "done", results=d["media"])
        else:
            logic.finish_media_scan(scan, "error", str(d.get("message") or "the scan failed")[:2000])
        return Response("ok")

    def post(self, request):
        run = _obj_for_token(request)
        if run is None:
            return Response({"detail": "invalid or expired token"}, status=403)
        if isinstance(run, BrowseRequest):
            return self._post_browse(run, request.data)
        if isinstance(run, MediaScan):
            return self._post_media(run, request.data)
        if isinstance(run, RestoreJob):
            return self._post_restore(run, request.data)
        d = request.data
        phase = d.get("phase")
        if phase == "start":
            run.status = "running"
            run.started_at = timezone.now()
            run.message = str(d.get("message", "running"))[:2000]
            run.save(update_fields=["status", "started_at", "message"])
            return Response("ok")
        if phase != "done":
            return Response({"detail": "phase must be start or done"}, status=400)
        status = d.get("status")
        if status not in ("ok", "warn", "error", "cancelled"):
            status = "error"
        for f in self.INT_FIELDS:
            try:
                setattr(run, f, max(0, int(d.get(f) or 0)))
            except (TypeError, ValueError):
                pass
        run.snapshot_id = str(d.get("snapshot_id", "")).strip()[:64]
        ss = str(d.get("systemstate_snapshot_id") or "").strip().lower()
        run.systemstate_snapshot_id = ss if logic.HEX64.match(ss) else ""
        run.systemstate_bytes = self._nullable_count(d.get("systemstate_bytes")) if run.systemstate_snapshot_id else None
        run.systemstate_added = self._nullable_count(d.get("systemstate_added")) if run.systemstate_snapshot_id else None
        run.job_id = run.policy_id
        for f in ("files_changed", "files_unmodified", "files_deleted", "bytes_new_files", "bytes_removed", "total_files"):
            setattr(run, f, self._nullable_count(d.get(f)))
        parent = str(d.get("diff_parent") or "").strip().lower()
        run.diff_parent = parent if logic.HEX64.match(parent) else ""
        run.warnings = self._warnings(d.get("warnings"))
        run.skipped = self._skipped(d.get("skipped"))
        livelog.apply_final(run, livelog.mask(str(d.get("log", ""))[-65536:], run))
        run.consistency_achieved = self._choice(d.get("consistency_achieved"), self.CONSISTENCY_VALUES)
        run.snapshot_backend = self._choice(d.get("snapshot_backend"), self.SNAPSHOT_BACKENDS)
        run.freeze_ms = self._freeze_ms(d.get("freeze_ms"))
        run.hook_results = self._hook_results(d.get("hook_results"))
        run.docker_detected = d.get("docker_detected") is True
        run.docker_projects = self._docker_projects(d.get("docker_projects"))
        run.docker_containers = self._docker_containers(d.get("docker_containers"))
        run.docker_seen_at = timezone.now() if run.docker_detected else None
        run.volumes_seen = self._volumes_seen(d.get("volumes_seen"))
        run.wbadmin_available = d.get("wbadmin_available") if isinstance(d.get("wbadmin_available"), bool) else None
        run.save(update_fields=[
            *self.INT_FIELDS, "snapshot_id", "systemstate_snapshot_id", "systemstate_bytes", "systemstate_added", "log", "log_bytes", "job_id", "files_changed", "files_unmodified", "files_deleted",
            "bytes_new_files", "bytes_removed", "total_files", "diff_parent", "warnings", "skipped",
            "consistency_achieved", "snapshot_backend", "freeze_ms", "hook_results",
            "docker_detected", "docker_projects", "docker_containers", "docker_seen_at", "volumes_seen", "wbadmin_available",
        ])
        if status == "cancelled" and not run.cancel_requested:
            status = "error"   # only an operator's Stop can end a run as cancelled
        logic.finish(run, status, str(d.get("message", "")))
        return Response("ok")


class AgentLog(APIView):
    """POST {token, offset, chunk}: the runner's live log. Appends to the run, restore or validation
    that holds the token (header X-Backup-Token, or `token` in the body) and to no other."""
    authentication_classes = []
    permission_classes = [AllowAny]

    def post(self, request):
        d = request.data if isinstance(request.data, dict) else {}
        if isinstance(d.get("token"), str):
            request._body_token = d["token"]   # the header wins; the body token is the fallback
        obj = _obj_for_token(request) or _validation_run_for_token(request)
        if obj is None:
            return Response({"detail": "invalid or expired token"}, status=403)
        if isinstance(obj, (BrowseRequest, MediaScan)):
            return Response({"offset": 0, "closed": True})   # a listing has no log
        chunk = d.get("chunk", "")
        try:
            offset = int(d.get("offset", 0))
        except (TypeError, ValueError):
            offset = -1
        if not isinstance(chunk, str) or offset < 0:
            logger.warning("backup log chunk rejected (400 malformed): %s id=%s", type(obj).__name__, obj.pk)
            livelog.touch(type(obj), obj.pk)
            return Response({"detail": "offset must be a non-negative integer and chunk a string"}, status=400)
        if len(chunk) > livelog.POST_MAX * 2:
            logger.warning("backup log chunk rejected (413 too large): %s id=%s", type(obj).__name__, obj.pk)
            livelog.touch(type(obj), obj.pk)
            return Response({"detail": "chunk is larger than 64 KB"}, status=413)
        try:
            end = livelog.append(type(obj), obj.pk, offset, chunk)
        except livelog.OffsetGap as e:
            logger.warning("backup log chunk rejected (409 offset %s ahead of %s): %s id=%s", offset, e.have, type(obj).__name__, obj.pk)
            livelog.touch(type(obj), obj.pk)
            return Response({"detail": f"offset {offset} is too far ahead of the stored log; resume at {e.have}", "offset": e.have}, status=409)
        except Exception:   # noqa: BLE001 - never a 500 for the runner: tell it where to resume
            logger.exception("backup log chunk failed unexpectedly: %s id=%s", type(obj).__name__, obj.pk)
            livelog.touch(type(obj), obj.pk)
            try:
                have = livelog.sent_end(type(obj).objects.get(pk=obj.pk))
            except Exception:   # noqa: BLE001
                have = 0
            return Response({"detail": "the log chunk could not be stored; resume at the given offset", "offset": have}, status=409)
        if end is None:
            return Response({"offset": livelog.sent_end(obj), "closed": True})
        return Response({"offset": end, "closed": False})


class AgentCancel(APIView):
    """The runner polls this every 15 s; true once an operator pressed Stop on the run."""
    authentication_classes = []
    permission_classes = [AllowAny]

    def get(self, request):
        run = _obj_for_token(request)
        if run is None or run.status not in ("dispatched", "running"):
            return Response({"detail": "invalid or expired token"}, status=403)
        if isinstance(run, BackupRun):
            try:   # one UPDATE by pk: no row lock held, never fails the poll
                BackupRun.objects.filter(pk=run.pk).update(last_heartbeat=timezone.now())
            except Exception:   # noqa: BLE001
                logging.getLogger(__name__).warning("heartbeat write failed for run %s", run.pk, exc_info=True)
        cancel = bool(getattr(run, "cancel_requested", False))
        return Response({"cancel": cancel, "by": (getattr(run, "cancel_reason", "") or "") if cancel else ""})

    post = get   # a runner may POST its poll (same answer)


class CancelRun(APIView):
    permission_classes = [IsAuthenticated, BackupPerms]

    def post(self, request, pk):
        run = get_object_or_404(_scoped_runs(request), pk=pk)
        if run.status in ("ok", "warn", "error", "cancelled"):
            return Response({"detail": f"This run is already {run.status}."}, status=409)
        if run.status == "pending":
            logic.finish(run, "cancelled", "cancelled by an operator before it started")
            code = 200
        else:
            run.cancel_requested = True
            run.cancel_reason = (getattr(request.user, "username", "") or "an operator")[:200]
            run.message = "stop requested; waiting for the agent to stop restic"
            run.save(update_fields=["cancel_requested", "cancel_reason", "message"])
            code = 202
        run.refresh_from_db()
        return Response(BackupRunSerializer(run).data, status=code)


def _offset(request) -> int:
    try:
        return max(0, int(request.query_params.get("offset", 0)))
    except (TypeError, ValueError):
        return 0


class GetRunLog(APIView):
    permission_classes = [IsAuthenticated, BackupPerms]

    def get(self, request, pk):
        run = get_object_or_404(_scoped_runs(request), pk=pk)
        from . import report
        from .logic import run_timeout_minutes

        tm = run_timeout_minutes(run.policy)   # None = no limit
        if "offset" in request.query_params:
            out = livelog.poll_payload(run, _offset(request))
            out["summary"] = report.run_summary(run)
            out["timeout_minutes"] = tm
            out["progress"] = BackupRunSerializer(run).data
            return Response(out)
        return Response({"id": run.id, "log": run.log, "message": run.message, "status": run.status,
                         "summary": report.run_summary(run), "timeout_minutes": tm})


class GetRunLogStream(APIView):
    """Server-sent events: log chunks, progress, keepalives, done. See backup/stream.py."""
    permission_classes = [IsAuthenticated, BackupPerms]

    def get(self, request, pk):
        run = get_object_or_404(_scoped_runs(request), pk=pk)
        uid = request.user.pk
        if stream.open_streams(uid) >= stream.MAX_STREAMS_PER_USER:
            return Response({"detail": "too many live logs are open; close one and retry"}, status=429)
        resp = StreamingHttpResponse(stream.event_stream(run.pk, _offset(request), user_id=uid),
                                     content_type="text/event-stream")
        resp["Cache-Control"] = "no-cache, no-transform"
        resp["X-Accel-Buffering"] = "no"   # nginx: do not buffer the stream
        return resp


# --------------------------------------------------------------------------- browse a repository (runs on the agent)

def _scoped_backends(request):
    qs = StorageBackend.objects.select_related("client").filter(
        Q(client__in=_allowed_clients(request)) | Q(client__isnull=True)
    )
    return qs


def _clean_browse_path(value) -> str:
    if value in (None, ""):
        return "/"
    if not isinstance(value, str) or not value.startswith("/") or logic._CTRL.search(value) \
            or ".." in value.split("/") or len(value) > 4096:
        raise ValidationError({"path": "must be an absolute snapshot path (no '..', no control characters)"})
    value = re.sub(r"/+", "/", value)
    return value.rstrip("/") or "/"


def _browse_payload(br: BrowseRequest, request) -> dict:
    offset = max(0, _qint(request, "offset", 0))
    limit = max(1, min(_qint(request, "limit", 500), 1000))
    key = "entries" if br.op in ("ls", "ils") else "snapshots"
    rows = (br.result or {}).get(key, [])
    return {
        "image_session": br.image_session_id,
        "id": br.id,
        "status": br.status,
        "op": br.op,
        "backend": br.backend_id,
        "agent_id": br.agent_id,
        "snapshot_id": br.snapshot_id,
        "path": br.path,
        "truncated": br.truncated,
        "total": len(rows),
        "offset": offset,
        "limit": limit,
        key: rows[offset:offset + limit],
        "error": (br.result or {}).get("error", "") if br.status == "error" else "",
        "finished_at": br.finished_at,
    }


WINIMG_REFUSAL = "This host is backed up by the winimg engine: its images are not restic snapshots and cannot be browsed or restored here."


def _is_winimg_host(agent) -> bool:
    last = BackupRun.objects.filter(agent_id=agent.agent_id).select_related("policy").order_by("-id").first()
    return last is not None and last.policy is not None and logic.is_winimg(last.policy)


def _winimg_refusal(backend, agent):
    """400 when the host's latest run is a winimg run and it has no restic repository on this location, else None."""
    last = BackupRun.objects.filter(agent_id=agent.agent_id).select_related("policy").order_by("-id").first()
    if last is not None and last.policy is not None and logic.is_winimg(last.policy) \
            and logic.existing_repo_key(backend, agent.agent_id) is None:
        return Response({"detail": WINIMG_REFUSAL}, status=400)
    return None


class BrowseStorage(APIView):
    """POST /backup/storage/<pk>/browse/ {agent_id, op: snapshots|ls, snapshot_id, path}

    200 with the cached answer, or 202 {"id"} after queuing a read-only restic call on the agent
    (poll GET /backup/browse/<id>/). 409 when the agent is offline and nothing is cached.
    """

    permission_classes = [IsAuthenticated, BackupBrowsePerms]

    def post(self, request, pk):
        backend = get_object_or_404(_scoped_backends(request), pk=pk)
        agent_id = request.data.get("agent_id")
        op = request.data.get("op")
        if not isinstance(agent_id, str) or not agent_id:
            raise ValidationError({"agent_id": "is required"})
        if op not in ("snapshots", "ls", "ils"):
            raise ValidationError({"op": "must be snapshots, ls or ils"})
        agent = get_object_or_404(_scoped_agents(request), agent_id=agent_id)
        if not _has_perm_on_agent(request.user, agent.agent_id):
            return Response({"detail": "No access to this agent."}, status=403)
        if backend.client_id and backend.client_id != agent.site.client_id:
            return Response({"detail": "This location belongs to another client."}, status=400)
        snapshot_id, path = "", ""
        if op == "ls":
            snapshot_id = request.data.get("snapshot_id")
            if not isinstance(snapshot_id, str) or not logic.HEX64.match(snapshot_id):
                raise ValidationError({"snapshot_id": "must be the full 64-character snapshot id"})
            path = _clean_browse_path(request.data.get("path"))
        if op in ("snapshots", "ils") and _is_winimg_host(agent) and logic.existing_repo_key(backend, agent.agent_id) is None:
            return self._winimg(request, backend, agent, op)
        refused = _winimg_refusal(backend, agent)
        if refused is not None:
            return refused
        if logic.existing_repo_key(backend, agent.agent_id) is None:
            return Response({"detail": "This host has no repository on this location."}, status=404)
        if op == "ils":
            return self._ils(request, backend, agent)
        cached = logic.find_cached_browse(backend.id, agent.agent_id, op, snapshot_id, path)
        if cached is not None:
            return Response(_browse_payload(cached, request), status=200)
        open_req = BrowseRequest.objects.filter(
            backend=backend, agent_id=agent.agent_id, op=op, snapshot_id=snapshot_id, path=path,
            status__in=["pending", "dispatched"],
            created_time__gt=timezone.now() - timedelta(minutes=logic.PENDING_BROWSE_MINUTES),
        ).first()
        if open_req is not None:
            return Response({"id": open_req.id, "status": open_req.status}, status=202)
        from tacticalrmm.constants import AGENT_STATUS_ONLINE

        if agent.status != AGENT_STATUS_ONLINE:
            return Response({"detail": "The agent is offline; browsing needs it online."}, status=409)
        br = BrowseRequest.objects.create(
            backend=backend, agent_id=agent.agent_id, op=op, snapshot_id=snapshot_id, path=path,
            requested_by=request.user.username,
        )
        logic.dispatch_read(br, agent)
        br.refresh_from_db()
        if br.status == "error":
            return Response({"detail": (br.result or {}).get("error", "could not dispatch")}, status=400)
        if br.status == "pending":   # went offline between the check and the send
            logic.finish_browse(br, "expired", "agent offline")
            return Response({"detail": "The agent is offline; browsing needs it online."}, status=409)
        return Response({"id": br.id, "status": br.status}, status=202)


    def _winimg(self, request, backend, agent, op):
        """Browse of a winimg (block image) host, served by the mounter service. 'snapshots' lists the manifests that
        can be mounted ('latest'); 'ils' {snapshot_id: manifest, path} lists one folder of the mounted image."""
        if not winimgmounter.configured():
            return Response({"detail": "The winimg image mounter is not configured on this server."}, status=409)
        if op == "snapshots":
            br = BrowseRequest.objects.create(
                backend=backend, agent_id=agent.agent_id, op="snapshots", requested_by=request.user.username,
            )
            logic.finish_browse(br, "done", result={"snapshots": [
                {"id": "latest", "time": "", "tags": ["image", "winimg"], "paths": [], "hostname": agent.hostname}]})
            return Response(_browse_payload(br, request), status=200)
        manifest = request.data.get("snapshot_id")
        if not isinstance(manifest, str) or not re.fullmatch(r"[A-Za-z0-9._/=-]{1,64}", manifest) or ".." in manifest:
            raise ValidationError({"snapshot_id": "must be 'latest' or a manifest key (up to 64 characters)"})
        try:
            inner = imagebrowse.clean_inner_path(request.data.get("path"))
        except imagebrowse.ImageBrowseError as e:
            return Response({"detail": str(e)}, status=400)
        session = imagebrowse.find_active_session(backend.id, agent.agent_id, manifest, manifest)
        if session is None:
            session = imagebrowse.new_session(
                backend=backend, source_agent_id=agent.agent_id, snapshot_id=manifest, image_path=manifest,   # a winimg session keeps the manifest in both
                host=None, user=request.user.username, engine="winimg",
            )
            imagebrowse.dispatch_session(session)
            session.refresh_from_db()
            if session.status == "error":
                return Response({"detail": session.error or "could not mount the image"},
                                status=409 if "busy" in (session.error or "") else 400)
        imagebrowse.touch(session)
        try:
            raw = winimgmounter.list_dir(session.mounter_session_id, inner.lstrip("/"))
        except winimgmounter.MounterError as e:
            if e.unknown_session:
                imagebrowse.finish_session(session, "expired", "the mounter no longer has this session")
            return Response({"detail": str(e)}, status=409 if e.unknown_session else 400)
        base = "" if inner == "/" else inner
        entries = [
            {"name": str(e.get("name"))[:1024], "path": f"{base}/{e.get('name')}"[:4096],
             "type": "dir" if e.get("type") == "dir" else "file",
             "size": e["size"] if isinstance(e.get("size"), int) and e["size"] >= 0 else 0,
             "mtime": str(e.get("mtime") or "")[:40]}
            for e in raw if isinstance(e.get("name"), str) and e["name"]
        ]
        result, truncated = logic.clean_listing("ls", entries, skip_path="")
        br = BrowseRequest.objects.create(
            backend=backend, agent_id=agent.agent_id, op="ils", snapshot_id=manifest, path=inner,
            image_session=session, requested_by=request.user.username,
        )
        logic.finish_browse(br, "done", result=result, truncated=truncated)
        return Response({**_browse_payload(br, request), "image_session": _session_payload(session)}, status=200)

    def _ils(self, request, backend, agent):
        """op 'ils' {snapshot_id, image_path, path}: one folder level INSIDE a disk image. Answered by the image
        session on a Proxmox host (never by the source agent, never by Django). Starts the session when there is none."""
        d = request.data
        snapshot_id = d.get("snapshot_id")
        if not isinstance(snapshot_id, str) or not logic.HEX64.match(snapshot_id):
            raise ValidationError({"snapshot_id": "must be the full 64-character snapshot id"})
        image_path = _clean_browse_path(d.get("image_path"))
        if image_path == "/":
            raise ValidationError({"image_path": "is required"})
        try:
            inner = imagebrowse.clean_inner_path(d.get("path"))
            snaps = logic.find_cached_browse(backend.id, agent.agent_id, "snapshots")
            listed = []
            for br in BrowseRequest.objects.filter(
                backend=backend, agent_id=agent.agent_id, op="ls", snapshot_id=snapshot_id, status="done",
                finished_at__gt=timezone.now() - timedelta(days=BrowseRequest.CACHE_DAYS),
            ).only("result"):
                listed.extend((br.result or {}).get("entries", []))
            imagebrowse.validate_image_request(snaps.result if snaps else None, listed, snapshot_id, image_path)
        except imagebrowse.ImageBrowseError as e:
            return Response({"detail": str(e)}, status=400)
        cached = imagebrowse.find_cached_ils(backend.id, agent.agent_id, snapshot_id, image_path, inner)
        if cached is not None:
            return Response(_browse_payload(cached, request), status=200)
        session = imagebrowse.find_active_session(backend.id, agent.agent_id, snapshot_id, image_path)
        if session is None:
            host = imagebrowse.pick_host(d.get("host") if isinstance(d.get("host"), int) else None)
            if host is None:
                return Response(
                    {"detail": "No Proxmox host is available to open the image (its agent is offline, or no host is "
                               "configured under restore validation)."}, status=409)
            session = imagebrowse.new_session(
                backend=backend, source_agent_id=agent.agent_id, snapshot_id=snapshot_id, image_path=image_path,
                host=host, user=request.user.username,
            )
            imagebrowse.dispatch_session(session)
            session.refresh_from_db()
            if session.status == "error":
                return Response({"detail": session.error or "could not start the image session"}, status=400)
        imagebrowse.touch(session)
        br = BrowseRequest.objects.filter(
            image_session=session, op="ils", path=inner, status__in=["pending", "dispatched"]
        ).first()
        if br is None:
            br = BrowseRequest.objects.create(
                backend=backend, agent_id=agent.agent_id, op="ils", snapshot_id=snapshot_id, path=inner,
                image_session=session, requested_by=request.user.username,
            )
        return Response(
            {"id": br.id, "status": br.status, "image_session": _session_payload(session)}, status=202
        )


class GetBrowseHosts(APIView):
    """GET /backup/storage/<pk>/hosts/ — only agents that really have a backup in this location.

    A host qualifies with a BackupRepoKey row for the location AND at least one ok/warn
    BackupRun there with a snapshot id. Database only, no agent round trip.
    """

    permission_classes = [IsAuthenticated, BackupBrowsePerms]

    def get(self, request, pk):
        backend = get_object_or_404(_scoped_backends(request), pk=pk)
        keyed = set(BackupRepoKey.objects.filter(backend=backend).values_list("agent_id", flat=True))
        good = {}
        runs = (
            BackupRun.objects.filter(backend=backend, agent_id__in=keyed, status__in=["ok", "warn"])
            .exclude(snapshot_id="")
            .order_by("-finished_at", "-id")
            .only("agent_id", "snapshot_id", "finished_at", "created_time")
        )
        for r in runs:
            when = r.finished_at or r.created_time
            g = good.get(r.agent_id)
            if g is None:
                good[r.agent_id] = {"at": when, "snap": r.snapshot_id, "n": 1}
            else:
                g["n"] += 1
                if when and (g["at"] is None or when > g["at"]):
                    g["at"], g["snap"] = when, r.snapshot_id
        rows = []
        for a in _scoped_agents(request).filter(agent_id__in=list(good)):
            if not _has_perm_on_agent(request.user, a.agent_id):
                continue
            g = good[a.agent_id]
            rows.append(
                {
                    "agent_id": a.agent_id,
                    "host": a.hostname,
                    "os": a.plat,
                    "client_name": a.site.client.name,
                    "site_name": a.site.name,
                    "agent_status": a.status,
                    "last_good_at": g["at"],
                    "last_snapshot_id": g["snap"],
                    "good_runs": g["n"],
                }
            )
        rows.sort(key=lambda r: (r["client_name"].lower(), r["host"].lower()))
        return Response(rows)


def _scoped_browse(request, pk):
    br = get_object_or_404(BrowseRequest.objects.select_related("backend"), pk=pk)
    if not _scoped_agents(request).filter(agent_id=br.agent_id).exists():
        raise Http404
    if br.backend_id and not _scoped_backends(request).filter(pk=br.backend_id).exists():
        raise Http404
    return br


class GetBrowse(APIView):
    """GET /backup/browse/<id>/?offset=&limit= — status and a page of the result."""

    permission_classes = [IsAuthenticated, BackupBrowsePerms]

    def get(self, request, pk):
        return Response(_browse_payload(_scoped_browse(request, pk), request))


# --------------------------------------------------------------------------- removable / network media scan

def _media_payload(scan: MediaScan) -> dict:
    return {
        "id": scan.id,
        "host": scan.host_id,
        "agent_id": scan.host.agent_id,
        "status": scan.status,
        "results": scan.results or [],
        "error": scan.error,
        "requested_by": scan.requested_by,
        "created": scan.created,
        "scanned_at": scan.updated if scan.status == "done" else None,
    }


def _media_agent(request, host):
    """The host of a scan request: the agent_id text or the numeric id; only agents this user may see."""
    qs = _scoped_agents(request).select_related("site")
    if isinstance(host, int) and not isinstance(host, bool) or (isinstance(host, str) and host.isdigit()):
        agent = qs.filter(pk=int(host)).first()
    elif isinstance(host, str) and host:
        agent = qs.filter(agent_id=host).first()
    else:
        raise ValidationError({"host": "is required"})
    if agent is None:
        raise Http404
    if not _has_perm_on_agent(request.user, agent.agent_id):
        raise Http404
    return agent


class MediaScans(APIView):
    """POST /backup/media/scan/ {host} -> 202 {id, status}; GET /backup/media/?host=<id> -> recent scans (newest first,
    the newest finished one is `latest`, the cache the form shows with its time)."""

    permission_classes = [IsAuthenticated, BackupPerms]

    def post(self, request):
        agent = _media_agent(request, request.data.get("host"))
        if not logic.agent_os(agent):
            return Response({"detail": "Only Windows and Linux hosts can be scanned."}, status=400)
        logic.expire_media_scans(agent)
        open_scan = MediaScan.objects.filter(
            host=agent, status="dispatched", created__gt=timezone.now() - timedelta(minutes=2)
        ).first()
        if open_scan is not None:
            return Response({"id": open_scan.id, "status": open_scan.status}, status=202)
        from tacticalrmm.constants import AGENT_STATUS_ONLINE

        if agent.status != AGENT_STATUS_ONLINE:
            return Response({"detail": "The agent is offline; scanning needs it online."}, status=409)
        scan = MediaScan.objects.create(host=agent, requested_by=request.user.username)
        logic.dispatch_media_scan(scan, agent)
        scan.refresh_from_db()
        if scan.status in ("error", "expired"):
            return Response({"detail": scan.error or "could not dispatch"}, status=409 if scan.status == "expired" else 400)
        return Response({"id": scan.id, "status": scan.status}, status=202)

    def get(self, request):
        agent = _media_agent(request, request.query_params.get("host"))
        logic.expire_media_scans(agent)
        scans = list(MediaScan.objects.select_related("host").filter(host=agent)[:10])
        latest = next((x for x in scans if x.status == "done"), None)
        return Response({
            "host": agent.id,
            "agent_id": agent.agent_id,
            "latest": _media_payload(latest) if latest else None,
            "scans": [_media_payload(x) for x in scans],
        })


class GetMediaScan(APIView):
    """GET /backup/media/<id>/ — status and results of one scan."""

    permission_classes = [IsAuthenticated, BackupPerms]

    def get(self, request, pk):
        scan = get_object_or_404(MediaScan.objects.select_related("host"), pk=pk)
        if not _scoped_agents(request).filter(pk=scan.host_id).exists():
            raise Http404
        logic.expire_media_scans(scan.host)
        scan.refresh_from_db()
        return Response(_media_payload(scan))


# --------------------------------------------------------------------------- image sessions (browse inside an image)

def _session_payload(s: ImageSession) -> dict:
    return {
        "id": s.id,
        "status": s.status,
        "snapshot_id": s.snapshot_id,
        "image_path": s.image_path,
        "host": s.exec_host.name if s.exec_host else ("winimg mounter" if s.engine == "winimg" else ""),
        "engine": s.engine,
        "parts": s.parts or [],
        "error": s.error if s.status in ("error", "cancelled", "expired") else "",
        "scratch_bytes": s.scratch_bytes,
        "seconds_left": imagebrowse.seconds_left(s),
        "expires_at": s.expires_at,
        "last_used_at": s.last_used_at,
        "created_time": s.created_time,
        "idle_minutes": ImageSession.IDLE_MINUTES,
        "hard_cap_hours": ImageSession.HARD_CAP_HOURS,
        "ntfs_note": imagebrowse.NTFS_NOTE,
    }


def _scoped_session(request, pk):
    s = get_object_or_404(ImageSession.objects.select_related("backend", "exec_host"), pk=pk)
    if not _scoped_agents(request).filter(agent_id=s.source_agent_id).exists():
        raise Http404
    if s.backend_id and not _scoped_backends(request).filter(pk=s.backend_id).exists():
        raise Http404
    return s


class GetImageSession(APIView):
    """GET image-sessions/<id>/ — state of a session: dumping / mounting / ready (time left) / ended."""

    permission_classes = [IsAuthenticated, BackupBrowsePerms]

    def get(self, request, pk):
        s = _scoped_session(request, pk)
        imagebrowse.end_reason(s)   # applies the idle / hard-cap rules even when the scheduler is slow
        s.refresh_from_db()
        return Response(_session_payload(s))


class ImageSessionKeepAlive(APIView):
    permission_classes = [IsAuthenticated, BackupBrowsePerms]

    def post(self, request, pk):
        s = _scoped_session(request, pk)
        if s.status in ImageSession.ACTIVE and not imagebrowse.end_reason(s):
            imagebrowse.touch(s)
        s.refresh_from_db()
        return Response(_session_payload(s))


class CancelImageSession(APIView):
    permission_classes = [IsAuthenticated, BackupBrowsePerms]

    def post(self, request, pk):
        s = _scoped_session(request, pk)
        if not imagebrowse.cancel_session(s):
            return Response({"detail": f"This session is already {s.status}."}, status=409)
        s.refresh_from_db()
        return Response(_session_payload(s), status=202)


def _image_session_for_token(request):
    token = _token(request)
    if not token:
        return None
    return (
        ImageSession.objects.select_related("backend", "exec_host")
        .filter(token=token, token_expires__gt=timezone.now())
        .first()
    )


class AgentImageJob(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]

    def get(self, request):
        s = _image_session_for_token(request)
        if s is None or s.status not in ImageSession.ACTIVE:
            return Response({"detail": "invalid or expired token"}, status=403)
        doc = imagebrowse.job_doc(s)
        if doc is None:
            imagebrowse.finish_session(s, "error", "host, location or repository no longer exists")
            return Response({"detail": "gone"}, status=410)
        if request.query_params.get("as") == "env":
            return HttpResponse(_env_doc(doc), content_type="text/plain")
        return Response(doc)


class AgentImageCancel(APIView):
    """The runner's cancel poller (runs during the dump too): {"cancel": true} = clean up and exit."""

    authentication_classes = []
    permission_classes = [AllowAny]

    def get(self, request):
        s = _image_session_for_token(request)
        if s is None:
            return Response({"detail": "invalid or expired token"}, status=403)
        return Response({"cancel": bool(imagebrowse.end_reason(s))})


class AgentImagePoll(APIView):
    """The serving loop: end?, folder requests, extract requests, extract snapshots to forget."""

    authentication_classes = []
    permission_classes = [AllowAny]

    def get(self, request):
        s = _image_session_for_token(request)
        if s is None:
            return Response({"detail": "invalid or expired token"}, status=403)
        return Response(imagebrowse.poll_doc(s))


class AgentImageReport(APIView):
    """phase: status | ready | listing | extract | forgot | done. The runner reports observations only."""

    authentication_classes = []
    permission_classes = [AllowAny]

    @staticmethod
    def _bytes(v):
        return v if isinstance(v, int) and not isinstance(v, bool) and 0 <= v < 2**62 else None

    def post(self, request):
        s = _image_session_for_token(request)
        if s is None:
            return Response({"detail": "invalid or expired token"}, status=403)
        d = request.data if isinstance(request.data, dict) else {}
        phase = d.get("phase")
        if phase == "done":
            return self._done(s, d)
        if s.status not in ImageSession.ACTIVE:
            return Response({"detail": "this session is closed"}, status=403)
        if phase == "status":
            if s.status in ("pending", "dispatched", "mounting"):
                s.status = "mounting"
            b = self._bytes(d.get("scratch_bytes"))
            if b is not None:
                s.scratch_bytes = b
            s.save(update_fields=["status", "scratch_bytes"])
            return Response("ok")
        if phase == "ready":
            s.parts = imagebrowse.clean_parts(d.get("parts"))
            b = self._bytes(d.get("scratch_bytes"))
            if b is not None:
                s.scratch_bytes = b
            s.mount_point = str(d.get("mount_point") or "")[:255]
            if d.get("ok") is True:
                s.status = "ready"
                s.save(update_fields=["status", "parts", "scratch_bytes", "mount_point"])
                imagebrowse.touch(s)
            else:
                s.save(update_fields=["parts", "scratch_bytes", "mount_point"])
            return Response("ok")
        if phase == "listing":
            br = BrowseRequest.objects.filter(pk=d.get("id") if isinstance(d.get("id"), int) else 0,
                                              image_session=s, status="dispatched").first()
            if br is None:
                return Response({"detail": "unknown request"}, status=404)
            if d.get("ok") is True:
                result, truncated = logic.clean_listing("ls", d.get("entries"), skip_path="")
                logic.finish_browse(br, "done", result=result, truncated=truncated)
            else:
                logic.finish_browse(br, "error", imagebrowse.scrub(str(d.get("error") or "listing failed")[:500], s))
            imagebrowse.touch(s)
            return Response("ok")
        if phase in ("extract", "forgot"):
            job = RestoreJob.objects.select_related("backend").filter(
                pk=d.get("restore_id") if isinstance(d.get("restore_id"), int) else 0, image_session=s,
                kind="imagefiles",
            ).first()
            if job is None:
                return Response({"detail": "unknown restore"}, status=404)
            if phase == "forgot":
                job.extract_forgotten = True
                job.save(update_fields=["extract_forgotten"])
                return Response("ok")
            return self._extract(s, job, d)
        return Response({"detail": "unknown phase"}, status=400)

    @staticmethod
    def _extract(s, job, d):
        if d.get("ok") is not True:
            if job.status == "extracting":
                logic.finish_restore(job, "error", "copying the files out of the image failed: "
                                     + imagebrowse.scrub(str(d.get("error") or "")[:500], s))
            return Response("ok")
        sid = d.get("snapshot_id")
        if not isinstance(sid, str) or not logic.HEX64.match(sid):
            return Response({"detail": "bad snapshot id"}, status=400)
        job.extract_snapshot_id = sid
        if job.status != "extracting":   # cancelled meanwhile: only record it so it is forgotten
            job.save(update_fields=["extract_snapshot_id"])
            return Response("ok")
        job.status = "pending"
        job.message = "files copied out of the image; waiting for the target agent"
        job.save(update_fields=["extract_snapshot_id", "status", "message"])
        agent = Agent.objects.select_related("site", "site__client").filter(agent_id=job.agent_id).first()
        if agent is not None:
            logic.dispatch_read(job, agent)   # offline: the scheduler sends it when the agent is back
        return Response("ok")

    @staticmethod
    def _done(s, d):
        status = d.get("status")
        message = imagebrowse.scrub(str(d.get("message") or "")[:1500], s)
        if s.status in ImageSession.ACTIVE:
            if status == "error":
                tail = imagebrowse.scrub(str(d.get("log") or "")[-3000:], s)
                imagebrowse.finish_session(s, "error", f"{message}\n{tail}".strip())
            elif status == "cancelled":
                imagebrowse.finish_session(s, "cancelled", message or "cancelled")
            else:
                imagebrowse.finish_session(s, "expired", message or "session ended")
        elif s.status == "error" and not s.error:
            s.error = message
        s.token = None
        s.save(update_fields=["token", "error"])
        return Response("ok")


# --------------------------------------------------------------------------- restores

def _scoped_restores(request):
    qs = RestoreJob.objects.select_related("client", "site", "backend", "image_session").filter(
        client__in=_allowed_clients(request)
    )
    qs = _scope_filter(qs, request)
    if request.query_params.get("agent_id"):
        qs = qs.filter(agent_id=request.query_params["agent_id"])
    status = request.query_params.get("status")
    if status == "running":
        qs = qs.filter(status__in=["dispatched", "running"])
    elif status:
        qs = qs.filter(status=status)
    if request.query_params.get("kind") in ("files", "image", "imagefiles", "server", "systemstate"):
        qs = qs.filter(kind=request.query_params["kind"])
    if request.query_params.get("target_kind") in ("agent-original", "agent-other", "proxmox", "aws"):
        qs = qs.filter(target_kind=request.query_params["target_kind"])
    return qs


class GetAddRestores(APIView):
    """GET restores/ (read) — POST restores/ {backend, agent_id, snapshot_id, kind, paths, target_path,
    overwrite, confirm} (can_manage_sites, like every other write in this module)."""

    permission_classes = [IsAuthenticated, BackupPerms]

    def get(self, request):
        limit = max(1, min(_qint(request, "limit", 200), 1000))
        return Response(RestoreJobSerializer(_scoped_restores(request)[:limit], many=True).data)

    def _post_imagefiles(self, request, backend, agent):
        d = request.data
        try:
            sid = int(d.get("image_session"))
        except (TypeError, ValueError):
            raise ValidationError({"image_session": "must be an image session id"})
        session = _scoped_session(request, sid)
        source = Agent.objects.select_related("site").filter(agent_id=session.source_agent_id).first()
        if source is None or source.site.client_id != agent.site.client_id:
            return Response({"detail": "Files can only be restored to a host of the same client as the image."}, status=400)
        if backend.provider == "nfs" and logic.agent_os(agent) == "windows":
            return Response({"detail": "NFS locations are Linux-only."}, status=400)
        listed = imagebrowse.cached_listed_inner_paths(
            session, backend.id, session.source_agent_id, session.snapshot_id, session.image_path
        )
        try:
            clean = imagebrowse.validate_imagefiles_restore(
                session=session, backend=backend, image_path=d.get("image_path"), paths=d.get("paths"),
                target_path=d.get("target_path"), overwrite=d.get("overwrite", False), hostname=agent.hostname,
                os_=logic.agent_os(agent), listed_paths=listed,
            )
        except logic.RestoreValidationError as e:
            return Response({"detail": str(e)}, status=400)
        target_key = None
        if session.engine == "winimg":
            # the winimg host has no repository: the extract snapshot goes into the TARGET agent's repository
            target_key = logic.existing_repo_key(backend, agent.agent_id)
            if target_key is None:
                return Response({"detail": "This host has no repository on this location."}, status=404)
            if imagebrowse.winimg_repo_url(backend, target_key) is None:
                return Response({"detail": "Restoring from a winimg image needs an S3 backup location."}, status=400)
        with transaction.atomic():
            job = logic.new_restore(
                backend=backend, agent=agent, snapshot_id=session.snapshot_id,
                snapshot_time=None if session.engine == "winimg" else logic.cached_snapshot_time(backend.id, session.source_agent_id, session.snapshot_id),
                user=request.user.username, image_session=session, **clean,
            )
            logic.audit_restore(job, request.user.username)
        imagebrowse.touch(session)
        if target_key is not None:
            try:
                snap = imagebrowse.winimg_extract(job, target_key)
            except winimgmounter.MounterError as e:
                logic.finish_restore(job, "error", "copying the files out of the image failed: " + str(e)[:500])
            else:
                job.extract_snapshot_id = snap
                job.status = "pending"
                job.message = "files copied out of the image; waiting for the target agent"
                job.save(update_fields=["extract_snapshot_id", "status", "message"])
                logic.dispatch_read(job, agent)   # offline: the scheduler sends it when the agent is back
            job.refresh_from_db()
        return Response(RestoreJobSerializer(job).data, status=201)

    def _post_systemstate(self, request, backend, agent):
        """kind 'systemstate': {backend, agent_id (whose repository), kind, systemstate_snapshot_id (default: the newest
        systemstate snapshot), target_agent_id (default: the same agent), confirm (target host name),
        acknowledge_systemstate: true, authoritative_sysvol}. Windows only; runs wbadmin on the target."""
        d = request.data
        target = agent
        tid = d.get("target_agent_id")
        if tid not in (None, "", agent.agent_id):
            target = Agent.objects.select_related("site", "site__client").filter(agent_id=tid).first() if isinstance(tid, str) else None
            if target is None or not _scoped_agents(request).filter(agent_id=tid).exists() or not _has_perm_on_agent(request.user, target.agent_id):
                return Response({"detail": "No access to the target agent."}, status=403)
            if target.site.client_id != agent.site.client_id:
                return Response({"detail": "The target agent belongs to another client."}, status=400)
        if logic.agent_os(target) != "windows" or logic.agent_os(agent) != "windows":
            return Response({"detail": "A system state restore is Windows-only; the target agent is not a Windows host."}, status=400)
        if logic.existing_repo_key(backend, agent.agent_id) is None:
            return Response({"detail": "This host has no repository on this location."}, status=404)
        if backend.provider == "nfs":
            return Response({"detail": "NFS locations are Linux-only."}, status=400)
        sid = d.get("systemstate_snapshot_id") or None
        snap_time = None
        if sid is None:
            sid, t = logic.newest_systemstate_snapshot(backend.id, agent.agent_id)
            if sid is None:
                return Response(
                    {"detail": "No system state snapshot is known for this host on this location. Open its snapshots first, or back it up with Include system state."},
                    status=400,
                )
            from django.utils.dateparse import parse_datetime

            snap_time = parse_datetime(t or "")
        elif isinstance(sid, str) and logic.HEX64.match(sid):
            if not logic.snapshot_has_tag(backend.id, agent.agent_id, sid, "systemstate"):
                return Response({"detail": "That snapshot is not tagged systemstate (or its listing is not cached: open the snapshots first)."}, status=400)
            snap_time = logic.cached_snapshot_time(backend.id, agent.agent_id, sid)
        try:
            clean = logic.validate_systemstate_restore(
                snapshot_id=sid, confirm=d.get("confirm"), acknowledge=d.get("acknowledge_systemstate"),
                hostname=target.hostname, target_os=logic.agent_os(target), source_os=logic.agent_os(agent),
                authoritative=d.get("authoritative_sysvol", False),
            )
        except logic.RestoreValidationError as e:
            return Response({"detail": str(e)}, status=400)
        if not logic.dispatch_allowed(target.agent_id):
            return Response({"detail": "The target agent is not on this server's backup allowlist."}, status=400)
        extra = {
            "authoritative_sysvol": clean.pop("authoritative_sysvol"),
            "target_agent_id": target.agent_id if target.agent_id != agent.agent_id else "",
        }
        with transaction.atomic():
            job = logic.new_restore(
                backend=backend, agent=agent, snapshot_id=sid, snapshot_time=snap_time,
                user=request.user.username, **clean, **extra,
            )
            logic.audit_restore(job, request.user.username)
        logic.dispatch_read(job, target)   # offline: the scheduler sends it when the agent is back
        job.refresh_from_db()
        return Response(RestoreJobSerializer(job).data, status=201)

    def _post_server(self, request, backend, agent):
        """kind 'server': {backend, agent_id, snapshot_id, kind: 'server', confirm, target: {kind, ...}}."""
        d = request.data
        t = d.get("target")
        if not isinstance(t, dict):
            raise ValidationError({"target": "is required"})
        os_ = logic.agent_os(agent)
        if logic.existing_repo_key(backend, agent.agent_id) is None:
            return Response({"detail": "This host has no repository on this location."}, status=404)
        sid = d.get("snapshot_id")
        if not isinstance(sid, str) or not logic.HEX64.match(sid):
            raise ValidationError({"snapshot_id": "must be the full 64-character snapshot id"})
        run = serverrestore.run_for_snapshot(backend, agent.agent_id, sid)
        source = SimpleNamespace(agent_id=agent.agent_id, hostname=agent.hostname, os=os_, client_id=agent.site.client_id)
        target_agent = host = rule = account = None
        taken = set()

        def pk(name):
            v = t.get(name)
            if v in (None, ""):
                return None
            try:
                return int(v)
            except (TypeError, ValueError):
                raise ValidationError({"target": {name: "must be an id"}})

        if t.get("kind") == "agent-other":
            aid = t.get("agent_id")
            ta = Agent.objects.select_related("site", "site__client").filter(agent_id=aid).first() if isinstance(aid, str) else None
            if ta is not None:
                if not _scoped_agents(request).filter(agent_id=aid).exists() or not _has_perm_on_agent(request.user, ta.agent_id):
                    return Response({"detail": "No access to the target agent."}, status=403)
                if not logic.dispatch_allowed(ta.agent_id):
                    return Response({"detail": "The target agent is not on this server's backup allowlist."}, status=400)
                if backend.provider == "nfs" and logic.agent_os(ta) == "windows":
                    return Response({"detail": "NFS locations are Linux-only."}, status=400)
                target_agent = SimpleNamespace(agent_id=ta.agent_id, hostname=ta.hostname, os=logic.agent_os(ta), client_id=ta.site.client_id)
        elif t.get("kind") == "proxmox":
            if pk("validation_host"):
                host = ValidationHost.objects.filter(pk=pk("validation_host")).first()
            if pk("isolation_rule"):
                rule = _scoped_isolation_rules(request).filter(pk=pk("isolation_rule")).first()
            if host is not None:
                taken = set(RestoreTarget.objects.filter(validation_host=host, kind="proxmox").exclude(
                    status__in=["destroyed", "error", "cancelled"]).values_list("vmid", flat=True))
        elif t.get("kind") == "aws":
            if pk("cloud_account"):
                account = CloudAccount.objects.filter(pk=pk("cloud_account")).first()
        try:
            clean = serverrestore.validate_target(
                t, source=source, run=run, backend=backend, is_superuser=_is_superuser(request.user), confirm=d.get("confirm"),
                target_agent=target_agent, host=host, rule=rule, account=account, taken_vmids=taken,
            )
        except logic.RestoreValidationError as e:
            return Response({"detail": str(e)}, status=400)
        if backend.provider == "nfs" and os_ == "windows" and clean["kind"] in ("agent-original",):
            return Response({"detail": "NFS locations are Linux-only."}, status=400)
        if clean["kind"] in ("agent-original", "agent-other"):
            exec_id = clean.get("target_agent_id") or agent.agent_id
            if not logic.dispatch_allowed(exec_id):
                return Response({"detail": "The agent is not on this server's backup allowlist."}, status=400)
        job = serverrestore.create_server_restore(
            backend=backend, source_agent=agent, snapshot_id=sid, snapshot_time=logic.cached_snapshot_time(backend.id, agent.agent_id, sid),
            clean=clean, user=request.user.username,
        )
        if clean["kind"] in ("agent-original", "agent-other"):
            ex = Agent.objects.select_related("site", "site__client").filter(agent_id=serverrestore.exec_agent_id(job)).first()
            if ex is not None:
                logic.dispatch_read(job, ex)   # offline: the scheduler sends it when the agent is back
            job.refresh_from_db()
        return Response(RestoreJobSerializer(job).data, status=201)

    def post(self, request):
        d = request.data
        try:
            backend_id = int(d.get("backend"))
        except (TypeError, ValueError):
            raise ValidationError({"backend": "must be a location id"})
        backend = get_object_or_404(_scoped_backends(request), pk=backend_id)
        agent_id = d.get("agent_id")
        if not isinstance(agent_id, str) or not agent_id:
            raise ValidationError({"agent_id": "is required"})
        if d.get("kind") == "imagefiles":
            agent = _scoped_agents(request).filter(agent_id=agent_id).first()
            if agent is None:
                return Response({"detail": "Unknown target agent."}, status=400)
        else:
            agent = get_object_or_404(_scoped_agents(request), agent_id=agent_id)
        if not _has_perm_on_agent(request.user, agent.agent_id):
            return Response({"detail": "No access to this agent."}, status=403)
        if backend.client_id and backend.client_id != agent.site.client_id:
            return Response({"detail": "This location belongs to another client."}, status=400)
        refused = _winimg_refusal(backend, agent)
        if refused is not None:
            return refused
        if d.get("kind") == "imagefiles":
            return self._post_imagefiles(request, backend, agent)
        if d.get("kind") == "server":
            return self._post_server(request, backend, agent)
        if d.get("kind") == "systemstate":
            return self._post_systemstate(request, backend, agent)
        if logic.existing_repo_key(backend, agent.agent_id) is None:
            return Response({"detail": "This host has no repository on this location."}, status=404)
        snapshot_id = d.get("snapshot_id")
        listed = (
            logic.cached_listed_paths(backend.id, agent.agent_id, snapshot_id)
            if isinstance(snapshot_id, str) and logic.HEX64.match(snapshot_id)
            else set()
        )
        try:
            clean = logic.validate_restore(
                snapshot_id=snapshot_id,
                kind=d.get("kind", "files"),
                paths=d.get("paths"),
                target_path=d.get("target_path"),
                overwrite=d.get("overwrite", False),
                confirm=d.get("confirm"),
                hostname=agent.hostname,
                os_=logic.agent_os(agent),
                listed_paths=listed,
            )
        except logic.RestoreValidationError as e:
            return Response({"detail": str(e)}, status=400)
        if backend.provider == "nfs" and logic.agent_os(agent) == "windows":
            return Response({"detail": "NFS locations are Linux-only."}, status=400)
        with transaction.atomic():
            job = logic.new_restore(
                backend=backend,
                agent=agent,
                snapshot_id=snapshot_id,
                snapshot_time=logic.cached_snapshot_time(backend.id, agent.agent_id, snapshot_id),
                user=request.user.username,
                **clean,
            )
            logic.audit_restore(job, request.user.username)
        logic.dispatch_read(job, agent)
        job.refresh_from_db()
        return Response(RestoreJobSerializer(job).data, status=201)


class GetRestore(APIView):
    permission_classes = [IsAuthenticated, BackupPerms]

    def get(self, request, pk):
        return Response(RestoreJobSerializer(get_object_or_404(_scoped_restores(request), pk=pk)).data)


class GetRestoreLog(APIView):
    permission_classes = [IsAuthenticated, BackupPerms]

    def get(self, request, pk):
        job = get_object_or_404(_scoped_restores(request), pk=pk)
        t = RestoreTarget.objects.select_related("validation_run").filter(restore=job, kind__in=serverrestore.EXTERNAL_KINDS).first()
        if t is not None and t.validation_run is not None:   # the runner's log lives on its run (+ the AWS worker's own notes)
            run = t.validation_run
            if "offset" in request.query_params:
                out = livelog.poll_payload(run, _offset(request))
                out["summary"] = None
                return Response(out)
            text = "\n".join(x for x in (t.log if t.kind == "aws" else "", run.log) if x)
            return Response({"id": job.id, "log": text, "message": job.message})
        if "offset" in request.query_params:
            out = livelog.poll_payload(job, _offset(request))
            out["summary"] = None
            return Response(out)
        return Response({"id": job.id, "log": job.log, "message": job.message})


class CancelRestore(APIView):
    """Same semantics as Stop on a run: pending -> cancelled now; dispatched/running -> the agent is told."""

    permission_classes = [IsAuthenticated, BackupPerms]

    def post(self, request, pk):
        job = get_object_or_404(_scoped_restores(request), pk=pk)
        if job.status in ("ok", "warn", "error", "cancelled"):
            return Response({"detail": f"This restore is already {job.status}."}, status=409)
        t = RestoreTarget.objects.filter(restore=job, kind__in=serverrestore.EXTERNAL_KINDS).first()
        if t is not None:   # proxmox / aws: the run (or the AWS worker, which watches it) does the stopping and the cleanup
            run = t.validation_run
            if run is None or t.status == "pending" and (t.kind == "aws" or run.status == "pending"):
                if run is not None and run.status == "pending":
                    validation.finish(run, "cancelled", "cancelled by an operator before it started")
                serverrestore.set_target(t, "cancelled", "cancelled by an operator before it started")
                code = 200
            else:
                run.cancel_requested = True
                run.message = "stop requested; the VM / AWS resources of this restore are removed"
                run.save(update_fields=["cancel_requested", "message"])
                code = 202
            job.refresh_from_db()
            return Response(RestoreJobSerializer(job).data, status=code)
        if job.status in ("pending", "extracting"):
            logic.finish_restore(job, "cancelled", "cancelled by an operator before it started")
            code = 200
        else:
            job.cancel_requested = True
            job.message = "stop requested; waiting for the agent to stop restic"
            job.save(update_fields=["cancel_requested", "message"])
            code = 202
        job.refresh_from_db()
        return Response(RestoreJobSerializer(job).data, status=code)


class DestroyRestore(APIView):
    """POST restores/<id>/destroy/ {confirm} — destroy a KEPT Proxmox VM or the tagged AWS resources of a whole-server
    restore. Superuser only; confirm must equal the host name of the restored server."""

    permission_classes = [IsAuthenticated, BackupPerms]

    def post(self, request, pk):
        job = get_object_or_404(_scoped_restores(request), pk=pk)
        if not _is_superuser(request.user):
            return Response({"detail": "Only a superuser can destroy a restored machine."}, status=403)
        t = get_object_or_404(RestoreTarget, restore=job)
        if request.data.get("confirm") != job.host:
            return Response({"detail": f"Type the host name ({job.host}) to confirm."}, status=400)
        ok, why = serverrestore.can_destroy(t)
        if not ok:
            return Response({"detail": why}, status=409)
        serverrestore.start_destroy(t, request.user.username)
        job.refresh_from_db()
        return Response(RestoreJobSerializer(job).data, status=202)


class AgentRestoreRunner(APIView):
    """GET agent/restore/runner/ — the AWS helper's script, to the holder of an AWS restore run's token (EC2 user-data
    carries only the API URL and that token). The script has no secret in it."""

    authentication_classes = []
    permission_classes = [AllowAny]

    def get(self, request):
        run = _validation_run_for_token(request)
        if run is None or run.mode != "restore" or not run.pve_agent_id.startswith("aws:"):
            return Response({"detail": "invalid or expired token"}, status=403)
        return HttpResponse(logic.runner_text(logic.RUNNERS["aws-helper"][2]), content_type="text/plain")


# --------------------------------------------------------------------------- cloud accounts (superuser only)

class GetAddCloudAccounts(APIView):
    permission_classes = [IsAuthenticated, SuperuserOnly]

    def get(self, request):
        # keys are never returned: has_keys only
        return Response(CloudAccountSerializer(CloudAccount.objects.all(), many=True).data)

    def post(self, request):
        s = CloudAccountSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        return Response(CloudAccountSerializer(s.save()).data, status=201)


class GetUpdateDeleteCloudAccount(APIView):
    permission_classes = [IsAuthenticated, SuperuserOnly]

    def get(self, request, pk):
        return Response(CloudAccountSerializer(get_object_or_404(CloudAccount, pk=pk)).data)

    def patch(self, request, pk):
        s = CloudAccountSerializer(get_object_or_404(CloudAccount, pk=pk), data=request.data, partial=True)
        s.is_valid(raise_exception=True)
        return Response(CloudAccountSerializer(s.save()).data)

    def delete(self, request, pk):
        obj = get_object_or_404(CloudAccount, pk=pk)
        if RestoreTarget.objects.filter(cloud_account=obj, status__in=["pending", "running", "destroying", "ok"], kind="aws").exists():
            return Response({"detail": "Restored AWS machines still use this account; destroy them first."}, status=409)
        obj.delete()
        return Response("ok")


# --------------------------------------------------------------------------- restore validation (Proxmox VMs)

def _audit_validation(username: str, message: str, *, agent_id: str = "", host: str = "", debug=None) -> None:
    """One AuditLog row per validation schedule created / run started (same pattern as audit_restore)."""
    from logs.models import AuditLog
    from tacticalrmm.constants import AuditActionType, AuditObjType

    AuditLog.objects.create(
        username=username,
        agent=host,
        agent_id=agent_id,
        object_type=AuditObjType.AGENT,
        action=AuditActionType.ADD,
        message=message[:1000],
        after_value=debug or {},
        debug_info={"feature": "backup_validation", **(debug or {})},
    )


def _scoped_validation_schedules(request):
    qs = ValidationSchedule.objects.select_related("client", "template", "template__host", "backend")
    if not _is_superuser(request.user):
        qs = qs.filter(Q(client__in=_allowed_clients(request)) | Q(client__isnull=True))
    client = _qint(request, "client")
    if client:
        qs = qs.filter(Q(client_id=client) | Q(client__isnull=True))
    return qs


def _scoped_validation_runs(request):
    qs = ValidationRun.objects.select_related("client", "schedule")
    if not _is_superuser(request.user):
        # sweeps and global schedules (no client) are infrastructure: superusers only
        qs = qs.filter(client__in=_allowed_clients(request))
    client = _qint(request, "client")
    if client:
        qs = qs.filter(client_id=client)
    if request.query_params.get("agent_id"):
        qs = qs.filter(source_agent_id=request.query_params["agent_id"])
    sched = _qint(request, "schedule")
    if sched:
        qs = qs.filter(schedule_id=sched)
    status = request.query_params.get("status")
    if status == "running":
        qs = qs.filter(status__in=["dispatched", "running"])
    elif status:
        qs = qs.filter(status=status)
    if request.query_params.get("mode") in ("validate", "sweep", "provision", "restore"):
        qs = qs.filter(mode=request.query_params["mode"])
    else:
        qs = qs.exclude(mode="restore")   # whole-server restores are shown on the Restores tab
    return qs


def _can_write_validation(request, client) -> bool:
    """Write access to a schedule: its client (needs can_manage_sites, checked by BackupPerms), or a superuser for a global one."""
    from tacticalrmm.permissions import _has_perm_on_client

    if client is None:
        return _is_superuser(request.user)
    return _has_perm_on_client(request.user, client.pk)


def _check_validation_sources(request, data: dict, instance=None):
    """The source agent and location named in a schedule must be ones this user may use."""
    agent_id = data.get("source_agent_id", getattr(instance, "source_agent_id", None))
    backend_id = data.get("backend", getattr(instance, "backend_id", None))
    template_id = data.get("template", getattr(instance, "template_id", None))
    client_id = data.get("client", getattr(instance, "client_id", None))
    if not isinstance(agent_id, str) or not agent_id:
        raise ValidationError({"source_agent_id": "is required"})
    agent = get_object_or_404(_scoped_agents(request), agent_id=agent_id)
    if not _has_perm_on_agent(request.user, agent.agent_id):
        raise ValidationError({"source_agent_id": "No access to this agent."})
    if client_id not in (None, "") and agent.site.client_id != int(client_id):
        raise ValidationError({"source_agent_id": "This host belongs to another client."})
    if client_id in (None, "") and not _is_superuser(request.user):
        raise ValidationError({"client": "Only a superuser can create a global item."})
    try:
        backend = get_object_or_404(_scoped_backends(request), pk=int(backend_id))
    except (TypeError, ValueError):
        raise ValidationError({"backend": "must be a location id"})
    if backend.client_id and backend.client_id != agent.site.client_id:
        raise ValidationError({"backend": "This location belongs to another client."})
    if logic.existing_repo_key(backend, agent.agent_id) is None:
        raise ValidationError({"backend": "This host has no repository on this location."})
    try:
        template = ValidationTemplate.objects.select_related("host").get(pk=int(template_id))
    except (TypeError, ValueError, ValidationTemplate.DoesNotExist):
        raise ValidationError({"template": "unknown template"})
    if template.os != logic.agent_os(agent):
        raise ValidationError({"template": f"The template is {template.os}, the source host is {logic.agent_os(agent) or 'unknown'}."})
    return agent


class GetAddValidationHosts(APIView):
    """GET (read) / POST (superuser only) /backup/validation/hosts/"""

    permission_classes = [IsAuthenticated, ValidationHostPerms]

    def get(self, request):
        return Response(ValidationHostSerializer(ValidationHost.objects.all(), many=True).data)

    def post(self, request):
        s = ValidationHostSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        return Response(ValidationHostSerializer(s.save()).data, status=201)


class GetUpdateDeleteValidationHost(APIView):
    permission_classes = [IsAuthenticated, ValidationHostPerms]

    def get(self, request, pk):
        return Response(ValidationHostSerializer(get_object_or_404(ValidationHost, pk=pk)).data)

    def patch(self, request, pk):
        obj = get_object_or_404(ValidationHost, pk=pk)
        s = ValidationHostSerializer(obj, data=request.data, partial=True)
        s.is_valid(raise_exception=True)
        return Response(ValidationHostSerializer(s.save()).data)

    def delete(self, request, pk):
        obj = get_object_or_404(ValidationHost, pk=pk)
        if ValidationRun.objects.filter(pve_agent_id=obj.agent_id, status__in=validation.ACTIVE).exists():
            return Response({"detail": "A validation is still active on this host."}, status=409)
        obj.delete()
        return Response("ok")


class TestValidationHost(APIView):
    """POST /backup/validation/hosts/<pk>/test/ — run `pveversion` over the host's SSH settings (direct mode)."""

    permission_classes = [IsAuthenticated, BackupPerms, ValidationHostPerms]

    def post(self, request, pk):
        host = get_object_or_404(ValidationHost, pk=pk)
        if host.mode != "direct":
            return Response({"ok": False, "output": "", "error": "This host uses the agent, not SSH."}, status=400)
        return Response(validation.check_direct(host))


class ProvisionValidationHost(APIView):
    """POST /backup/validation/hosts/<pk>/provision/ — a provision-only run: the runner builds the isolation bridge
    and firewall table on the Proxmox host and proves them. No VM, no restore. Body: optional {"rule": <id>}."""

    permission_classes = [IsAuthenticated, BackupPerms, ValidationHostPerms]

    def post(self, request, pk):
        host = get_object_or_404(ValidationHost, pk=pk)
        if not host.enabled:
            return Response({"detail": "This host is disabled."}, status=409)
        if ValidationRun.objects.filter(pve_agent_id=host.agent_id, mode="provision", status__in=validation.ACTIVE).exists():
            return Response({"detail": "A provisioning run is already queued or running on this host."}, status=409)
        rule = None
        if request.data.get("rule") not in (None, ""):
            try:
                rule = IsolationRule.objects.get(pk=int(request.data["rule"]))
            except (TypeError, ValueError, IsolationRule.DoesNotExist):
                raise ValidationError({"rule": "unknown isolation rule"})
        run = validation.new_provision(host, rule)
        _audit_validation(
            request.user.username,
            f"{request.user.username} started isolation provisioning run #{run.id} on validation host '{host.name}'",
            debug={"run_id": run.id, "host": host.name, "rule": run.isolation_rule_name},
        )
        if run.status == "pending":
            validation.dispatch_validation(run)
        run.refresh_from_db()
        return Response(ValidationRunSerializer(run).data, status=201)


def _scoped_isolation_rules(request):
    qs = IsolationRule.objects.select_related("client")
    if not _is_superuser(request.user):
        qs = qs.filter(Q(client__in=_allowed_clients(request)) | Q(client__isnull=True))
    client = _qint(request, "client")
    if client:
        qs = qs.filter(Q(client_id=client) | Q(client__isnull=True))
    return qs


class GetAddIsolationRules(APIView):
    """GET (read) / POST (can_manage_sites; a global rule: superuser only) /backup/validation/isolation-rules/"""

    permission_classes = [IsAuthenticated, BackupPerms]

    def get(self, request):
        return Response(IsolationRuleSerializer(_scoped_isolation_rules(request), many=True).data)

    def post(self, request):
        s = IsolationRuleSerializer(data=request.data, context={"request": request})
        s.is_valid(raise_exception=True)
        obj = s.save()
        _audit_validation(
            request.user.username,
            f"{request.user.username} created isolation rule #{obj.id} '{obj.name}' "
            f"({'global' if obj.client_id is None else 'client ' + obj.client.name})",
            debug={"rule_id": obj.id, "allow_ips": obj.allow_ips, "allow_hosts": obj.allow_hosts},
        )
        return Response(IsolationRuleSerializer(obj).data, status=201)


class GetUpdateDeleteIsolationRule(APIView):
    permission_classes = [IsAuthenticated, BackupPerms]

    @staticmethod
    def _writable(request, obj) -> bool:
        return _can_write_validation(request, obj.client)   # global: superuser; client: access to that client

    def get(self, request, pk):
        return Response(IsolationRuleSerializer(get_object_or_404(_scoped_isolation_rules(request), pk=pk)).data)

    def patch(self, request, pk):
        obj = get_object_or_404(_scoped_isolation_rules(request), pk=pk)
        if not self._writable(request, obj):
            return Response({"detail": "No access to this rule."}, status=403)
        s = IsolationRuleSerializer(obj, data=request.data, partial=True, context={"request": request})
        s.is_valid(raise_exception=True)
        obj = s.save()
        _audit_validation(
            request.user.username, f"{request.user.username} changed isolation rule #{obj.id} '{obj.name}'",
            debug={"rule_id": obj.id, "allow_ips": obj.allow_ips, "allow_hosts": obj.allow_hosts},
        )
        return Response(IsolationRuleSerializer(obj).data)

    def delete(self, request, pk):
        obj = get_object_or_404(_scoped_isolation_rules(request), pk=pk)
        if not self._writable(request, obj):
            return Response({"detail": "No access to this rule."}, status=403)
        if obj.schedules.exists():
            return Response({"detail": "Schedules still use this rule."}, status=409)
        name = obj.name
        obj.delete()
        _audit_validation(request.user.username, f"{request.user.username} deleted isolation rule '{name}'")
        return Response("ok")


def _scoped_ai_templates(request):
    qs = AiValidationTemplate.objects.select_related("client")
    if not _is_superuser(request.user):
        qs = qs.filter(Q(client__in=_allowed_clients(request)) | Q(client__isnull=True))
    client = _qint(request, "client")
    if client:
        qs = qs.filter(Q(client_id=client) | Q(client__isnull=True))
    return qs


class GetAddAiTemplates(APIView):
    """GET (read) / POST (can_manage_sites; a global template: superuser only) /backup/validation/ai-templates/"""

    permission_classes = [IsAuthenticated, BackupPerms]

    def get(self, request):
        return Response(AiValidationTemplateSerializer(_scoped_ai_templates(request), many=True).data)

    def post(self, request):
        s = AiValidationTemplateSerializer(data=request.data, context={"request": request})
        s.is_valid(raise_exception=True)
        obj = s.save()
        _audit_validation(
            request.user.username,
            f"{request.user.username} created AI validation template #{obj.id} '{obj.name}' "
            f"({'global' if obj.client_id is None else 'client ' + obj.client.name}, {len(obj.probes)} probes)",
            debug={"ai_template_id": obj.id},
        )
        return Response(AiValidationTemplateSerializer(obj).data, status=201)


class GetUpdateDeleteAiTemplate(APIView):
    permission_classes = [IsAuthenticated, BackupPerms]

    def get(self, request, pk):
        return Response(AiValidationTemplateSerializer(get_object_or_404(_scoped_ai_templates(request), pk=pk)).data)

    def patch(self, request, pk):
        obj = get_object_or_404(_scoped_ai_templates(request), pk=pk)
        if not _can_write_validation(request, obj.client):   # global: superuser only
            return Response({"detail": "No access to this template."}, status=403)
        s = AiValidationTemplateSerializer(obj, data=request.data, partial=True, context={"request": request})
        s.is_valid(raise_exception=True)
        obj = s.save()
        _audit_validation(
            request.user.username, f"{request.user.username} changed AI validation template #{obj.id} '{obj.name}'",
            debug={"ai_template_id": obj.id},
        )
        return Response(AiValidationTemplateSerializer(obj).data)

    def delete(self, request, pk):
        obj = get_object_or_404(_scoped_ai_templates(request), pk=pk)
        if not _can_write_validation(request, obj.client):
            return Response({"detail": "No access to this template."}, status=403)
        if obj.schedules.exists():
            return Response({"detail": "Schedules still use this template."}, status=409)
        name = obj.name
        obj.delete()
        _audit_validation(request.user.username, f"{request.user.username} deleted AI validation template '{name}'")
        return Response("ok")


class RerunValidationAi(APIView):
    """POST /backup/validation/runs/<pk>/ai/ - queue the AI evaluation of a finished run again (e.g. after a prompt
    change). The scheduler tick picks it up; the deterministic verdict is not recomputed."""

    permission_classes = [IsAuthenticated, BackupPerms]

    def post(self, request, pk):
        run = get_object_or_404(_scoped_validation_runs(request), pk=pk)
        if run.client_id is None and not _is_superuser(request.user):
            return Response({"detail": "No access to this run."}, status=403)
        ok, why = ai_validation.requeue(run)
        if not ok:
            return Response({"detail": why}, status=409)
        _audit_validation(
            request.user.username, f"{request.user.username} re-ran the AI evaluation of validation run #{run.id}",
            debug={"run_id": run.id},
        )
        run.refresh_from_db()
        return Response(ValidationRunSerializer(run).data, status=202)


class GetAddValidationTemplates(APIView):
    """Templates are part of the host's infrastructure config: read for all, write for superusers."""

    permission_classes = [IsAuthenticated, ValidationHostPerms]

    def get(self, request):
        qs = ValidationTemplate.objects.select_related("host")
        if _qint(request, "host"):
            qs = qs.filter(host_id=_qint(request, "host"))
        return Response(ValidationTemplateSerializer(qs, many=True).data)

    def post(self, request):
        s = ValidationTemplateSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        return Response(ValidationTemplateSerializer(s.save()).data, status=201)


class GetUpdateDeleteValidationTemplate(APIView):
    permission_classes = [IsAuthenticated, ValidationHostPerms]

    def get(self, request, pk):
        return Response(ValidationTemplateSerializer(get_object_or_404(ValidationTemplate, pk=pk)).data)

    def patch(self, request, pk):
        obj = get_object_or_404(ValidationTemplate, pk=pk)
        s = ValidationTemplateSerializer(obj, data=request.data, partial=True)
        s.is_valid(raise_exception=True)
        return Response(ValidationTemplateSerializer(s.save()).data)

    def delete(self, request, pk):
        obj = get_object_or_404(ValidationTemplate, pk=pk)
        if ValidationRun.objects.filter(
            schedule__template=obj, status__in=validation.ACTIVE
        ).exists():
            return Response({"detail": "A validation using this template is still active."}, status=409)
        obj.delete()
        return Response("ok")


class GetAddValidationSchedules(APIView):
    """GET (read) / POST (can_manage_sites) /backup/validation/schedules/"""

    permission_classes = [IsAuthenticated, BackupPerms]

    def get(self, request):
        return Response(ValidationScheduleSerializer(_scoped_validation_schedules(request), many=True).data)

    def post(self, request):
        s = ValidationScheduleSerializer(data=request.data, context={"request": request})
        s.is_valid(raise_exception=True)
        agent = _check_validation_sources(request, request.data)
        with transaction.atomic():
            obj = s.save(source_host=agent.hostname)
            _audit_validation(
                request.user.username,
                f"{request.user.username} created restore validation schedule #{obj.id} '{obj.name}' for "
                f"{agent.hostname} every {obj.frequency} day(s) on template {obj.template.name}",
                agent_id=agent.agent_id, host=agent.hostname,
                debug={"schedule_id": obj.id, "paths": obj.paths, "template": obj.template.name, "frequency": obj.frequency},
            )
        return Response(ValidationScheduleSerializer(obj).data, status=201)


class GetUpdateDeleteValidationSchedule(APIView):
    permission_classes = [IsAuthenticated, BackupPerms]

    def get(self, request, pk):
        return Response(ValidationScheduleSerializer(get_object_or_404(_scoped_validation_schedules(request), pk=pk)).data)

    def patch(self, request, pk):
        obj = get_object_or_404(_scoped_validation_schedules(request), pk=pk)
        if not _can_write_validation(request, obj.client):
            return Response({"detail": "No access to this schedule."}, status=403)
        s = ValidationScheduleSerializer(obj, data=request.data, partial=True, context={"request": request})
        s.is_valid(raise_exception=True)
        agent = _check_validation_sources(request, request.data, instance=obj)
        return Response(ValidationScheduleSerializer(s.save(source_host=agent.hostname)).data)

    def delete(self, request, pk):
        obj = get_object_or_404(_scoped_validation_schedules(request), pk=pk)
        if not _can_write_validation(request, obj.client):
            return Response({"detail": "No access to this schedule."}, status=403)
        if obj.runs.filter(status__in=validation.ACTIVE).exists():
            return Response({"detail": "A validation of this schedule is still active."}, status=409)
        obj.delete()
        return Response("ok")


class RunValidationNow(APIView):
    """POST /backup/validation/schedules/<pk>/run/ — queue one run now (also for a disabled schedule)."""

    permission_classes = [IsAuthenticated, BackupPerms]

    def post(self, request, pk):
        sched = get_object_or_404(_scoped_validation_schedules(request), pk=pk)
        if not _can_write_validation(request, sched.client):
            return Response({"detail": "No access to this schedule."}, status=403)
        if sched.runs.filter(status__in=validation.ACTIVE).exists():
            return Response({"detail": "A validation of this schedule is already queued or running."}, status=409)
        with transaction.atomic():
            run = validation.new_run(sched)
            run.evidence = {**run.evidence, "forced": True, "requested_by": request.user.username}
            run.save(update_fields=["evidence"])
            _audit_validation(
                request.user.username,
                f"{request.user.username} started restore validation run #{run.id} of schedule "
                f"#{sched.id} '{sched.name}' for {sched.source_host}, snapshot {run.snapshot_id[:8] or 'none'}",
                agent_id=sched.source_agent_id, host=sched.source_host,
                debug={"run_id": run.id, "schedule_id": sched.id, "snapshot_id": run.snapshot_id},
            )
        if run.status == "pending":
            validation.dispatch_validation(run)
        run.refresh_from_db()
        return Response(ValidationRunSerializer(run).data, status=201)


class GetValidationRuns(APIView):
    permission_classes = [IsAuthenticated, BackupPerms]

    def get(self, request):
        limit = max(1, min(_qint(request, "limit", 200), 1000))
        return Response(ValidationRunSerializer(_scoped_validation_runs(request)[:limit], many=True).data)


class GetValidationRun(APIView):
    permission_classes = [IsAuthenticated, BackupPerms]

    def get(self, request, pk):
        return Response(ValidationRunSerializer(get_object_or_404(_scoped_validation_runs(request), pk=pk)).data)


class GetValidationRunLog(APIView):
    permission_classes = [IsAuthenticated, BackupPerms]

    def get(self, request, pk):
        run = get_object_or_404(_scoped_validation_runs(request), pk=pk)
        if "offset" in request.query_params:
            out = livelog.poll_payload(run, _offset(request))
            out["summary"] = None
            return Response(out)
        return Response({"id": run.id, "log": run.log, "message": run.message})


class CancelValidationRun(APIView):
    permission_classes = [IsAuthenticated, BackupPerms]

    def post(self, request, pk):
        run = get_object_or_404(_scoped_validation_runs(request), pk=pk)
        if run.client_id is None and not _is_superuser(request.user):
            return Response({"detail": "No access to this run."}, status=403)
        if run.status in validation.FINISHED:
            return Response({"detail": f"This run is already {run.status}."}, status=409)
        if run.status == "pending":
            validation.finish(run, "cancelled", "cancelled by an operator before it started")
            code = 200
        else:
            run.cancel_requested = True
            run.message = "stop requested; the runner will clean up the VM"
            run.save(update_fields=["cancel_requested", "message"])
            code = 202
        run.refresh_from_db()
        return Response(ValidationRunSerializer(run).data, status=code)


# agent side: the runner on the Proxmox host, authenticated by the run's one-time token

def _validation_run_for_token(request):
    token = _token(request)
    if not token:
        return None
    return (
        ValidationRun.objects.select_related("backend", "schedule")
        .filter(token=token, token_expires__gt=timezone.now(), status__in=["dispatched", "running"])
        .first()
    )


class AgentValidateJob(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]

    def get(self, request):
        run = _validation_run_for_token(request)
        if run is None:
            return Response({"detail": "invalid or expired token"}, status=403)
        doc = validation.job_doc(run)
        if doc is None:
            validation.finish(run, "error", "validation host, location or repository no longer exists")
            return Response({"detail": "gone"}, status=410)
        if request.query_params.get("as") == "env":
            return HttpResponse(_env_doc(doc), content_type="text/plain")
        return Response(doc)


class AgentValidateCancel(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]

    def get(self, request):
        run = _validation_run_for_token(request)
        if run is None:
            return Response({"detail": "invalid or expired token"}, status=403)
        return Response({"cancel": bool(run.cancel_requested)})


class AgentValidateReport(APIView):
    """phase: start | vm | check | done. The runner reports observations; the verdict is computed here."""

    authentication_classes = []
    permission_classes = [AllowAny]

    def post(self, request):
        run = _validation_run_for_token(request)
        if run is None:
            return Response({"detail": "invalid or expired token"}, status=403)
        d = request.data if isinstance(request.data, dict) else {}
        phase = d.get("phase")
        with transaction.atomic():
            run = ValidationRun.objects.select_for_update(of=("self",)).select_related("backend", "schedule").get(pk=run.pk)
            if run.status not in ("dispatched", "running"):
                return Response({"detail": "this run is closed"}, status=403)
            if phase == "start":
                run.status = "running"
                run.started_at = run.started_at or timezone.now()
                run.message = validation.scrub(str(d.get("message", "running"))[:2000], run)
                run.save(update_fields=["status", "started_at", "message"])
                return Response("ok")
            if phase == "vm":
                host = ValidationHost.objects.filter(agent_id=run.pve_agent_id).first()
                vmid = d.get("vmid")
                if host is None:
                    return Response({"detail": "unknown host"}, status=400)
                ok, why = validation.record_vm(run, vmid, str(d.get("vm_name", "")), host)
                return Response("ok") if ok else Response({"detail": why}, status=409)
            if phase == "check":
                if not validation.record_check(run, d.get("check")):
                    return Response({"detail": "unknown or malformed check"}, status=400)
                if d["check"].get("id") == "cleanup" and d["check"].get("status") == "pass":
                    run.cleaned_at = timezone.now()
                    run.save(update_fields=["cleaned_at"])
                return Response("ok")
            if phase == "probes":
                return Response("ok") if validation.record_probes(run, d.get("probes")) else Response({"detail": "malformed probes"}, status=400)
            if phase != "done":
                return Response({"detail": "phase must be start, vm, check, probes or done"}, status=400)
            return self._done(run, d)

    @staticmethod
    def _done(run, d):
        livelog.apply_final(run, validation.scrub(str(d.get("log", ""))[-65536:], run))
        ev = d.get("evidence")
        evidence = dict(run.evidence or {})
        if isinstance(ev, dict):
            text = validation.scrub(json.dumps(ev, separators=(",", ":"))[:20000], run)
            try:
                evidence["runner"] = json.loads(text)
            except ValueError:
                evidence["runner"] = {"truncated": text[:2000]}
        run.evidence = evidence
        run.save(update_fields=["log", "log_bytes", "evidence"])
        reported = d.get("status")
        message = validation.scrub(str(d.get("message", "")), run)
        if run.mode == "restore":
            serverrestore.conclude(run, reported, message)
            return Response("ok")
        if reported == "cancelled" and run.cancel_requested:
            validation.finish(run, "cancelled", message or "cancelled by an operator")
            return Response("ok")
        if run.mode in ("sweep", "provision"):
            validation.finish(run, "ok" if reported == "ok" else "error", message)
            return Response("ok")
        verdict = validation.evaluate_validation(run)
        if verdict == "pass":
            validation.finish(run, "ok", message or "all required checks passed")
        else:
            seen = {c.get("id"): c.get("status") for c in run.checks}
            bad = [c for c in validation.required_checks(run) if seen.get(c) != "pass"]
            validation.finish(run, "error", f"restore NOT proven; not passed: {', '.join(bad)}. {message}")
        return Response("ok")
