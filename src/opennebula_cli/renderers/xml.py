"""XML renderer."""

from __future__ import annotations

from typing import Any
from xml.etree.ElementTree import Element, SubElement, tostring

from opennebula_cli.renderers.base import RenderContext, to_primitive

OFFICIAL_XML_ITEM_TAGS: dict[str, str] = {
    "vm": "VM",
    "host": "HOST",
    "image": "IMAGE",
    "template": "VMTEMPLATE",
    "vnet": "VNET",
    "datastore": "DATASTORE",
    "cluster": "CLUSTER",
    "user": "USER",
    "group": "GROUP",
    "acl": "ACL",
    "secgroup": "SECURITY_GROUP",
    "market": "MARKETPLACE",
    "marketapp": "MARKETPLACEAPP",
}


def _append(parent: Element, key: str, value: Any, *, official_schema: bool) -> None:
    if key == "#text":
        text = "" if value is None else str(value).strip()
        if text:
            parent.text = f"{parent.text}{text}" if parent.text else text
        return
    if key.startswith("@") and len(key) > 1:
        parent.set(key[1:], "" if value is None else str(value))
        return
    if isinstance(value, list) and official_schema:
        for item in value:
            _append(parent, key, item, official_schema=True)
        return
    node = SubElement(parent, key)
    if isinstance(value, dict):
        for child_key, child_value in value.items():
            _append(node, str(child_key), child_value, official_schema=official_schema)
    elif isinstance(value, list):
        for item in value:
            _append(node, "item", item, official_schema=False)
    else:
        node.text = "" if value is None else str(value)


def render_xml(data: Any, *, ctx: RenderContext) -> None:
    """Render XML output."""

    primitive = to_primitive(data)
    if ctx.official_schema:
        item_tag = OFFICIAL_XML_ITEM_TAGS.get(
            (ctx.resource or "").lower(),
            (ctx.resource or "RESULT").upper(),
        )
        if isinstance(primitive, list):
            root = Element(f"{item_tag}_POOL")
            for item in primitive:
                _append(root, item_tag, item, official_schema=True)
        elif isinstance(primitive, dict):
            root = Element(item_tag)
            for key, value in primitive.items():
                _append(root, str(key), value, official_schema=True)
        else:
            root = Element(item_tag)
            root.text = "" if primitive is None else str(primitive)
    else:
        root = Element(ctx.resource or "result")
        if isinstance(primitive, dict):
            for key, value in primitive.items():
                _append(root, str(key), value, official_schema=False)
        elif isinstance(primitive, list):
            for item in primitive:
                _append(root, "item", item, official_schema=False)
        else:
            root.text = str(primitive)
    ctx.console.file.write(f"{tostring(root, encoding='unicode')}\n")
