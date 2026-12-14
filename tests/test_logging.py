from vlooper.logging import redact


def test_redacts_credentials() -> None:
    dsn = "postgresql://vlooper_user:s3cretpass@postgres:5432/vlooper_db"
    text = (
        f"token=ghp_{'a' * 36} "
        "bot=123456789:AAaaBBccDDeeFFggHHiiJJkkLLmmNNOOPP "
        f"key=sk-{'b' * 24} dsn={dsn}"
    )
    redacted = redact(text)
    assert "ghp_" not in redacted
    assert "123456789:" not in redacted
    assert f"sk-{'b' * 24}" not in redacted
    assert "s3cretpass" not in redacted
    assert "postgresql://vlooper_user:***@postgres" in redacted
