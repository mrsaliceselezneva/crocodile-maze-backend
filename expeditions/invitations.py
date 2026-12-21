from django.db import transaction
from django.db.models import Exists, F, OuterRef, QuerySet
from django.shortcuts import get_object_or_404
from rest_framework.exceptions import PermissionDenied, ValidationError

from core.management_api import StateConflict
from users.models import Role, User

from .models import GroupInvitation, Membership, StudyGroup


def pending_invitations() -> QuerySet[GroupInvitation]:
    members = Membership.objects.filter(group_id=OuterRef("group_id"), student_id=OuterRef("student_id"))
    return GroupInvitation.objects.filter(
        ~Exists(members), teacher_id=F("group__teacher_id"),
        teacher__is_active=True, teacher__role__code=Role.Code.TEACHER,
        student__is_active=True, student__role__code=Role.Code.STUDENT,
    ).order_by("-pk")


def lock_teacher(teacher_id: int, *, actor: User | None = None) -> User:
    # При блокировке аккаунта сначала блокируется User, затем освобождаются его группы.
    teacher = User.objects.select_for_update(of=("self",), no_key=True).filter(
        pk=teacher_id, is_active=True, role__code=Role.Code.TEACHER,
    ).first()
    if actor and (not teacher or teacher.session_version != actor.session_version):
        raise PermissionDenied("Доступ к группе изменился.")
    if not teacher:
        raise ValidationError({"teacher_id": ["Выберите действующего учителя."]})
    return teacher


def invite_student(group: StudyGroup, username: str) -> None:
    """Учитель и группа уже заблокированы. Повторный запрос возвращает то же приглашение."""
    student = User.objects.select_for_update(of=("self",)).filter(
        username__iexact=username, is_active=True, role__code=Role.Code.STUDENT,
    ).first()
    if not student:
        raise ValidationError({"username": ["Проверьте хендл ученика."]})
    if group.memberships.filter(student=student).exists():
        raise StateConflict("Ученик уже в этой группе.")
    previous = group.invitations.filter(student=student).first()
    if previous:
        if previous.teacher_id == group.teacher_id:
            return
        previous.delete()
    group.invitations.create(student=student, teacher_id=group.teacher_id)


@transaction.atomic
def answer_invitation(student: User, invitation_id: int, accept: bool) -> None:
    # Один и тот же порядок при ответе, прямом добавлении и отзыве. После ожидания
    # блокировок проверяем адресата и отправителя заново, прежде чем менять состав.
    group = get_object_or_404(
        StudyGroup.objects.select_for_update(of=("self",)),
        invitations__pk=invitation_id, invitations__student_id=student.pk,
    )
    if not User.objects.select_for_update().filter(
        pk=student.pk, role_id=student.role_id, is_active=True, session_version=student.session_version,
    ).exists():
        raise PermissionDenied("Доступ к приглашениям изменился.")
    invitation = get_object_or_404(
        pending_invitations(), pk=invitation_id, group=group, student=student,
    )
    if accept:
        Membership.objects.create(group=group, student=student)
    invitation.delete()
