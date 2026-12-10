import json
import sys
from functools import wraps
from io import StringIO
from typing import Dict, Optional

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.core.paginator import Paginator
from django.http import JsonResponse, HttpResponse
from django.views.decorators.csrf import csrf_exempt
from django.db.models import Count, Q
from django.contrib.auth.hashers import get_hasher
from django.contrib.auth.decorators import login_not_required
from guardian.shortcuts import get_objects_for_user

from core.importer.datasets_exporter import DatasetsExporter
from core.importer.projects_exporter import ProjectsExporter
from core.lcsb.rems import handle_rems_callback
from core.lcsb.rems import synchronizer
from core.models import (
    User,
    Cohort,
    Partner,
    DiseaseTerm,
    Endpoint,
)
from core.constants import Permissions
from core.models.term_model import TermCategory, PhenotypeTerm, StudyTerm, GeneTerm
from core.utils import DaisyLogger
from web.views.utils import get_client_ip, get_user_or_contact_by_oidc_id


logger = DaisyLogger(__name__)


def create_error_response(
    message: str, more: Optional[Dict] = None, status: int = 500
) -> JsonResponse:
    if more is None:
        more = {}
    body = {"status": "Error", "description": message}
    return JsonResponse({**more, **body}, status=status)


def match_person_relation(field_name: str, value: str) -> Q:
    """
    Matches a Project whose contacts, local_custodians, or company_personnel
    has the given value (case-insensitive) for the given field name.
    """
    return (
        Q(**{f"contacts__{field_name}__iexact": value})
        | Q(**{f"local_custodians__{field_name}__iexact": value})
        | Q(**{f"company_personnel__{field_name}__iexact": value})
    )


def filter_by_user_permissions(request, queryset, model_name):
    if getattr(request, "api_user", None):
        permission = f"core.{Permissions.PROTECTED.value}_{model_name.lower()}"
        return get_objects_for_user(
            request.api_user,
            permission,
            klass=queryset,
            use_groups=True,
            accept_global_perms=True,
        )
    return queryset


def protect_api(write_required=False):
    """
    Checks if there is a GET or POST parameter that:
    * contains either GLOBAL_API_KEY from settings
    * matches one of User's api_key attribute
    """

    def decorator(view):
        @wraps(view)
        def wrapper(request, *args, **kwargs):
            key = (
                request.GET.get("API_KEY")
                or request.POST.get("API_KEY")
                or request.headers.get("X-API-Key")
            )
            if not key:
                return create_error_response("API key required", status=401)

            global_api_key = getattr(settings, "GLOBAL_API_KEY", None)
            if global_api_key and key == global_api_key:
                request.is_global_api = True
                return view(request, *args, **kwargs)

            if write_required or request.method not in ["GET", "HEAD", "OPTIONS"]:
                return create_error_response(
                    "Write operations require global API key", status=403
                )

            if user := User.objects.filter(api_key=key).first():
                request.api_user = user
                return view(request, *args, **kwargs)

            hashed_key = get_hasher("default").encode(key, salt=settings.SECRET_KEY)
            if endpoint := Endpoint.objects.filter(api_key=hashed_key).first():
                request.api_endpoint_id = endpoint.id
                return view(request, *args, **kwargs)
            return create_error_response("Invalid API key", status=401)

        return wrapper

    return decorator


"""
Rapido API method, we should probably use django rest framework if we want to develop API further.
"""


def users(request):
    return JsonResponse(
        {
            "results": [
                {"id": user.pk, "text": str(user)}
                for user in User.objects.all()
                if not user.username == "AnonymousUser"
            ]
        }
    )


@login_not_required
@csrf_exempt
def cohorts(request):
    return JsonResponse(
        {
            "results": [
                cohort.to_dict() for cohort in Cohort.objects.filter(_is_published=True)
            ]
        }
    )


@protect_api()
def partners_extended(request):
    fields = request.GET.get("fields", None)
    partners = Partner.objects.all()
    if "published" in request.GET:
        published = request.GET.get("published", "true").lower() == "true"
        partners = partners.filter(_is_published=published)
    return JsonResponse(
        {"results": [partner.to_dict(fields=fields) for partner in partners]}
    )


@login_not_required
@csrf_exempt
def partners(request):
    if request.GET.get("API_KEY") or request.headers.get("X-API-Key"):
        return partners_extended(request)

    partners = Partner.objects.filter(_is_published=True)
    return JsonResponse({"results": [partner.to_dict() for partner in partners]})


@login_not_required
def termsearch(request, category):
    search = request.GET.get("search")
    page = request.GET.get("page")
    if not search or not page:
        return create_error_response("Missing 'search' or 'page' parameter", status=400)

    if category == TermCategory.disease.value:
        matching_terms = DiseaseTerm.objects.filter(label__icontains=search).order_by(
            "id"
        )
    elif category == TermCategory.phenotype.value:
        matching_terms = PhenotypeTerm.objects.filter(label__icontains=search).order_by(
            "id"
        )
    elif category == TermCategory.study.value:
        matching_terms = StudyTerm.objects.filter(label__icontains=search).order_by(
            "id"
        )
    elif category == TermCategory.gene.value:
        matching_terms = GeneTerm.objects.filter(label__icontains=search).order_by("id")
    else:
        matching_terms = []

    paginator = Paginator(matching_terms, 25)

    if int(page) > paginator.num_pages:
        return create_error_response("Page number out of range", status=400)

    matching_terms_on_page = paginator.get_page(page)

    results = []
    for matching_term in matching_terms_on_page:
        results.append({"id": matching_term.id, "text": matching_term.label})

    return JsonResponse(
        {"results": results, "pagination": {"more": int(page) < paginator.num_pages}}
    )


@login_not_required
@csrf_exempt
@protect_api()
def datasets(request):
    endpoint_id = getattr(request, "api_endpoint_id", None)
    global_export = getattr(request, "is_global_api", False)
    objects = get_filtered_entities(request, "Dataset")
    objects = filter_by_user_permissions(request, objects, "dataset")
    if "project_id" in request.GET:
        project_id = request.GET.get("project_id", "")
        objects = objects.filter(project__id=project_id)
    if "project_title" in request.GET:
        project_title = request.GET.get("project_title", "")
        objects = objects.filter(project__title__iexact=project_title)
    exporter = DatasetsExporter(
        objects=objects,
        endpoint_id=endpoint_id,
        include_unpublished=global_export or hasattr(request, "api_user"),
    )

    try:
        buffer = exporter.export_to_buffer(StringIO())

        return HttpResponse(buffer.getvalue())
    except Exception as e:
        return create_error_response(
            "Something went wrong during exporting the datasets", {"more": str(e)}
        )


def get_filtered_entities(request, model_name):
    model_class = getattr(sys.modules["core.models"], model_name)
    filters = {}
    for filter_key in request.GET:
        if not getattr(model_class, filter_key, False):
            continue
        filters[filter_key] = request.GET.get(filter_key)

    return model_class.objects.filter(**filters)


@login_not_required
@csrf_exempt
@protect_api()
def contracts(request):
    objects = get_filtered_entities(request, "Contract")
    objects = objects.annotate(c=Count("project__datasets__exposures")).filter(c__gt=0)
    objects = filter_by_user_permissions(request, objects, "contract")
    if "project_id" in request.GET:
        project_id = request.GET.get("project_id", "")
        objects = objects.filter(project__id=project_id)
    try:
        object_dicts = []
        for contract in objects:
            cd = contract.to_dict()
            cd["source"] = settings.SERVER_URL
            object_dicts.append(cd)
        objects_json_buffer = StringIO()
        json.dump({"items": object_dicts}, objects_json_buffer, indent=4)
        return HttpResponse(objects_json_buffer.getvalue())
    except Exception as e:
        return create_error_response(
            "Something went wrong during exporting the contracts", {"more": str(e)}
        )


@login_not_required
@csrf_exempt
@protect_api()
def projects(request):
    endpoint_id = getattr(request, "api_endpoint_id", None)
    global_export = getattr(request, "is_global_api", False)
    fields = request.GET.get("fields", None)
    objects = get_filtered_entities(request, "Project")
    objects = filter_by_user_permissions(request, objects, "project")
    if "project_id" in request.GET:
        project_id = request.GET.get("project_id", "")
        objects = objects.filter(id=project_id)
    if "contact_email" in request.GET or "oidc_id" in request.GET:
        person_conditions = []
        if "contact_email" in request.GET:
            person_conditions.append(
                match_person_relation("email", request.GET.get("contact_email", ""))
            )
        if "oidc_id" in request.GET:
            person_conditions.append(
                match_person_relation("oidc_id", request.GET.get("oidc_id", ""))
            )
        person_q = person_conditions[0]
        for condition in person_conditions[1:]:
            person_q |= condition
        objects = objects.filter(person_q).distinct()

    exporter = ProjectsExporter(
        objects=objects,
        endpoint_id=endpoint_id,
        include_unpublished=global_export or hasattr(request, "api_user"),
    )

    try:
        buffer = exporter.export_to_buffer(StringIO(), fields=fields)

        return HttpResponse(buffer.getvalue())
    except Exception as e:
        return create_error_response(
            "Something went wrong during exporting the projects", {"more": str(e)}
        )


@login_not_required
@csrf_exempt
def rems_endpoint(request):
    if request.method != "POST":
        return create_error_response("Method not allowed", status=405)
    try:
        if not getattr(settings, "REMS_INTEGRATION_ENABLED", False):
            raise RuntimeError("REMS endpoint called, but it's disabled.")

        ip = get_client_ip(request)
        logger.debug(f"REMS endpoint called from: {ip}...")

        allowed_ips = getattr(settings, "REMS_ALLOWED_IP_ADDRESSES", [])
        skip_check_setting = getattr(settings, "REMS_SKIP_IP_CHECK", False)
        if "*" in allowed_ips:
            skip_check_setting = True

        if len(allowed_ips) == 0 and not skip_check_setting:
            raise RuntimeError("REMS - the IP whitelist is empty, import failed!")

        if ip not in allowed_ips and not skip_check_setting:
            raise RuntimeError("REMS - the IP is not in the whitelist, import failed!")

        status = True if handle_rems_callback(request) else False
        logger.debug(f"REMS - was import successful?: {status}!")
        if status:
            return JsonResponse({"status": "Success"}, status=200)
        else:
            return JsonResponse({"status": "Failure"}, status=500)
    except (RuntimeError, ImproperlyConfigured) as ex:
        message = f"REMS - something is wrong with the configuration!"
        more = str(ex)
        logger.debug(f"{message} ({more})")
        return create_error_response(message)
    except Exception as ex:
        message = f"REMS - something went wrong during the import!"
        more = str(ex)
        logger.debug(f"{message} ({more}")
        return create_error_response(message, {"more": more})


@login_not_required
@csrf_exempt
@protect_api(write_required=True)
def force_keycloak_synchronization(request) -> JsonResponse:
    if request.method != "POST":
        return create_error_response("Method not allowed", status=405)
    try:
        logger.debug("Forcing refreshing the account information from Keycloak...")
        synchronizer.synchronize_all()
        logger.debug("...successfully refreshed the information from Keycloak!")
        return JsonResponse(
            f"OK ({synchronizer.__class__.__name__})", status=200, safe=False
        )
    except Exception as ex:
        return JsonResponse(
            f"Something went wrong (using: {synchronizer.__class__.__name__}): {ex}",
            status=500,
            safe=False,
        )


@login_not_required
@csrf_exempt
@protect_api()
def permissions(request, user_oidc_id: str) -> JsonResponse:
    system_daisy_user, created = User.objects.get_or_create(
        username="system::daisy",
    )
    if created:
        system_daisy_user.email = "lcsb.sysadmins+daisy@uni.lu"
        system_daisy_user.save()

    logger.debug("Permission API endpoint called...")
    user_found, contact_found, user, contact = get_user_or_contact_by_oidc_id(
        user_oidc_id
    )
    logger.debug(
        "...found User: " + str(user_found) + ", found Contact: " + str(contact_found)
    )

    if not user_found and not contact_found:
        message = "No contact nor user found!"
        logger.debug(message)
        return create_error_response(message, status=404)

    try:
        if user:
            permissions = user.get_access_permissions()
            return JsonResponse(permissions, status=200, safe=False)
        elif contact:
            permissions = contact.get_access_permissions()
            return JsonResponse(permissions, status=200, safe=False)
    except Exception as e:
        message = "Something went wrong during exporting the permissions"
        more = str(e)
        logger.debug(f"{message} ({more}")
        return create_error_response(message, {"more": more}, status=404)
