"""Authoritative OpenNebula 7.4 state and type enum labels."""

from __future__ import annotations

HOST_STATES: tuple[str, ...] = (
    "INIT",
    "MONITORING_MONITORED",
    "MONITORED",
    "ERROR",
    "DISABLED",
    "MONITORING_ERROR",
    "MONITORING_INIT",
    "MONITORING_DISABLED",
    "OFFLINE",
)

IMAGE_STATES: tuple[str, ...] = (
    "INIT",
    "READY",
    "USED",
    "DISABLED",
    "LOCKED",
    "ERROR",
    "CLONE",
    "DELETE",
    "USED_PERS",
    "LOCKED_USED",
    "LOCKED_USED_PERS",
)

IMAGE_TYPES: tuple[str, ...] = (
    "OS",
    "CDROM",
    "DATABLOCK",
    "KERNEL",
    "RAMDISK",
    "CONTEXT",
    "BACKUP",
    "FILESYSTEM",
)

DATASTORE_STATES: tuple[str, ...] = (
    "READY",
    "DISABLED",
)

DATASTORE_TYPES: tuple[str, ...] = (
    "IMAGE",
    "SYSTEM",
    "FILE",
    "BACKUP",
)

VNET_STATES: tuple[str, ...] = (
    "INIT",
    "READY",
    "LOCK_CREATE",
    "LOCK_DELETE",
    "DONE",
    "ERROR",
    "UPDATE_FAILURE",
)

MARKETPLACEAPP_STATES: tuple[str, ...] = (
    "INIT",
    "READY",
    "LOCKED",
    "ERROR",
    "DISABLED",
)

MARKETPLACEAPP_TYPES: tuple[str, ...] = (
    "UNKNOWN",
    "IMAGE",
    "VMTEMPLATE",
    "SERVICE_TEMPLATE",
)

__all__ = [
    "DATASTORE_STATES",
    "DATASTORE_TYPES",
    "HOST_STATES",
    "IMAGE_STATES",
    "IMAGE_TYPES",
    "MARKETPLACEAPP_STATES",
    "MARKETPLACEAPP_TYPES",
    "VNET_STATES",
]
