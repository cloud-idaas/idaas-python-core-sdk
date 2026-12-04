import time

from cloud_idaas.core.factory import IDaaSCredentialProviderFactory


def loop_sample():
    while True:
        credential_provider_pam = IDaaSCredentialProviderFactory.get_idaas_credential_provider()
        access_token_pam = credential_provider_pam.get_bearer_token()
        print("Access token acquired:", bool(access_token_pam))
        time.sleep(10)


if __name__ == "__main__":
    IDaaSCredentialProviderFactory.init()
    loop_sample()
