import os
import hashlib
import secrets
from datetime import timedelta
from django.conf import settings
from django.utils import timezone

from django.contrib.auth.tokens import PasswordResetTokenGenerator
from django.core.exceptions import ValidationError
from django.shortcuts import get_object_or_404
from rest_framework import generics, status
from rest_framework.authentication import TokenAuthentication
from rest_framework.authtoken.models import Token
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.status import (
    HTTP_400_BAD_REQUEST,
    HTTP_409_CONFLICT,
    HTTP_201_CREATED,
)
from django.core.management import call_command

from forkapi.authentication.HeaderAuthentication import HeaderAuthentication
from . import models, password_validation
from .models import PasswordResetToken, UserSettings
from .serializers import (
    UserSerializer,
    ResetPasswordRequestSerializer,
    UserProfileSerializer,
    UserSettingsSerializer,
)


class SignUpView(generics.CreateAPIView):
    authentication_classes = [HeaderAuthentication]
    serializer_class = UserSerializer
    permission_classes = (AllowAny,)

    def perform_create(self, serializer):
        """
        Creating and UserSettings for the user
        """
        instance = serializer.save()

        ##TODO:// Check if settings preferred_translate_language is needed
        UserSettings.objects.create(
            user=instance, preferred_translate_language="English"
        )


class LoginView(generics.CreateAPIView):
    """
    Retrieve Access Token for the user so can manage creating endpoint in recipe
    """

    authentication_classes = [HeaderAuthentication]

    def post(self, request, *args, **kwargs):
        user = get_object_or_404(models.User, email=request.data["email"])
        if not user.check_password(request.data["password"]):
            return Response("Forbidden", status.HTTP_403_FORBIDDEN)
        token, created = Token.objects.get_or_create(user=user)
        serializer = UserSerializer(user)
        # Temporary workaround for default language for recipe.filters.FilterRecipeByLanguage anonymous user does not have .settings
        os.environ["DEFAULT_RECIPE_DISPLAY_LANGUAGE"] = (
            user.settings.preferred_translate_language or "None"
        )
        return Response({"token": token.key, "user": serializer.data})


class UserProfileInfo(generics.RetrieveAPIView):
    authentication_classes = [TokenAuthentication]
    permission_classes = [IsAuthenticated]
    serializer_class = UserProfileSerializer

    def retrieve(self, request, *args, **kwargs):
        instance = request.user
        serializer = self.get_serializer(instance)
        return Response(serializer.data)


class DeleteAccountView(generics.DestroyAPIView):
    authentication_classes = [TokenAuthentication]
    queryset = models.User.objects.all()

    def destroy(self, request, *args, **kwargs):
        instance = request.user
        self.perform_destroy(instance)
        call_command("flush", interactive=False)
        return Response(status=status.HTTP_204_NO_CONTENT)


class UpdateUserPasswordUsernameAndEmail(generics.UpdateAPIView):
    authentication_classes = [TokenAuthentication]
    permission_classes = (IsAuthenticated,)
    queryset = models.User.objects.all()

    def put(self, request, *args, **kwargs):
        """
        Update password action
        """
        user = request.user
        new_password = request.data.get("new_password")
        old_password = request.data.get("old_password")

        if not user.check_password(old_password):
            return Response(
                data={"errors": ["Old password does not match current password"]},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            password_validation.validate_password_and_save_it(new_password, user=user)
        except ValidationError as ex:
            return Response(data={"errors": ex.messages}, status=HTTP_400_BAD_REQUEST)

        PasswordResetToken.objects.filter(email=user.email).delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

    def patch(self, request, *args, **kwargs):
        """
        Patch user username and email
        """
        partial = True
        instance = request.user
        serializer = UserSerializer(
            instance=instance, data=request.data, partial=partial
        )

        # TODO: Must be refactored errors from serializer -
        #  "{'username': [ErrorDetail(string='user with this username already exists.', code='unique')], 'email': [ErrorDetail(string='user with this email address already exists.', code='unique')]}"
        if not serializer.is_valid():
            errors = serializer.errors
            error_msg = (
                "This email address already exists or is invalid.Please choice another."
                if "email" in errors and "username" not in errors
                else "This username already exists.Please choice another."
                if "email" not in errors and "username" in errors
                else "This username and the email already exists.Please choice another."
            )

            return Response(data={"errors": [error_msg]}, status=HTTP_409_CONFLICT)

        self.perform_update(serializer)
        return Response(serializer.data)


class RequestPasswordReset(generics.GenericAPIView):
    """
    View to handle creating of password reset token request
    """

    authentication_classes = [HeaderAuthentication]
    permission_classes = (IsAuthenticated,)
    serializer_class = ResetPasswordRequestSerializer

    def post(self, request):
        serializer = self.serializer_class(data=request.data)
        if serializer.is_valid():
            email = request.data["email"]
            user = models.User.objects.filter(email=email).first()

            if user:
                token_generator = PasswordResetTokenGenerator()
                django_token = token_generator.make_token(user)
                nonce = secrets.token_urlsafe(32)
                token = f"{django_token}.{nonce}"
                PasswordResetToken.objects.filter(email=email).delete()
                PasswordResetToken.objects.create(
                    email=email,
                    token=hashlib.sha256(token.encode("utf-8")).hexdigest(),
                )

                return Response(
                    data={"token": token},
                    status=status.HTTP_201_CREATED,
                )

        return Response(
            {"error": "User with provided email not found"},
            status=status.HTTP_404_NOT_FOUND,
        )


class ResetPassword(generics.GenericAPIView):
    """
    View to reset the password if their available reset token
    The token got deleted after usage
    """

    permission_classes = (AllowAny,)
    authentication_classes = []

    def post(self, request, *args, **kwargs):
        password = request.data.get("password")
        confirm_password = request.data.get("confirm_password")

        if password != confirm_password:
            return Response(
                data={
                    "errors": [
                        "Confirm new password and the new password does not match"
                    ]
                },
                status=HTTP_400_BAD_REQUEST,
            )

        token_value = request.query_params.get("token")
        if not token_value or "." not in token_value:
            return Response(
                {"detail": "Invalid password reset token"},
                status=status.HTTP_404_NOT_FOUND,
            )

        token_hash = hashlib.sha256(token_value.encode("utf-8")).hexdigest()
        token = models.PasswordResetToken.objects.filter(token=token_hash).first()
        if not token:
            return Response(
                {"detail": "Invalid password reset token"},
                status=status.HTTP_404_NOT_FOUND,
            )

        if timezone.now() - token.created_at > timedelta(
            seconds=settings.PASSWORD_RESET_TIMEOUT
        ):
            token.delete()
            return Response(
                {"detail": "Invalid password reset token"},
                status=status.HTTP_404_NOT_FOUND,
            )

        django_token = token_value.rsplit(".", 1)[0]
        user = get_object_or_404(models.User, email=token.email)
        if not PasswordResetTokenGenerator().check_token(user, django_token):
            models.PasswordResetToken.objects.filter(email=token.email).delete()
            return Response(
                {"detail": "Invalid password reset token"},
                status=status.HTTP_404_NOT_FOUND,
            )

        try:
            password_validation.validate_password_and_save_it(password, user=user)
        except ValidationError as ex:
            return Response(
                data={"errors": ex.messages}, status=HTTP_400_BAD_REQUEST
            )

        models.PasswordResetToken.objects.filter(email=token.email).delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class UserSettingsView(generics.GenericAPIView):
    serializer_class = UserSettingsSerializer
    authentication_classes = [TokenAuthentication]
    permission_classes = (IsAuthenticated,)

    def get(self, request, *args, **kwargs):
        user = request.user
        instance = UserSettings.objects.get(user=user)
        serializer = self.get_serializer(instance)
        return Response(serializer.data)

    def patch(self, request, *args, **kwargs):
        user = request.user
        instance = UserSettings.objects.get(user=user)
        language = request.data.get("language")
        compact_pdf = request.data.get("compact_pdf")
        emoji_recipes = request.data.get("emoji_recipes")

        if language:
            instance.preferred_translate_language = language
            # TODO: Temporary workaround for default language for recipe.filters.FilterRecipeByLanguage
            os.environ["DEFAULT_RECIPE_DISPLAY_LANGUAGE"] = language
        if compact_pdf is not None:
            instance.compact_pdf = compact_pdf

        if emoji_recipes is not None:
            instance.emoji_recipes = emoji_recipes

        instance.save()
        serializer = self.get_serializer(instance)
        return Response(serializer.data, status=HTTP_201_CREATED)
