import pytest

from exception_classifier import ErrorCategory, classify_exception


telethon_errors = pytest.importorskip("telethon.errors")


@pytest.mark.parametrize(
    ("error_name", "category"),
    [
        ("UserBannedInChannelError", ErrorCategory.ACCOUNT_RESTRICTED),
        ("ChannelPrivateError", ErrorCategory.TARGET_UNAVAILABLE),
    ],
)
def test_chat_restrictions_are_not_account_quarantines(error_name, category):
    error_type = getattr(telethon_errors, error_name, None)
    if error_type is None:
        pytest.skip(f"{error_name} is unavailable in this Telethon version")

    result = classify_exception(error_type(request=None))

    assert result.category is category
    assert result.is_quarantinable is False
    assert result.terminal is False


@pytest.mark.parametrize("message", ["banned", "blocked", "revoked"])
def test_string_fallback_does_not_promote_broad_keywords(message):
    result = classify_exception(RuntimeError(message))

    assert result.category is not ErrorCategory.ACCOUNT_BANNED


def test_string_fallback_does_not_quarantine_on_duplicated():
    result = classify_exception(RuntimeError("duplicated"))

    assert result.category is not ErrorCategory.AUTH_KEY_DUPLICATED


def test_auth_key_duplicated_string_still_matches():
    result = classify_exception(RuntimeError("auth_key_duplicated"))

    assert result.category is ErrorCategory.AUTH_KEY_DUPLICATED
    assert result.terminal is True


def test_two_ip_authorization_key_string_is_duplicated():
    result = classify_exception(RuntimeError(
        "The authorization key (session file) was used under two different IP addresses simultaneously"
    ))

    assert result.category is ErrorCategory.AUTH_KEY_DUPLICATED


def test_string_fallback_does_not_flood_on_spam():
    result = classify_exception(RuntimeError("spam"))

    assert result.category is not ErrorCategory.ACCOUNT_FLOOD


def test_flood_string_still_matches():
    result = classify_exception(RuntimeError("flood wait"))

    assert result.category is ErrorCategory.ACCOUNT_FLOOD


def test_disconnected_is_retryable_network():
    result = classify_exception(RuntimeError("Cannot send requests while disconnected"))
    assert result.retryable is True
    assert result.is_quarantinable is False