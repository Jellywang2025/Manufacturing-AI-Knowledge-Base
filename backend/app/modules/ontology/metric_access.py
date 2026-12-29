from sqlalchemy import ColumnElement, and_, or_, select

from app.core.policy import PermissionContext, current_web_operation_condition
from app.modules.ontology.access import RULING_READ
from app.modules.ontology.metric_models import MetricDefinition
from app.modules.ontology.object_access import object_scope
from app.modules.ontology.object_models import BusinessObject
from otc_domain_pack.mapping_templates import OBJECTS


def metric_definition_scope(context: PermissionContext) -> ColumnElement[bool]:
    object_code = MetricDefinition.definition["object_code"].as_string()
    custom_visible = select(BusinessObject.id).where(
        BusinessObject.code == object_code, object_scope(context),
    ).correlate(MetricDefinition).exists()
    return and_(
        MetricDefinition.workspace_id == context.selected_workspace(),
        current_web_operation_condition(context, RULING_READ, all_company=True),
        or_(object_code.in_(tuple(OBJECTS)), custom_visible),
    )
