from typing import Annotated, Any, Dict, List, Optional

from pydantic import Field

from apps.opspilot.metis.llm.common.tool_shell import RunnableConfig, tool
from apps.opspilot.metis.llm.tools.monitor.utils import call_monitor_rpc, to_monitor_epoch_ms, wrap_error
from apps.opspilot.metis.llm.tools.user_clock import timezone_name_from_config

_LEVEL = "只接受 info、warning、error、critical、no_data。不接受中文或大写 ERROR。不传表示不按级别筛选。"
_STATUS = "只接受 new、closed、recovered。活跃告警是 new。不传表示不按状态筛选。"
_ALERT_TYPE = "只接受 alert、no_data。不传表示不按类型筛选。"
_INSTANCE_IDS = "监控实例 ID、主机名或 IP。不是 CMDB 的 inst_uuid 或 _id。"
_OBJECT_ID = "监控对象类型的数字 id，来自 monitor_list_objects。不是实例 ID。"


@tool(
    description=(
        "【监控策略告警】查询监控扫描产生的主机/实例活跃告警（MonitorAlert），"
        "对应监控详情页「告警列表」，不是告警中心工单；监控侧告警未必同步到告警中心。"
        "查某台主机是否还在告时，应用本工具并传 instance_ids（监控 instance_id/主机名/IP），"
        "可与 alerts_list_alerts 一起用；不要只查告警中心就下「无告警」结论。"
        "monitor_obj_id 可选，只能是 monitor_list_objects 返回的数字对象类型 id；"
        "禁止把实例标识填进 monitor_obj_id，禁止 CMDB 的 inst_uuid/_id。"
        "level、alert_type、instance_ids 的合法值写在参数说明里。"
    )
)
def monitor_list_active_alerts(
    config: RunnableConfig = None,
    monitor_obj_id: Annotated[Optional[str], Field(description=_OBJECT_ID)] = None,
    limit: int = 10,
    instance_ids: Annotated[Optional[List[str]], Field(description=_INSTANCE_IDS)] = None,
    level: Annotated[Optional[Any], Field(description=_LEVEL)] = None,
    alert_type: Annotated[Optional[Any], Field(description=_ALERT_TYPE)] = None,
) -> Dict[str, Any]:
    if monitor_obj_id not in (None, ""):
        obj_id = str(monitor_obj_id).strip()
        if not obj_id.isdigit():
            return wrap_error(
                "monitor_obj_id 必须是监控对象类型的数字 id（来自 monitor_list_objects 的 id）；"
                "CMDB 返回的 monitor_id、实例名、IP 或形如 1_IP_端口 的标识请放 instance_ids，不要填 monitor_obj_id。"
            )
    query_data = {
        "monitor_obj_id": monitor_obj_id,
        "limit": limit,
        "instance_ids": instance_ids or [],
        "level": level,
        "alert_type": alert_type,
    }
    return call_monitor_rpc(
        "query_latest_active_alerts",
        config,
        query_data=query_data,
    )


@tool(
    description=(
        "【监控策略告警历史】按时间窗查询监控扫描告警片段。"
        "必填 monitor_obj_id、start、end。"
        "status、level、alert_type、instance_ids 的合法值写在参数说明里。"
        "没写时区的时间按当前用户时区理解，不要当成 UTC；写了 Z 或 ±HH:MM 则按该偏移。"
    )
)
def monitor_query_alert_segments(
    monitor_obj_id: Annotated[Optional[str], Field(description=_OBJECT_ID)] = None,
    start: Optional[Any] = None,
    end: Optional[Any] = None,
    config: RunnableConfig = None,
    instance_ids: Annotated[Optional[List[str]], Field(description=_INSTANCE_IDS)] = None,
    status: Annotated[Optional[Any], Field(description=_STATUS)] = None,
    level: Annotated[Optional[Any], Field(description=_LEVEL)] = None,
    alert_type: Annotated[Optional[Any], Field(description=_ALERT_TYPE)] = None,
    page: int = 1,
    page_size: int = 100,
) -> Dict[str, Any]:
    if not monitor_obj_id:
        return wrap_error("monitor_obj_id is required")
    if start in (None, ""):
        return wrap_error("start is required")
    if end in (None, ""):
        return wrap_error("end is required")
    try:
        tz_name = timezone_name_from_config(config)
        start_ms = to_monitor_epoch_ms(start, tz_name)
        end_ms = to_monitor_epoch_ms(end, tz_name)
    except ValueError as exc:
        return wrap_error(str(exc))
    query_data = {
        "monitor_obj_id": monitor_obj_id,
        "start": start_ms,
        "end": end_ms,
        "instance_ids": instance_ids or [],
        "status": status,
        "level": level,
        "alert_type": alert_type,
        "page": page,
        "page_size": page_size,
    }
    return call_monitor_rpc(
        "query_monitor_alert_segments",
        config,
        query_data=query_data,
    )
