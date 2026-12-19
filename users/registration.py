from dataclasses import dataclass

from django.db.models import Q, QuerySet, Value
from django.db.models.functions import Concat

from .models import Role, User


@dataclass(frozen=True)
class RegistrationPage:
    count: int
    pending_count: int
    results: QuerySet[User]


def registration_rows() -> QuerySet[User]:
    return User.objects.select_related("avatar").order_by("id")


def registration_page(*, status: str, search: str, page: int, page_size: int) -> RegistrationPage:
    users = registration_rows()
    guests = users.filter(role__code=Role.Code.GUEST)
    pending = guests.filter(registration_status=User.RegistrationStatus.PENDING)
    if status == "APPROVED":
        rows = users.filter(role__code=Role.Code.STUDENT)
    else:
        rows = guests.filter(registration_status=status)

    if search:
        rows = rows.alias(
            full_name=Concat("first_name", Value(" "), "last_name"),
            surname_first=Concat("last_name", Value(" "), "first_name"),
        ).filter(
            Q(username__icontains=search)
            | Q(full_name__icontains=search)
            | Q(surname_first__icontains=search)
        )

    count = rows.count()
    pending_count = (
        count if status == User.RegistrationStatus.PENDING and not search else pending.count()
    )
    start = (page - 1) * page_size
    results = rows[start : start + page_size] if start < count else rows.none()
    return RegistrationPage(count=count, pending_count=pending_count, results=results)


def decide_registration(user_id: int, *, approve: bool) -> bool:
    # Условие и решение входят в один UPDATE. Конкурирующий запрос после
    # ожидания блокировки увидит, что заявка уже закрыта.
    guest = Role.objects.get(code=Role.Code.GUEST)
    pending = User.objects.filter(
        pk=user_id,
        role=guest,
        registration_status=User.RegistrationStatus.PENDING,
    )
    if approve:
        student = Role.objects.get(code=Role.Code.STUDENT)
        return bool(pending.update(role=student, registration_status=None))
    return bool(pending.update(registration_status=User.RegistrationStatus.REJECTED))
