from server.routers.llm_connections import MASKED_API_KEY, mask_secrets


def test_mask_secrets_hides_every_secret_field():
    config = {
        "api_key": "sk-real",
        "aws_access_key_id": "AKIA123",
        "aws_secret_access_key": "aws-secret",
        "aws_region_name": "us-east-1",
        "access_token": "codex-access",
        "refresh_token": "codex-refresh",
        "expires_at": 123,
    }

    safe = mask_secrets(config)

    assert safe["api_key"] == MASKED_API_KEY
    assert safe["aws_secret_access_key"] == MASKED_API_KEY
    assert safe["access_token"] == MASKED_API_KEY
    assert safe["refresh_token"] == MASKED_API_KEY
    assert safe["aws_access_key_id"] == "AKIA123"
    assert safe["aws_region_name"] == "us-east-1"
    assert safe["expires_at"] == 123
    assert "sk-real" not in str(safe) and "aws-secret" not in str(safe) and "codex-" not in str(safe)


def test_mask_secrets_leaves_absent_secrets_out():
    safe = mask_secrets({"aws_region_name": "us-east-1"})

    assert safe == {"aws_region_name": "us-east-1", "api_key": None}
