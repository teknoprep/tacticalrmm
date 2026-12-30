import json
from contextlib import suppress

import psutil
import requests
import validators
from django.conf import settings
from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone as djangotime
from django.utils.decorators import method_decorator
from django.views.decorators.csrf import csrf_exempt
from redis import from_url
from rest_framework import serializers
from rest_framework import status as drf_status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import AllowAny, IsAuthenticated

from agents.permissions import PiPerms
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from core.ai_match import match_procedures
from core.ai_remote import remote_blob_fields
from core.decorators import monitoring_view, monitoring_view_v2
from core.tasks import sync_mesh_perms_task
from core.utils import (
    get_core_settings,
    run_server_script,
    run_test_url_rest_action,
    sysd_svc_is_running,
    token_is_valid,
)
from logs.models import AuditLog
from tacticalrmm.constants import (
    CELERY_HEARTBEAT_CACHE_KEY,
    CELERY_HEARTBEAT_MAX_AGE,
    AuditActionType,
    PAStatus,
)
from tacticalrmm.helpers import days_until_cert_expires, notify_error
from tacticalrmm.logger import logger
from tacticalrmm.permissions import (
    _has_perm_on_agent,
    _has_partial_perm_on_client,
    _has_perm_on_site,
)


def _can_manage_all_ai(user) -> bool:
    """Superusers, or roles with can_manage_all_ai_tasks, may edit/delete AI
    tasks & bulk commands created by other users and outside their agent scope."""
    if getattr(user, "is_superuser", False):
        return True
    role = getattr(user, "role", None)
    if not role:
        return False
    return bool(
        getattr(role, "is_superuser", False)
        or getattr(role, "can_manage_all_ai_tasks", False)
    )

from .models import (
    AIAgentGroup,
    AIModel,
    AIProvider,
    AIProviderKey,
    AITask,
    AITaskRun,
    BulkAICommand,
    CodeSignToken,
    CoreSettings,
    CustomField,
    GlobalKVStore,
    Schedule,
    URLAction,
)
from .permissions import (
    AITaskPerms,
    BulkAIPerms,
    CodeSignPerms,
    CoreSettingsPerms,
    CustomFieldPerms,
    GlobalKeyStorePerms,
    RunServerScriptPerms,
    SchedulePerms,
    ServerMaintPerms,
    URLActionPerms,
    WebTerminalPerms,
)
from .serializers import (
    AIAgentGroupSerializer,
    AIModelSerializer,
    AIProviderKeySerializer,
    AIProviderSerializer,
    AITaskSerializer,
    AITaskRunSerializer,
    BulkAICommandSerializer,
    CodeSignTokenSerializer,
    CoreSettingsSerializer,
    CustomFieldSerializer,
    KeyStoreSerializer,
    ScheduleSerializer,
    URLActionSerializer,
)


class GetEditCoreSettings(APIView):
    permission_classes = [IsAuthenticated, CoreSettingsPerms]

    def get(self, request):
        settings = CoreSettings.objects.first()
        return Response(CoreSettingsSerializer(settings).data)

    def put(self, request):
        data = request.data.copy()

        if getattr(settings, "HOSTED", False):
            for i in ("mesh_site", "mesh_token", "mesh_username"):
                data.pop(i, None)

            data["sync_mesh_with_trmm"] = True
            data["enable_server_scripts"] = False
            data["enable_server_webterminal"] = False

        # a blank admin key keeps the stored one (same rule as the provider api_key); only an
        # explicit clear flag blanks it
        clear_admin_key = data.get("clear_ai_anthropic_admin_key") in (True, "true", "True")
        if clear_admin_key:
            if data.get("ai_anthropic_admin_key"):
                return notify_error("Either set a new admin key or clear it, not both.")
            data["ai_anthropic_admin_key"] = ""
        elif not data.get("ai_anthropic_admin_key"):
            data.pop("ai_anthropic_admin_key", None)

        coresettings = CoreSettings.objects.first()
        serializer = CoreSettingsSerializer(
            instance=coresettings, data=data, partial=True
        )
        serializer.is_valid(raise_exception=True)
        serializer.save()
        sync_mesh_perms_task.delay()

        return Response("ok")


@api_view()
@permission_classes([AllowAny])
def home(request):
    return Response({"status": "ok"})


@api_view()
def version(request):
    return Response(settings.APP_VER)


@api_view()
@permission_classes([IsAuthenticated, ServerMaintPerms])
def clear_cache(request):
    from core.utils import clear_entire_cache

    clear_entire_cache()
    return Response("Cache was cleared!")


@api_view()
def dashboard_info(request):
    if request.user.is_installer_user:
        return notify_error("")

    from core.utils import token_is_expired
    from tacticalrmm.utils import get_latest_trmm_ver, runcmd_placeholder_text

    core_settings = get_core_settings()
    return Response(
        {
            "trmm_version": settings.TRMM_VERSION,
            "latest_trmm_ver": get_latest_trmm_ver(),
            "dark_mode": request.user.dark_mode,
            "show_community_scripts": request.user.show_community_scripts,
            "dbl_click_action": request.user.agent_dblclick_action,
            "default_agent_tbl_tab": request.user.default_agent_tbl_tab,
            "url_action": (
                request.user.url_action.id if request.user.url_action else None
            ),
            "client_tree_sort": request.user.client_tree_sort,
            "client_tree_splitter": request.user.client_tree_splitter,
            "loading_bar_color": request.user.loading_bar_color,
            "clear_search_when_switching": request.user.clear_search_when_switching,
            "hosted": getattr(settings, "HOSTED", False),
            "date_format": request.user.date_format,
            "default_date_format": core_settings.date_format,
            "token_is_expired": token_is_expired(),
            "open_ai_integration_enabled": bool(core_settings.open_ai_token),
            "dash_info_color": request.user.dash_info_color,
            "dash_positive_color": request.user.dash_positive_color,
            "dash_negative_color": request.user.dash_negative_color,
            "dash_warning_color": request.user.dash_warning_color,
            "run_cmd_placeholder_text": runcmd_placeholder_text(),
            "server_scripts_enabled": core_settings.server_scripts_enabled,
            "web_terminal_enabled": core_settings.web_terminal_enabled,
            "block_local_user_logon": core_settings.block_local_user_logon,
            "sso_enabled": core_settings.sso_enabled,
        }
    )


@api_view(["POST"])
@permission_classes([IsAuthenticated, CoreSettingsPerms])
def email_test(request):
    core = get_core_settings()

    msg, ok = core.send_mail(
        subject="Test from Tactical RMM", body="This is a test message", test=True
    )
    if not ok:
        return notify_error(msg)

    return Response(msg)


@api_view(["POST"])
@permission_classes([IsAuthenticated, ServerMaintPerms])
def server_maintenance(request):
    from tacticalrmm.utils import reload_nats

    if "action" not in request.data:
        return notify_error("The data is incorrect")

    if request.data["action"] == "reload_nats":
        reload_nats()
        return Response("Nats configuration was reloaded successfully.")

    if request.data["action"] == "rm_orphaned_tasks":
        from autotasks.tasks import remove_orphaned_win_tasks

        remove_orphaned_win_tasks.delay()
        return Response("The task has been initiated.")

    if request.data["action"] == "prune_db":
        from logs.models import AuditLog, PendingAction

        if "prune_tables" not in request.data:
            return notify_error("The data is incorrect.")

        tables = request.data["prune_tables"]
        records_count = 0
        if "audit_logs" in tables:
            auditlogs = AuditLog.objects.filter(action=AuditActionType.CHECK_RUN)
            records_count += auditlogs.count()
            auditlogs.delete()

        if "pending_actions" in tables:
            pendingactions = PendingAction.objects.filter(status=PAStatus.COMPLETED)
            records_count += pendingactions.count()
            pendingactions.delete()

        if "alerts" in tables:
            from alerts.models import Alert

            alerts = Alert.objects.all()
            records_count += alerts.count()
            alerts.delete()

        return Response(f"{records_count} records were pruned from the database")

    return notify_error("The data is incorrect")


class GetAddCustomFields(APIView):
    permission_classes = [IsAuthenticated, CustomFieldPerms]

    def get(self, request):
        if "model" in request.query_params.keys():
            fields = CustomField.objects.filter(model=request.query_params["model"])
        else:
            fields = CustomField.objects.all()
        return Response(CustomFieldSerializer(fields, many=True).data)

    def patch(self, request):
        if "model" in request.data.keys():
            fields = CustomField.objects.filter(model=request.data["model"])
            return Response(CustomFieldSerializer(fields, many=True).data)

        return notify_error("The request was invalid")

    def post(self, request):
        serializer = CustomFieldSerializer(data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()

        return Response("ok")


class GetUpdateDeleteCustomFields(APIView):
    permission_classes = [IsAuthenticated, CustomFieldPerms]

    def get(self, request, pk):
        custom_field = get_object_or_404(CustomField, pk=pk)

        return Response(CustomFieldSerializer(custom_field).data)

    def put(self, request, pk):
        custom_field = get_object_or_404(CustomField, pk=pk)

        serializer = CustomFieldSerializer(
            instance=custom_field, data=request.data, partial=True
        )
        serializer.is_valid(raise_exception=True)
        serializer.save()

        return Response("ok")

    def delete(self, request, pk):
        get_object_or_404(CustomField, pk=pk).delete()

        return Response("ok")


class CodeSign(APIView):
    permission_classes = [IsAuthenticated, CodeSignPerms]

    def get(self, request):
        token = CodeSignToken.objects.first()
        return Response(CodeSignTokenSerializer(token).data)

    def patch(self, request):
        import requests

        token = request.data["token"].strip().replace(" ", "").lower()
        if not validators.uuid(token):
            return notify_error("Invalid token format.")

        try:
            r = requests.post(
                settings.CHECK_TOKEN_URL,
                json={"token": token, "api": settings.ALLOWED_HOSTS[0]},
                headers={"Content-type": "application/json"},
                timeout=15,
            )
        except Exception as e:
            return notify_error(str(e))

        if r.status_code in (400, 401):
            return notify_error(r.json()["ret"])
        elif r.status_code == 200:
            t = CodeSignToken.objects.first()
            if t is None:
                CodeSignToken.objects.create(token=token)
            else:
                t.token = token
                t.save(update_fields=["token"])
            return Response("Token was saved")

        try:
            ret = r.json()["ret"]
        except:
            ret = "Something went wrong"
        return notify_error(ret)

    def post(self, request):
        from agents.models import Agent
        from agents.tasks import send_agent_update_task

        token, is_valid = token_is_valid()
        if not is_valid:
            return notify_error("Invalid token")

        agent_ids: list[str] = list(
            Agent.objects.only("pk", "agent_id").values_list("agent_id", flat=True)
        )
        send_agent_update_task.delay(agent_ids=agent_ids, token=token, force=True)
        return Response("Agents will be code signed shortly")

    def delete(self, request):
        CodeSignToken.objects.all().delete()
        return Response("ok")


class GetAddKeyStore(APIView):
    permission_classes = [IsAuthenticated, GlobalKeyStorePerms]

    def get(self, request):
        keys = GlobalKVStore.objects.all()
        return Response(KeyStoreSerializer(keys, many=True).data)

    def post(self, request):
        serializer = KeyStoreSerializer(data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()

        return Response("ok")


class UpdateDeleteKeyStore(APIView):
    permission_classes = [IsAuthenticated, GlobalKeyStorePerms]

    def put(self, request, pk):
        key = get_object_or_404(GlobalKVStore, pk=pk)

        serializer = KeyStoreSerializer(instance=key, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()

        return Response("ok")

    def delete(self, request, pk):
        get_object_or_404(GlobalKVStore, pk=pk).delete()

        return Response("ok")


class GetAddURLAction(APIView):
    permission_classes = [IsAuthenticated, URLActionPerms]

    def get(self, request):
        actions = URLAction.objects.all()
        return Response(URLActionSerializer(actions, many=True).data)

    def post(self, request):
        serializer = URLActionSerializer(data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()

        return Response("ok")


class UpdateDeleteURLAction(APIView):
    permission_classes = [IsAuthenticated, CoreSettingsPerms]

    def put(self, request, pk):
        action = get_object_or_404(URLAction, pk=pk)

        serializer = URLActionSerializer(
            instance=action, data=request.data, partial=True
        )
        serializer.is_valid(raise_exception=True)
        serializer.save()

        return Response("ok")

    def delete(self, request, pk):
        get_object_or_404(URLAction, pk=pk).delete()

        return Response("ok")


class RunURLAction(APIView):
    permission_classes = [IsAuthenticated, URLActionPerms]

    def patch(self, request):
        from requests.utils import requote_uri

        from agents.models import Agent
        from clients.models import Client, Site
        from tacticalrmm.utils import RE_DB_VALUE, get_db_value

        if "agent_id" in request.data.keys():
            if not _has_perm_on_agent(request.user, request.data["agent_id"]):
                raise PermissionDenied()

            instance = get_object_or_404(Agent, agent_id=request.data["agent_id"])
        elif "site" in request.data.keys():
            if not _has_perm_on_site(request.user, request.data["site"]):
                raise PermissionDenied()

            instance = get_object_or_404(Site, pk=request.data["site"])
        elif "client" in request.data.keys():
            if not _has_partial_perm_on_client(request.user, request.data["client"]):
                raise PermissionDenied()

            instance = get_object_or_404(Client, pk=request.data["client"])
        else:
            return notify_error("received an incorrect request")

        action = get_object_or_404(URLAction, pk=request.data["action"])

        url_pattern = action.pattern

        for string, model, prop in RE_DB_VALUE.findall(url_pattern):
            value = get_db_value(string=f"{model}.{prop}", instance=instance)

            url_pattern = url_pattern.replace(string, str(value))

        AuditLog.audit_url_action(
            username=request.user.username,
            urlaction=action,
            instance=instance,
            debug_info={"ip": request._client_ip},
        )

        return Response(requote_uri(url_pattern))


class RunTestURLAction(APIView):
    permission_classes = [IsAuthenticated, URLActionPerms]

    class InputSerializer(serializers.Serializer):
        pattern = serializers.CharField(required=True)
        rest_body = serializers.CharField()
        rest_headers = serializers.CharField()
        rest_method = serializers.ChoiceField(
            required=True, choices=["get", "post", "put", "delete", "patch"]
        )
        run_instance_type = serializers.ChoiceField(
            choices=["agent", "client", "site", "none"]
        )
        run_instance_id = serializers.CharField(allow_null=True)

    def post(self, request):
        serializer = self.InputSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        url = serializer.validated_data.get("pattern")
        body = serializer.validated_data.get("rest_body", None)
        headers = serializer.validated_data.get("rest_headers", None)
        method = serializer.validated_data.get("rest_method")
        instance_type = serializer.validated_data.get("run_instance_type", None)
        instance_id = serializer.validated_data.get("run_instance_id", None)

        # make sure user has permissions to run against client/agent/site
        if instance_type == "agent":
            if not _has_perm_on_agent(request.user, instance_id):
                raise PermissionDenied()

        elif instance_type == "site":
            if not _has_perm_on_site(request.user, instance_id):
                raise PermissionDenied()

        elif instance_type == "client":
            if not _has_partial_perm_on_client(request.user, instance_id):
                raise PermissionDenied()

        result, replaced_url, replaced_body = run_test_url_rest_action(
            url=url,
            body=body,
            headers=headers,
            method=method,
            instance_type=instance_type,
            instance_id=instance_id,
        )

        AuditLog.audit_url_action_test(
            username=request.user.username,
            url=url,
            body=replaced_body,
            headers=headers,
            instance_type=instance_type,
            instance_id=instance_id,
            debug_info={"ip": request._client_ip},
        )

        return Response({"url": replaced_url, "result": result, "body": replaced_body})


class GetAddSchedule(APIView):
    permission_classes = [IsAuthenticated, SchedulePerms]

    def get(self, request):
        schedules = Schedule.objects.all()
        return Response(ScheduleSerializer(schedules, many=True).data)

    def post(self, request):
        serializer = ScheduleSerializer(data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()

        return Response(serializer.data)


class UpdateDeleteSchedule(APIView):
    permission_classes = [IsAuthenticated, SchedulePerms]

    def put(self, request, pk):
        schedule = get_object_or_404(Schedule, pk=pk)

        serializer = ScheduleSerializer(
            instance=schedule, data=request.data, partial=True
        )
        serializer.is_valid(raise_exception=True)
        serializer.save()

        return Response(serializer.data)

    def delete(self, request, pk):
        schedule = get_object_or_404(Schedule, pk=pk)

        try:
            schedule.delete()
        except IntegrityError:
            return notify_error("This schedule is currently in use.")

        return Response(pk)


class TestRunServerScript(APIView):
    permission_classes = [IsAuthenticated, RunServerScriptPerms]

    def post(self, request):
        core: CoreSettings = CoreSettings.objects.first()  # type: ignore
        if not core.server_scripts_enabled:
            return notify_error(
                "This feature is disabled. It can be enabled in Global Settings."
            )

        code: str = request.data["code"]
        if not code.startswith("#!"):
            return notify_error("Missing shebang!")

        stdout, stderr, execution_time, retcode = run_server_script(
            body=code,
            args=request.data["args"],
            env_vars=request.data["env_vars"],
            timeout=request.data["timeout"],
            shell=request.data["shell"],
        )

        ret = {
            "stdout": stdout,
            "stderr": stderr,
            "execution_time": f"{execution_time:.4f}",
            "retcode": retcode,
        }

        audit_before = {
            "body": code,
            "args": request.data["args"],
            "env_vars": request.data["env_vars"],
            "timeout": request.data["timeout"],
            "shell": request.data["shell"],
        }

        AuditLog.audit_test_script_run(
            username=request.user.username,
            before_value=audit_before,
            after_value=ret,
            agent=None,
            debug_info={"ip": request._client_ip},
        )

        return Response(ret)


@api_view(["POST"])
@permission_classes([IsAuthenticated, WebTerminalPerms])
def webterm_perms(request):
    # this view is only used to display a notification if feature is disabled
    # perms are actually enforced in the consumer
    core: CoreSettings = CoreSettings.objects.first()  # type: ignore
    if not core.web_terminal_enabled:
        ret = "This feature is disabled. It can be enabled in Global Settings."
        return Response(ret, status=drf_status.HTTP_412_PRECONDITION_FAILED)

    return Response("ok")


class TwilioSMSTest(APIView):
    permission_classes = [IsAuthenticated, CoreSettingsPerms]

    def post(self, request):
        core = get_core_settings()
        if not core.sms_is_configured:
            return notify_error(
                "All fields are required, including at least 1 recipient"
            )

        msg, ok = core.send_sms("TacticalRMM Test SMS", test=True)
        if not ok:
            return notify_error(msg)

        return Response(msg)


@csrf_exempt
@monitoring_view_v2
def status_v2(request):
    from agents.models import Agent
    from clients.models import Client, Site
    from tacticalrmm.helpers import get_nats_ports
    from tacticalrmm.utils import get_celery_queue_len, localhost_port_is_open

    disk_usage: int = round(psutil.disk_usage("/").percent)
    mem_usage: int = round(psutil.virtual_memory().percent)

    cert_days = days_until_cert_expires()

    redis_url = f"redis://{settings.REDIS_HOST}"
    redis_ping = False
    with suppress(Exception):
        with from_url(redis_url) as conn:
            conn.ping()
            redis_ping = True

    celery_queue_health = "healthy"
    try:
        queue_len = get_celery_queue_len()
    except RuntimeError as e:
        queue_len = -1
        celery_queue_health = "unhealthy"
        logger.error(f"Error getting celery queue length: {e}")

    # -1 means no heartbeat has ever been recorded or redis is unreachable
    celery_heartbeat_age = -1
    celery_heartbeat_health = "unhealthy"
    with suppress(Exception):
        last_heartbeat = cache.get(CELERY_HEARTBEAT_CACHE_KEY)
        if last_heartbeat is not None:
            celery_heartbeat_age = int(djangotime.now().timestamp()) - last_heartbeat
            if celery_heartbeat_age <= CELERY_HEARTBEAT_MAX_AGE:
                celery_heartbeat_health = "healthy"

    nats_std_port, nats_ws_port = get_nats_ports()
    mesh_port = getattr(settings, "MESH_PORT", 4430)

    ret = {
        "version": settings.TRMM_VERSION,
        "latest_agent_version": settings.LATEST_AGENT_VER,
        "agent_count": Agent.objects.count(),
        "client_count": Client.objects.count(),
        "site_count": Site.objects.count(),
        "disk_usage_percent": disk_usage,
        "mem_usage_percent": mem_usage,
        "days_until_cert_expires": cert_days,
        "cert_expired": cert_days is not None and cert_days < 0,
        "redis_ping": redis_ping,
        "celery_queue_len": queue_len,
        "celery_queue_health": celery_queue_health,
        "celery_heartbeat_age": celery_heartbeat_age,
        "celery_heartbeat_health": celery_heartbeat_health,
        "nats_std_ping": localhost_port_is_open(nats_std_port),
        "nats_ws_ping": localhost_port_is_open(nats_ws_port),
        "mesh_ping": localhost_port_is_open(mesh_port),
        "services_running": {
            "mesh": sysd_svc_is_running("meshcentral.service"),
            "daphne": sysd_svc_is_running("daphne.service"),
            "celery": sysd_svc_is_running("celery.service"),
            "celerybeat": sysd_svc_is_running("celerybeat.service"),
            "redis": sysd_svc_is_running("redis-server.service"),
            "nats": sysd_svc_is_running("nats.service"),
            "nats-api": sysd_svc_is_running("nats-api.service"),
        },
    }

    return JsonResponse(ret, json_dumps_params={"indent": 2})


# TODO deprecated
@csrf_exempt
@monitoring_view
def status(request):
    from agents.models import Agent
    from clients.models import Client, Site

    disk_usage: int = round(psutil.disk_usage("/").percent)
    mem_usage: int = round(psutil.virtual_memory().percent)

    cert_days = days_until_cert_expires()

    redis_url = f"redis://{settings.REDIS_HOST}"
    redis_ping = False
    with suppress(Exception):
        with from_url(redis_url) as conn:
            conn.ping()
            redis_ping = True

    ret = {
        "version": settings.TRMM_VERSION,
        "latest_agent_version": settings.LATEST_AGENT_VER,
        "agent_count": Agent.objects.count(),
        "client_count": Client.objects.count(),
        "site_count": Site.objects.count(),
        "disk_usage_percent": disk_usage,
        "mem_usage_percent": mem_usage,
        "days_until_cert_expires": cert_days,
        "cert_expired": cert_days is not None and cert_days < 0,
        "redis_ping": redis_ping,
    }

    if settings.DOCKER_BUILD:
        ret["services_running"] = "not available in docker"
    else:
        ret["services_running"] = {
            "django": sysd_svc_is_running("rmm.service"),
            "mesh": sysd_svc_is_running("meshcentral.service"),
            "daphne": sysd_svc_is_running("daphne.service"),
            "celery": sysd_svc_is_running("celery.service"),
            "celerybeat": sysd_svc_is_running("celerybeat.service"),
            "redis": sysd_svc_is_running("redis-server.service"),
            "postgres": sysd_svc_is_running("postgresql.service"),
            "mongo": sysd_svc_is_running("mongod.service"),
            "nats": sysd_svc_is_running("nats.service"),
            "nats-api": sysd_svc_is_running("nats-api.service"),
            "nginx": sysd_svc_is_running("nginx.service"),
        }
    return JsonResponse(ret, json_dumps_params={"indent": 2})


class OpenAICodeCompletion(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request: Request) -> Response:
        settings = get_core_settings()

        if not settings.open_ai_token:
            return notify_error(
                "Open AI API Key not found. Open Global Settings > Open AI."
            )

        if not request.data["prompt"]:
            return notify_error("Not prompt field found")

        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {settings.open_ai_token}",
        }

        data = {
            "messages": [
                {
                    "role": "user",
                    "content": request.data["prompt"],
                },
            ],
            "model": settings.open_ai_model,
            "temperature": 0.5,
            "max_tokens": 1000,
            "n": 1,
            "stop": None,
        }

        try:
            response = requests.post(
                "https://api.openai.com/v1/chat/completions",
                headers=headers,
                data=json.dumps(data),
            )
        except Exception as e:
            return notify_error(str(e))

        response_data = json.loads(response.text)

        if "error" in response_data:
            return notify_error(
                f"The Open AI API returned an error: {response_data['error']['message']}"
            )

        return Response(response_data["choices"][0]["message"]["content"])


class GetAddAIProvider(APIView):
    permission_classes = [IsAuthenticated, CoreSettingsPerms]

    def get(self, request):
        providers = AIProvider.objects.all().prefetch_related("models")
        return Response(AIProviderSerializer(providers, many=True).data)

    def post(self, request):
        serializer = AIProviderSerializer(data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response("ok")


class UpdateDeleteAIProvider(APIView):
    permission_classes = [IsAuthenticated, CoreSettingsPerms]

    def put(self, request, pk):
        provider = get_object_or_404(AIProvider, pk=pk)
        data = request.data.copy()
        # don't wipe an existing key when the field is left blank on edit
        if not data.get("api_key"):
            data.pop("api_key", None)
        serializer = AIProviderSerializer(instance=provider, data=data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response("ok")

    def delete(self, request, pk):
        get_object_or_404(AIProvider, pk=pk).delete()
        return Response("ok")


def _save_pool_key(serializer, key_changed: bool, **extra):
    """Save a pool key, keep the display hint in step with the key, report a duplicate id."""
    from core.ai_key_rotation import local_hint

    try:
        # atomic: a failed insert must not poison an outer transaction (ATOMIC_REQUESTS, tests)
        with transaction.atomic():
            obj = serializer.save(**extra)
    except IntegrityError:
        return None
    if key_changed and obj.api_key:
        obj.key_hint = local_hint(obj.api_key)
        AIProviderKey.objects.filter(pk=obj.pk).update(key_hint=obj.key_hint)
    return obj


class GetAddAIProviderKeys(APIView):
    """The rotation pool of one provider (Anthropic only). The key itself is never returned."""

    permission_classes = [IsAuthenticated, CoreSettingsPerms]

    def get(self, request, pk):
        provider = get_object_or_404(AIProvider, pk=pk)
        keys = AIProviderKey.objects.filter(provider=provider).select_related("provider")
        return Response(AIProviderKeySerializer(keys, many=True).data)

    def post(self, request, pk):
        provider = get_object_or_404(AIProvider, pk=pk)
        if provider.name != "anthropic":
            return notify_error("Key rotation pools are only supported for the anthropic provider.")
        serializer = AIProviderKeySerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        obj = _save_pool_key(serializer, True, provider=provider)
        if obj is None:
            return notify_error("That Anthropic key id is already in the pool.")
        return Response(AIProviderKeySerializer(obj).data)


class UpdateDeleteAIProviderKey(APIView):
    permission_classes = [IsAuthenticated, CoreSettingsPerms]

    def put(self, request, pk):
        key = get_object_or_404(AIProviderKey.objects.select_related("provider"), pk=pk)
        if key.provider.name != "anthropic":
            return notify_error("Key rotation pools are only supported for the anthropic provider.")
        data = request.data.copy()
        # a blank key keeps the stored one
        if not data.get("api_key"):
            data.pop("api_key", None)
        key_changed = "api_key" in data and data["api_key"].strip() != key.api_key
        serializer = AIProviderKeySerializer(instance=key, data=data, partial=True)
        serializer.is_valid(raise_exception=True)
        extra = {}
        if key_changed:
            # a different key: what we learned about the old one no longer applies
            extra = {"anthropic_key_id": "", "status": "unknown", "last_error": ""}
        obj = _save_pool_key(serializer, key_changed, **extra)
        if obj is None:
            return notify_error("That Anthropic key id is already in the pool.")
        return Response(AIProviderKeySerializer(obj).data)

    def delete(self, request, pk):
        get_object_or_404(AIProviderKey, pk=pk).delete()
        return Response("ok")


class RunAIKeyRotation(APIView):
    """'Sync now': queues the daily job (it makes several calls to Anthropic, so it does not run
    inside the request) and returns 202 with the status as it is now; the UI polls the settings
    GET for the new one. A short cache lock stops repeated clicks from queueing it again."""

    permission_classes = [IsAuthenticated, CoreSettingsPerms]
    LOCK_KEY = "ai_key_rotation_run"
    LOCK_SECONDS = 300

    def post(self, request):
        from core.tasks import rotate_ai_provider_keys

        queued = cache.add(self.LOCK_KEY, 1, self.LOCK_SECONDS)
        if queued:
            try:
                rotate_ai_provider_keys.delay()
            except Exception:
                cache.delete(self.LOCK_KEY)
                raise
        core = CoreSettings.objects.first()
        return Response(
            {
                "queued": queued,
                "ai_key_rotation_status": (core.ai_key_rotation_status if core else {}) or {},
            },
            status=drf_status.HTTP_202_ACCEPTED,
        )


class AINativeProviders(APIView):
    """Providers the installed pi runtime supports natively - the Providers dropdown in
    Settings > AI is built from this, so a provider added by a pi upgrade shows up without
    a code change (2026-09-27). Falls back to the built-in label list if the bridge is down."""

    permission_classes = [IsAuthenticated, CoreSettingsPerms]

    def get(self, request):
        from .serializers import native_pi_providers

        rows = native_pi_providers()
        if rows is None:
            rows = [
                {"id": k, "name": v, "api_key": True, "base_url": "", "base_url_required": k == "custom", "model_count": None}
                for k, v in AIProvider.PROVIDER_CHOICES
            ]
            return Response({"providers": rows, "source": "fallback"})
        return Response({"providers": rows, "source": "pi"})


class AIAvailableModels(APIView):
    """Which models can be attached right now. Asks each provider what it actually
    serves today (so a model released this morning is offered), and marks anything the
    installed runtime cannot yet run - those become runnable on the next catalog check,
    or immediately if autoregister is on."""

    permission_classes = [IsAuthenticated, CoreSettingsPerms]

    def get(self, request):
        import requests as _requests
        from django.conf import settings

        providers = [
            {"name": p.name, "api_key": p.api_key, "base_url": p.base_url}
            for p in AIProvider.objects.filter(enabled=True)
            if p.api_key
        ]
        bridge = getattr(settings, "PI_BRIDGE_URL", "http://127.0.0.1:8787")
        probe = request.query_params.get("probe", "1") not in ("0", "false", "False")
        try:
            r = _requests.post(
                f"{bridge}/pi/models",
                json={"providers": providers, "probe": probe},
                timeout=(10, 120 if probe else 20),
            )
            data = r.json()
        except Exception as e:
            return Response({"models": [], "error": str(e)})
        # Retired models stay in the runtime's bundled list for years; do not offer them
        # as new attachments. (live_at_provider is None when discovery could not answer -
        # keep those, since we cannot prove anything either way.)
        models = [m for m in (data.get("models") or []) if m.get("live_at_provider") is not False]
        data["models"] = models
        return Response(data)


class HelpdeskAssist(APIView):
    """AI helper that interviews the admin and drafts the helpdesk POLICY +
    helpdesk.js code. Stateless; the client replays the conversation each call."""

    permission_classes = [IsAuthenticated, CoreSettingsPerms]

    def post(self, request):
        import requests as _requests
        from django.conf import settings as dj_settings
        from core.tasks import _resolve_ai_model

        core = get_core_settings()
        model = _resolve_ai_model(None)
        if not model:
            return Response(
                {
                    "reply": "No enabled AI model / default is configured. Add a provider "
                    "and model (and mark one default) above first."
                }
            )
        trmm_base_url = (
            dj_settings.CORS_ORIGIN_WHITELIST[0]
            if getattr(dj_settings, "CORS_ORIGIN_WHITELIST", None)
            else ""
        )
        payload = {
            "provider": model.provider.name,
            "model_id": model.model_id,
            "api_key": model.provider.api_key,
            "thinking_level": model.thinking_level,
            "trmm_base_url": trmm_base_url,
            "base_url": core.ai_helpdesk_api_base_url or "",
            "current_policy": core.ai_helpdesk_prompt or "",
            "current_code": core.ai_helpdesk_code or "",
            "messages": request.data.get("messages") or [],
        }
        bridge = getattr(dj_settings, "PI_BRIDGE_URL", "http://127.0.0.1:8787")
        try:
            r = _requests.post(f"{bridge}/pi/assist", json=payload, timeout=300)
            return Response(r.json())
        except Exception as e:
            return Response({"reply": f"(bridge error: {e})"})


class AIAutomationApprovalView(APIView):
    """The approval surface for ONE ticket's automation, used by the AI Decision window (which is
    where the ticket's AI note points the technician).

    GET  ?ticket_ref=...            -> what this ticket is waiting on, or what was approved
         &subject=<id>
    POST {action: "propose"}        -> (re)write the plan from the subject's rule, for review
         {action: "approve"}        -> a technician says GO on the plan they were shown
         {action: "decline", reason}

    Technicians may approve - that is the owner's ruling of 2026-09-28 - so any authenticated user
    who can see this endpoint can. What bounds the damage is not who they are but WHAT they are
    approving: `approve` refuses if the plan or the rule changed since it was displayed, and the
    interpreter only acts on an approval whose digests still match. A support contact's approval
    (the tokenised channel) is recorded with its own capacity so a rule that needs customer-side
    verification can demand exactly that.
    """

    permission_classes = [IsAuthenticated]

    def get(self, request):
        from core.ai_approval import review

        from core.models import AIAutomationApproval, AITicketAutomationSubject

        ticket_ref = str(request.query_params.get("ticket_ref") or "").strip()
        if not ticket_ref:
            return Response({"error": "ticket_ref is required"}, status=400)
        subject_id = request.query_params.get("subject")
        qs = AIAutomationApproval.objects.filter(ticket_ref=ticket_ref)
        if subject_id:
            qs = qs.filter(subject_id=subject_id)
        row = qs.order_by("-created").first()
        if not row:
            return Response({"state": "none", "ticket_ref": ticket_ref})
        subj = AITicketAutomationSubject.objects.filter(pk=row.subject_id).first()
        return Response(review(row, (subj.statements if subj else None)))

    def post(self, request):
        from core.ai_approval import (
            CAPACITY_SUPPORT_CONTACT,
            CAPACITY_TECHNICIAN,
            approve,
            decline,
            propose,
            review,
        )

        from core.models import AIAutomationApproval, AITicketAutomationSubject

        d = request.data or {}
        action = str(d.get("action") or "propose").lower()
        ticket_ref = str(d.get("ticket_ref") or "").strip()
        if not ticket_ref:
            return Response({"error": "ticket_ref is required"}, status=400)
        subj = AITicketAutomationSubject.objects.filter(pk=d.get("subject")).first()

        if action == "propose":
            # WHICH SUBJECT? The window does not know, and should not have to: it has a ticket. So
            # resolve it here the same way the poller does - read the ticket and ask the subjects
            # which one fires on it. That is what makes "show me the plan" a button a technician can
            # press on any ticket, rather than something only the automation can create.
            if subj is None:
                from core.ai_autowork import find_subject, hd_op

                core = get_core_settings()
                t = ((hd_op(core, "get_ticket", {"ticket": ticket_ref}) or {}).get("ticket") or {})
                if not t:
                    return Response({"error": f"could not read {ticket_ref} from the helpdesk"}, status=502)
                msgs = ((hd_op(core, "get_ticket", {"ticket": ticket_ref}) or {}).get("messages") or [])
                # INTERNAL NOTES ARE EXCLUDED, exactly as the poller does it. Including them fed
                # the AI's OWN notes back into subject matching: after one run, the note's wording
                # matched a different subject ("suspicious email...") and the wrong automation
                # claimed the ticket. The customer's words decide which subject runs, never ours.
                body_text = str(t.get("description") or "") + "\n" + "\n".join(
                    str(m.get("text") or "") for m in msgs if (m.get("type") or "") != "Note"
                )
                subj = find_subject(
                    subject_line=str(t.get("email_subject") or t.get("name") or ""),
                    body=body_text,
                    sender=str(t.get("email") or t.get("partner_email") or ""),
                    client=str(t.get("partner_company_name") or ""),
                )
                if subj is None:
                    return Response({"error": f"no automation subject matches {ticket_ref} - there is nothing to plan"}, status=400)
            if not (subj.statements or {}).get("blocks"):
                return Response({"error": f"subject '{subj.name}' has no rule yet - there is nothing to review"}, status=400)
            row = propose(ticket_ref=ticket_ref, subject=subj, statements=subj.statements,
                          proposed_by=request.user.username)
            return Response({"ok": True, **review(row, subj.statements)})

        row = AIAutomationApproval.objects.filter(ticket_ref=ticket_ref).order_by("-created").first()
        if row is None:
            return Response({"error": "nothing has been proposed for this ticket"}, status=400)

        if action == "approve":
            # A technician in the console, or a support contact arriving through the tokenised
            # channel. The capacity is recorded because rules can demand the stronger one.
            capacity = d.get("capacity") if d.get("capacity") in (CAPACITY_TECHNICIAN, CAPACITY_SUPPORT_CONTACT) else CAPACITY_TECHNICIAN
            try:
                approve(row, by=request.user.username, capacity=capacity,
                        plan=d.get("plan") if isinstance(d.get("plan"), dict) else None,
                        rule=(subj.statements if subj is not None else None))
            except ValueError as e:
                # Not a 500: this is the gate doing its job, and the window shows the message and
                # asks the technician to look again.
                return Response({"error": str(e), **review(row, (subj.statements if subj else None))}, status=409)
            return Response({"ok": True, **review(row, (subj.statements if subj else None))})

        if action == "decline":
            decline(row, by=request.user.username, reason=str(d.get("reason") or ""))
            return Response({"ok": True, **review(row, (subj.statements if subj else None))})

        return Response({"error": f"unknown action '{action}'"}, status=400)


class AIKbArticles(APIView):
    """Search and read helpdesk KB articles.

    The helpdesk op `list_kb_articles` called WITHOUT a partner_id returns EVERY article in the
    Odoo system (id, title, company, category). I previously assumed otherwise from the tool's
    parameter list and told the owner there was no cross-customer search - that was wrong, and this
    endpoint now does what the data actually allows:

      ?q=sendplot          search the whole catalogue (title / company / category)
      ?ids=40,44           resolve specific ids, INCLUDING their text, for the popout
      ?all=1               the whole catalogue, for a count

    The catalogue is cached in-process for a few minutes: it is ~10KB and only changes when
    somebody edits the helpdesk, so a keystroke must not cost a helpdesk call.
    """

    permission_classes = [IsAuthenticated]

    # Per-process cache (each uwsgi worker keeps its own). Small, short, and never authoritative:
    # anything that must be exact is read by id.
    _catalogue: dict = {"at": 0.0, "rows": []}
    _ttl = 600

    def _catalogue_rows(self):
        import time

        now = time.time()
        if self._catalogue["rows"] and now - self._catalogue["at"] < self._ttl:
            return self._catalogue["rows"]
        from core.ai_autowork import hd_op

        core = get_core_settings()
        try:
            rows = hd_op(core, "list_kb_articles", {}) or []
        except Exception as e:
            logger.warning("kb catalogue unavailable: %s", e)
            rows = []
        rows = [r for r in rows if isinstance(r, dict) and r.get("id")]
        if rows:
            type(self)._catalogue = {"at": now, "rows": rows}
            return rows
        return self._catalogue["rows"]

    def get(self, request):
        import re as _re

        q = str(request.query_params.get("q") or "").strip()
        raw_ids = str(request.query_params.get("ids") or "")
        ids = [int(x) for x in _re.findall(r"\d+", raw_ids)][:25]

        # ---- specific ids: resolve, with text (the chips' labels and the popout) -------------
        if ids:
            from core.ai_autowork import hd_op

            core = get_core_settings()
            out = []
            for i in ids:
                try:
                    a = hd_op(core, "get_kb_article", {"id": i})
                except Exception as e:  # a KB hiccup must not break the editor
                    logger.warning("kb article %s unavailable: %s", i, e)
                    a = None
                if isinstance(a, dict):
                    title = str(a.get("title") or "").strip()
                    content = str(a.get("content") or "")
                    company = str(a.get("company") or "").strip()
                    url = str(a.get("url") or "").strip()
                    # A helpdesk that does not know an id answers with an empty shape, not with an
                    # error. Anything with no title, body, company or link is not an article.
                    if title or content or company or url:
                        out.append({"id": i, "title": title or f"Article {i}", "company": company,
                                    "url": url, "content": content})
                        continue
                out.append({"id": i, "title": f"Article {i}", "company": "", "url": "", "content": "",
                            "missing": True})
            return Response({"articles": out})

        # ---- whole catalogue (counts / diagnostics only) -------------------------------------
        if request.query_params.get("all"):
            rows = self._catalogue_rows()
            return Response({"articles": [self._brief(r) for r in rows], "catalogue_size": len(rows)})

        # ---- search ---------------------------------------------------------------------------
        # NOTHING is fetched until the query is worth running. Owner's shape: "every time a few
        # characters are typed in and then there is a pause you use that as the filter" - so an
        # empty or 1-char field shows NOTHING rather than dumping the library, and the helpdesk is
        # not called at all.
        if len(q) < 2:
            return Response({"articles": [], "needs_more": True})

        rows = self._catalogue_rows()
        needle = q.lower()
        scored = []
        for r in rows:
            title = str(r.get("title") or "")
            company = str(r.get("company") or "")
            category = str(r.get("category") or "")
            tl, cl, kl = title.lower(), company.lower(), category.lower()
            if needle in tl:
                rank = 0 if tl.startswith(needle) else 1
            elif needle in cl:
                rank = 2
            elif needle in kl:
                rank = 3
            else:
                continue
            scored.append((rank, tl, r))
        scored.sort(key=lambda x: (x[0], x[1]))
        return Response({
            "articles": [self._brief(r) for _, _, r in scored[:40]],
            "total": len(scored),
            "catalogue_size": len(rows),
            # THE CAP IS REAL AND IS NOT HIDDEN. `list_kb_articles` answers with at most 100 rows
            # and ignores limit/offset, so this searches that slice and nothing more. Saying so in
            # the editor is the difference between "not here" and "this search cannot see it".
            "catalogue_capped": len(rows) >= 100,
        })

    @staticmethod
    def _brief(row: dict) -> dict:
        return {
            "id": row.get("id"),
            "title": str(row.get("title") or f"Article {row.get('id')}"),
            "company": str(row.get("company") or ""),
            "category": str(row.get("category") or ""),
        }


class AIRuleVocabulary(APIView):
    """The rule language itself: conditions, actions, the fixed prelude and terminator.

    Served from core/ai_rules.py so the editor can never offer a verb the interpreter does not
    know - the same reason AGENT_SURFACES is served rather than duplicated in the UI."""

    permission_classes = [IsAuthenticated]

    def get(self, request):
        from core.ai_rules import vocabulary

        return Response(vocabulary())


class AIRuleDraft(APIView):
    """"Have an AI help write this rule" - one button in the subject editor.

    The model is given the technician's plain-English description plus the procedures available
    to this subject, and returns a rule tree. For each step it must decide whether the work is
    MECHANICAL (the same commands every time -> it writes the finished powershell/cmd/bash
    script, which a human then reviews) or needs JUDGEMENT every time (-> an IF/THEN block that
    calls the AI at run time).

    Nothing here is trusted: the tree is validated against the vocabulary and errors come back
    to the editor to be fixed, and the draft is never saved by this endpoint - it only fills the
    form. The prelude and terminator are added by the serializer on save, so a draft cannot skip
    the approval gate even if the model tried to."""

    permission_classes = [IsAuthenticated]

    def post(self, request):
        import json as _json

        import requests as _requests
        from django.conf import settings as dj_settings

        from core.ai_rules import DRAFT_SYSTEM_PROMPT, draft_content, validate
        from core.models import AIProcedure, AITicketAutomationSubject
        from core.tasks import _resolve_ai_model

        description = str(request.data.get("description") or "").strip()
        if not description:
            return Response({"error": "Describe what the rule should do, in plain English."}, status=400)
        if len(description) > 4000:
            description = description[:4000]

        subj = None
        if request.data.get("subject"):
            subj = AITicketAutomationSubject.objects.filter(pk=request.data.get("subject")).first()

        # The procedures this rule may cite: the subject's own selection when it has one, else
        # every approved procedure (the AI-mined corpus is the point - it is what makes the
        # rule concrete instead of generic).
        qs = AIProcedure.objects.exclude(status="retired")
        if subj is not None and subj.procedures.exists():
            procs = list(subj.procedures.all())
        else:
            procs = list(qs.order_by("-occurrence_count")[:60])
        plist = [
            {"id": p.pk, "title": p.title, "status": p.status, "applies_to": p.applies_to,
             "symptom": p.symptom, "fix": p.fix}
            for p in procs
        ]

        core = get_core_settings()
        from core.agent_groups import headless_orchestrator_fields

        model = _resolve_ai_model(None)
        if not model:
            return Response({"error": "No AI model is configured. Add one in Settings > Pi.dev AI."}, status=400)
        payload = {
            **headless_orchestrator_fields(core, surface="subjects"),
            "provider": model.provider.name,
            "model_id": model.model_id,
            "api_key": model.provider.api_key,
            "system_prompt": DRAFT_SYSTEM_PROMPT,
            "content": draft_content(
                description=description, procedures=plist,
                subject={"name": subj.name if subj else "", "description": subj.description if subj else "",
                         "instructions": subj.instructions if subj else "",
                         "actions": [a.get("name") for a in (subj.fix_actions or []) if isinstance(a, dict) and a.get("name")] if subj else []},
            ),
            "purpose": "rule-draft", "username": request.user.username,
        }
        bridge = getattr(dj_settings, "PI_BRIDGE_URL", "http://127.0.0.1:8787")
        try:
            r = _requests.post(f"{bridge}/pi/analyze", json=payload, timeout=(10, 300))
            out = r.json()
        except Exception as e:
            return Response({"error": f"The AI service did not answer: {e}"[:300]}, status=502)
        if out.get("error"):
            return Response({"error": str(out["error"])[:300]}, status=502)

        import re as _re

        text = (out.get("text") or "").strip()
        text = _re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=_re.I | _re.M)
        try:
            data = _json.loads(text)
        except Exception:
            m = _re.search(r"\{[\s\S]*\}", text)
            try:
                data = _json.loads(m.group(0)) if m else {}
            except Exception:
                data = {}
        statements = data.get("statements") if isinstance(data, dict) else None
        if not isinstance(statements, dict) or not statements.get("blocks"):
            return Response({"error": "The AI did not return a usable rule. Try describing it again, or write it by hand."}, status=502)
        clean, errors = validate(statements)
        # A draft that does not validate is returned WITH its problems so a person can fix them
        # in the form - refusing outright would hide what the model was trying to say.
        from core.ai_rules import bind_run_scripts, english

        # COLLAPSE ANY INLINE SCRIPT INTO THE LIBRARY (owner, 2026-10-06). The assistant may write a
        # body when no attached action fits; bind it into a reviewed action and leave the rule
        # naming it, so the form shows a short rule and the new action can be added to the subject.
        added_actions = []
        if clean and isinstance(clean, dict) and clean.get("blocks"):
            existing = [a for a in (subj.fix_actions or []) if isinstance(a, dict)] if subj else []
            have = {a.get("name") for a in existing}
            bound, actions, _added, _changed = bind_run_scripts(clean, existing)
            added_actions = [a for a in actions if a.get("name") not in have]
            clean = bound

        return Response({
            "statements": clean,
            "english": english(clean) if clean else [],
            "errors": errors,
            "added_actions": added_actions,
            "notes": str(data.get("notes") or "")[:1500],
        })


class AIPromptAssist(APIView):
    """AI helper that interviews the admin and drafts the PROMPT for an AI task or
    Bulk AI command (and, for bulk, the combined-report instruction). Stateless;
    the client replays the conversation each call."""

    permission_classes = [IsAuthenticated]

    def post(self, request):
        import requests as _requests
        from django.conf import settings as dj_settings
        from core.tasks import _resolve_ai_model

        core = get_core_settings()
        model = _resolve_ai_model(None)
        if not model:
            return Response(
                {
                    "reply": "No enabled AI model / default is configured. Ask an admin to "
                    "add a provider and model (and mark one default) in Global Settings."
                }
            )
        trmm_base_url = (
            dj_settings.CORS_ORIGIN_WHITELIST[0]
            if getattr(dj_settings, "CORS_ORIGIN_WHITELIST", None)
            else ""
        )
        # kind: "single" (one-machine AI Task) | "multi" (multi-machine AI Task -
        # a primary + a roster of role-labeled machines in ONE run) | "bulk" (same
        # op fanned out independently to many agents, no cross-machine coordination).
        # See docs/SCHEDULING.md (pi-ai-helpdesk repo) for when each applies.
        req_kind = request.data.get("kind")
        kind = req_kind if req_kind in ("single", "multi", "bulk") else "single"
        # For "multi", pass along the role labels the admin has already entered (if
        # any) so the assistant writes a prompt that references THOSE exact labels
        # instead of inventing generic placeholders.
        machine_roles = request.data.get("machine_roles") or []
        payload = {
            "mode": "task_prompt",
            "kind": kind,
            "machine_roles": machine_roles if isinstance(machine_roles, list) else [],
            "provider": model.provider.name,
            "model_id": model.model_id,
            "api_key": model.provider.api_key,
            "thinking_level": model.thinking_level,
            "trmm_base_url": trmm_base_url,
            "helpdesk_enabled": bool(
                (core.ai_helpdesk_code or "").strip()
                and (core.ai_helpdesk_api_base_url or "").strip()
            ),
            "current_prompt": request.data.get("current_prompt") or "",
            "current_report": request.data.get("current_report") or "",
            "messages": request.data.get("messages") or [],
        }
        bridge = getattr(dj_settings, "PI_BRIDGE_URL", "http://127.0.0.1:8787")
        try:
            r = _requests.post(f"{bridge}/pi/assist", json=payload, timeout=300)
            return Response(r.json())
        except Exception as e:
            return Response({"reply": f"(bridge error: {e})"})


class GetAddAIAgentGroup(APIView):
    permission_classes = [IsAuthenticated, CoreSettingsPerms]

    def get(self, request):
        from core.agent_groups import AGENT_SURFACES, ROLE_CATALOG

        groups = AIAgentGroup.objects.all().prefetch_related("members")
        return Response(
            {
                "groups": AIAgentGroupSerializer(groups, many=True).data,
                "roles": ROLE_CATALOG,
                # The headless rules Settings > Pi.dev AI lets you route individually.
                # Served from AGENT_SURFACES so the UI labels and the resolver's keys
                # are the same list.
                "surfaces": AGENT_SURFACES,
            }
        )

    def post(self, request):
        serializer = AIAgentGroupSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data)


class UpdateDeleteAIAgentGroup(APIView):
    permission_classes = [IsAuthenticated, CoreSettingsPerms]

    def put(self, request, pk):
        group = get_object_or_404(AIAgentGroup.objects.prefetch_related("members"), pk=pk)
        serializer = AIAgentGroupSerializer(instance=group, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data)

    def delete(self, request, pk):
        get_object_or_404(AIAgentGroup, pk=pk).delete()
        return Response("ok")


class SeedAIAgentGroups(APIView):
    """Create/refresh the built-in Coding and IT groups. Safe to re-run."""

    permission_classes = [IsAuthenticated, CoreSettingsPerms]

    def post(self, request):
        from core.agent_groups import seed_builtin_groups

        reset = bool(request.data.get("reset_members"))
        result = seed_builtin_groups(reset_members=reset)
        groups = AIAgentGroup.objects.all().prefetch_related("members")
        return Response(
            {
                **result,
                "groups": AIAgentGroupSerializer(groups, many=True).data,
            }
        )


class GetAddAIModel(APIView):
    permission_classes = [IsAuthenticated, CoreSettingsPerms]

    def get(self, request):
        models = AIModel.objects.all().select_related("provider")
        return Response(AIModelSerializer(models, many=True).data)

    def post(self, request):
        serializer = AIModelSerializer(data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response("ok")


class UpdateDeleteAIModel(APIView):
    permission_classes = [IsAuthenticated, CoreSettingsPerms]

    def put(self, request, pk):
        model = get_object_or_404(AIModel, pk=pk)
        serializer = AIModelSerializer(instance=model, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response("ok")

    def delete(self, request, pk):
        get_object_or_404(AIModel, pk=pk).delete()
        return Response("ok")


# Mirrors agents/views.py PiMultiSession.MAX_MACHINES - the same roster shape
# (buildTools({machines})) backs both the interactive multi-machine chat and a
# multi-machine AI Task, so the cap is shared deliberately.
AI_TASK_MAX_MACHINES = 8
AI_TASK_MAX_ROLE_LEN = 400


def _validate_ai_task_machines(user, primary_agent_id, machines_in):
    """Validate + normalize the `machines` list for a (possibly multi-machine) AI
    Task. Returns (clean_machines, error_response). error_response is None on
    success; clean_machines is [] when machines_in is empty/absent (ordinary
    single-machine task - unchanged behavior).

    Every rule here mirrors PiMultiSession (agents/views.py), which validates the
    SAME roster shape for the interactive multi-machine chat: max count, no
    duplicates, agent exists, caller has permission on it. A scheduled task must not
    be a looser way to reach a machine than the chat already is.
    """
    from agents.models import Agent

    if not machines_in:
        return [], None
    if not isinstance(machines_in, list):
        return None, notify_error("machines must be a list.")
    if len(machines_in) + 1 > AI_TASK_MAX_MACHINES:
        return None, notify_error(
            f"A task may have at most {AI_TASK_MAX_MACHINES} machines total "
            f"(primary + additional)."
        )
    agent_ids = [str((m or {}).get("agent_id") or "").strip() for m in machines_in]
    if "" in agent_ids:
        return None, notify_error("Every additional machine needs an agent selected.")
    if str(primary_agent_id) in agent_ids:
        return None, notify_error(
            "A machine cannot be listed as both the primary and an additional machine."
        )
    if len(set(agent_ids)) != len(agent_ids):
        return None, notify_error("The same machine was added more than once.")
    for aid in agent_ids:
        if not _has_perm_on_agent(user, aid):
            return None, notify_error(
                "You do not have permission on one of the selected machines."
            )
    existing = set(
        Agent.objects.filter(agent_id__in=agent_ids).values_list("agent_id", flat=True)
    )
    missing = [a for a in agent_ids if a not in existing]
    if missing:
        return None, notify_error("One of the selected machines no longer exists.")
    clean = [
        {
            "agent_id": str((m or {}).get("agent_id") or "").strip(),
            "role": str((m or {}).get("role") or "").strip()[:AI_TASK_MAX_ROLE_LEN],
        }
        for m in machines_in
    ]
    return clean, None


class GetAddAITask(APIView):
    permission_classes = [IsAuthenticated, AITaskPerms]

    def get(self, request):
        from agents.models import Agent

        agent_id = request.query_params.get("agent_id")
        site = request.query_params.get("site")
        client = request.query_params.get("client")
        # only tasks on agents this user's role is allowed to see
        permitted = Agent.objects.filter_by_role(request.user)  # type: ignore
        qs = AITask.objects.select_related("agent", "agent__site", "model").filter(
            agent__in=permitted
        )
        if agent_id:
            qs = qs.filter(agent__agent_id=agent_id)
        elif site:
            qs = qs.filter(agent__site_id=site)
        elif client:
            qs = qs.filter(agent__site__client_id=client)
        return Response(AITaskSerializer(qs.order_by("agent__hostname", "name"), many=True).data)

    def post(self, request):
        from agents.models import Agent

        data = request.data.copy()
        agent_id = data.pop("agent_id", None)
        if agent_id:
            if isinstance(agent_id, list):
                agent_id = agent_id[0]
            agent = get_object_or_404(Agent, agent_id=agent_id)
            if not _has_perm_on_agent(request.user, agent.agent_id):
                raise PermissionDenied()
            data["agent"] = agent.pk
            clean_machines, err = _validate_ai_task_machines(
                request.user, agent.agent_id, data.get("machines")
            )
            if err is not None:
                return err
            data["machines"] = clean_machines
        serializer = AITaskSerializer(data=data, partial=True)
        serializer.is_valid(raise_exception=True)
        obj = serializer.save(
            created_by=request.user.username, modified_by=request.user.username
        )
        _apply_once_schedule(obj)
        return Response("ok")


def _apply_once_schedule(task):
    """Arm a task's next execution: run_at for one-time, next_run for recurring
    scheduled, or neither for on-demand 'now' tasks."""
    import datetime as _dt

    from django.utils import timezone as _tz

    from core.tasks import _compute_task_next_run

    if task.schedule_type == AITask.SCHEDULE_ONCE:
        if task.run_time:
            # Same clock as every other wall-clock schedule (AITask.effective_timezone):
            # a one-time 03:00 must mean the same 03:00 the daily version would.
            try:
                from zoneinfo import ZoneInfo

                zone = ZoneInfo(task.effective_timezone)
            except Exception:
                zone = None
            now = _tz.now().astimezone(zone) if zone else _tz.localtime()
            target = now.replace(
                hour=task.run_time.hour,
                minute=task.run_time.minute,
                second=0,
                microsecond=0,
            )
            if target <= now:
                target += _dt.timedelta(days=1)
            task.run_at = target
        task.next_run = None
    elif task.run_mode == "now":
        task.run_at = None
        task.next_run = None
    else:  # recurring scheduled (interval/daily/weekly/monthly)
        task.run_at = None
        task.next_run = _compute_task_next_run(task)
    task.save(update_fields=["run_at", "next_run"])


class UpdateDeleteAITask(APIView):
    permission_classes = [IsAuthenticated, AITaskPerms]

    def put(self, request, pk):
        task = get_object_or_404(AITask.objects.select_related("agent"), pk=pk)
        if not _has_perm_on_agent(request.user, task.agent.agent_id):
            raise PermissionDenied()
        data = request.data.copy()
        if "machines" in data:
            clean_machines, err = _validate_ai_task_machines(
                request.user, task.agent.agent_id, data.get("machines")
            )
            if err is not None:
                return err
            data["machines"] = clean_machines
        serializer = AITaskSerializer(instance=task, data=data, partial=True)
        serializer.is_valid(raise_exception=True)
        obj = serializer.save(modified_by=request.user.username)
        _apply_once_schedule(obj)
        return Response("ok")

    def delete(self, request, pk):
        task = get_object_or_404(AITask.objects.select_related("agent"), pk=pk)
        # own-scope agent access OR the elevated "manage all AI tasks" permission
        if not (
            _can_manage_all_ai(request.user)
            or _has_perm_on_agent(request.user, task.agent.agent_id)
        ):
            raise PermissionDenied()
        task.delete()
        return Response("ok")


class RunAITaskNow(APIView):
    permission_classes = [IsAuthenticated, AITaskPerms]

    def post(self, request, pk):
        from core.tasks import run_ai_task

        task = get_object_or_404(AITask.objects.select_related("agent"), pk=pk)
        if not _has_perm_on_agent(request.user, task.agent.agent_id):
            raise PermissionDenied()
        run_ai_task.delay(pk, triggered_by="manual")
        return Response("Task queued to run now")


class AITaskRuns(APIView):
    """List run history for a task, or all recent runs for an agent."""

    permission_classes = [IsAuthenticated, AITaskPerms]

    def get(self, request):
        from django.db.models import Q
        from agents.models import Agent

        permitted = Agent.objects.filter_by_role(request.user)  # type: ignore
        # runs belong to a task (task.agent) or a bulk command (agent set directly)
        qs = AITaskRun.objects.select_related(
            "task", "task__agent", "bulk", "agent"
        ).filter(Q(agent__in=permitted) | Q(task__agent__in=permitted))
        task_id = request.query_params.get("task_id")
        bulk_id = request.query_params.get("bulk_id")
        agent_id = request.query_params.get("agent_id")
        client_id = request.query_params.get("client")
        site_id = request.query_params.get("site")
        if task_id:
            qs = qs.filter(task_id=task_id)
        elif bulk_id:
            qs = qs.filter(bulk_id=bulk_id)
        elif agent_id:
            qs = qs.filter(
                Q(agent__agent_id=agent_id) | Q(task__agent__agent_id=agent_id)
            )
        elif client_id:
            qs = qs.filter(
                Q(agent__site__client_id=client_id)
                | Q(task__agent__site__client_id=client_id)
            )
        elif site_id:
            qs = qs.filter(
                Q(agent__site_id=site_id) | Q(task__agent__site_id=site_id)
            )
        return Response(AITaskRunSerializer(qs[:500], many=True).data)


class AIHistoryScope(APIView):
    """Aggregated chat-session history for a whole client or site (every machine
    under it), so an operator can review all AI activity in one place."""

    permission_classes = [IsAuthenticated, AITaskPerms]

    def get(self, request):
        import requests as _requests
        from agents.models import Agent

        permitted = Agent.objects.filter_by_role(request.user)  # type: ignore
        client_id = request.query_params.get("client")
        site_id = request.query_params.get("site")
        if client_id:
            agents = permitted.filter(site__client_id=client_id)
        elif site_id:
            agents = permitted.filter(site_id=site_id)
        else:
            return Response({"sessions": []})
        amap = {a.agent_id: a.hostname for a in agents}
        if not amap:
            return Response({"sessions": []})
        bridge = getattr(settings, "PI_BRIDGE_URL", "http://127.0.0.1:8787")
        try:
            r = _requests.get(
                f"{bridge}/pi/history_bulk",
                params={"agent_ids": ",".join(amap.keys())},
                timeout=20,
            )
            data = r.json()
        except Exception:
            data = {"sessions": []}
        # Same rule as the per-device tab (AgentPiHistory): cost comes from the ledger,
        # and a conversation whose transcript was deleted still shows what it spent.
        from core.models import AISpendEntry, session_spend_map

        spend = session_spend_map(AISpendEntry.objects.filter(agent__agent_id__in=amap))
        sessions = data.get("sessions") or []
        for s in sessions:
            s["hostname"] = amap.get(s.get("agent_id"), "")
            row = spend.pop(s.get("session_id") or "", None)
            s["cost"] = round(row["cost"], 6) if row else 0.0
            s["cost_turns"] = row["turns"] if row else 0
            if row:
                s["cost_models"] = row["models"]
                s["cost_recovered"] = row["backfilled"]
        if spend:
            # Rows we could not match to a live session: attribute them by agent so the
            # money still appears against the right machine.
            by_agent = {
                r["session_id"]: r["agent__agent_id"]
                for r in AISpendEntry.objects.filter(agent__agent_id__in=amap)
                .values("session_id", "agent__agent_id")
                .distinct()
            }
            for sid, row in spend.items():
                aid = by_agent.get(sid, "")
                sessions.append({
                    "session_id": sid,
                    "agent_id": aid,
                    "hostname": amap.get(aid, ""),
                    "name": "(transcript deleted)",
                    "label": "",
                    "user": row["actor"],
                    "model": (row["models"] or [""])[0],
                    "started": row["first"].isoformat() if row["first"] else "",
                    "last_activity": row["last"].isoformat() if row["last"] else "",
                    "last_message": "",
                    "multi": False,
                    "transcript_deleted": True,
                    "cost": round(row["cost"], 6),
                    "cost_turns": row["turns"],
                    "cost_models": row["models"],
                    "cost_recovered": row["backfilled"],
                })
        data["sessions"] = sessions
        return Response(data)


class AITaskRunLive(APIView):
    """Return live progress for an in-flight run (from redis, written by the
    bridge), falling back to the persisted run record when finished."""

    permission_classes = [IsAuthenticated, AITaskPerms]

    def get(self, request, run_id):
        import json as _json

        from redis import from_url

        live = None
        try:
            with from_url(
                f"redis://{settings.REDIS_HOST}:6379", decode_responses=True
            ) as conn:
                raw = conn.get(f"pi_run:{run_id}")
            if raw:
                live = _json.loads(raw)
        except Exception:
            live = None

        run = AITaskRun.objects.select_related("task__agent", "agent").filter(
            run_id=run_id
        ).first()
        # only expose runs on agents this user is allowed to see
        run_agent = run.get_agent() if run else None
        if run_agent and not _has_perm_on_agent(request.user, run_agent.agent_id):
            raise PermissionDenied()
        return Response(
            {
                "live": live,
                "run": AITaskRunSerializer(run).data if run else None,
            }
        )


class AISendEmail(APIView):
    """Send a plain-text email through the RMM server's configured SMTP.

    Called by the pi-trmm-bridge (X-API-KEY service auth) on behalf of the AI
    assistant (chat or scheduled AI task) when the operator asks for results
    to be emailed. Uses the exact same SMTP settings as TRMM alerting.
    """

    permission_classes = [IsAuthenticated]

    MAX_RECIPIENTS = 10
    MAX_SUBJECT = 200
    MAX_BODY = 100_000
    MAX_ATTACH_B64 = 34_000_000          # ~25 MB decoded

    def post(self, request):
        from django.core.exceptions import ValidationError
        from django.core.validators import validate_email

        from logs.models import DebugLog

        core = get_core_settings()
        if not core.ai_module_enabled:
            return notify_error("AI module is disabled.")
        if not core.email_is_configured:
            return notify_error(
                "SMTP is not configured in TRMM global settings (Settings > Global Settings > Email Alerts)."
            )

        raw_to = request.data.get("to") or ""
        if isinstance(raw_to, str):
            recipients = [
                e.strip()
                for e in raw_to.replace(";", ",").split(",")
                if e.strip()
            ]
        elif isinstance(raw_to, list):
            recipients = [str(e).strip() for e in raw_to if str(e).strip()]
        else:
            recipients = []

        if not recipients or len(recipients) > self.MAX_RECIPIENTS:
            return notify_error(
                f"Provide between 1 and {self.MAX_RECIPIENTS} recipient email addresses."
            )
        for e in recipients:
            try:
                validate_email(e)
            except ValidationError:
                return notify_error(f"Invalid email address: {e}")

        # ---- optional attachment ------------------------------------------
        # Sent as base64 by the bridge, whose capture store holds the bytes. The AI never
        # handles the content (a 500KB export would not survive its context), so this is
        # the only path by which a large file can be emailed at all.
        import base64 as _b64
        import re as _re

        att_b64 = str(request.data.get("attachment_base64") or "")
        att_name = str(request.data.get("attachment_filename") or "").strip()[:180]
        att_mime = str(request.data.get("attachment_mimetype") or "").strip()[:100]
        attachment = None
        if att_b64:
            if not att_name:
                return notify_error("attachment_filename is required when sending an attachment.")
            if len(att_b64) > self.MAX_ATTACH_B64:
                return notify_error(
                    f"Attachment is too large ({len(att_b64)} base64 chars); "
                    f"limit is {self.MAX_ATTACH_B64}."
                )
            try:
                attachment = _b64.b64decode(att_b64, validate=True)
            except Exception:
                return notify_error("attachment_base64 is not valid base64.")
            # Path traversal and control characters have no business in a filename.
            att_name = _re.sub(r"[\\/]+", "_", att_name)
            att_name = _re.sub(r"[\x00-\x1f]", "", att_name) or "attachment"
            if not att_mime:
                ext = att_name.rsplit(".", 1)[-1].lower() if "." in att_name else ""
                att_mime = {
                    "csv": "text/csv", "txt": "text/plain", "log": "text/plain",
                    "json": "application/json", "xml": "application/xml",
                    "html": "text/html", "pdf": "application/pdf", "zip": "application/zip",
                    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    "xls": "application/vnd.ms-excel",
                }.get(ext, "application/octet-stream")

        subject = str(request.data.get("subject") or "").strip()[: self.MAX_SUBJECT]
        body = str(request.data.get("body") or "")[: self.MAX_BODY]
        # Optional HTML body -> sent as multipart/alternative (plain `body` is the
        # fallback). The AI supplies fully-formed HTML with INLINE styles.
        html_body = str(request.data.get("html") or "")[: self.MAX_BODY] or None
        if not subject or not body:
            return notify_error("Both subject and body are required.")

        # ---- From address + display name ----------------------------------
        # Rules (server decides; the model cannot freely spoof From identity):
        #  1. actor_email (tech driving the chat) whose domain is in
        #     ai_mail_tech_from_domains  -> send AS that tech so replies hit them
        #     Display name: ALWAYS the tech's real name (never a model invention,
        #     never the generic SMTP brand name).
        #  2. explicit from_address with @ only if its domain is the SMTP domain
        #     OR an allowlisted tech-from domain
        #  3. bare local-part            -> <local>@<smtp domain>
        #  4. nothing                    -> pi-<job_ref|random>@<smtp domain>
        # For 2/3/4 (system / random / non-tech From): display name is the
        # configured SMTP brand ("BlueCloud Support" / smtp_from_name). The model
        # may not invent a From display name on any path.
        import re
        import secrets

        smtp_domain = (core.smtp_from_email or "").split("@")[-1].strip().lower()
        # Brand name for non-personal (system/random pi-*) From on AI mail only.
        # Deliberately NOT smtp_from_name ("BlueCloud RMM") — that's for RMM alerts.
        brand_from_name = "BlueCloud Support"
        raw_from = str(request.data.get("from_address") or "").strip()
        # Model-supplied from_name is intentionally ignored (it was inventing
        # "BlueCloud Technical Documentation" etc.). Identity is server policy.
        actor_email = str(request.data.get("actor_email") or "").strip()
        actor_name = str(request.data.get("actor_name") or "").strip()[:120]
        tech_domains = [
            str(d).strip().lower()
            for d in (getattr(core, "ai_mail_tech_from_domains", None) or [])
            if str(d).strip()
        ]

        def _domain_of(addr: str) -> str:
            return addr.rsplit("@", 1)[-1].strip().lower() if "@" in addr else ""

        def _allowed_send_domain(domain: str) -> bool:
            if not domain:
                return False
            if smtp_domain and domain == smtp_domain:
                return True
            return domain in tech_domains

        def _resolve_tech_display_name(email: str, hint: str) -> str:
            """Prefer the session-provided name; else look up the RMM user."""
            if hint:
                return hint
            try:
                from accounts.models import User

                u = (
                    User.objects.filter(email__iexact=email)
                    .exclude(email="")
                    .order_by("id")
                    .first()
                )
                if u:
                    full = (u.get_full_name() or "").strip()
                    if full:
                        return full[:120]
                    if u.username:
                        return str(u.username)[:120]
            except Exception:
                pass
            # last resort: local-part of the email, title-cased
            local = email.split("@", 1)[0].replace(".", " ").replace("_", " ").strip()
            return (local.title() if local else brand_from_name)[:120]

        from_address = None
        from_name = None
        used_tech_from = False
        # 1) Tech From when allowlisted — display name is ALWAYS the tech
        if actor_email and "@" in actor_email:
            try:
                validate_email(actor_email)
            except ValidationError:
                actor_email = ""
            if actor_email and _domain_of(actor_email) in tech_domains:
                from_address = actor_email
                from_name = _resolve_tech_display_name(actor_email, actor_name)
                used_tech_from = True

        # 2/3/4) fallbacks — system/random From uses the brand display name
        if not from_address:
            if raw_from and "@" in raw_from:
                if not _allowed_send_domain(_domain_of(raw_from)):
                    return notify_error(
                        f"from_address domain not allowed: {raw_from}. "
                        f"Allowed domains: {', '.join([smtp_domain] + tech_domains) if smtp_domain else ', '.join(tech_domains) or '(none)'}"
                    )
                from_address = raw_from
                # If they explicitly pointed at the tech's own address, still use tech name
                if (
                    actor_email
                    and from_address.lower() == actor_email.lower()
                    and _domain_of(from_address) in tech_domains
                ):
                    from_name = _resolve_tech_display_name(actor_email, actor_name)
                    used_tech_from = True
                else:
                    from_name = brand_from_name
            else:
                if raw_from:
                    local = raw_from
                else:
                    job_ref = str(request.data.get("job_ref") or "").strip()
                    base = job_ref or secrets.token_hex(4)
                    local = f"pi-{base}"
                # sanitize local part to valid email-local characters
                local = re.sub(r"[^A-Za-z0-9._+-]", "", local)[:64] or f"pi-{secrets.token_hex(4)}"
                if not smtp_domain:
                    return notify_error(
                        "SMTP from-address has no domain configured; cannot build a From address."
                    )
                from_address = f"{local}@{smtp_domain}"
                from_name = brand_from_name

        if not from_name:
            from_name = brand_from_name

        try:
            validate_email(from_address)
        except ValidationError:
            return notify_error(f"Invalid From address: {from_address}")

        # test=True makes send_mail return the REAL smtp error on failure
        # (with test=False it always returns ok); behavior is otherwise identical.
        msg, ok = core.send_mail(
            subject,
            body,
            override_recipients=recipients,
            override_from=from_address,
            override_from_name=from_name,
            html_body=html_body,
            attachment=attachment,
            attachment_filename=att_name if attachment else None,
            attachment_mimetype=att_mime if attachment else None,
            test=True,
        )
        if not ok:
            return notify_error(f"Email send failed: {msg}")

        DebugLog.info(
            message=f"AI assistant sent email to {', '.join(recipients)} from "
            f"{from_name} <{from_address}>: "
            f"{subject} (requested by {request.user.username}"
            + (f"; actor={actor_email}" if actor_email else "")
            + (f"; tech_from={used_tech_from}")
            + ")"
            + (f" [attachment: {att_name}, {len(attachment)} bytes]" if attachment else "")
        )
        return Response(
            {
                "ok": True,
                "detail": (
                    f"Email sent to {', '.join(recipients)} from "
                    f"{from_name} <{from_address}>"
                    + (
                        f" with attachment {att_name} ({len(attachment)} bytes)"
                        if attachment
                        else ""
                    )
                ),
                "from_address": from_address,
                "from_name": from_name,
            }
        )


class AIRmmClients(APIView):
    """GET /core/ai/rmm-clients/?q=<name filter>  - every RMM client with site and device
    counts, plus totals. Read-only, for the Pi bridge's list_rmm_clients tool.

    Scoped by the caller's role (filter_by_role) exactly like the dashboard, so it can
    never show a client the calling account could not already see. Carries no device
    detail - get_device_hardware and find_devices are for that.
    """

    permission_classes = [IsAuthenticated]

    def get(self, request):
        from django.db.models import Count, Q

        from agents.models import Agent
        from clients.models import Client
        from tacticalrmm.constants import AgentMonType

        q = (request.query_params.get("q") or "").strip()
        clients = Client.objects.filter_by_role(request.user).order_by("name")  # type: ignore
        if q:
            clients = clients.filter(name__icontains=q)
        clients = clients.annotate(n_sites=Count("sites", distinct=True))
        counts = {
            row["site__client_id"]: row
            for row in Agent.objects.filter_by_role(request.user)  # type: ignore
            .values("site__client_id")
            .annotate(
                devices=Count("id"),
                servers=Count("id", filter=Q(monitoring_type=AgentMonType.SERVER)),
                workstations=Count("id", filter=Q(monitoring_type=AgentMonType.WORKSTATION)),
            )
        }
        out = []
        for c in clients:
            n = counts.get(c.id, {})
            out.append({
                "id": c.id,
                "name": c.name,
                "sites": c.n_sites,
                "devices": n.get("devices", 0),
                "servers": n.get("servers", 0),
                "workstations": n.get("workstations", 0),
            })
        return Response({
            "total_clients": len(out),
            "total_sites": sum(x["sites"] for x in out),
            "total_devices": sum(x["devices"] for x in out),
            "clients_with_no_devices": sum(1 for x in out if not x["devices"]),
            "filter": q or None,
            "clients": out,
        })


class AIDeviceNote(APIView):
    """Durable per-device memory for Pi.dev AI.

    - GET  ?agent_id=<id>    -> {"notes": "..."}  (UI view + bridge session start)
    - POST {agent_id, note}  -> append ONE timestamped note (pi-trmm-bridge
                                save_device_note tool)
    - PUT  {agent_id, notes} -> replace the whole notes blob (UI editor)

    The notes are injected into the AI's system prompt so future runs start with
    context saved during earlier runs (device roles, key paths, quirks, fixes).
    Bounded so the prompt stays small; oldest entries are dropped first.
    """

    permission_classes = [IsAuthenticated]
    # Keep device memory BRIEF so it never clogs the AI prompt: each note is one
    # short line, and the whole blob is bounded (oldest entries drop first).
    MAX_NOTES = 1500  # total characters kept per device
    MAX_NOTE_LEN = 200  # max characters per single note (longer is truncated)

    def _agent(self, request):
        from agents.models import Agent

        agent_id = request.data.get("agent_id") or request.query_params.get("agent_id")
        if not agent_id:
            return None, notify_error("agent_id is required.")
        agent = get_object_or_404(Agent, agent_id=agent_id)
        if not _has_perm_on_agent(request.user, agent.agent_id):
            raise PermissionDenied()
        return agent, None

    def get(self, request):
        agent, err = self._agent(request)
        if err:
            return err
        return Response({"agent_id": agent.agent_id, "notes": agent.ai_notes or ""})

    @staticmethod
    def _body(line):
        # the note text, ignoring any leading "[date] " prefix
        line = line.strip()
        return (line.split("] ", 1)[-1] if line.startswith("[") else line).strip().lower()

    def post(self, request):
        agent, err = self._agent(request)
        if err:
            return err
        # Enforce brevity: collapse ALL whitespace/newlines to one line, then cap.
        note = " ".join(str(request.data.get("note") or "").split()).strip()
        note = note[: self.MAX_NOTE_LEN].strip()
        if not note:
            return notify_error("note is required.")
        existing = (agent.ai_notes or "").strip()
        lines = [ln for ln in existing.splitlines() if ln.strip()]
        # skip near-duplicates (same text ignoring the [date] prefix)
        if note.lower() in {self._body(ln) for ln in lines}:
            return Response({"ok": True, "notes": existing, "skipped": "duplicate"})
        lines.append(f"[{djangotime.now().strftime('%Y-%m-%d')}] {note}")
        # bound the total; drop oldest lines first until within the cap
        while len(lines) > 1 and len("\n".join(lines)) > self.MAX_NOTES:
            lines.pop(0)
        agent.ai_notes = "\n".join(lines)[-self.MAX_NOTES:]
        agent.save(update_fields=["ai_notes"])
        return Response({"ok": True, "notes": agent.ai_notes})

    def put(self, request):
        agent, err = self._agent(request)
        if err:
            return err
        # human-curated edit: keep line structure but enforce the same total cap
        notes = str(request.data.get("notes") or "").strip()[: self.MAX_NOTES]
        agent.ai_notes = notes
        agent.save(update_fields=["ai_notes"])
        return Response({"ok": True, "notes": agent.ai_notes})
class AITicketConsole(APIView):
    """Pi AI Ticket Console (Tools menu): list every ticket the AI has touched,
    newest-worked first, with what it did + the link to open its chat."""

    permission_classes = [IsAuthenticated, PiPerms]

    def get(self, request):
        from django.conf import settings as dj_settings

        from core.models import AIDecisionRequest, AITicketState

        base = (
            dj_settings.CORS_ORIGIN_WHITELIST[0]
            if getattr(dj_settings, "CORS_ORIGIN_WHITELIST", None) else ""
        )
        toks, ctxs = {}, {}
        for d in AIDecisionRequest.objects.order_by("id").values("ticket_ref", "token", "context"):
            toks[d["ticket_ref"]] = d["token"]
            ctxs[d["ticket_ref"]] = d["context"] or {}
        from django.db.models.functions import Coalesce

        # Newest-worked first, by when the AI actually triaged/acted (not bookkeeping saves).
        states = list(
            AITicketState.objects.annotate(worked=Coalesce("last_triaged", "updated"))
            .order_by("-worked")[:500]
        )
        # Batch-fetch the current Odoo stage for these tickets (one bridge call, cached 10 s
        # so reopening or refreshing the console does not pay the Odoo round trip again).
        import hashlib

        from django.core.cache import cache

        stages = {}
        try:
            import requests as _requests

            refs_sig = hashlib.md5(",".join(str(s.ticket_ref) for s in states).encode()).hexdigest()[:16]
            ck = f"ai_ticket_console_stages:{refs_sig}"
            stages = cache.get(ck)
            if stages is None:
                core = get_core_settings()
                bridge = getattr(dj_settings, "PI_BRIDGE_URL", "http://127.0.0.1:8787")
                resp = _requests.post(
                    f"{bridge}/pi/ticket-stages",
                    json={
                        "refs": [s.ticket_ref for s in states],
                        "helpdesk_api": {
                            "base_url": core.ai_helpdesk_api_base_url or "",
                            "api_key": core.ai_helpdesk_api_key or "",
                        },
                        "helpdesk_code": core.ai_helpdesk_code or "",
                    },
                    timeout=(5, 30),
                )
                stages = (resp.json() or {}).get("stages") or {}
                if stages:
                    cache.set(ck, stages, 10)
        except Exception:
            stages = {}

        # A ticket DELETED in Odoo won't come back in the stage batch. If we got a real
        # batch (at least one stage resolved), drop our stale rows for any requested ref
        # that's missing - so the console never shows a deleted ticket. If the batch is
        # empty (fetch failed / helpdesk not configured) we touch nothing (safe).
        if stages:
            present = set(stages.keys())
            deleted_refs = [s.ticket_ref for s in states if s.ticket_ref not in present]
            if deleted_refs:
                dset = set(deleted_refs)
                AITicketState.objects.filter(ticket_ref__in=deleted_refs).delete()
                AIDecisionRequest.objects.filter(ticket_ref__in=deleted_refs).delete()
                states = [s for s in states if s.ticket_ref not in dset]

        # stages[ref] is {stage, assignee} (older builds returned a bare stage string).
        def _stage(ref):
            v = stages.get(ref)
            if isinstance(v, dict):
                return v.get("stage", ""), v.get("assignee", ""), bool(v.get("assignee_is_bot"))
            return (v or ""), "", False

        # RECONCILE against Odoo (source of truth): if a ticket is Cancelled/Closed/Done
        # in Odoo but our AI status doesn't reflect a matching terminal state, sync it -
        # so the console never shows a closed ticket as "needs input" etc.
        # AUTOMATION STATUSES ARE LEFT ALONE (owner, 2026-10-15). "auto_closed" et al. say more than
        # "closed": they say the AUTOMATION resolved it, and the reply handler keys off exactly that
        # (core/tasks.py: a "thanks, it's working" reply to an auto_closed ticket is re-closed by
        # itself). Rewriting them to "closed" every time someone opened this console is why
        # TICKET/62724's "the webpage is running again. Thanks" was re-worked and left for a tech.
        # A closed stage is consistent with them, so there is nothing to reconcile.
        automation_done = {"auto_closed", "auto_closed_duplicate", "auto_replied"}

        def _terminal(stage):
            s = (stage or "").lower()
            if "cancel" in s:
                return "cancelled", {"cancelled", "cancelled_clean"}
            if "closed" in s:  # Closed + AI Closed
                return "closed", {"closed", "resolved"} | automation_done
            if "done" in s or "billing" in s:
                return "done", {"done", "closed"} | automation_done
            return None, None

        reconciled = []
        for st in states:
            canon, ok_set = _terminal(_stage(st.ticket_ref)[0])
            if canon and st.status not in ok_set:
                st.status = canon
                reconciled.append(st)
        if reconciled:
            AITicketState.objects.bulk_update(reconciled, ["status"])

        rows = []
        for st in states:
            ctx = ctxs.get(st.ticket_ref, {})
            tok = toks.get(st.ticket_ref)
            rows.append({
                "ticket_ref": st.ticket_ref,
                "subject": st.subject,
                "client": ctx.get("client") or "",
                "device": ctx.get("affected_device") or "",
                "requester": st.requester,
                "status": st.status,
                "odoo_status": _stage(st.ticket_ref)[0],
                "assigned_to": _stage(st.ticket_ref)[1],
                "assigned_to_bot": _stage(st.ticket_ref)[2],
                "classification": st.classification,
                "is_alert": st.is_alert,
                "summary": st.summary,
                "proposed_action": st.proposed_action,
                "updated": (st.last_triaged or st.updated).isoformat() if (st.last_triaged or st.updated) else "",
                "token": tok,
                "decision_url": (f"{base}/ai-decision/{tok}" if (base and tok) else ""),
            })
        return Response(rows)


class AITicketConsoleItem(APIView):
    """Detail for one ticket (what the AI did = the decision thread) + auto-resolve."""

    permission_classes = [IsAuthenticated, PiPerms]

    def get(self, request, ticket_ref):
        from core.models import AIDecisionRequest, AITicketState

        st = get_object_or_404(AITicketState, ticket_ref=ticket_ref)
        dr = AIDecisionRequest.objects.filter(ticket_ref=ticket_ref).order_by("-id").first()
        return Response({
            "ticket_ref": st.ticket_ref, "subject": st.subject, "status": st.status,
            "classification": st.classification, "summary": st.summary,
            "proposed_action": st.proposed_action, "is_alert": st.is_alert,
            "messages": (dr.messages if dr else []) or [],
            "context": (dr.context if dr else {}) or {},
        })

    def post(self, request, ticket_ref):
        # Kick off a read-only AI auto-resolve attempt (writes an internal note).
        from core.models import AITicketState
        from core.tasks import attempt_ai_ticket_resolve

        get_object_or_404(AITicketState, ticket_ref=ticket_ref)
        attempt_ai_ticket_resolve.delay(ticket_ref)
        return Response({"queued": True})


class AITicketCompletionStart(APIView):
    """Ticket Console magic button: start a "Complete this ticket" run.

    POST {mode: "readonly"|"fix"}. `readonly` investigates and reports; `fix` may also run the
    reviewed fixes of the subject that matched. Both hand back proposed procedures + an automation
    rule for a person to approve (see AITicketCompletionApprove).
    """

    permission_classes = [IsAuthenticated, PiPerms]

    def post(self, request, ticket_ref):
        import uuid

        from core.models import AITicketCompletion, AITicketState
        from core.serializers import AITicketCompletionSerializer
        from core.tasks import run_ai_ticket_completion

        ref = str(ticket_ref or "").strip()
        if not AITicketState.objects.filter(ticket_ref=ref).exists():
            return Response({"error": f"{ref} is not a ticket the console knows about"}, status=404)
        mode = str(request.data.get("mode") or "readonly").lower()
        if mode not in ("readonly", "fix"):
            return Response({"error": "mode must be 'readonly' or 'fix'"}, status=400)
        running = AITicketCompletion.objects.filter(ticket_ref=ref, status="running").first()
        if running:
            return Response({"error": "a completion run is already in progress for this ticket",
                             **AITicketCompletionSerializer(running).data}, status=409)
        comp = AITicketCompletion.objects.create(
            ticket_ref=ref, mode=mode, started_by=request.user.username, run_id=uuid.uuid4().hex,
        )
        run_ai_ticket_completion.delay(comp.pk)
        return Response(AITicketCompletionSerializer(comp).data)


class AITicketCompletionDetail(APIView):
    """One completion run, plus the live progress from redis while it is still running."""

    permission_classes = [IsAuthenticated, PiPerms]

    def get(self, request, pk):
        import json as _json

        from core.models import AITicketCompletion
        from core.serializers import AITicketCompletionSerializer

        comp = get_object_or_404(AITicketCompletion, pk=pk)
        live = None
        try:
            from redis import from_url

            with from_url(f"redis://{settings.REDIS_HOST}:6379", decode_responses=True) as conn:
                raw = conn.get(f"pi_completion:{comp.run_id}")
            if raw:
                live = _json.loads(raw)
        except Exception:
            live = None
        return Response({**AITicketCompletionSerializer(comp).data, "live": live})


class AITicketCompletionApprove(APIView):
    """Approve the reusable artifacts a successful run proposed: save the procedures and the rule."""

    permission_classes = [IsAuthenticated, PiPerms]

    def post(self, request, pk):
        from core.ai_completion import apply_artifacts
        from core.models import AITicketCompletion
        from core.serializers import AITicketCompletionSerializer

        comp = get_object_or_404(AITicketCompletion, pk=pk)
        if comp.status != "awaiting_review":
            return Response({"error": f"this run is {comp.status}, not awaiting review"}, status=400)
        result = apply_artifacts(comp)
        return Response({**AITicketCompletionSerializer(comp).data, **result})


class AITicketCompletionDecline(APIView):
    """Reject the proposed artifacts. The run itself still happened; nothing reusable is saved."""

    permission_classes = [IsAuthenticated, PiPerms]

    def post(self, request, pk):
        from core.models import AITicketCompletion
        from core.serializers import AITicketCompletionSerializer

        comp = get_object_or_404(AITicketCompletion, pk=pk)
        if comp.status != "awaiting_review":
            return Response({"error": f"this run is {comp.status}, not awaiting review"}, status=400)
        comp.status = "declined"
        comp.save(update_fields=["status", "updated"])
        return Response(AITicketCompletionSerializer(comp).data)


class AITicketCompletionAttemptFix(APIView):
    """After a read-only run, start a Fix & Report run carrying its findings as context."""

    permission_classes = [IsAuthenticated, PiPerms]

    def post(self, request, pk):
        import uuid

        from core.models import AITicketCompletion
        from core.serializers import AITicketCompletionSerializer
        from core.tasks import run_ai_ticket_completion

        prev = get_object_or_404(AITicketCompletion, pk=pk)
        running = AITicketCompletion.objects.filter(ticket_ref=prev.ticket_ref, status="running").first()
        if running:
            return Response({"error": "a completion run is already in progress for this ticket",
                             **AITicketCompletionSerializer(running).data}, status=409)
        comp = AITicketCompletion.objects.create(
            ticket_ref=prev.ticket_ref, mode="fix", started_by=request.user.username,
            run_id=uuid.uuid4().hex, subject=prev.subject,
            prior_findings=(prev.summary or "")[:6000],
        )
        run_ai_ticket_completion.delay(comp.pk)
        return Response(AITicketCompletionSerializer(comp).data)


class AIReportSchedules(APIView):
    """Operator-defined reports: list and create. The '+' in Global Settings posts here."""

    permission_classes = [IsAuthenticated, PiPerms]

    def get(self, request):
        from core.models import AIReportSchedule
        from core.serializers import AIReportScheduleSerializer

        return Response(AIReportScheduleSerializer(AIReportSchedule.objects.all(), many=True).data)

    def post(self, request):
        from core.serializers import AIReportScheduleSerializer

        data = dict(request.data)
        data["created_by"] = request.user.username
        ser = AIReportScheduleSerializer(data=data)
        ser.is_valid(raise_exception=True)
        ser.save()
        return Response(ser.data)


class AIReportScheduleDetail(APIView):
    """Edit, delete, or send one immediately (the 'send now' button)."""

    permission_classes = [IsAuthenticated, PiPerms]

    def put(self, request, pk):
        from core.models import AIReportSchedule
        from core.serializers import AIReportScheduleSerializer

        sch = get_object_or_404(AIReportSchedule, pk=pk)
        ser = AIReportScheduleSerializer(instance=sch, data=request.data, partial=True)
        ser.is_valid(raise_exception=True)
        ser.save()
        return Response(ser.data)

    def delete(self, request, pk):
        from core.models import AIReportSchedule

        get_object_or_404(AIReportSchedule, pk=pk).delete()
        return Response("ok")

    def post(self, request, pk):
        """Send it now, without disturbing its schedule state.

        Handed to Celery rather than run here. These reports take four to six minutes, and
        uwsgi's harakiri is 300s, so running one inline gets the worker killed part-way and
        the email never goes out while the UI shows a 502. The task owns stamping last_run
        and last_result, so the result still lands on the schedule row either way.
        """
        from core.models import AIReportSchedule
        from core.tasks import run_ai_report_now

        sch = get_object_or_404(AIReportSchedule, pk=pk)
        rcpt = sch.recipients or ""
        to = [x.strip() for x in rcpt.replace(";", ",").split(",") if x.strip()]
        if not to:
            return notify_error("This report has no recipients yet.")

        run_ai_report_now.delay(sch.pk)
        return Response(
            f"Started - {sch.name} is generating now and will be emailed to "
            f"{', '.join(to)} in a few minutes. The result appears on this row when it finishes."
        )


class AISpendEntryView(APIView):
    """Record one billed AI turn in the spend ledger (see core.models.AISpendEntry).

    Posted fire-and-forget by the bridge as each turn settles, so the ledger is current
    without a backfill. Idempotent on (session_id, turn_index): a retry cannot double-bill.

    Every dollar field is stored exactly as the pi runtime reported it. This endpoint does
    NOT price anything itself - see the accounting rule on the model.
    """

    permission_classes = [IsAuthenticated, PiPerms]

    def get(self, request):
        """Running total for one window (a chat, a ticket, or every chat on one device).

        The live meter is in-memory and dies on refresh; this is what restocks it.
        GET /core/ai/spend-entry/?session_id=<pi session id>   <- ONE conversation
        GET /core/ai/spend-entry/?ticket_ref=TICKET/60427      <- every chat on a ticket
        GET /core/ai/spend-entry/?agent_id=<uuid>              <- every chat on a device

        session_id is what the chat window meters: a NEW conversation must start at
        $0.00 even on a device that has spent hundreds, while a resumed conversation
        must restock its own spend after a refresh. The device/ticket totals stay
        available (and are shown next to the per-chat figure) for billing.
        """
        from django.db.models import Count, DecimalField, Max, Sum, Value
        from django.db.models.functions import Coalesce

        from core.models import AISpendEntry, session_scope_q

        session_id = str(request.query_params.get("session_id") or "").strip()
        ticket = str(request.query_params.get("ticket_ref") or "").strip()
        agent_id = str(request.query_params.get("agent_id") or "").strip()
        if session_id:
            rows = AISpendEntry.objects.filter(session_scope_q(session_id))
        elif ticket:
            rows = AISpendEntry.objects.filter(ticket_ref=ticket)
        elif agent_id:
            rows = AISpendEntry.objects.filter(agent__agent_id=agent_id)
        else:
            return notify_error("session_id, ticket_ref or agent_id is required")

        money = DecimalField(max_digits=18, decimal_places=10)
        zero = Value(0, output_field=money)
        sums = {
            "cost_total": Coalesce(Sum("cost_total"), zero),
            "cost_input": Coalesce(Sum("cost_input"), zero),
            "cost_output": Coalesce(Sum("cost_output"), zero),
            "cost_cache_read": Coalesce(Sum("cost_cache_read"), zero),
            "cost_cache_write": Coalesce(Sum("cost_cache_write"), zero),
            "input_tokens": Coalesce(Sum("input_tokens"), Value(0)),
            "output_tokens": Coalesce(Sum("output_tokens"), Value(0)),
            "cache_read_tokens": Coalesce(Sum("cache_read_tokens"), Value(0)),
            "cache_write_tokens": Coalesce(Sum("cache_write_tokens"), Value(0)),
            "reasoning_tokens": Coalesce(Sum("reasoning_tokens"), Value(0)),
            "turns": Count("id"),
        }
        tot = rows.aggregate(**sums)
        by_model = list(
            rows.values("provider", "model_id")
            .annotate(cost=Coalesce(Sum("cost_total"), zero), turns=Count("id"))
            .order_by("-cost")
        )
        latest = rows.order_by("-at").values("context_tokens").first() or {}
        # Highest turn_index already written for THIS session. Rows are idempotent on
        # (session_id, turn_index), so a resumed chat must continue past the largest
        # index that exists - not past its row COUNT. They differ for sessions written
        # before per-session hydration, and a collision would silently drop a real
        # charge (get_or_create returns the old row and the new spend is lost).
        max_turn = rows.aggregate(n=Max("turn_index"))["n"] if session_id else None
        switch_agg = rows.filter(was_model_switch=True).aggregate(
            n=Count("id"),
            spend=Coalesce(Sum("cost_cache_write"), zero),
        )

        def f(v):
            return float(v or 0)

        return Response({
            # Which window these figures describe, so a caller that asked for a chat
            # cannot mistake them for the device total (or the reverse).
            "scope": "session" if session_id else ("ticket" if ticket else "agent"),
            "turns": tot["turns"],
            "cost_total": f(tot["cost_total"]),
            "spend": {
                "input": f(tot["cost_input"]),
                "output": f(tot["cost_output"]),
                "cacheRead": f(tot["cost_cache_read"]),
                "cacheWrite": f(tot["cost_cache_write"]),
            },
            "tokens": {
                "input": tot["input_tokens"] or 0,
                "output": tot["output_tokens"] or 0,
                "cacheRead": tot["cache_read_tokens"] or 0,
                "cacheWrite": tot["cache_write_tokens"] or 0,
                "reasoning": tot["reasoning_tokens"] or 0,
            },
            "by_model": [
                {
                    "model": (f"{r['provider']}/{r['model_id']}").strip("/") or "unknown",
                    "turns": r["turns"],
                    "cost": f(r["cost"]),
                }
                for r in by_model
                if r["model_id"] or r["provider"]
            ],
            "model_switches": switch_agg["n"] or 0,
            "switch_spend": f(switch_agg["spend"]),
            "context_tokens": int(latest.get("context_tokens") or 0),
            "max_turn_index": int(max_turn or 0),
            "pricing_known": not rows.filter(priced=False).exists(),
        })

    def post(self, request):
        from decimal import Decimal, InvalidOperation

        from django.utils.dateparse import parse_datetime

        from accounts.models import User
        from agents.models import Agent
        from core.models import AISpendEntry

        d = request.data
        session_id = str(d.get("session_id") or "").strip()[:64]
        if not session_id:
            return notify_error("session_id is required")
        try:
            turn_index = int(d.get("turn_index") or 0)
        except (TypeError, ValueError):
            turn_index = 0

        at = parse_datetime(str(d.get("at") or "")) or djangotime.now()

        def dec(v):
            try:
                return Decimal(str(v if v is not None else 0))
            except (InvalidOperation, ValueError):
                return Decimal(0)

        def pint(v):
            try:
                n = int(v or 0)
            except (TypeError, ValueError):
                return 0
            return n if n > 0 else 0

        actor = str(d.get("actor_username") or "").strip()
        user = User.objects.filter(username=actor).first() if actor else None

        agent = None
        agent_id = str(d.get("agent_id") or "").strip()
        if agent_id:
            # NOTE: Agent.client is a PROPERTY (it resolves through site.client), not a
            # field - passing it to .only() raises and produced a 500 that the bridge's
            # fire-and-forget write swallowed, so device-chat spend silently went
            # unrecorded. Follow the real relation instead.
            agent = Agent.objects.select_related("site__client").filter(
                agent_id=agent_id
            ).first()

        tokens = d.get("tokens") or {}
        cost = d.get("cost") or {}

        row, created = AISpendEntry.objects.get_or_create(
            session_id=session_id,
            turn_index=turn_index,
            defaults={
                "surface": str(d.get("surface") or "device_chat")[:20],
                "role": str(d.get("role") or "")[:32],
                "provider": str(d.get("provider") or "")[:50],
                "model_id": str(d.get("model_id") or "")[:255],
                "actor_user": user,
                "actor_username": actor[:150],
                "agent": agent,
                "agent_hostname": (str(d.get("agent_hostname") or "")
                                   or (agent.hostname if agent else ""))[:255],
                "client": (str(d.get("client") or "")
                           or (agent.site.client.name if agent else ""))[:255],
                "site": (str(d.get("site") or "")
                         or (agent.site.name if agent else ""))[:255],
                "ticket_ref": str(d.get("ticket_ref") or "")[:100],
                "input_tokens": pint(tokens.get("input")),
                "output_tokens": pint(tokens.get("output")),
                "cache_read_tokens": pint(tokens.get("cacheRead")),
                "cache_write_tokens": pint(tokens.get("cacheWrite")),
                "reasoning_tokens": pint(tokens.get("reasoning")),
                "total_tokens": pint(tokens.get("total")),
                "cost_input": dec(cost.get("input")),
                "cost_output": dec(cost.get("output")),
                "cost_cache_read": dec(cost.get("cacheRead")),
                "cost_cache_write": dec(cost.get("cacheWrite")),
                "cost_total": dec(cost.get("total")),
                "priced": bool(d.get("priced", True)),
                "context_tokens": pint(d.get("context_tokens")),
                "was_model_switch": bool(d.get("was_model_switch")),
                "at": at,
            },
        )
        return Response({"ok": True, "id": row.id, "deduped": not created})


class AISpendReport(APIView):
    """Aggregated spend for a time range, grouped however the report asks.

    GET /core/ai/spend-report/?start=<iso>&end=<iso>&group_by=day|client|user|model|surface|ticket
    Optional filters: client, user, model, surface.

    Returns totals plus the grouped rows, so the UI renders a table without doing maths.
    """

    permission_classes = [IsAuthenticated, PiPerms]

    GROUPS = {
        "day": "day",
        "client": "client",
        "user": "actor_username",
        "model": "model_id",
        "surface": "surface",
        "ticket": "ticket_ref",
    }

    def get(self, request):
        from django.db.models import Count, DecimalField, Sum, Value
        from django.db.models.functions import Coalesce, TruncDate
        from datetime import timedelta as dt_timedelta

        from django.utils.dateparse import parse_datetime

        from core.models import AISpendEntry

        q = request.query_params
        end = parse_datetime(str(q.get("end") or "")) or djangotime.now()
        start = parse_datetime(str(q.get("start") or "")) or (end - dt_timedelta(days=30))

        rows = AISpendEntry.objects.filter(at__gte=start, at__lte=end)
        for param, field in (("client", "client"), ("user", "actor_username"),
                             ("model", "model_id"), ("surface", "surface")):
            val = str(q.get(param) or "").strip()
            if val:
                rows = rows.filter(**{field: val})

        money = DecimalField(max_digits=18, decimal_places=10)
        sums = {
            "cost_total": Coalesce(Sum("cost_total"), Value(0), output_field=money),
            "cost_input": Coalesce(Sum("cost_input"), Value(0), output_field=money),
            "cost_output": Coalesce(Sum("cost_output"), Value(0), output_field=money),
            "cost_cache_read": Coalesce(Sum("cost_cache_read"), Value(0), output_field=money),
            "cost_cache_write": Coalesce(Sum("cost_cache_write"), Value(0), output_field=money),
            "input_tokens": Coalesce(Sum("input_tokens"), Value(0)),
            "output_tokens": Coalesce(Sum("output_tokens"), Value(0)),
            "cache_read_tokens": Coalesce(Sum("cache_read_tokens"), Value(0)),
            "cache_write_tokens": Coalesce(Sum("cache_write_tokens"), Value(0)),
            "turns": Count("id"),
        }

        group_by = str(q.get("group_by") or "day")
        field = self.GROUPS.get(group_by, "day")
        grouped = rows.annotate(day=TruncDate("at")) if field == "day" else rows
        buckets = list(
            grouped.values(field).annotate(**sums).order_by(
                "day" if field == "day" else "-cost_total"
            )
        )

        def f(v):
            return float(v or 0)

        totals = rows.aggregate(**sums)
        return Response({
            "start": start.isoformat(),
            "end": end.isoformat(),
            "group_by": group_by,
            "totals": {
                **{k: f(v) for k, v in totals.items() if k.startswith("cost_")},
                "turns": totals["turns"],
                "input_tokens": totals["input_tokens"],
                "output_tokens": totals["output_tokens"],
                "cache_read_tokens": totals["cache_read_tokens"],
                "cache_write_tokens": totals["cache_write_tokens"],
                "cost_per_turn": (f(totals["cost_total"]) / totals["turns"]) if totals["turns"] else 0,
                "unpriced_turns": rows.filter(priced=False).count(),
            },
            "rows": [
                {
                    "key": str(b[field]) if b[field] not in (None, "") else "(none)",
                    "turns": b["turns"],
                    "cost_total": f(b["cost_total"]),
                    "cost_input": f(b["cost_input"]),
                    "cost_output": f(b["cost_output"]),
                    "cost_cache_read": f(b["cost_cache_read"]),
                    "cost_cache_write": f(b["cost_cache_write"]),
                    "input_tokens": b["input_tokens"],
                    "output_tokens": b["output_tokens"],
                    "cache_read_tokens": b["cache_read_tokens"],
                    "cache_write_tokens": b["cache_write_tokens"],
                    "cost_per_turn": (f(b["cost_total"]) / b["turns"]) if b["turns"] else 0,
                }
                for b in buckets
            ],
        })


class AIWorkEntryView(APIView):
    """Record one burst of work as it happens (see TicketWorkEntry).

    Posted by the bridge when a chat burst ends, so the ledger is current without anyone
    running a backfill. Idempotent on (ticket/agent, actor, started_at): a retry cannot
    double-count time.
    """

    permission_classes = [IsAuthenticated, PiPerms]

    def post(self, request):
        from django.utils.dateparse import parse_datetime

        from accounts.models import User
        from core.models import TicketWorkEntry

        d = request.data
        started = parse_datetime(str(d.get("started_at") or ""))
        ended = parse_datetime(str(d.get("ended_at") or ""))
        if not started or not ended:
            return notify_error("started_at and ended_at are required (ISO 8601)")
        actor = str(d.get("actor_username") or "").strip()
        u = User.objects.filter(username=actor).first()
        ref = str(d.get("ticket_ref") or "")[:100]
        agent = str(d.get("agent_id") or "")[:200]
        existing = TicketWorkEntry.objects.filter(
            ticket_ref=ref, agent_id=agent, actor_username=actor, started_at=started).first()
        if existing:
            return Response({"ok": True, "id": existing.id, "deduped": True})
        row = TicketWorkEntry.objects.create(
            ticket_ref=ref, agent_id=agent,
            actor_kind=str(d.get("actor_kind") or "tech_via_ai")[:20],
            actor_user=u, actor_username=actor[:150],
            actor_display=((u.get_full_name() or u.username) if u else actor)[:200],
            surface=str(d.get("surface") or "ticket_chat")[:20],
            started_at=started, ended_at=ended,
            human_minutes=d.get("human_minutes"), ai_minutes=d.get("ai_minutes") or 0,
            confidence=str(d.get("confidence") or "measured")[:12],
            method=str(d.get("method") or "")[:120],
            evidence=d.get("evidence") or {},
            source=str(d.get("source") or "live")[:40],
            note=str(d.get("note") or "")[:400],
        )
        return Response({"ok": True, "id": row.id})


class AIActionCreditView(APIView):
    """Record that a HUMAN drove an AI-performed ticket action.

    Written by the bridge as it happens, because the helpdesk cannot know: every write is
    performed by the integration's API user, so "closed by the bot" is what gets stored whether
    the AI acted alone or a technician sat in the chat and directed it. The daily activity report
    reads this to credit the person instead of the machine.
    """

    permission_classes = [IsAuthenticated, PiPerms]

    def post(self, request):
        from django.utils import timezone as djangotime

        from accounts.models import User
        from core.models import AIActionCredit

        ref = str(request.data.get("ticket_ref") or "").strip()
        actor = str(request.data.get("actor_username") or "").strip()
        if not ref or not actor:
            return notify_error("ticket_ref and actor_username are required")
        u = User.objects.filter(username=actor).first()
        row = AIActionCredit.objects.create(
            ticket_ref=ref[:100],
            actor_user=u, actor_username=actor[:150],
            actor_display=((u.get_full_name() or u.username) if u else actor)[:200],
            action=str(request.data.get("action") or "other")[:40],
            surface=str(request.data.get("surface") or "decision_chat")[:20],
            session_id=str(request.data.get("session_id") or "")[:64],
            at=djangotime.now(),
            source="live",
            detail=str(request.data.get("detail") or "")[:400],
        )
        return Response({"ok": True, "id": row.id})


class AIProcedures(APIView):
    """The AI Procedures library (RMM-native, helpdesk-agnostic). GET lists/searches;
    POST creates a procedure. Editable from the Ticket Console 'Procedures' view."""

    permission_classes = [IsAuthenticated, PiPerms]

    def get(self, request):
        from django.db.models import Q

        from core.models import AIProcedure
        from core.serializers import AIProcedureSerializer

        qs = AIProcedure.objects.all()
        q = (request.query_params.get("q") or "").strip()
        cat = (request.query_params.get("category") or "").strip()
        status_f = (request.query_params.get("status") or "").strip()
        if q:
            cond = (
                Q(title__icontains=q) | Q(symptom__icontains=q) | Q(fix__icontains=q)
                | Q(applies_to__icontains=q) | Q(root_cause__icontains=q) | Q(category__icontains=q)
            )
            # allow searching by the 7-digit code (with or without leading zeros)
            if q.strip().isdigit():
                cond |= Q(id=int(q.strip()))
            qs = qs.filter(cond)
        if cat:
            qs = qs.filter(category__iexact=cat)
        if status_f:
            qs = qs.filter(status=status_f)
        else:
            # Retired guidance is kept (it can be un-retired, and old tickets point at it) but
            # is not part of the library: the default view is the live guidance only.
            qs = qs.exclude(status="retired")
        cats = sorted(
            c for c in AIProcedure.objects.exclude(category="").values_list("category", flat=True).distinct()
        )
        from core.models import PROCEDURE_CATEGORIES

        return Response({
            "procedures": AIProcedureSerializer(qs[:1000], many=True).data,
            "categories": cats,
            "all_categories": PROCEDURE_CATEGORIES,
            # The count of what this view actually lists - not every row in the table.
            "total": qs.count(),
            "retired": AIProcedure.objects.filter(status="retired").count(),
        })

    def post(self, request):
        from core.models import normalize_procedure_category
        from core.serializers import AIProcedureSerializer

        data = dict(request.data)
        data.setdefault("origin", "human")
        data["updated_by"] = request.user.username
        if data.get("category") is not None:
            data["category"] = normalize_procedure_category(data.get("category"))
        ser = AIProcedureSerializer(data=data)
        ser.is_valid(raise_exception=True)
        ser.save()
        return Response(ser.data)


class AIProcedureDetail(APIView):
    """Get / update / delete ONE procedure (used by the Console editor)."""

    permission_classes = [IsAuthenticated, PiPerms]

    def _obj(self, pk):
        from core.models import AIProcedure

        return get_object_or_404(AIProcedure, pk=pk)

    def get(self, request, pk):
        from core.serializers import AIProcedureSerializer

        return Response(AIProcedureSerializer(self._obj(pk)).data)

    def put(self, request, pk):
        from core.serializers import AIProcedureSerializer

        obj = self._obj(pk)
        data = dict(request.data)
        data["updated_by"] = request.user.username
        if data.get("category") is not None:
            from core.models import normalize_procedure_category

            data["category"] = normalize_procedure_category(data.get("category"))
        ser = AIProcedureSerializer(obj, data=data, partial=True)
        ser.is_valid(raise_exception=True)
        ser.save()
        return Response(ser.data)

    def delete(self, request, pk):
        self._obj(pk).delete()
        return Response({"deleted": True})


class AITicketAutomationSubjects(APIView):
    """Ticket Automation Subjects: the kinds of ticket the AI may work alone.
    GET lists; POST creates (approved immediately - a human made it)."""

    permission_classes = [IsAuthenticated, PiPerms]

    def get(self, request):
        from core.models import AITicketAutomationSubject
        from core.serializers import AITicketAutomationSubjectSerializer

        qs = AITicketAutomationSubject.objects.prefetch_related("procedures").all()
        st = (request.query_params.get("status") or "").strip()
        if st:
            qs = qs.filter(status=st)
        return Response({
            "subjects": AITicketAutomationSubjectSerializer(qs, many=True).data,
            "modes": AITicketAutomationSubject.MODE,
        })

    def post(self, request):
        from django.utils import timezone as _tz

        from core.serializers import AITicketAutomationSubjectSerializer

        data = dict(request.data)
        data.setdefault("status", "approved")
        ser = AITicketAutomationSubjectSerializer(data=data)
        ser.is_valid(raise_exception=True)
        obj = ser.save(approved_at=_tz.now(), approved_by=request.user.username)
        return Response(AITicketAutomationSubjectSerializer(obj).data)


class AITicketAutomationSubjectDetail(APIView):
    permission_classes = [IsAuthenticated, PiPerms]

    def _obj(self, pk):
        from core.models import AITicketAutomationSubject

        return get_object_or_404(AITicketAutomationSubject, pk=pk)

    def put(self, request, pk):
        from django.utils import timezone as _tz

        from core.serializers import AITicketAutomationSubjectSerializer

        obj = self._obj(pk)
        was = obj.status
        ser = AITicketAutomationSubjectSerializer(obj, data=dict(request.data), partial=True)
        ser.is_valid(raise_exception=True)
        obj = ser.save()
        if obj.status == "approved" and was != "approved":
            obj.approved_at = _tz.now()
            obj.approved_by = request.user.username
            obj.save(update_fields=["approved_at", "approved_by"])
        return Response(AITicketAutomationSubjectSerializer(obj).data)

    def delete(self, request, pk):
        self._obj(pk).delete()
        return Response({"deleted": True})


class AutomationSubjectDecide(APIView):
    """Approve/reject a proposal from the daily report email. No login: the 40-character
    token IS the credential, and the only thing it can do is flip ONE proposal to approved
    or rejected. It cannot edit rules or widen a mode.

    WHY THIS IS A TWO-STEP (owner, 2026-09-25). It used to decide on the GET, and the very
    first real approval proved why that is wrong:

        104.47.55.254  HEAD /...decide/approve/Y2mT.../  12:20:17   <- Microsoft 365 mail scanner
        50.212.237.129 GET  /...decide/approve/Y2mT.../  12:20:18   <- the owner, one second later

    Django maps HEAD onto get() when no head handler exists, so Defender/Safe Links SILENTLY
    APPROVED the subject while scanning the mail, the token was consumed, and the human's own
    click landed on "Link already used or invalid". Every approval went that way. Worse, the
    same scan of a Reject link would have auto-rejected a good proposal, and a subject could
    go live without anyone ever clicking.

    So: GET is SAFE - it only renders a confirmation page with a button. HEAD does nothing at
    all. The decision happens on POST, which no mail scanner or link-prefetcher performs.
    Tokens are not blanked afterwards; `status != proposed` enforces single use and still
    lets a repeat visit say WHICH subject it was and what it became.
    """

    permission_classes = []
    authentication_classes = []

    @staticmethod
    def _page(title, body, color, extra=""):
        from django.http import HttpResponse
        from html import escape

        resp = HttpResponse(
            "<!doctype html><html><head><meta charset='utf-8'><title>%s</title>"
            "<meta name='robots' content='noindex,nofollow'>"
            "<meta name='viewport' content='width=device-width,initial-scale=1'></head>"
            "<body style='font-family:Segoe UI,Arial,sans-serif;max-width:640px;margin:60px auto;color:#1f2937'>"
            "<div style='border-left:6px solid %s;padding:16px 20px;background:#f9fafb'>"
            "<h2 style='margin:0 0 8px'>%s</h2><div>%s</div>%s</div></body></html>"
            % (escape(title), color, escape(title), body, extra)
        )
        # Belt and braces: never let a proxy or scanner cache or pre-render this.
        resp["Cache-Control"] = "no-store, no-cache, must-revalidate, private"
        resp["X-Robots-Tag"] = "noindex, nofollow"
        return resp

    def _lookup(self, action, token):
        from core.models import AITicketAutomationSubject

        field = "approve_token" if action == "approve" else "reject_token"
        return AITicketAutomationSubject.objects.filter(**{field: str(token or "")[:64]}).first()

    def head(self, request, action, token):
        """A mail scanner's reachability probe. Answer it; change nothing."""
        from django.http import HttpResponse

        resp = HttpResponse(status=200)
        resp["Cache-Control"] = "no-store"
        return resp

    def get(self, request, action, token):
        """SAFE. Shows what the link would do and asks for one more click."""
        from django.http import HttpResponse
        from html import escape

        token = str(token or "")[:64]
        if action not in ("approve", "reject") or not token:
            return HttpResponse("Bad request", status=400)
        subj = self._lookup(action, token)
        if not subj:
            return self._page(
                "Link not recognised",
                "This link does not match any proposal. Nothing was changed. "
                "Open the Procedures page &rarr; Ticket Automation Subjects to manage them.",
                "#6b7280",
            )
        if subj.status != "proposed":
            decided = (
                f" on {subj.approved_at:%d %b %Y %H:%M} UTC" if subj.approved_at else ""
            )
            by = f" by {escape(subj.approved_by)}" if subj.approved_by else ""
            if subj.proposal_kind == "extend" and subj.extends_subject_id and subj.status == "retired":
                return self._page(
                    "Already applied",
                    f"These rules were already merged into <b>{escape(subj.extends_subject.name)}</b>"
                    f"{decided}{by}. Nothing was changed by opening this link again.",
                    "#6b7280",
                )
            return self._page(
                f"Already {subj.status}",
                f"<b>{escape(subj.name)}</b> was already <b>{escape(subj.status)}</b>{decided}{by}. "
                "Nothing was changed by opening this link again.",
                "#6b7280",
            )

        is_extend = subj.proposal_kind == "extend" and subj.extends_subject_id
        target = subj.extends_subject if is_extend else None
        if action == "approve":
            verb, colour, btn = "Approve", "#166534", "Yes - approve it"
            if is_extend and target:
                what = (
                    f"This will <b>widen the existing subject</b> <b>{escape(target.name)}</b> with the "
                    f"extra recognition rules below, and no new subject will be created."
                )
            else:
                what = (
                    f"This will make <b>{escape(subj.name)}</b> live in "
                    f"<b>{escape(subj.get_mode_display())}</b> mode. Matching tickets that arrive from "
                    "now on will be worked automatically, and it replies only on a confident verdict. "
                    + ("When it has finished, the ticket is filed to <b>AI Closed</b> for a person to "
                       "promote to Closed."
                       if subj.may_close_ticket else
                       "This subject <b>leaves the ticket OPEN</b>, tagged for input: it answers the "
                       "customer and a person finishes the job.")
                )
        else:
            verb, colour, btn = "Reject", "#991b1b", "Yes - reject it"
            what = (
                f"This will reject <b>{escape(subj.name)}</b>. It will not be proposed again "
                "under that name and nothing will be automated."
            )

        rules = "<br>".join(
            f"<code>{escape(k)}</code>: {escape(json.dumps(v))}" for k, v in (subj.match or {}).items()
        ) or "<i>none</i>"
        # THE RULE IS SHOWN TOO (owner, 2026-10-06). A script only runs from inside an IF in the rule,
        # so the person approving must read the rule and not just the script: the script body on its
        # own, with no rule, never runs at all.
        if (subj.statements or {}).get("blocks"):
            from core.ai_rules import english as _rule_english

            rendered = escape("\n".join(_rule_english(subj.statements)))
            rules += (
                "<div style='margin-top:12px'><b>Rule (what it may do, in order):</b>"
                "<pre style='background:#f6f8fa;border:1px solid #e5e7eb;border-radius:6px;padding:10px;"
                "font-size:12px;white-space:pre-wrap;margin:4px 0 0'>" + rendered + "</pre></div>"
            )
        elif subj.mode == "device_fix" and subj.fix_actions:
            rules += (
                "<div style='margin-top:12px;color:#b45309'><b>No rule.</b> The reviewed script(s) "
                "below are stored library data and will <b>not run</b> - add a rule with an IF that "
                "reaches the script on the Procedures page first.</div>"
            )
        # A SCRIPT PROPOSAL IS APPROVED WITH THE SCRIPT IN FRONT OF YOU (owner, 2026-10-02): the
        # daily report now proposes Fix-mode subjects that carry a reviewed PowerShell script, so
        # the approval page shows exactly what will run, where, and which values it reads.
        if subj.mode == "device_fix" and subj.fix_actions:
            tgt = (subj.fix_target or {}).get("hostname") if isinstance(subj.fix_target, dict) else ""
            where = (f"Runs on <b>{escape(tgt)}</b>" if tgt else
                     "<span style='color:#b45309'><b>No device pinned</b> - it cannot run until one is "
                     "chosen on the Procedures page</span>")
            for a in subj.fix_actions:
                params = ", ".join(f"{escape(p.get('name', ''))} ({escape(p.get('type', ''))})" for p in a.get("params") or [])
                rules += (
                    f"<div style='margin-top:12px'><b>Script:</b> {escape(a.get('name', ''))} &middot; {where}"
                    + (f" &middot; reads from the ticket: {params}" if params else "") + "</div>"
                    f"<pre style='background:#f6f8fa;border:1px solid #e5e7eb;border-radius:6px;padding:10px;"
                    f"font-size:12px;white-space:pre-wrap;max-height:420px;overflow:auto'>{escape(a.get('command', ''))}</pre>"
                )
        form = (
            f"<form method='post' style='margin-top:18px'>"
            f"<button type='submit' style='background:{colour};color:#fff;padding:11px 20px;border:0;"
            f"border-radius:4px;font-size:14px;font-weight:600;cursor:pointer'>{btn}</button>"
            f"</form>"
            f"<div style='font-size:11px;color:#6b7280;margin-top:10px'>Nothing has changed yet. "
            f"This second click exists because mail-security scanners open links in email "
            f"automatically; they cannot press this button.</div>"
        )
        return self._page(
            f"{verb} this proposal?",
            f"<div style='margin-bottom:10px'>{what}</div>"
            f"<div style='margin-top:10px'><b>Recognises:</b>"
            f"<div style='font-size:12px;margin:4px 0 0 10px'>{rules}</div></div>",
            colour,
            form,
        )

    def post(self, request, action, token):
        """The actual decision. Scanners do not POST."""
        from django.http import HttpResponse
        from django.utils import timezone as _tz
        from html import escape

        from core.ai_subjects_report import merge_subject_match

        token = str(token or "")[:64]
        if action not in ("approve", "reject") or not token:
            return HttpResponse("Bad request", status=400)
        subj = self._lookup(action, token)
        if not subj:
            return self._page("Link not recognised",
                              "This link does not match any proposal. Nothing was changed.", "#6b7280")
        if subj.status != "proposed":
            return self._page(f"Already {subj.status}",
                              f"<b>{escape(subj.name)}</b> is already <b>{escape(subj.status)}</b>. "
                              "Nothing was changed.", "#6b7280")

        if action == "reject":
            subj.status = "rejected"
            subj.enabled = False
            subj.save(update_fields=["status", "enabled", "updated"])
            return self._page("Rejected",
                              f"<b>{escape(subj.name)}</b> was rejected and will not be proposed "
                              "again under that name.", "#991b1b")

        # APPROVE. An extension merges into the subject it widens; it does not become a
        # second live row saying almost the same thing.
        target = subj.extends_subject if subj.proposal_kind == "extend" else None
        if target:
            added = merge_subject_match(target, subj.match or {})
            target.save(update_fields=["match", "updated"])
            subj.status = "retired"
            subj.enabled = False
            subj.approved_at = _tz.now()
            subj.approved_by = "email-link"
            subj.save(update_fields=["status", "enabled", "approved_at", "approved_by", "updated"])
            detail = "".join(f"<li><code>{escape(k)}</code>: {escape(json.dumps(v))}</li>" for k, v in added.items())
            return self._page(
                "Subject widened",
                f"<b>{escape(target.name)}</b> now also recognises these tickets. No new subject was "
                f"created.<ul style='margin:8px 0'>{detail or '<li><i>already covered - nothing to add</i></li>'}</ul>"
                "Edit or narrow it any time on the Procedures page &rarr; Ticket Automation Subjects.",
                "#166534",
            )

        subj.status = "approved"
        subj.enabled = True
        subj.approved_at = _tz.now()
        subj.approved_by = "email-link"
        subj.save(update_fields=["status", "enabled", "approved_at", "approved_by", "updated"])
        return self._page(
            "Approved - live",
            f"<b>{escape(subj.name)}</b> is now live in <b>{escape(subj.get_mode_display())}</b> mode. "
            "Matching tickets that arrive from now on will be worked automatically. "
            "It replies only on a confident verdict, and files the ticket to AI Closed only if this "
            "subject is allowed to close (see the closing switch in the editor). "
            "Edit, narrow or switch it off any time on the Procedures page &rarr; Ticket Automation Subjects.",
            "#166534",
        )


class AIMobileInbox(APIView):
    """Everything this user may work on from the phone app: every AI Decision (ticket chat)
    and every Pi device chat on the agents their role can see, with which of them are LIVE
    on the bridge right now and who is driving. One call; the app renders a list."""

    permission_classes = [IsAuthenticated, PiPerms]

    def get(self, request):
        import requests as _requests

        from agents.models import Agent
        from core.models import AIDecisionRequest, AITicketState

        bridge = getattr(settings, "PI_BRIDGE_URL", "http://127.0.0.1:8787")
        live = {}
        try:
            for row in _requests.get(f"{bridge}/pi/live", timeout=5).json().get("live", []):
                live[(row["scope"], row["session_id"])] = row
        except Exception:
            live = {}
        live_by_scope = {}
        for (scope, sid), row in live.items():
            live_by_scope.setdefault(scope, []).append({**row, "session_id": sid})

        # WHO AM I, to the helpdesk and to the bridge? "My tickets" = assigned to me in the
        # helpdesk (Odoo user id, resolved once via the read-only find_staff_user op and
        # cached), OR being driven by me right now, OR the last person to work its chat.
        from django.core.cache import cache

        from core.ai_autowork import hd_op

        me = request.user
        my_names = {x.strip().lower() for x in (me.username, me.first_name, me.last_name,
                    f"{me.first_name} {me.last_name}".strip(), (me.email or "").split("@")[0],
                    me.username.split("@")[0]) if x and x.strip()}
        ck = f"pi_staff_odoo_id:{me.pk}"
        my_odoo_id = cache.get(ck)
        if my_odoo_id is None:
            try:
                core = get_core_settings()
                found = hd_op(core, "find_staff_user", {
                    "email": me.email or me.username, "name": f"{me.first_name} {me.last_name}".strip()}) or {}
                my_odoo_id = int(found.get("id") or 0) if found.get("found") else 0
            except Exception:
                my_odoo_id = 0
            cache.set(ck, my_odoo_id, 3600)

        def is_me(name) -> bool:
            n = str(name or "").strip().lower()
            return bool(n) and (n in my_names or any(x and (x in n or n in x) for x in my_names if len(x) > 3))

        # Assignee per OPEN ticket, from the helpdesk itself (one call). The state table only
        # records an assignee when the bot claims a ticket, so it cannot answer "assigned to
        # me"; the helpdesk can, for every open ticket including those a technician owns.
        assignee_by_ref = {}
        open_rows = []
        core_s = get_core_settings()
        try:
            # Read-only and slow-changing: 10 s of cache makes a reload of the inbox instant
            # without ever showing a stale ticket list.
            # A cache outage must never fail the page, so both cache calls are guarded.
            open_rows = None
            try:
                open_rows = cache.get("ai_mobile_open_tickets")
            except Exception:
                open_rows = None
            if open_rows is None:
                open_rows = hd_op(core_s, "list_open_tickets", {"all_assignees": True, "all_teams": True}) or []
                if open_rows:
                    try:
                        cache.set("ai_mobile_open_tickets", open_rows, 10)
                    except Exception:
                        pass
            for row in open_rows:
                if row.get("ref"):
                    assignee_by_ref[row["ref"]] = {"id": row.get("assignee_id") or 0, "name": row.get("assignee") or ""}
        except Exception:
            assignee_by_ref = {}
            open_rows = []

        # WHICH THREADS DOES THIS PERSON NEED TO SEE?
        #
        # Recency alone was wrong. Triage updates hundreds of rows a day, so a window of
        # "the newest N by updated" is churned by automation - and the tickets a human has
        # ESCALATED are old by definition (they have been waiting). Every Tier - 3 ticket
        # fell off the list: 8 of them, all with threads, none visible. So the rule is now
        # STATE first, recency second: every OPEN ticket is always listed, and recent
        # activity fills the rest.
        open_refs = [r["ref"] for r in (open_rows or []) if r.get("ref")]
        recent_qs = AIDecisionRequest.objects.order_by("-updated")[:300]
        by_ref = {}
        for d in recent_qs:
            by_ref.setdefault(d.ticket_ref, d)
        if open_refs:
            missing = [r for r in open_refs if r not in by_ref]
            for d in AIDecisionRequest.objects.filter(ticket_ref__in=missing).order_by("-updated"):
                by_ref.setdefault(d.ticket_ref, d)
        # CRM discovery threads are never "open tickets"; list them on their own merit.
        for d in AIDecisionRequest.objects.filter(subject_kind="crm").order_by("-updated")[:50]:
            by_ref.setdefault(d.subject_ref or d.ticket_ref, d)
        # EVERY open ticket is listed, including ones with no AI thread yet (DEV tickets
        # assigned to a technician, tickets in a non-default team, or a team of none):
        # the inbox is the phone's work queue, so it cannot depend on the poller having
        # created AIDecisionRequest first. Tapping one mints its thread (AIMobileOpenTicket).
        from datetime import datetime as _dt
        from datetime import timezone as _dtz
        from types import SimpleNamespace

        def _row_time(v):
            s = str(v or "").strip().replace(" ", "T")
            try:
                t = _dt.fromisoformat(s)
            except ValueError:
                return None
            return t.replace(tzinfo=_dtz.utc) if t.tzinfo is None else t

        for row in (open_rows or []):
            ref = row.get("ref")
            if not ref or ref in by_ref:
                continue
            partner = str(row.get("partner") or "")
            by_ref[ref] = SimpleNamespace(
                ticket_ref=ref, token=None, status="open",
                updated=_row_time(row.get("write_date")) or _row_time(row.get("created"))
                or _dt.now(_dtz.utc),
                question="",
                context={
                    "subject": row.get("subject") or "",
                    "client": partner.split(",")[0].strip(),
                    "summary": (row.get("body") or "").strip()[:240],
                    "requester": row.get("requester_email") or "",
                },
                subject_kind="ticket", subject_ref=ref, subject_key=ref,
            )
        dec_rows = sorted(by_ref.values(), key=lambda x: x.updated, reverse=True)

        # Last person to work each ticket's chat, from the bridge's history index.
        last_worked = {}
        refs = [d.ticket_ref for d in dec_rows]
        # CURRENT STAGE + assignee for EVERY listed ticket, open or closed, in one helpdesk
        # call. A closed ticket you last worked is still yours - it is shown, with its stage,
        # not hidden; and this covers assignment on closed tickets that list_open_tickets
        # cannot see.
        # These three helpdesk/bridge reads are independent: run them together and cache
        # each for 10 s. A cold load pays one round trip instead of three; a reload is instant.
        import hashlib
        from concurrent.futures import ThreadPoolExecutor

        refs_sig = hashlib.md5(",".join(sorted(refs)).encode()).hexdigest()[:16]
        crm_rows = [d for d in dec_rows if d.subject_kind == "crm"]
        crm_sig = hashlib.md5(",".join(str(d.subject_key or "") for d in crm_rows).encode()).hexdigest()[:16]

        def _stages_call():
            return hd_op(core_s, "get_ticket_stages",
                         {"refs": [r for r in refs if not r.startswith("LEAD/")]}) or {}

        def _crm_call():
            # CRM discovery threads live in a different table, so their stage comes from the
            # opportunity. There are only ever a handful, so one call each is fine.
            out = {}
            for d in crm_rows:
                try:
                    o = hd_op(core_s, "get_opportunity",
                              {"lead": d.subject_key, "messages": 0}) or {}
                    if not o.get("error"):
                        out[d.ticket_ref] = {"stage": o.get("stage") or "", "stage_id": o.get("stage_id") or 0,
                                             # An opportunity is "closed" when it is won or lost; neither
                                             # should be hidden from the engineer who scoped it.
                                             "closed": False, "assignee": o.get("salesperson") or ""}
                except Exception:
                    pass
            return out

        def _hist_dec_call():
            r = _requests.post(f"{bridge}/pi/history_bulk",
                               json={"agent_ids": [f"decision:{ref}" for ref in refs]}, timeout=20)
            return r.json().get("sessions", [])

        def _cached(key, fn, default):
            try:
                v = cache.get(key)
                if v is not None:
                    return v
            except Exception:
                pass
            try:
                v = fn()
            except Exception:
                return default
            try:
                if v:
                    cache.set(key, v, 10)
            except Exception:
                pass
            return v

        stages = {}
        hist_sessions = []
        with ThreadPoolExecutor(max_workers=3) as pool:
            f_stages = pool.submit(_cached, f"ai_mobile_stages:{refs_sig}", _stages_call, {})
            f_crm = pool.submit(_cached, f"ai_mobile_crm:{crm_sig}", _crm_call, {})
            f_hist = pool.submit(_cached, f"ai_mobile_hist_dec:{refs_sig}", _hist_dec_call, [])
            stages = dict(f_stages.result() or {})
            crm_stages = f_crm.result() or {}
            hist_sessions = f_hist.result() or []
        stages.update(crm_stages)
        last_worked = {}
        for srow in hist_sessions:
            ref = str(srow.get("agent_id") or "").replace("decision:", "", 1)
            prev = last_worked.get(ref)
            if not prev or str(srow.get("last_activity") or "") > str(prev.get("last_activity") or ""):
                last_worked[ref] = srow

        # Ticket chats: newest first, open ones first.
        states = {t.ticket_ref: t for t in AITicketState.objects.order_by("-created")[:900]}
        subj_by_ref = {r.get("ref"): r for r in (open_rows or []) if r.get("ref")}
        decisions = []
        for d in dec_rows:
            st = states.get(d.ticket_ref)
            ctx = d.context if isinstance(d.context, dict) else {}
            lv = live_by_scope.get(f"decision:{d.ticket_ref}") or []
            lw = last_worked.get(d.ticket_ref) or {}
            hd_as = assignee_by_ref.get(d.ticket_ref) or {}
            stg = stages.get(d.ticket_ref) or {}
            assignee_id = int(hd_as.get("id") or 0) or (int(st.assignee_seen) if (st and str(st.assignee_seen or "").isdigit()) else 0)
            assignee_name = hd_as.get("name") or (stg.get("assignee") if not stg.get("assignee_is_bot") else "") or ""
            driver = lv[0]["driver"] if lv else None
            mine = bool((my_odoo_id and assignee_id == my_odoo_id) or is_me(assignee_name)
                        or is_me(driver) or is_me(lw.get("user")))
            decisions.append({
                "kind": "decision", "ticket_ref": d.ticket_ref, "token": d.token,
                "status": d.status, "updated": d.updated.isoformat(),
                "subject": ((st.subject if st else "") or ctx.get("subject")
                            or (subj_by_ref.get(d.ticket_ref) or {}).get("subject") or ""),
                "client": ctx.get("client") or "", "summary": (ctx.get("summary") or d.question or "")[:240],
                "requester": (st.requester if st else "") or ctx.get("requester") or "",
                "assignee_id": assignee_id, "assignee": assignee_name,
                "assigned_to_me": bool((my_odoo_id and assignee_id == my_odoo_id) or is_me(assignee_name)),
                "open": (not stg.get("closed")) if stg else (d.ticket_ref in assignee_by_ref),
                "stage": stg.get("stage") or "",
                "stage_id": stg.get("stage_id") or 0,
                # Authoritative, by stage id from the helpdesk - never guessed from the
                # stage's name (see get_ticket_stages).
                "closed": bool(stg.get("closed")) if stg else False,
                "subject_kind": d.subject_kind,
                "last_worked_by": lw.get("user") or "", "last_worked_at": lw.get("last_activity") or "",
                "mine": mine,
                "ticket_status": st.status if st else "", "classification": st.classification if st else "",
                "live": bool(lv), "driver": driver,
                "streaming": bool(lv and lv[0].get("streaming")),
                "url": f"/ai-decision/{d.token}" if d.token else "",
            })

        # Device chats on permitted agents.
        # Only the columns the list renders: the Agent row carries big blobs (wmi_detail,
        # disks, services, ai_notes) and decoding 1,200 of them took ~1.1 s for a list that
        # shows hostname + client + online/offline.
        permitted = (Agent.objects.filter_by_role(request.user)  # type: ignore
                     .select_related("site__client")
                     .only("agent_id", "hostname", "last_seen", "offline_time", "overdue_time",
                           "site__name", "site__client__name")
                     .order_by("hostname", "agent_id"))
        amap = {a.agent_id: a for a in permitted}
        chats = []
        if amap:
            def _hist_agents():
                r = _requests.post(f"{bridge}/pi/history_bulk",
                                   json={"agent_ids": list(amap.keys())}, timeout=30)
                return r.json().get("sessions", [])

            # Keyed by the agent set: a limited role sees a subset of agents and must never
            # read another user's cached sessions for agents outside its role.
            agents_sig = hashlib.md5(",".join(sorted(amap.keys())).encode()).hexdigest()[:16]
            sessions = _cached(f"ai_mobile_hist_agents:{agents_sig}", _hist_agents, [])
            for s in sessions:
                a = amap.get(s.get("agent_id"))
                if a is None:
                    # not an agent this user's role may see (e.g. from a shared cache)
                    continue
                lv = live.get((s.get("agent_id"), s.get("session_id")))
                chats.append({
                    "mine": bool(is_me(s.get("user")) or (lv and is_me(lv.get("driver")))),
                    "kind": "chat", "agent_id": s.get("agent_id"), "hostname": a.hostname if a else "",
                    "client": a.site.client.name if a else "", "session_id": s.get("session_id"),
                    "label": s.get("label") or "", "name": s.get("name") or "",
                    "summary": (s.get("last_message") or "")[:240], "user": s.get("user") or "",
                    "updated": s.get("last_activity") or s.get("started") or "",
                    "live": bool(lv), "driver": (lv["driver"] if lv else None), "streaming": bool(lv and lv.get("streaming")),
                    "url": f"/pichat/{s.get('agent_id')}?resume={s.get('session_id')}",
                })
            chats.sort(key=lambda c: (not c["live"], c["updated"]), reverse=False)
            chats.sort(key=lambda c: c["updated"], reverse=True)
            chats.sort(key=lambda c: not c["live"])
        agents = [{"agent_id": a.agent_id, "hostname": a.hostname, "client": a.site.client.name, "online": a.status == "online"}
                  for a in sorted(amap.values(), key=lambda x: x.hostname.lower())]
        return Response({"decisions": decisions, "chats": chats[:300], "agents": agents,
                         "me": {"username": request.user.username, "odoo_user_id": my_odoo_id,
                                "display": f"{me.first_name} {me.last_name}".strip() or me.username,
                                "can_take_over": bool(request.user.is_superuser or (request.user.role and getattr(request.user.role, "can_take_over_ai_session", False)))}})


class AIMobileOpenTicket(APIView):
    """Open (or mint) the durable AI Decision thread for an OPEN helpdesk ticket.

    The mobile inbox lists every open ticket, but a ticket the automation never touched
    has no AIDecisionRequest yet (so no token to open /ai-decision/<token>). This reuses
    the newest thread for the ticket if one exists, or creates it, following the same
    one-durable-thread-per-ticket rule as the poller and the Odoo hand-off."""

    permission_classes = [IsAuthenticated, PiPerms]

    def post(self, request):
        from django.conf import settings as dj_settings
        from django.utils.crypto import get_random_string

        from core.ai_autowork import hd_op
        from core.models import AIDecisionRequest
        from core.utils import get_core_settings

        ref = str(request.data.get("ticket_ref") or "").strip()
        if not ref:
            return Response({"error": "ticket_ref is required"}, status=400)

        existing = AIDecisionRequest.objects.filter(ticket_ref=ref).order_by("-updated").first()
        if not existing:
            # Still OPEN, according to the helpdesk itself - never trust a client-supplied ref.
            try:
                rows = hd_op(get_core_settings(), "list_open_tickets",
                             {"all_assignees": True, "all_teams": True}) or []
            except Exception:
                rows = []
            row = next((r for r in rows if r.get("ref") == ref), None)
            if row is None:
                return Response({"error": f"{ref} is not an open ticket"}, status=404)
            partner = str(row.get("partner") or "")
            existing = AIDecisionRequest.objects.create(
                token=get_random_string(32), ticket_ref=ref, question="",
                context={
                    "subject": row.get("subject") or "",
                    "client": partner.split(",")[0].strip(),
                    "summary": (row.get("body") or "").strip()[:240],
                    "requester": row.get("requester_email") or "",
                },
                messages=[], status="open",
            )

        base = (
            dj_settings.CORS_ORIGIN_WHITELIST[0]
            if getattr(dj_settings, "CORS_ORIGIN_WHITELIST", None) else ""
        )
        return Response({"ticket_ref": ref, "token": existing.token,
                         "url": f"{base}/ai-decision/{existing.token}" if base else ""})


class AIProceduresMineNow(APIView):
    """Manually trigger a procedure-mining run now (respects the backfill/incremental
    window). Handy for a first backfill without waiting for the schedule."""

    permission_classes = [IsAuthenticated, PiPerms]

    def post(self, request):
        from core.tasks import mine_ticket_procedures

        mine_ticket_procedures.delay(force=True)
        return Response({"queued": True})


class AIProceduresMiningStatus(APIView):
    """Live status of the procedure miner (written to Redis by the bridge as it runs),
    so the Procedures window can show what's being looked at in real time."""

    permission_classes = [IsAuthenticated, PiPerms]

    def get(self, request):
        import json as _json

        from redis import from_url

        data = None
        try:
            with from_url(f"redis://{settings.REDIS_HOST}:6379", decode_responses=True) as conn:
                raw = conn.get("pi_mining")
            if raw:
                data = _json.loads(raw)
        except Exception:
            data = None
        return Response(data or {"running": False, "phase": "idle", "log": []})


class AIProceduresMiningStop(APIView):
    """Request the running miner to stop gracefully (it finishes the current ticket and
    exits between companies). Sets a Redis flag the bridge checks each loop."""

    permission_classes = [IsAuthenticated, PiPerms]

    def post(self, request):
        from redis import from_url

        try:
            with from_url(f"redis://{settings.REDIS_HOST}:6379", decode_responses=True) as conn:
                conn.set("pi_mining:stop", "1", ex=3600)
        except Exception:
            return notify_error("Could not reach Redis to signal stop.")
        return Response({"stopping": True})


class AIDecisionSession(APIView):
    """Mint a short-lived, STATEFUL streaming decision-chat session (WebSocket) for a
    ticket - the same machinery as the device chat, so it never blocks a web worker
    and keeps its full context across turns. Returns a pi-bridge session token."""

    # Same access model as the device chat: requires the AI module + can_use_ai.
    permission_classes = [IsAuthenticated, PiPerms]

    def post(self, request, token):
        from django.conf import settings as dj_settings

        from agents.pi_session import create_pi_session
        from core.models import AIDecisionRequest
        from core.tasks import _resolve_ai_model

        d = get_object_or_404(AIDecisionRequest, token=token)
        core = get_core_settings()
        user = request.user
        is_super = user.is_superuser or (user.role and user.role.is_superuser)
        # Write mode uses the SAME permission as the device chat (role.ai_write_tier);
        # auto-approve uses can_use_ai_autoapprove. Superusers get both.
        from accounts.models import ai_write_tier_for

        write_tier = ai_write_tier_for(user)
        mut = write_tier != "none"
        aa = bool(is_super or (user.role and user.role.can_use_ai_autoapprove))
        # Auto-credential is its OWN grant, not a side effect of Auto-approve: approving a
        # device change and handing over a live password are different decisions.
        ac = bool(is_super or (user.role and user.role.can_use_ai_autocredential))
        # Sales/ERP is its own grant too. When the role does not have it the quotation
        # tool is not shipped to the bridge at all (blank sales_code below), so it cannot
        # be called, listed or hinted at - a permission, not a prompt.
        sales_ok = bool(is_super or (user.role and user.role.can_use_ai_sales))
        from core.ai_access import allowed_models, denied_message
        # WHAT THIS ROLE MAY RUN (core/ai_access.py). `allowed` may be EMPTY on purpose: a
        # role with models NONE but an agent group allowed runs on that group's orchestrator.
        allowed = allowed_models(user)
        from agents.views import _pi_operator_policy
        operator_policy = _pi_operator_policy(core, user)
        # AI Decision is ticket work first — use the global default model. The Desktop
        # Access model is available in the picker for when the tech wants it; do not
        # force it on every ticket chat.
        chosen = next((m for m in allowed if m.is_default), allowed[0] if allowed else None)
        req_id = request.data.get("model_id")
        if req_id:
            match = next((m for m in allowed if m.model_id == req_id), None)
            if match:
                chosen = match
            # Remembered model was removed, or this role cannot use it.
            # Open on the permitted default instead of refusing the window.
        # STAGE DEFAULT GROUP (owner, 2026-12-30): a ticket in the DEV stage opens its AI
        # Decision window on AutoBots (slug autobots) instead of the starred default group.
        # An explicit group_id/model_id in the request, a resumed session, or the window's
        # per-ticket remembered choice all still win - pick_group checks those first. The
        # group must be enabled and permitted for this user's role, or None is returned and
        # the normal default applies.
        from core.agent_groups import apply_group, stage_default_group, group_provider_keys
        _stage_default = None
        _stages_now = {}
        if d.subject_kind != "crm":
            try:
                from core.ai_autowork import hd_op as _hdop_stage

                _stages_now = _hdop_stage(core, "get_ticket_stages", {"refs": [d.ticket_ref]}) or {}
            except Exception:
                _stages_now = {}
            _stage_name = ((_stages_now.get(d.ticket_ref) or {}).get("stage") or "")
            _stage_default = stage_default_group(_stage_name, user)
        group_meta = {}
        chosen = apply_group(group_meta, request, chosen, default_group=_stage_default)
        if chosen is None:
            # Neither an individual model nor a group the role may use produced one.
            return notify_error(
                denied_message(user)
                or "No AI models are available. Ask an admin to configure providers/models "
                "and grant the role access (or set the models to NONE and grant an agent "
                "group instead)."
            )

        def mdict(m, full=False):
            base = {"provider": m.provider.name, "model_id": m.model_id,
                    "display_name": m.display_name, "thinking_level": m.thinking_level,
                    "base_url": m.provider.base_url}
            return {**base, "api_key": m.provider.api_key} if full else base

        base_url = (
            dj_settings.CORS_ORIGIN_WHITELIST[0]
            if getattr(dj_settings, "CORS_ORIGIN_WHITELIST", None) else ""
        )
        # WHAT IS THIS THREAD ABOUT? A helpdesk ticket, or (2026-09-16) a CRM opportunity
        # being scoped before a quote. The opportunity is read here rather than in the
        # bridge so the window opens with the brief, the chatter and any existing
        # quotations already in context - discovery starts from what is known.
        from core.ai_autowork import hd_op as _hdop2

        _is_crm = d.subject_kind == "crm"
        _opp = {}
        if _is_crm:
            try:
                _opp = _hdop2(core, "get_opportunity", {"lead": d.subject_key}) or {}
            except Exception:
                _opp = {}
            if _opp.get("error"):
                return notify_error(f"Cannot read {d.subject_key}: {_opp['error']}")
        # _stages_now was already read above for the stage default (non-CRM tickets).
        # Owner's rule: any agent checks first whether this thing is already being worked.
        _already = None
        try:
            if _is_crm:
                raise RuntimeError("not applicable to a CRM subject")
            from core.ai_workclaims import already_being_worked

            _ctx = d.context if isinstance(d.context, dict) else {}
            _already = already_being_worked(
                subject_line=str(_ctx.get("summary") or _ctx.get("subject") or ""),
                requester_email=str(_ctx.get("requester") or ""),
                customer=str(_ctx.get("client") or ""),
                exclude_ticket=d.ticket_ref,
            )
            if _already:
                _already = {"ticket_ref": _already["ticket_ref"], "worker": _already["worker"],
                            "what": _already["what"]}
        except Exception:
            _already = None
        blob = {
            "kind": "decision",
            "ticket_ref": d.ticket_ref,
            "already_worked": _already,
            "ticket_stage": (_opp.get("stage") or "") if _is_crm
            else ((_stages_now.get(d.ticket_ref) or {}).get("stage") or ""),
            # Subject of the thread. The bridge builds a different tool belt and a
            # different ceiling from these two fields (see startDecisionChat).
            "subject_kind": d.subject_kind,
            "subject_ref": d.subject_key,
            "discovery_prompt": (getattr(core, "ai_discovery_prompt", "") or "") if _is_crm else "",
            "decision_url": f"{base_url}/ai-decision/{token}" if base_url else "",
            # Controls shown in the window (mirror the device chat).
            # Write mode on a discovery session follows the SAME role tier as everywhere
            # else (ai_write_tier). It starts OFF, as it does on a ticket, because surveying
            # an estate to price work rarely needs to change it - but a technician who is
            # allowed to make changes is allowed to make them here too: discovery routinely
            # turns into "while I'm in here, fix it". What stays refused regardless is
            # customer contact (the rep owns that) and pricing.
            "write_tier_max": write_tier,
            "mutate_allowed": mut,
            "allow_mutating": False,  # Write mode OFF by default - tech must enable it (needs write rights)
            "autoapprove_allowed": aa,
            # May this window read stored IT Notebook credentials without asking each time?
            # PRIVILEGED rows are excluded from this and still prompt every time (enforced
            # in the bridge, not here).
            "autocredential_allowed": ac,
            "autototp_allowed": ac,
            # Show the live token/cost meter? Visibility only - grants no capability.
            "cost_visible": bool(is_super or (user.role and user.role.can_view_ai_cost)),
            # May this ticket window be paired to a phone? See core/ai_remote.py.
            **remote_blob_fields(core, user, is_super),
            # Discovery starts with CUSTOMER email off - a stray message here goes to a
            # prospect, and that conversation is the sales rep's. The technician can switch
            # it on in the window when they mean to; internal email (our own domain) does
            # not need it, only Write mode or an approval click. See send_email in tools.js.
            "allow_email": False if _is_crm else True,
            "require_approval": True,
            "question": d.question,
            "context": ({**(d.context if isinstance(d.context, dict) else {}),
                         "opportunity": _opp,
                         "client": (d.context or {}).get("client") or _opp.get("partner") or ""}
                        if _is_crm else d.context),
            "username": user.username,
            "is_admin": bool(user.is_superuser or (user.role and user.role.is_superuser)),  # ADMIN DIRECTIVE 2026-10-25
            # Identity of the tech working this chat, so the bridge can assign the
            # ticket to them (matched to an Odoo user) as soon as they start talking.
            "user_email": getattr(user, "email", "") or "",
            "user_display": (user.get_full_name() if hasattr(user, "get_full_name") else "") or user.username,
            "provider": chosen.provider.name,
            "model_id": chosen.model_id,
            "thinking_level": chosen.thinking_level,
            "base_url": chosen.provider.base_url,
            "api_key": chosen.provider.api_key,
            # True when the BROWSER named a model (an AI History resume, or a picker
            # choice carried into a reconnect). An explicit ask outranks whatever this
            # conversation was last using - see pibridge/src/model-memory.js.
            "model_requested": bool(req_id),
            "allowed_models": [mdict(m, full=True) for m in allowed],
            "agent_group": group_meta.get("agent_group"),
            "agent_groups": group_meta.get("agent_groups") or [],
            "agent_group_keys": group_provider_keys(group_meta.get("agent_group")),
            "decision_prompt": core.ai_ticket_decision_prompt or "",
            # Start the chat in the state the operator last chose, not always OFF. Gated by
            # the role permission above, so remembering it can never grant it.
            "auto_approve": bool(aa and getattr(user, "ai_autoapprove_default", False)),
            "auto_credential": bool(ac and getattr(user, "ai_autocredential_default", False)),
            # The customer-reply standard lives in the HELPDESK POLICY. The ticket chat is
            # the surface that actually answers customers, so it must receive it - it did
            # not, and produced replies below the standard while the policy sat unread.
            "helpdesk_prompt": core.ai_helpdesk_prompt or "",
            # Our own approved runbooks that match this ticket (deterministic keyword
            # match, code-side) so accumulated knowledge steers the answer.
            "procedures": match_procedures(
                d.ticket_ref or "",
                (d.context or {}).get("subject", "") if isinstance(d.context, dict) else "",
                (d.context or {}).get("summary", "") if isinstance(d.context, dict) else "",
                (d.context or {}).get("proposed_action", "") if isinstance(d.context, dict) else "",
                d.question or "",
            ),
            # The prior thread (triage note + any earlier chat) so a fresh WS session
            # still shows the history and the AI has continuity.
            "prior_messages": [
                {"role": m.get("role") or "assistant", "content": str(m.get("content") or "")}
                for m in (d.messages or [])
            ],
            "helpdesk_api": {
                "base_url": core.ai_helpdesk_api_base_url or "",
                "api_key": core.ai_helpdesk_api_key or "",
            },
            "helpdesk_code": core.ai_helpdesk_code or "",
            # Two locks, both must be open: the global switch (is the ERP wired up at all)
            # and this technician's role permission (may THEY work in it).
            "sales_enabled": bool(getattr(core, "ai_sales_enabled", False) and sales_ok),
            "sales_allowed": sales_ok,
            "sales_prompt": (getattr(core, "ai_sales_prompt", "") or "") if sales_ok else "",
            "sales_code": (getattr(core, "ai_sales_code", "") or "") if (getattr(core, "ai_sales_enabled", False) and sales_ok) else "",
            # Same Odoo credentials as helpdesk
            "sales_api": {
                "base_url": core.ai_helpdesk_api_base_url or "",
                "api_key": core.ai_helpdesk_api_key or "",
            },
            "persist_history": True,
            "operator": operator_policy,
        }
        # An admin's per-TICKET capability grant (core/session_caps.py) ORs into the blob here,
        # so both the bridge session and the window below see the same permissions.
        _apply_session_caps(blob, request.user, d.ticket_ref if not _is_crm else d.subject_key, is_super)
        pi_token = create_pi_session(data=blob)
        return Response({
            "token": pi_token,
            "ticket_ref": d.ticket_ref,
            "subject_kind": d.subject_kind,
            "subject_ref": d.subject_key,
            "hostname": (f"Opportunity {d.subject_key}" if _is_crm else f"Ticket {d.ticket_ref}"),
            "client": (d.context or {}).get("client") or _opp.get("partner") or _opp.get("email_domain") or "",
            "site": (_opp.get("name") or "") if _is_crm else ((d.context or {}).get("affected_device") or ""),
            "model_id": chosen.model_id,
            "model_display": chosen.display_name,
            "allowed_models": [mdict(m) for m in allowed],
            "agent_groups": group_meta.get("agent_groups") or [],
            "agent_group": group_meta.get("agent_group"),
            "require_approval": True,
            "write_tier_max": blob.get("write_tier_max") or "none",
            "mutate_allowed": bool(blob.get("mutate_allowed")),
            "autoapprove_allowed": bool(blob.get("autoapprove_allowed")),
            "auto_approve": bool(blob.get("autoapprove_allowed") and getattr(request.user, "ai_autoapprove_default", False)),
            "autocredential_allowed": bool(blob.get("autocredential_allowed")),
            "autototp_allowed": bool(blob.get("autototp_allowed")),
            "auto_credential": bool(blob.get("autocredential_allowed") and getattr(request.user, "ai_autocredential_default", False)),
            "allow_email": bool(blob.get("allow_email", True)),
            # Which of the above came from an admin GRANT rather than the user's role, so the
            # window can label them ("granted for this ticket").
            "caps_granted": blob.get("caps_granted") or [],
            # May this user hand capabilities to others? (Lets the window show the admin panel;
            # the API enforces it regardless - this is a courtesy, not the permission.)
            "can_grant_caps": bool(is_super or (user.role and user.role.can_edit_core_settings)),
            "remote_allowed": blob["remote_allowed"],
            "operator_enabled": operator_policy["enabled"],
            "operator_machines": [
                {"agent_id": m["agent_id"], "hostname": m["hostname"]}
                for m in operator_policy["machines"]
            ],
        })


@method_decorator(csrf_exempt, name="dispatch")
def _apply_session_caps(blob: dict, user, ticket_ref: str, is_super: bool) -> dict:
    """OR any admin per-ticket capability grant into a chat blob (core/session_caps.py)."""
    from core.session_caps import apply_caps

    try:
        apply_caps(blob, user, "ticket", ticket_ref or "")
    except Exception:
        pass          # never break opening a chat over a grant lookup
    # Auto-TOTP is its own capability now: default it to whatever auto-credential allows (the
    # behaviour before grants existed) unless a grant or the caller set it explicitly.
    blob.setdefault("autototp_allowed", bool(blob.get("autocredential_allowed")))
    return blob


class AutoworkDuplicates(APIView):
    """Which tickets are held behind the one the automation is working RIGHT NOW.

    Asked by the unattended session itself (tool: list_duplicate_tickets), because a
    duplicate usually arrives WHILE the first ticket is being worked - TICKET/61475 landed
    three minutes into TICKET/61474. Passing the list at session start would miss exactly
    the case this exists for, so the session re-reads it before it finishes and answers
    every ticket about the incident in one go.

    Localhost only: the bridge calls it over the loopback with the TRMM API key, the same
    way it reads agents and runs commands.
    """

    permission_classes = [IsAuthenticated]

    def get(self, request, ticket_ref):
        from core.models import AITicketState

        held = list(
            AITicketState.objects.filter(duplicate_of=ticket_ref, status="on_hold")
            .values("ticket_ref", "subject", "requester", "created")
        )
        return Response({
            "primary": ticket_ref,
            "duplicates": [
                {"ticket_ref": h["ticket_ref"], "subject": h["subject"],
                 "requester": h["requester"], "arrived": h["created"].isoformat()}
                for h in held
            ],
        })


@method_decorator(csrf_exempt, name="dispatch")
class HelpdeskTriageHook(APIView):
    """The helpdesk tells US the moment a ticket lands in New - no waiting for the poll.

    Odoo 19 can send an outbound webhook from an automation rule (trigger "on_stage_set",
    action state "webhook"), so this needs no Odoo module and no custom code on that side.
    What it cannot do is set a header, so the shared secret travels in the PATH over HTTPS
    and this view is otherwise deliberately dumb:

      * it authenticates ONLY by constant-time comparison of that secret;
      * it accepts nothing but ticket references - no state, no instructions, nothing that
        could steer a decision. Everything about HOW a ticket is handled still comes from
        our own side, so the worst a forged call can do is make us re-read a ticket;
      * it does no work in-request: it hands the refs to the ORDINARY poller, scoped to
        those tickets, so the ingest rules have exactly one implementation.

    POST /core/ai/hooks/helpdesk/<secret>/   {"name": "TICKET/61470"}  (or a list, or _id)
    """

    permission_classes = [AllowAny]
    authentication_classes = []

    def post(self, request, secret):
        import hmac

        from django.conf import settings as dj_settings

        want = str(getattr(dj_settings, "ODOO_AI_SHARED_SECRET", "") or "")
        if not want or not hmac.compare_digest(str(secret or ""), want):
            # Same answer for "no secret configured" and "wrong secret": a prober learns nothing.
            return Response({"detail": "not found"}, status=404)

        payload = request.data if isinstance(request.data, (dict, list)) else {}
        rows = payload if isinstance(payload, list) else [payload]
        refs = []
        for row in rows[:50]:
            if not isinstance(row, dict):
                continue
            for key in ("name", "ref", "ticket_ref", "display_name"):
                v = str(row.get(key) or "").strip()
                if v.upper().startswith("TICKET/"):
                    refs.append(v)
                    break
        refs = list(dict.fromkeys(refs))[:20]
        if not refs:
            # An id alone is not enough: resolving it would need another Odoo round-trip,
            # and the poller will pick the ticket up within two minutes anyway. Say so.
            return Response({"queued": [], "detail": "no ticket reference in the payload - "
                                                     "add the 'name' field to the webhook's fields"}, status=202)

        from core.tasks import poll_helpdesk_tickets

        poll_helpdesk_tickets.delay(only_refs=refs)
        logger.info("helpdesk webhook: instant triage requested for %s", ", ".join(refs))
        return Response({"queued": refs})


class AIDiscoveryStart(APIView):
    """Open (or re-open) a PRE-SALES DISCOVERY thread for a CRM opportunity.

    An IT technician is assigned an opportunity and needs to find out what the customer
    actually has before anyone can quote it. This mints ONE durable thread per
    opportunity - the same rule the ticket path uses, for the same reason: two threads
    for one subject means two half-conversations and two AIs that disagree.

    The link is posted into the opportunity's chatter, so the sales rep (who may have no
    RMM access at all) can see that discovery is happening and read the outcome in the
    place they already work.

    POST {"lead": "LEAD/837" | 837 | the Odoo URL}
    """

    permission_classes = [IsAuthenticated, PiPerms]

    def post(self, request):
        from django.conf import settings as dj_settings
        from django.utils.crypto import get_random_string

        from core.ai_autowork import hd_op
        from core.models import AIDecisionRequest

        core = get_core_settings()
        raw = str(request.data.get("lead") or "").strip()
        if not raw:
            return notify_error("Which opportunity? Paste its Odoo link, or its id.")

        opp = hd_op(core, "get_opportunity", {"lead": raw, "messages": 0}) or {}
        if opp.get("error"):
            return notify_error(f"Could not read that opportunity: {opp['error']}")
        ref = opp.get("ref") or ""
        if not ref:
            return notify_error(f"That does not look like a CRM opportunity: {raw}")

        # Which RMM client is this? Resolved from the opportunity's partner, else the
        # sender's email domain - and left EMPTY rather than guessed, because a discovery
        # session pointed at the wrong customer's devices is worse than one that asks.
        client_name = opp.get("partner") or ""
        if not client_name and opp.get("email_domain"):
            try:
                r = hd_op(core, "resolve_client_by_domain", {"domain": opp["email_domain"]}) or {}
                client_name = r.get("client") or r.get("name") or ""
            except Exception:
                client_name = ""

        existing = (
            AIDecisionRequest.objects.filter(subject_kind="crm", subject_ref=ref)
            .order_by("-updated")
            .first()
        )
        created = False
        if existing:
            d = existing
        else:
            d = AIDecisionRequest.objects.create(
                token=get_random_string(32),
                # ticket_ref carries the subject too, so every existing consumer that
                # keys off it (AI History, the mobile inbox, the bridge's session
                # directory) finds this thread without being taught a new field.
                ticket_ref=ref,
                subject_kind="crm",
                subject_ref=ref,
                question="",
                context={
                    "subject": opp.get("name") or "",
                    "client": client_name,
                    "summary": (opp.get("description") or "")[:2000],
                    "requester": opp.get("email") or "",
                    "opportunity_url": opp.get("url") or "",
                    "stage_at_open": opp.get("stage") or "",
                },
                status="open",
            )
            created = True

        base = (
            dj_settings.CORS_ORIGIN_WHITELIST[0]
            if getattr(dj_settings, "CORS_ORIGIN_WHITELIST", None) else ""
        )
        url = f"{base}/ai-decision/{d.token}" if base else ""

        # Tell the chatter, once, when the thread is first opened. Not on every resume:
        # the rep does not need a notification each time an engineer reconnects.
        if created and url:
            who = (request.user.get_full_name() or request.user.username).strip()
            try:
                hd_op(core, "add_opportunity_note", {"lead": ref, "message":
                      f"<p><b>Pi.dev AI - pre-sales discovery started</b> by {who}.</p>"
                      f"<p>An engineer is surveying what the customer has so this can be quoted from fact. "
                      f"Findings will be posted here as a scope document (current state, in/out of scope, "
                      f"phases in engineering hours, assumptions, and what still needs confirming).</p>"
                      f'<p><a href="{url}">Open the discovery session</a> (BlueCloud AI - RMM login required)</p>'})
            except Exception:
                pass   # the thread is the point; the courtesy note is not worth failing for

        return Response({
            "token": d.token, "url": url, "created": created,
            "subject_ref": ref, "opportunity": opp.get("name") or "",
            "stage": opp.get("stage") or "", "client": client_name,
            "odoo_url": opp.get("url") or "",
            "quotations": opp.get("quotations") or [],
        })


class AIScheduleAction(APIView):
    """Create/list AI scheduled actions (run once at a due time). Human-directed for
    now - NOT created automatically by triage."""

    permission_classes = [IsAuthenticated]

    def get(self, request):
        from agents.models import Agent
        from core.models import AIScheduledAction

        # Scope the same way as /ai/tasks/: agent, site, or client. Without a filter
        # we still return everything the user is permitted to see (capped).
        qs = AIScheduledAction.objects.select_related(
            "agent", "agent__site", "agent__site__client"
        ).order_by("run_at")
        agent_id = request.query_params.get("agent_id")
        site = request.query_params.get("site")
        client = request.query_params.get("client")
        ticket_ref = request.query_params.get("ticket_ref")
        status = request.query_params.get("status")
        permitted = Agent.objects.filter_by_role(request.user)  # type: ignore
        qs = qs.filter(agent__in=permitted) | qs.filter(agent__isnull=True)
        if agent_id:
            qs = qs.filter(agent__agent_id=agent_id)
        elif site:
            qs = qs.filter(agent__site_id=site)
        elif client:
            qs = qs.filter(agent__site__client_id=client)
        if ticket_ref:
            qs = qs.filter(ticket_ref=ticket_ref)
        if status:
            qs = qs.filter(status=status)
        rows = qs.distinct()[:200]
        return Response([{
            "id": r.id, "ticket_ref": r.ticket_ref,
            "agent": r.agent.hostname if r.agent else None,
            "agent_id": r.agent.agent_id if r.agent else None,
            "hostname": r.agent.hostname if r.agent else None,
            "client": (r.agent.site.client.name if r.agent and r.agent.site_id else None),
            "site": (r.agent.site.name if r.agent and r.agent.site_id else None),
            "action": r.action, "run_at": r.run_at.isoformat(),
            "status": r.status, "allow_mutating": r.allow_mutating,
            "created_by": r.created_by, "result": r.result,
        } for r in rows])

    def post(self, request):
        from django.utils import timezone as djangotime
        from django.utils.dateparse import parse_datetime

        from agents.models import Agent
        from core.models import AIScheduledAction

        raw = str(request.data.get("run_at") or "").strip()
        run_at = parse_datetime(raw)
        if not run_at:
            return notify_error("run_at must be an ISO 8601 datetime (e.g. 2026-07-22T07:00:00Z).")
        if djangotime.is_naive(run_at):
            run_at = djangotime.make_aware(run_at, djangotime.get_current_timezone())
        action = str(request.data.get("action") or "").strip()
        if not action:
            return notify_error("action is required.")
        agent = None
        aid = request.data.get("agent_id")
        if aid:
            agent = Agent.objects.filter(agent_id=aid).first()
            if not agent:
                return notify_error(f"agent not found: {aid}")
        obj = AIScheduledAction.objects.create(
            agent=agent, ticket_ref=(request.data.get("ticket_ref") or "")[:100],
            action=action, run_at=run_at,
            allow_mutating=bool(request.data.get("allow_mutating", True)),
            created_by=getattr(request.user, "username", "")[:150],
        )
        return Response({"id": obj.id, "run_at": obj.run_at.isoformat(), "status": obj.status})

    def delete(self, request, pk=None):
        from core.models import AIScheduledAction

        pk = pk or request.data.get("id")
        obj = get_object_or_404(AIScheduledAction, pk=pk)
        obj.delete()
        return Response({"ok": True})
class AIResolveDevices(APIView):
    """Link an Odoo company (+ optional requester username) to the RMM client and
    the user's device(s). Called by the pi-trmm-bridge during ticket resolution.

    Body: {domain?, company_name?, username?}
    Returns: {rmm_client, match_method, confidence, agents:[...], candidates:[...]}
    """

    permission_classes = [IsAuthenticated]

    _STOP = {"the", "and", "inc", "llc", "pc", "co", "company", "corp",
             "group", "of", "services", "service", "pa", "ltd", "lp"}

    @classmethod
    def _toks(cls, s):
        import re
        return {t for t in re.sub(r"[^a-z0-9 ]", " ", (s or "").lower()).split()
                if t and t not in cls._STOP}

    @staticmethod
    def _norm(s):
        import re
        return re.sub(r"[^a-z0-9]", "", (s or "").lower())

    def _find_client(self, domain, company_name):
        import json

        from clients.models import Client

        core = get_core_settings()
        try:
            cmap = json.loads(core.ai_ticket_client_map or "{}")
        except Exception:
            cmap = {}
        clients = list(Client.objects.all())
        by_name = {self._norm(c.name): c for c in clients}
        # 1) explicit override (domain then company)
        ov = (cmap.get("by_domain", {}) or {}).get((domain or "").lower()) \
            or (cmap.get("by_company", {}) or {}).get(company_name or "")
        if ov and self._norm(ov) in by_name:
            return by_name[self._norm(ov)], "override", 1.0
        # 2) exact normalized name match
        if company_name and self._norm(company_name) in by_name:
            return by_name[self._norm(company_name)], "exact_name", 1.0
        # 3) fuzzy token overlap (fraction of the RMM client's tokens covered)
        ct = self._toks(company_name)
        best, score = None, 0.0
        if ct:
            for c in clients:
                rt = self._toks(c.name)
                if not rt:
                    continue
                inter = len(rt & ct)
                if not inter:
                    continue
                s = inter / max(len(rt), len(ct))
                if s > score:
                    best, score = c, s
        if best and score >= 0.6:
            return best, "fuzzy", round(score, 2)
        return None, "none", 0.0

    @staticmethod
    def _nuser(s):
        import re
        s = (s or "").split("\\")[-1].split("@")[0]
        return re.sub(r"[^a-z0-9]", "", s.lower())

    def _name_candidates(self, username, person_name):
        """Normalized login-name guesses from the email local part + the person's
        display name (handles JaneSmith vs 'Jane Smith', jsmith,
        jane.smith, smith, etc.)."""
        import re

        cands = set()
        if username:
            cands.add(self._nuser(username))
        parts = [p for p in re.split(r"[^A-Za-z0-9]+", person_name or "") if p]
        if parts:
            first, last = parts[0].lower(), parts[-1].lower()
            cands.update({
                self._nuser(person_name), first + last, last + first,
                first[:1] + last, last + first[:1], first + last[:1], last,
            })
        return {c for c in cands if len(c) >= 4}

    def post(self, request):
        from agents.models import Agent

        domain = (request.data.get("domain") or "").strip().lower()
        company_name = (request.data.get("company_name") or "").strip()
        person_name = (request.data.get("person_name") or "").strip()
        hostname = (request.data.get("hostname") or "").strip()
        username = (request.data.get("username") or "").strip()
        if username and "@" in username:
            username = username.split("@", 1)[0]
        if username and "\\" in username:
            username = username.split("\\", 1)[-1]

        # A device hostname may arrive as an FQDN (pve01.acme.local) - the
        # agent's hostname is the SHORT name (pve01), so match on that.
        short_host = hostname.split(".")[0].strip() if hostname else ""

        client, method, confidence = self._find_client(domain, company_name)

        # FALLBACK: if the company name/domain didn't resolve but we have a device
        # hostname, find the AGENT by hostname - the agent's client IS the company.
        # (This is the reliable path for host-named alerts, e.g. a Proxmox backup report
        #  for pve01.acme.local -> the pve01 agent -> its RMM client.)
        if not client and short_host:
            ha = list(
                Agent.objects.filter(hostname__iexact=short_host)
                .select_related("site", "site__client")[:20]
            ) or list(
                Agent.objects.filter(hostname__icontains=short_host)
                .select_related("site", "site__client")[:20]
            )
            client_ids = {a.site.client_id for a in ha if a.site_id}
            if ha and len(client_ids) == 1:
                client = ha[0].site.client
                method, confidence = "hostname", 0.9

        if not client:
            # The company didn't resolve AND the hostname is ambiguous (the same name
            # exists at several clients). Still hand back those candidates WITH the client
            # each one belongs to, so an automated caller can disambiguate on its own -
            # e.g. by asking each candidate for its own FQDN - instead of dead-ending.
            # Returning them is not an assertion that any of them is the right device.
            amb = []
            if short_host:
                amb = list(
                    Agent.objects.filter(hostname__iexact=short_host)
                    .select_related("site", "site__client")[:20]
                ) or list(
                    Agent.objects.filter(hostname__icontains=short_host)
                    .select_related("site", "site__client")[:20]
                )
            return Response({
                "rmm_client": None, "match_method": "none", "confidence": 0.0,
                "agents": [], "candidates": [],
                "hostname_searched": hostname or None,
                "ambiguous_matches": [
                    {"agent_id": a.agent_id, "hostname": a.hostname,
                     "client": a.client.name if a.client else "",
                     "site": a.site.name if a.site_id else ""}
                    for a in amb
                ],
                "note": "No RMM client match by company name, domain, or device hostname. "
                        "ambiguous_matches lists devices sharing this hostname across clients - "
                        "confirm identity on the device before trusting any of them.",
            })

        base_url = (settings.CORS_ORIGIN_WHITELIST[0]
                    if getattr(settings, "CORS_ORIGIN_WHITELIST", None) else "")

        def _agent_dict(a):
            return {
                "agent_id": a.agent_id,
                "hostname": a.hostname,
                # Which client this device actually belongs to. Callers that act
                # automatically MUST check this: hostname lookups fall back to a
                # global search, and reused names (vm01, pve01) are extremely common,
                # so a match is not proof the device is this customer's.
                "client": a.client.name if a.client else "",
                "os": a.operating_system,
                "plat": a.plat,
                "logged_in_user": a.logged_in_username,
                "last_user": a.last_logged_in_user,
                "last_seen": str(a.last_seen) if a.last_seen else None,
                "online": a.status == "online" if hasattr(a, "status") else None,
                "device_url": f"{base_url}/agents/{a.agent_id}" if base_url else "",
            }

        agents = list(
            Agent.objects.filter(site__client=client)
            .select_related("site", "site__client")
            .only("agent_id", "hostname", "operating_system", "plat",
                  "logged_in_username", "last_logged_in_user", "last_seen", "site")
        )
        cands = self._name_candidates(username, person_name)
        matched = []
        if cands:
            for a in agents:
                keys = {self._nuser(a.logged_in_username), self._nuser(a.last_logged_in_user)}
                keys.discard("")
                # strong match: a normalized login equals one of our name candidates
                if keys & cands:
                    matched.append(a)

        # Hostname lookup - the right way to find a SERVER/infra device named in a
        # ticket (e.g. pve01). Search within the client first, then globally.
        host_matches = []
        if hostname:
            hl = (short_host or hostname).lower()
            host_matches = [a for a in agents if hl in (a.hostname or "").lower()]
            if not host_matches:
                extra = (
                    Agent.objects.filter(hostname__icontains=short_host or hostname)
                    .select_related("site", "site__client")
                    .only("agent_id", "hostname", "operating_system", "plat",
                          "logged_in_username", "last_logged_in_user", "last_seen", "site")[:20]
                )
                host_matches = list(extra)
        # candidates = client's agents (cap), so a human/AI can pick if no exact user match
        candidates = agents[:50]
        return Response({
            "rmm_client": client.name,
            "match_method": method,
            "confidence": confidence,
            "username_searched": username or None,
            "name_candidates": sorted(cands),
            "hostname_searched": hostname or None,
            "hostname_matches": [_agent_dict(a) for a in host_matches],
            "agents": [_agent_dict(a) for a in matched],
            "candidates": [_agent_dict(a) for a in candidates],
            "agent_count": len(agents),
        })


class GetAddBulkAICommand(APIView):
    permission_classes = [IsAuthenticated, BulkAIPerms]

    def get(self, request):
        cmds = BulkAICommand.objects.select_related("model", "client", "site").prefetch_related("agents")
        return Response(BulkAICommandSerializer(cmds, many=True).data)

    def post(self, request):
        from agents.models import Agent
        from tacticalrmm.permissions import _has_perm_on_client, _has_perm_on_site

        data = request.data.copy()
        agent_ids = data.pop("agent_ids", None) or []
        if isinstance(agent_ids, str):
            agent_ids = [agent_ids]
        # validate target access (mirrors bulk command)
        if data.get("target") == "client" and data.get("client"):
            if not _has_perm_on_client(request.user, data["client"]):
                raise PermissionDenied()
        elif data.get("target") == "site" and data.get("site"):
            if not _has_perm_on_site(request.user, data["site"]):
                raise PermissionDenied()

        serializer = BulkAICommandSerializer(data=data, partial=True)
        serializer.is_valid(raise_exception=True)
        cmd = serializer.save(
            created_by=request.user.username, modified_by=request.user.username
        )
        if agent_ids:
            cmd.agents.set(Agent.objects.filter(agent_id__in=agent_ids))
        _arm_bulk_next_run(cmd)
        return Response("ok")


def _arm_bulk_next_run(cmd):
    from core.tasks import _compute_bulk_next_run

    # only recurring commands get a next_run; "now" ones run on demand
    cmd.next_run = (
        _compute_bulk_next_run(cmd) if cmd.run_mode == "schedule" else None
    )
    cmd.save(update_fields=["next_run"])


class UpdateDeleteBulkAICommand(APIView):
    permission_classes = [IsAuthenticated, BulkAIPerms]

    def put(self, request, pk):
        from agents.models import Agent

        cmd = get_object_or_404(BulkAICommand, pk=pk)
        data = request.data.copy()
        agent_ids = data.pop("agent_ids", None)
        serializer = BulkAICommandSerializer(instance=cmd, data=data, partial=True)
        serializer.is_valid(raise_exception=True)
        cmd = serializer.save(modified_by=request.user.username)
        if agent_ids is not None:
            cmd.agents.set(Agent.objects.filter(agent_id__in=agent_ids))
        _arm_bulk_next_run(cmd)
        return Response("ok")

    def delete(self, request, pk):
        get_object_or_404(BulkAICommand, pk=pk).delete()
        return Response("ok")


class RunBulkAICommandNow(APIView):
    permission_classes = [IsAuthenticated, BulkAIPerms]

    def post(self, request, pk):
        from core.tasks import run_bulk_ai_command

        get_object_or_404(BulkAICommand, pk=pk)
        run_bulk_ai_command.delay(pk, triggered_by="manual")
        return Response("Bulk AI command queued to run now")


class BulkAICommandResults(APIView):
    """Latest run per agent for one bulk command (computers-left / results-right
    viewer). Scoped to the agents the caller may see."""

    permission_classes = [IsAuthenticated, BulkAIPerms]

    def get(self, request, pk):
        from agents.models import Agent

        get_object_or_404(BulkAICommand, pk=pk)
        permitted = Agent.objects.filter_by_role(request.user)  # type: ignore
        runs = (
            AITaskRun.objects.filter(bulk_id=pk, agent__in=permitted)
            .select_related("agent__site__client")
            .order_by("agent_id", "-started_at")
        )
        seen = set()
        latest = []
        for r in runs:
            if r.agent_id in seen:
                continue
            seen.add(r.agent_id)
            latest.append(r)
        latest.sort(key=lambda r: (r.agent.hostname.lower() if r.agent else ""))
        return Response(AITaskRunSerializer(latest, many=True).data)


def _revoke_ai_agent_tasks(cmd_id=None):
    """Revoke (terminate) queued/active Celery AI runner tasks. If cmd_id is
    given, only tasks for that bulk command; otherwise all AI runner tasks.
    Returns the number of tasks revoked."""
    from tacticalrmm.celery import app

    names = (
        "run_bulk_ai_agent",
        "run_bulk_ai_command",
        "run_ai_task",
    )
    revoked = 0
    try:
        insp = app.control.inspect(timeout=8)
        buckets = []
        for getter in (insp.active, insp.reserved, insp.scheduled):
            try:
                buckets.append(getter() or {})
            except Exception:
                pass
        for bucket in buckets:
            for _worker, tasks in bucket.items():
                for t in tasks:
                    tname = t.get("name", "") or ""
                    if not any(tname.endswith(n) for n in names):
                        continue
                    if cmd_id is not None:
                        args = t.get("args") or []
                        # run_bulk_ai_agent(cmd_id, agent_pk, ...) / run_bulk_ai_command(cmd_id)
                        if not (isinstance(args, list) and args and args[0] == cmd_id):
                            continue
                    app.control.revoke(t["id"], terminate=True, signal="SIGTERM")
                    revoked += 1
    except Exception:
        pass
    return revoked


def _abort_bridge_runs(run_ids=None, all_runs=False):
    """Tell the bridge to abort in-flight headless runs (stops LLM spend)."""
    bridge = getattr(settings, "PI_BRIDGE_URL", "http://127.0.0.1:8787")
    payload = {"all": True} if all_runs else {"run_ids": list(run_ids or [])}
    try:
        r = requests.post(f"{bridge}/pi/run/abort", json=payload, timeout=15)
        return r.json()
    except Exception as e:
        return {"ok": False, "error": str(e)}


class StopBulkAICommand(APIView):
    """Kill switch for one bulk AI command: disable it, revoke its queued/active
    Celery tasks, abort its in-flight bridge runs, and mark running rows stopped."""

    permission_classes = [IsAuthenticated, BulkAIPerms]

    def post(self, request, pk):
        from core.tasks import cmd_stop_set

        cmd = get_object_or_404(BulkAICommand, pk=pk)
        # 1) stop it from (re)dispatching
        cmd.enabled = False
        cmd.next_run = None
        cmd.save(update_fields=["enabled", "next_run"])
        # set the per-command stop flag so any queued backlog no-ops on execute
        cmd_stop_set(pk)
        # 2) revoke queued/active celery runner tasks for this command
        revoked = _revoke_ai_agent_tasks(cmd_id=pk)
        # 3) abort in-flight bridge runs + mark rows stopped
        running = AITaskRun.objects.filter(bulk_id=pk, status="running")
        run_ids = list(running.values_list("run_id", flat=True))
        bridge = _abort_bridge_runs(run_ids=run_ids)
        stopped = running.update(
            status="error",
            summary="Stopped by operator",
            finished_at=djangotime.now(),
        )
        return Response(
            {
                "detail": f"Stopped '{cmd.name}': disabled, {revoked} queued tasks revoked, "
                f"{bridge.get('aborted', 0)} live runs aborted, {stopped} rows marked stopped.",
                "revoked": revoked,
                "aborted": bridge.get("aborted", 0),
                "stopped": stopped,
            }
        )


class StopAllAIRuns(APIView):
    """Emergency stop: abort ALL in-flight AI runs (bulk + scheduled) and revoke
    all queued AI runner tasks. Does NOT disable schedules (use per-command stop
    for that) - purely halts current spend."""

    permission_classes = [IsAuthenticated, BulkAIPerms]

    def post(self, request):
        from core.tasks import ai_kill_set

        # set the global kill flag first so any queued backlog no-ops on execute
        ai_kill_set(seconds=900)
        revoked = _revoke_ai_agent_tasks(cmd_id=None)
        bridge = _abort_bridge_runs(all_runs=True)
        stopped = AITaskRun.objects.filter(status="running").update(
            status="error",
            summary="Stopped by operator (emergency stop)",
            finished_at=djangotime.now(),
        )
        return Response(
            {
                "detail": f"Emergency stop: {revoked} queued tasks revoked, "
                f"{bridge.get('aborted', 0)} live runs aborted, {stopped} rows marked stopped.",
                "revoked": revoked,
                "aborted": bridge.get("aborted", 0),
                "stopped": stopped,
            }
        )


class PreviewBulkAITargets(APIView):
    """Return how many/which online agents a target selection would hit."""

    permission_classes = [IsAuthenticated, BulkAIPerms]

    def post(self, request):
        from core.tasks import _resolve_bulk_targets

        class _Tmp:
            pass

        tmp = _Tmp()
        tmp.target = request.data.get("target", "all")
        tmp.client_id = request.data.get("client")
        tmp.site_id = request.data.get("site")
        tmp.mon_type = request.data.get("mon_type", "all")
        tmp.os_type = request.data.get("os_type", "all")
        tmp.filters = request.data.get("filters") or []
        tmp.filter_match = request.data.get("filter_match", "any")
        # resolve the FULL matched set (ignore exclusions) so the UI can show
        # every match with an exclude checkbox; we mark/count exclusions below.
        tmp.exclude_agent_ids = []
        exclude_ids = set(request.data.get("exclude_agent_ids") or [])

        agent_ids = request.data.get("agent_ids") or []

        class _AgentsProxy:
            def values_list(self, *a, **k):
                from agents.models import Agent

                return Agent.objects.filter(agent_id__in=agent_ids).values_list("pk", flat=True)

        tmp.agents = _AgentsProxy()
        agents = _resolve_bulk_targets(tmp)
        from core.tasks import _bulk_max_agents

        cap = _bulk_max_agents()
        effective = [a for a in agents if a.agent_id not in exclude_ids]
        return Response(
            {
                "online_count": len(effective),  # after exclusions (what will run)
                "matched_count": len(agents),  # before exclusions
                "excluded_count": len(agents) - len(effective),
                "cap": cap,
                "over_cap": len(effective) > cap,
                "agents": [
                    {
                        "agent_id": a.agent_id,
                        "hostname": a.hostname,
                        "client": a.client.name,
                        "site": a.site.name,
                        "excluded": a.agent_id in exclude_ids,
                    }
                    for a in agents[:500]
                ],
            }
        )


class AIVerifierLint(APIView):
    """Validate an alert-verifier rule set without running it: lists each rule (name,
    shell, enabled, parked) and anything structurally wrong, so rules can be authored
    in Global Settings without trial and error."""

    permission_classes = [IsAuthenticated, PiPerms]

    def post(self, request):
        import requests as _requests

        bridge = getattr(settings, "PI_BRIDGE_URL", "http://127.0.0.1:8787")
        code = request.data.get("code")
        if code is None:
            code = get_core_settings().ai_verifier_code or ""
        try:
            r = _requests.post(f"{bridge}/pi/verify-lint", json={"code": code}, timeout=(5, 30))
            return Response(r.json())
        except Exception as e:
            return Response({"ok": False, "error": f"bridge error: {e}", "rules": []})


class AIHelpdeskCaps(APIView):
    """Report how each helpdesk operation is CLASSIFIED and which surfaces may use it.

    Runs no operation. Product code denies any operation the integration declares as
    mutating but leaves unclassified - the safe default, but a silent one: adding an
    operation to helpdesk.js, or dropping exports.opClasses, otherwise only surfaces when
    enforcement blocks a working feature. This makes it visible in Global Settings first.
    """

    permission_classes = [IsAuthenticated, PiPerms]

    def post(self, request):
        import requests as _requests

        core = get_core_settings()
        bridge = getattr(settings, "PI_BRIDGE_URL", "http://127.0.0.1:8787")
        code = request.data.get("code")
        if code is None:
            code = core.ai_helpdesk_code or ""
        if not code.strip():
            return Response({"ok": False, "error": "no helpdesk integration code configured"})
        try:
            r = _requests.post(
                f"{bridge}/pi/helpdesk-caps",
                json={
                    "helpdesk_code": code,
                    "helpdesk_api": {
                        "base_url": core.ai_helpdesk_api_base_url or "",
                        "api_key": core.ai_helpdesk_api_key or "",
                    },
                },
                timeout=(5, 60),
            )
            return Response(r.json())
        except Exception as e:
            return Response({"ok": False, "error": f"bridge error: {e}", "ops": []})


class AIVerifierTest(APIView):
    """Dry-run a verifier against ONE real ticket and return the verdict + evidence.
    ALWAYS forced dry_run, so testing can never cancel a ticket - it only inspects the
    device read-only and reports what the rule would decide."""

    permission_classes = [IsAuthenticated, PiPerms]

    def post(self, request):
        import requests as _requests

        core = get_core_settings()
        ref = (request.data.get("ticket_ref") or "").strip()
        if not ref:
            return Response({"error": "ticket_ref required"}, status=status.HTTP_400_BAD_REQUEST)
        code = request.data.get("code")
        if code is None:
            code = core.ai_verifier_code or ""
        if not code.strip():
            return Response({"error": "no verifier code to test"}, status=status.HTTP_400_BAD_REQUEST)
        bridge = getattr(settings, "PI_BRIDGE_URL", "http://127.0.0.1:8787")
        try:
            r = _requests.post(
                f"{bridge}/pi/verify-alert",
                json={
                    "ticket_ref": ref,
                    "verifier_code": code,
                    "dry_run": True,  # hard-forced: a test must never change a ticket
                    "helpdesk_api": {
                        "base_url": core.ai_helpdesk_api_base_url or "",
                        "api_key": core.ai_helpdesk_api_key or "",
                    },
                    "helpdesk_code": core.ai_helpdesk_code or "",
                },
                timeout=(10, 420),
            )
            return Response(r.json())
        except Exception as e:
            return Response({"matched": False, "error": f"bridge error: {e}"})


class AIModelCatalogRefresh(APIView):
    """Re-read what each enabled provider currently offers, diff it against the last
    snapshot, and let helpdesk.js report any change. Returns the run summary."""

    permission_classes = [IsAuthenticated, CoreSettingsPerms]

    def post(self, request):
        from core.tasks import refresh_ai_model_catalog

        result = refresh_ai_model_catalog(force=True)
        core = get_core_settings()
        return Response({
            "result": result,
            "checked": core.ai_model_catalog_checked,
        })


class AIRuntimeStatus(APIView):
    """What the AI runtime is now, what it could be, and whether an update could run
    right this second. Read-only - safe to poll from the settings screen."""

    permission_classes = [IsAuthenticated, CoreSettingsPerms]

    def get(self, request):
        from core.tasks import (
            _runtime_busy,
            _runtime_installed_version,
            _runtime_latest_version,
        )

        core = get_core_settings()
        installed, ierr = _runtime_installed_version()
        latest, lerr = _runtime_latest_version(core.ai_runtime_update_target)
        busy, detail = _runtime_busy()
        return Response({
            "installed": installed,
            "installed_error": ierr,
            "latest": latest,
            "latest_error": lerr,
            "update_available": bool(installed and latest and installed != latest),
            "busy": busy,
            "busy_detail": detail,
            "last_run": core.ai_runtime_update_last_run,
            "last_result": core.ai_runtime_update_last_result,
            "last_version": core.ai_runtime_update_last_version,
        })


class AIDailyReportSendNow(APIView):
    """Build and email the activity report immediately, ignoring the schedule."""

    permission_classes = [IsAuthenticated, CoreSettingsPerms]

    def post(self, request):
        from core.tasks import send_daily_ticket_report

        result = send_daily_ticket_report(force=True)
        core = get_core_settings()
        return Response({"result": result, "last_run": core.ai_daily_report_last_run})


class AITechProductivitySendNow(APIView):
    """Build and email the Technician Productivity Analysis immediately.

    Separate endpoint from the activity report because it is a separate report with a separate
    window default (a week, not a day): coaching conversations happen on a weekly rhythm, and a
    single day is far too little data to score anyone on.
    """

    permission_classes = [IsAuthenticated, CoreSettingsPerms]

    def post(self, request):
        from core.tasks import send_tech_productivity_report

        hours = request.data.get("hours")
        recipients = request.data.get("recipients") or None
        options = request.data.get("options") or {}
        result = send_tech_productivity_report(
            hours=int(hours) if hours else None,
            recipients_override=recipients,
            options=options,
        )
        return Response({"result": result})


class AIRuntimeUpdateNow(APIView):
    """Run the update immediately, ignoring the time window. Everything else still
    applies: it refuses while work is in flight, probes compatibility, and rolls back."""

    permission_classes = [IsAuthenticated, CoreSettingsPerms]

    def post(self, request):
        from core.tasks import run_ai_runtime_update

        result = run_ai_runtime_update(force=True)
        core = get_core_settings()
        return Response({
            "result": result,
            "last_run": core.ai_runtime_update_last_run,
            "last_version": core.ai_runtime_update_last_version,
        })
