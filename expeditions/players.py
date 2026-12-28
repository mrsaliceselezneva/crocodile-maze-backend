from users.models import Role

PRIVATE_ROLES = (Role.Code.TEACHER, Role.Code.ADMIN)
PLAYER_ROLES = (Role.Code.STUDENT, *PRIVATE_ROLES)
