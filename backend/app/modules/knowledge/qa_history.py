from sqlalchemy import Select, select

from app.core.policy import PermissionContext, current_web_credential_condition
from app.modules.knowledge.models import Space
from app.modules.knowledge.permissions import (
    READ,
    current_operation_condition,
    readable_history_document_ids,
    space_condition,
)
from app.modules.knowledge.qa_models import Citation, Question, QuestionBasis


def visible_questions(context: PermissionContext, space_id: int | None = None) -> Select[tuple[Question]]:
    # 重识状态影响新取材；旧回答按引用资料的现时阅读权和正式业务状态回读。
    source_space = Question.space_id if space_id is None else space_id
    readable = readable_history_document_ids(context, source_space).correlate(Question)
    missing_source = (
        select(Citation.id)
        .where(Citation.question_id == Question.id, Citation.document_id.not_in(readable))
        .exists()
    )
    missing_basis = (
        select(QuestionBasis.document_id)
        .where(QuestionBasis.question_id == Question.id, QuestionBasis.document_id.not_in(readable))
        .exists()
    )
    query = select(Question).where(
        Question.asked_by == context.user_id,
        current_web_credential_condition(context),
        current_operation_condition(context, READ),
        ~missing_source,
        ~missing_basis,
    )
    if space_id is not None:
        return query.where(Question.space_id == space_id)
    return query.join(Space, Space.id == Question.space_id).where(space_condition(context))
