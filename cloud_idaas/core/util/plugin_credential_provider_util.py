import logging
import sys
from importlib.metadata import entry_points
from threading import RLock
from typing import Optional

from cloud_idaas.core.constants import PluginConstants
from cloud_idaas.core.exceptions import ConfigException
from cloud_idaas.core.provider.plugin_credential_provider import PluginCredentialProvider

logger = logging.getLogger(__name__)


class PluginCredentialProviderUtil:
    _discovery_lock = RLock()
    _plugin_credential_provider_dict: Optional[dict[str, PluginCredentialProvider]] = None

    @classmethod
    def _init_plugin_credential_provider_dict(cls):
        if cls._plugin_credential_provider_dict:
            return
        # Python 3.10+ uses entry_points(group=...)
        # Python 3.9 uses entry_points().get(group, [])
        if sys.version_info >= (3, 10):
            eps = entry_points(group=PluginConstants.PLUGIN_GROUP_NAME)
        else:
            eps = entry_points().get(PluginConstants.PLUGIN_GROUP_NAME, [])
        cls._plugin_credential_provider_dict = {}
        for ep in eps:
            try:
                # load plugin class
                plugin_cls = ep.load()

                if not issubclass(plugin_cls, PluginCredentialProvider):
                    logger.warning("Plugin %s does not implement PluginCredentialProvider, skipping", ep.name)
                    continue

                plugin = plugin_cls()

                cls._plugin_credential_provider_dict[ep.name] = plugin
                logger.info("Loaded plugin %s", ep.name)
            except Exception:
                logger.error("Failed to load plugin %s", ep.name)

    @classmethod
    def get_plugin_credential_provider(cls, plugin_name: Optional[str]) -> PluginCredentialProvider:
        if not plugin_name or not plugin_name.strip():
            raise ConfigException(error_message="plugin_name can not be empty.")

        with cls._discovery_lock:
            if cls._plugin_credential_provider_dict is None:
                cls._init_plugin_credential_provider_dict()
            plugin_credential_provider = (cls._plugin_credential_provider_dict or {}).get(plugin_name)
        if not plugin_credential_provider:
            raise ConfigException(error_message=f"Plugin {plugin_name} not found")

        return plugin_credential_provider
