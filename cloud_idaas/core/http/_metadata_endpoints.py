"""Instance metadata hosts that always use a direct connection."""

from ipaddress import IPv6Address
from typing import Optional

_INSTANCE_METADATA_HOSTS = frozenset(
    {
        # Alibaba Cloud ECS
        "100.100.100.200",
        # Shared by AWS EC2 and Google Compute Engine
        "169.254.169.254",
        # AWS EC2 IPv6
        "fd00:ec2::254",
        # Google Compute Engine
        "metadata.google.internal",
        "fd20:ce::254",
        # Tencent Cloud CVM
        "metadata.tencentyun.com",
        "169.254.0.23",
        "169.254.10.10",
    }
)


def is_instance_metadata_host(hostname: Optional[str]) -> bool:
    if not hostname:
        return False
    host = hostname.rstrip(".").lower()
    if ":" in host:
        try:
            host = IPv6Address(host).compressed
        except ValueError:
            return False
    return host in _INSTANCE_METADATA_HOSTS
