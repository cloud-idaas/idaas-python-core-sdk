import os

from cloud_idaas.core.constants import OAuth2Constants
from cloud_idaas.core.factory import IDaaSCredentialProviderFactory


def token_exchange_sample():
    IDaaSCredentialProviderFactory.init()

    token_exchange_provider = IDaaSCredentialProviderFactory.get_idaas_token_exchange_credential_provider()

    # Use a user access token issued by the same IDaaS instance for the calling application.
    subject_token = os.environ["IDAAS_SUBJECT_TOKEN"]

    access_token = token_exchange_provider.get_issued_token(
        subject_token=subject_token,
        subject_token_type=OAuth2Constants.ACCESS_TOKEN_TYPE_VALUE,
    )

    print("Access token exchanged:", bool(access_token))
    return access_token


if __name__ == "__main__":
    print("=== Token Exchange Sample ===")
    token_exchange_sample()
