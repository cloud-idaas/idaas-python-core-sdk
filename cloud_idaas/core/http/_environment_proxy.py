"""Resolve and select an opt-in proxy for HTTPS destinations."""

import logging
import os
from typing import Optional
from urllib.parse import unquote, urlsplit

import urllib3

from cloud_idaas.core.config.http_configuration import HttpConfiguration
from cloud_idaas.core.exceptions import ConfigException, HttpException
from cloud_idaas.core.http._metadata_endpoints import is_instance_metadata_host

logger = logging.getLogger(__name__)


def _proxy_env(name: str) -> str:
    value = os.environ.get(name)
    if value is not None:
        return value.strip()
    lowercase = name.lower()
    value = os.environ.get(lowercase)
    if value is None:
        return ""
    logger.warning("Using lowercase proxy environment variable %s. Prefer %s.", lowercase, name)
    return value.strip()


def resolve_proxies(configuration: Optional[HttpConfiguration], use_env_proxy: Optional[bool]) -> dict[str, str]:
    if configuration is not None:
        settings = (configuration.use_https_proxy, configuration.https_proxy)
        if any(value is not None for value in settings):
            if configuration.use_https_proxy is True:
                return {"https": configuration.https_proxy or ""}
            if not configuration._allow_proxy_environment_fallback:
                return {}
        elif use_env_proxy is None:
            use_env_proxy = configuration._use_env_proxy
    if use_env_proxy is None:
        enabled = _proxy_env("IDAAS_USE_HTTPS_PROXY").lower()
        if enabled not in ("", "true", "false"):
            raise ConfigException("InvalidProxyConfiguration", "IDAAS_USE_HTTPS_PROXY must be true or false")
        use_env_proxy = enabled == "true"
    if not use_env_proxy:
        return {}
    return {"https": _proxy_env("HTTPS_PROXY")}


def select_proxy(url, proxies, clients, lock, options, direct):
    proxy_url = proxies.get("https")
    if not proxy_url:
        return direct
    target = urlsplit(url)
    if target.scheme != "https" or is_instance_metadata_host(target.hostname):
        return direct
    with lock:
        if proxy_url not in clients:
            proxy = urllib3.util.parse_url(proxy_url)
            if proxy.scheme not in ("http", "https") or not proxy.host:
                raise HttpException("Invalid proxy configuration")
            proxy_headers = None
            if proxy.auth is not None:
                proxy_headers = urllib3.make_headers(proxy_basic_auth=unquote(proxy.auth))
                proxy = proxy._replace(auth=None)
            clients[proxy_url] = urllib3.ProxyManager(proxy.url, proxy_headers=proxy_headers, **options)
        return clients[proxy_url]
