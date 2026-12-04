"""Check the installed wheel's exchange return contract with mypy."""

from cloud_idaas.core import (
    IDaaSCredentialProviderFactory,
    IDaaSMachineTokenExchangeCredentialProvider,
    IDaaSTokenResponse,
)


def exchange(provider: IDaaSMachineTokenExchangeCredentialProvider) -> IDaaSTokenResponse:
    return provider.get_credential("DUMMY_SUBJECT", "urn:ietf:params:oauth:token-type:access_token")


def exchange_via_factory(subject: str, actor: str, token_type: str) -> IDaaSTokenResponse:
    provider = IDaaSCredentialProviderFactory.get_idaas_token_exchange_credential_provider()
    return provider.get_credential(
        subject, token_type, actor_token=actor, actor_token_type=token_type, scope="api|read"
    )
