from pathlib import Path

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=Path(__file__).resolve().parent.parent / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
        hide_input_in_errors=True,
    )

    postgres_user: str = Field(min_length=1)
    postgres_password: SecretStr = Field(min_length=1)
    postgres_db: str = Field(min_length=1)
    postgres_host: str = "127.0.0.1"
    postgres_port: int = Field(default=5432, ge=1, le=65535)


class BotSettings(Settings):
    redis_host: str = "127.0.0.1"
    redis_port: int = Field(default=6379, ge=1, le=65535)
    bot_token: SecretStr = Field(min_length=1)
    gemini_api_key: SecretStr = SecretStr("")
    gemini_model: str = Field(
        default="gemini-3-flash-preview", pattern=r"^[a-zA-Z0-9_.-]+$"
    )


class WebSettings(BotSettings):
    admin_username: str = Field(default="admin", min_length=1, max_length=100)
    admin_password: SecretStr = SecretStr("")
    webhook_url: str = ""
    webhook_secret: SecretStr = SecretStr("")
    web_host: str = "127.0.0.1"
    web_port: int = Field(default=8080, ge=1, le=65535)

    @field_validator("admin_password")
    @classmethod
    def check_admin_password(cls, value: SecretStr) -> SecretStr:
        if value.get_secret_value() and len(value.get_secret_value()) < 12:
            raise ValueError(
                "Пароль администратора должен содержать не меньше 12 символов."
            )
        return value

    @field_validator("webhook_secret")
    @classmethod
    def check_webhook_secret(cls, value: SecretStr) -> SecretStr:
        import re

        if value.get_secret_value() and not re.fullmatch(
            r"[A-Za-z0-9_-]{32,256}", value.get_secret_value()
        ):
            raise ValueError(
                "Секрет webhook должен содержать от 32 до 256 латинских букв, цифр, _ или -."
            )
        return value
