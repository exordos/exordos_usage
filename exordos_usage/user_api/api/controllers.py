#    Copyright 2026 Genesis Corporation.
#
#    All Rights Reserved.
#
#    Licensed under the Apache License, Version 2.0 (the "License"); you may
#    not use this file except in compliance with the License. You may obtain
#    a copy of the License at
#
#         http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
#    WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
#    License for the specific language governing permissions and limitations
#    under the License.

import datetime
import logging
import uuid

from gcl_iam import exceptions as iam_exceptions
from gcl_iam import rules
from oslo_config import cfg
from restalchemy.api import controllers
from restalchemy.common import contexts, exceptions
from restalchemy.dm import filters as sql_filters

from exordos_usage.common import clients
from exordos_usage.user_api.dm import models, reports, usage

Core = clients.Core
Ecosystem = clients.Ecosystem
Victoria = clients.Victoria


class InvalidUsageQuery(exceptions.ValidationErrorException):
    message = "Select a project and a valid UTC range up to 31 days."


def select_project(iam, requested):
    iam.enforcer.enforce(rules.Rule("usage", "interval", "read"), do_raise=True)
    scope = iam.introspection_info().get("project_id")
    if scope and requested and uuid.UUID(str(scope)) != uuid.UUID(requested):
        raise iam_exceptions.Forbidden()
    if not scope and not requested:
        raise InvalidUsageQuery()
    return uuid.UUID(str(scope or requested))


class HealthController(controllers.Controller):
    def filter(self, filters, order_by=None):
        """Check service health without authentication."""
        return {"status": "ok"}


class ApiEndpointController(controllers.RoutesListController):
    __TARGET_PATH__ = "/v1/"


class UsageRoutesController(controllers.RoutesListController):
    __TARGET_PATH__ = "/v1/usage/"


class HypervisorsUsageRoutesController(controllers.RoutesListController):
    __TARGET_PATH__ = "/v1/usage/hypervisors/"


class NodesUsageRoutesController(controllers.RoutesListController):
    __TARGET_PATH__ = "/v1/usage/nodes/"


class ReportController(controllers.Controller):
    view = "summary"

    def filter(self, filters, order_by=None):
        """Read usage totals, a time series or a grouped breakdown."""
        params = self.request.GET
        allowed = {
            "start",
            "end",
            "project_id",
            "realm_uuid",
            "resource_uuid",
            "metric",
        }
        if self.view == "timeseries":
            allowed.add("step")
        if self.view == "breakdown":
            allowed.update({"group_by", "page_limit", "page_marker"})
        if set(params) - allowed or any(len(params.getall(k)) != 1 for k in params):
            raise InvalidUsageQuery()
        context = contexts.get_context()
        try:
            project = select_project(context.iam_context, params.get("project_id"))
            start, end = usage.utc(params["start"]), usage.utc(params["end"])
            if end <= start or end - start > datetime.timedelta(days=31):
                raise InvalidUsageQuery()
            if any(
                value.minute % 5 or value.second or value.microsecond
                for value in (start, end)
            ):
                raise InvalidUsageQuery()
            realm = uuid.UUID(params["realm_uuid"]) if "realm_uuid" in params else None
            resource = (
                uuid.UUID(params["resource_uuid"])
                if "resource_uuid" in params
                else None
            )
            metric = params.get("metric")
            if metric is not None and metric not in reports.METRIC_UNITS:
                raise InvalidUsageQuery()
            step = params.get("step", "1h")
            if step not in reports.STEPS:
                raise InvalidUsageQuery()
            if self.view == "timeseries":
                seconds = reports.STEPS[step]
                points = (
                    (usage.milliseconds(end) - 1) // (seconds * 1000)
                    - usage.milliseconds(start) // (seconds * 1000)
                    + 1
                )
                if points > 2000:
                    raise InvalidUsageQuery()
            group_by = params.get("group_by", "realm")
            if group_by not in {"realm", "resource"}:
                raise InvalidUsageQuery()
            limit = int(params.get("page_limit", "100"))
            if not 1 <= limit <= 200:
                raise InvalidUsageQuery()
            marker = (
                uuid.UUID(params["page_marker"]) if "page_marker" in params else None
            )
        except (ValueError, KeyError, OverflowError) as exc:
            raise InvalidUsageQuery() from exc
        result, next_marker = reports.read_report(
            context.get_session(),
            project,
            start,
            end,
            view=self.view,
            realm=realm,
            resource=resource,
            metric=metric,
            step=step,
            group_by=group_by,
            page_limit=limit,
            marker=marker,
        )
        response = {
            "project_id": str(project),
            "start": start,
            "end": end,
            **({"step": step} if self.view == "timeseries" else {}),
            **({"group_by": group_by} if self.view == "breakdown" else {}),
            **result,
        }
        headers = {"X-Pagination-Marker": next_marker} if next_marker else {}
        return response, 200, headers


class SummaryController(ReportController):
    view = "summary"


class TimeseriesController(ReportController):
    view = "timeseries"


class BreakdownController(ReportController):
    view = "breakdown"


class CurrentUsageUnavailable(exceptions.RestAlchemyException):
    code = 503
    message = "Current resource usage is temporarily unavailable."


class InvalidCurrentUsageQuery(exceptions.ValidationErrorException):
    message = "Select a project and a valid realm_uuid."


class InvalidHypervisorUsageQuery(exceptions.ValidationErrorException):
    message = "Select a valid hypervisor_uuid."


class UnsupportedHypervisorUsage(exceptions.RestAlchemyException):
    code = 422
    message = "Current usage requires an exordos_local_hyper host node."


class InvalidNodeUsageQuery(exceptions.ValidationErrorException):
    message = "Select a valid node_uuid."


class NodeCurrentUsageController(controllers.Controller):
    query_key = "node_uuid"
    query_error = InvalidNodeUsageQuery

    def lookup(self, resource, authorization):
        return Core.node(resource, authorization)

    def host_node(self, resource, body):
        return resource

    def filter(self, filters, order_by=None):
        """Read live node utilization after Core verifies resource access."""
        params = self.request.GET
        if set(params) != {self.query_key} or len(params.getall(self.query_key)) != 1:
            raise self.query_error()
        try:
            resource = uuid.UUID(params[self.query_key])
        except ValueError as exc:
            raise self.query_error() from exc
        authorization = self.request.headers.get("Authorization")
        if not authorization:
            raise iam_exceptions.Unauthorized()
        try:
            status, body = self.lookup(resource, authorization)
        except Exception as exc:
            logging.getLogger(__name__).exception(
                "Failed to verify compute resource access"
            )
            raise CurrentUsageUnavailable() from exc
        if status == 401:
            raise iam_exceptions.InvalidAuthTokenError()
        if status == 403:
            raise iam_exceptions.Forbidden()
        if status == 404:
            raise exceptions.NotFoundError(path=self.request.path)
        try:
            node = self.host_node(resource, body)
            settings = cfg.CONF.victoria
            result = Victoria(
                settings.endpoint, settings.username, settings.password
            ).current(node, datetime.datetime.now(datetime.timezone.utc))
        except UnsupportedHypervisorUsage:
            raise
        except Exception as exc:
            logging.getLogger(__name__).exception("Failed to read node usage")
            raise CurrentUsageUnavailable() from exc
        return {self.query_key: str(resource), "resource_uuid": str(node), **result}


class HypervisorCurrentUsageController(NodeCurrentUsageController):
    query_key = "hypervisor_uuid"
    query_error = InvalidHypervisorUsageQuery

    def lookup(self, resource, authorization):
        return Core.hypervisor(resource, authorization)

    def host_node(self, resource, body):
        spec = body["driver_spec"]
        if spec["kind"] != "exordos_local_hyper" or not spec.get("node"):
            raise UnsupportedHypervisorUsage()
        return uuid.UUID(spec["node"])


class CurrentUsageController(controllers.Controller):
    def filter(self, filters, order_by=None):
        """Read current CPU and memory utilization for a project realm."""
        params = self.request.GET
        if set(params) - {"project_id", "realm_uuid"} or any(
            len(params.getall(key)) != 1 for key in params
        ):
            raise InvalidCurrentUsageQuery()
        context = contexts.get_context()
        try:
            project = select_project(context.iam_context, params.get("project_id"))
            realm = uuid.UUID(params["realm_uuid"])
        except (ValueError, KeyError) as exc:
            raise InvalidCurrentUsageQuery() from exc
        # Resolve ownership before making any external metrics request.
        bindings = models.UsageBinding.objects.get_all(
            session=context.get_session(),
            filters={
                "project_id": sql_filters.EQ(project),
                "realm_uuid": sql_filters.EQ(realm),
                "valid_until": sql_filters.Is(None),
            },
        )
        if not bindings:
            raise exceptions.NotFoundError(path=self.request.path)
        if len(bindings) != 1:
            raise CurrentUsageUnavailable()
        binding = bindings[0]
        try:
            ownership = Ecosystem.from_config().realm(realm)
        except Exception as exc:
            logging.getLogger(__name__).exception(
                "Failed to verify current realm ownership"
            )
            raise CurrentUsageUnavailable() from exc
        if (
            ownership is None
            or ownership["project_id"] != project
            or ownership["resource_uuid"] != binding.resource_uuid
        ):
            raise exceptions.NotFoundError(path=self.request.path)
        settings = cfg.CONF.victoria
        try:
            result = Victoria(
                settings.endpoint, settings.username, settings.password
            ).current(
                binding.resource_uuid, datetime.datetime.now(datetime.timezone.utc)
            )
        except Exception as exc:
            logging.getLogger(__name__).exception(
                "Failed to read current resource usage"
            )
            raise CurrentUsageUnavailable() from exc
        return {
            "project_id": str(project),
            "realm_uuid": str(realm),
            "resource_uuid": str(binding.resource_uuid),
            **result,
        }
