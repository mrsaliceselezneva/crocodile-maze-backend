from dataclasses import dataclass
from typing import Literal

from django.db.models import Q, QuerySet, Value
from django.db.models.functions import Concat

from .models import Role, User

ADMISSION_ROLES = (Role.Code.STUDENT, Role.Code.TEACHER)


@dataclass(frozen=True)
class RegistrationPage:
    count: int
    pending_count: int
    results: QuerySet[User]


def registration_rows() -> QuerySet[User]:
    return User.objects.select_related("avatar").order_by("id")


def search_users(rows: QuerySet[User], search: str) -> QuerySet[User]:
    if search:
        rows = rows.alias(
            full_name=Concat("first_name", Value(" "), "last_name"),
            surname_first=Concat("last_name", Value(" "), "first_name"),
        ).filter(
            Q(username__icontains=search)
            | Q(full_name__icontains=search)
            | Q(surname_first__icontains=search)
        )
    return rows


def registration_page(*, status: str, search: str, page: int, page_size: int) -> RegistrationPage:
    users = registration_rows()
    guests = users.filter(role__code=Role.Code.GUEST)
    pending = guests.filter(registration_status=User.RegistrationStatus.PENDING)
    if status == "APPROVED":
        rows = users.filter(role__code=Role.Code.STUDENT)
    else:
        rows = guests.filter(registration_status=status)

    rows = search_users(rows, search)
    count = rows.count()
    pending_count = (
        count if status == User.RegistrationStatus.PENDING and not search else pending.count()
    )
    start = (page - 1) * page_size
    results = rows[start : start + page_size] if start < count else rows.none()
    return RegistrationPage(count=count, pending_count=pending_count, results=results)


def decide_registration(
    user_id: int,
    *,
    action: Literal["approve", "reject", "accept"],
    role: Role.Code = Role.Code.STUDENT,
) -> bool:
    # Только явное решение из «Отказов» может отменить отказ. Проверяем
    # исходный статус в том же UPDATE, чтобы запоздавший запрос его не перезаписал.
    expected = (
        User.RegistrationStatus.REJECTED if action == "accept" else User.RegistrationStatus.PENDING
    )
    guest = Role.objects.get(code=Role.Code.GUEST)
    applicant = User.objects.filter(pk=user_id, role=guest, registration_status=expected)
    if action == "reject":
        return bool(applicant.update(registration_status=User.RegistrationStatus.REJECTED))
    if role not in ADMISSION_ROLES:
        raise ValueError("Можно принять только ученика или учителя.")
    target = Role.objects.get(code=role)
    return bool(applicant.update(role=target, registration_status=None))
