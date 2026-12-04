# Human federation for local development

Select `HUMAN` + `OIDC` + `COMPUTER`. Under `authnConfiguration`, `humanAuthenticateClientId` identifies the device authorization client and defaults to `iap_developer`. The SDK requests `openid offline_access` for the human session. Set the top-level `clientId` and `scope` to the target application and its granted permissions. The SDK uses the human access token as the target application's `client_assertion` under the rule named by `applicationFederatedCredentialName`.

Configure the HTTPS token and device authorization endpoints on the authorization server shared by both clients. Keep TLS certificate verification enabled. The target application's federation rule must trust the human login and restrict the allowed users. Complete verification in your browser using the link shown in the terminal. The SDK prefers `verification_uri_complete` when available. Device authorization ends at the earlier of device code expiry or 180 seconds from the initial request. Polling defaults to five seconds and adds five seconds on `slow_down`.

The session cache is bound to the instance, human client, token endpoint, device endpoint and human scope. The SDK keeps the previous refresh token when a refresh response omits it and stores a replacement when one is issued. If the server returns `invalid_grant`, the SDK checks for a newer refresh token from the same login before requesting device authorization again. A missing or unusable session can also require a new login. Transient refresh errors follow the configured failure policy.

Use `CLOUD_IDAAS_HUMAN_CREDENTIAL_CACHE_PATH` to choose a private cache file. On POSIX, use a directory accessible only to its owner (0700) and an owner-only file (0600). When private storage is unavailable, the SDK uses memory. Keep cache files separate for each user and SDK. Remove obsolete unbound caches after upgrading and revoke the old session if others could read them.

Do not log tokens, assertions, Refresh Tokens, STS credentials or third-party response bodies. Verification links and short user codes belong only in the user's interactive terminal or UI. The example performs one GetCallerIdentity call using the freshly issued STS snapshot; applications needing repeated cloud calls should use the Akless adapter's dynamic credential interface.

The SDK dispatches the prompt on a worker. GUI applications should schedule display on their UI thread and return promptly. The caller stops waiting at the device deadline even if host UI code is still running.

## Setup

The default prompt requires an interactive stdout terminal. A GUI or redirected command can supply
`user_code_handler=show_prompt` to `IDaaSCredentialProviderFactory.init` or `init_with_config`.
The handler receives the verification URI and the short user code, or an empty string when the complete URI is sufficient. Concurrent callers share the pending login.

Install the compatible Core SDK and Alibaba Cloud Akless adapter, plus `alibabacloud-sts20150401`. The adapter is an optional example dependency, not a Core dependency.

Copy [the configuration example](../samples/human-federation.example.json) outside the repository and set `CLOUD_IDAAS_CONFIG_PATH` to that file. For this STS example, configure the PAM Developer API endpoint in `developerApiEndpoint` and a target scope granted for obtaining role credentials. Replace the example instance, client IDs, authentication endpoints and federation rule with your administrator's values.

Set `ALIBABA_CLOUD_ROLE_ARN` to the permitted role and `ALIBABA_CLOUD_STS_ENDPOINT` to your regional STS hostname (without a scheme). Run [the example](../samples/human_federation.py):

```sh
python samples/human_federation.py
```

The example compares the caller's assumed-role ARN with the configured RAM role. It prints a fixed success or failure message without exposing credentials.
