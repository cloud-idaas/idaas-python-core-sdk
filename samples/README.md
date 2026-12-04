# Samples

Use Python 3.9 or later and install `cloud-idaas-core`. Prepare a valid IDaaS application, an HTTPS authentication endpoint and an explicit scope granted to that application, following the root README.

Keep credentials in the configured environment variables or credential sources. The default configuration is `~/.cloud_idaas/client-config.json`; select another path with `CLOUD_IDAAS_CONFIG_PATH`. Do not put credential values in command-line arguments or logs.

- `client_secret_authentication.py` demonstrates repeated acquisition through the cached Provider.
- `token_exchange_with_client_secret_authentication.py` reads `IDAAS_SUBJECT_TOKEN` from the environment and exchanges it for the configured scope.

Samples print acquisition status only. Pass the resulting token to the intended authenticated request without printing it.

For personnel federation, see [setup and the complete STS example](../docs/human-federation.md).
