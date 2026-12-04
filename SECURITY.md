# Security

Report suspected vulnerabilities privately to the package author address listed
in `pyproject.toml`: cloudidaas@list.alibaba-inc.com. Use GitHub private vulnerability
reporting when it is available for this repository. Do not post an exploit or
credential material in a public issue.

Include the affected version, a minimal reproduction with fake credentials,
expected and observed behavior, and the impact. Remove tokens, private keys,
session material, customer identifiers and internal endpoints from attachments.
This project does not currently promise a support period for historical releases.

Keep TLS verification enabled and configure authentication endpoints from trusted
application settings. Credential objects redact their debugging representations;
explicit token accessors and serialization still return the values requested by
the caller, so protect those values and do not log them.
