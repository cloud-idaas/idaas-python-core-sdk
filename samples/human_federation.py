"""Human login -> target application -> PAM STS -> GetCallerIdentity, without logging credentials."""

import os
import sys

from alibabacloud_sts20150401.client import Client as StsClient
from alibabacloud_tea_openapi.models import Config

from cloud_idaas.adapter.alibabacloud.pam import IDaaSPamAklessCredentialFactory
from cloud_idaas.core import IDaaSCredentialProviderFactory as Factory


def main() -> None:
    """Read the external Core configuration and verify that STS accepts the issued credentials."""
    role_arn = os.environ["ALIBABA_CLOUD_ROLE_ARN"]
    endpoint = os.environ["ALIBABA_CLOUD_STS_ENDPOINT"]
    provider = None
    try:
        Factory.init(os.environ["CLOUD_IDAAS_CONFIG_PATH"])
        provider = IDaaSPamAklessCredentialFactory.get_alibaba_cloud_credentials_provider(role_arn)
        credentials = provider.get_credentials()
        client = StsClient(
            Config(
                access_key_id=credentials.access_key_id,
                access_key_secret=credentials.access_key_secret,
                security_token=credentials.security_token,
                endpoint=endpoint,
                protocol="https",
            )
        )
        response = client.get_caller_identity()
        expected = role_arn.replace(":role/", ":assumed-role/", 1) + "/"
        if not response.body or not (response.body.arn or "").startswith(expected):
            raise RuntimeError("Caller identity returned a different role")
        print("GetCallerIdentity confirmed the expected Akless role.")
    finally:
        if provider is not None:
            provider.close()
        Factory.reset()


if __name__ == "__main__":
    try:
        main()
    except Exception:
        # Third-party exceptions may include response bodies; keep interactive output fixed.
        print("Human federation verification failed; check configuration and authorization", file=sys.stderr)
        sys.exit(1)
