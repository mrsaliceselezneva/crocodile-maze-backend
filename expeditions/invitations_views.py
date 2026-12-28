from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.request import Request
from rest_framework.response import Response

from core.management_api import DETAIL_ERRORS, INVALID, StrictSerializer

from .game_views import STUDENT_ERRORS, GameView, IsStudent
from .group_serializers import GroupPersonSerializer
from .invitations import answer_invitation, pending_invitations


class StudentInvitationSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    group_id = serializers.IntegerField()
    group_name = serializers.CharField(source="group.name")
    teacher = GroupPersonSerializer()


class InvitationAnswerSerializer(StrictSerializer):
    accept = serializers.BooleanField()

    def validate_accept(self, value: bool) -> bool:
        if type(self.initial_data["accept"]) is not bool:
            raise serializers.ValidationError("Передайте true или false.")
        return value


class InvitationListView(GameView):
    permission_classes = [IsStudent]

    @extend_schema(
        summary="Мои приглашения в учебные группы",
        responses={200: StudentInvitationSerializer(many=True), **STUDENT_ERRORS},
    )
    def get(self, request: Request) -> Response:
        invitations = pending_invitations().filter(student=request.user).select_related("group", "teacher").only(
            "group__name", "teacher__username", "teacher__first_name", "teacher__last_name",
        )
        return Response(StudentInvitationSerializer(invitations, many=True).data)


class InvitationAnswerView(GameView):
    permission_classes = [IsStudent]

    @extend_schema(
        summary="Принять или отклонить приглашение в группу",
        request=InvitationAnswerSerializer,
        responses={204: None, 400: INVALID, 404: DETAIL_ERRORS[404], **STUDENT_ERRORS},
    )
    def post(self, request: Request, pk: int) -> Response:
        form = InvitationAnswerSerializer(data=request.data)
        form.is_valid(raise_exception=True)
        answer_invitation(request.user, pk, **form.validated_data)
        return Response(status=204)
