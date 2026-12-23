"""
Helpers for the Links and Object References Zarr convention.

The convention stores links, object references in datasets, and object references in attributes with
paths relative to the node that holds them. See :ref:`sec-zarr-storage-links-references-convention` and
https://github.com/hdmf-dev/zarr-links-references for the specification.
"""

import os
import posixpath
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit
from urllib.request import url2pathname

CONVENTIONS_ATTR = "zarr_conventions"
"""Attribute in which a Group or Array registers the conventions it uses"""

LINKS_REFERENCES_ATTR = "links_references"
"""Attribute holding the properties of the Links and Object References convention"""

LINKS_REFERENCES_CONVENTION = {
    "uuid": "93624424-4c95-4eda-b86a-f1880206739f",
    "schema_url": "https://raw.githubusercontent.com/hdmf-dev/zarr-links-references/refs/tags/v1/schema.json",
    "spec_url": "https://github.com/hdmf-dev/zarr-links-references/blob/v1/README.md",
    "name": "links_references",
    "description": "Links and object references between nodes of Zarr hierarchies",
}
"""Registration of the Links and Object References convention in ``zarr_conventions``"""

REF_CONVENTION = {
    "uuid": "d89b30cf-ed8c-43d5-9a16-b492f0cd8786",
    "schema_url": "https://raw.githubusercontent.com/R-CF/zarr_convention_ref/refs/tags/v2.0.0/schema.json",
    "spec_url": "https://github.com/R-CF/zarr_convention_ref/blob/v2.0.0/README.md",
    "name": "ref",
    "description": "External Reference Convention",
}
"""Registration of the ``ref`` convention, whose objects identify the targets of links and references"""


def declares(attrs, convention):
    """
    Return whether the attributes of a node register a convention in ``zarr_conventions``.

    An entry matches by its ``uuid``, or by its ``name`` when it has no ``uuid``.

    :param attrs: The attributes of the Group or Array
    :param convention: The registration of the convention, e.g., :py:const:`LINKS_REFERENCES_CONVENTION`
    """
    for entry in attrs.get(CONVENTIONS_ATTR) or ():
        if not isinstance(entry, dict):
            continue
        if "uuid" in entry:
            if entry["uuid"] == convention["uuid"]:
                return True
        elif entry.get("name") == convention["name"]:
            return True
    return False


def add_conventions(registered, *conventions):
    """
    Return the ``zarr_conventions`` list with each of *conventions* registered once.

    :param registered: The current value of ``zarr_conventions``, or None
    :param conventions: The registrations to add
    """
    result = list(registered or [])
    for convention in conventions:
        if not declares({CONVENTIONS_ATTR: result}, convention):
            result.append(dict(convention))
    return result


def without_conventions(registered, *conventions):
    """
    Return the entries of a ``zarr_conventions`` list that do not register any of *conventions*.

    :param registered: The value of ``zarr_conventions``
    :param conventions: The registrations to leave out
    """
    return [
        entry
        for entry in registered or ()
        if not any(declares({CONVENTIONS_ATTR: [entry]}, convention) for convention in conventions)
    ]


def get_links_references(attrs):
    """
    Return the ``links_references`` attribute of a node, or None when the node does not use the convention.

    The attribute is only read when the node registers the convention, as the convention requires.

    :param attrs: The attributes of the Group or Array
    """
    value = attrs.get(LINKS_REFERENCES_ATTR)
    if isinstance(value, dict) and declares(attrs, LINKS_REFERENCES_CONVENTION):
        return value
    return None


def get_ref_object(value, attrs):
    """
    Return the ``ref`` object of an attribute value that is a reference, or None for any other value.

    A reference in an attribute is ``{"ref": {"node": ...}}``, and the node holding the attribute
    registers the ``ref`` convention.

    :param value: The value of the attribute
    :param attrs: All attributes of the node that holds the attribute
    """
    if (
        isinstance(value, dict)
        and set(value) == {"ref"}
        and isinstance(value["ref"], dict)
        and "node" in value["ref"]
        and declares(attrs, REF_CONVENTION)
    ):
        return value["ref"]
    return None


def relative_path(target, start):
    """
    Return the path from the node at *start* to the node at *target*, as the ``ref`` convention stores it.

    Both are absolute paths within the same store. ``..`` is the parent of *start*, so the path from
    ``/general/extracellular_ephys/electrodes/group`` to ``/general/extracellular_ephys/g`` is ``../../g``.
    """
    return posixpath.relpath("/" + target.lstrip("/"), "/" + start.lstrip("/"))


def resolve_path(start, node):
    """
    Return the absolute path of a node given by *node*, a path relative to the node at *start*.

    This inverts :py:func:`relative_path`. An absolute *node* is returned normalized.
    """
    return posixpath.normpath(posixpath.join("/" + start.lstrip("/"), node))


def source_to_uri(source):
    """
    Return the ``uri`` that identifies a store from the ``source`` that hdmf-zarr computes for a link.

    hdmf-zarr stores the location of another store as a path relative to the store being written,
    so the two stores can be moved together. That path is kept as a relative URI reference with ``/``
    separators. An absolute filesystem path becomes a ``file://`` URI, and a URL is kept as it is.

    :param source: A path relative to the store being written, an absolute path, or a URL
    """
    if "://" in source:
        return source
    if os.path.isabs(source):
        return Path(source).as_uri()
    return source.replace(os.sep, "/")


def resolve_uri(uri, base):
    """
    Return the location of the store identified by *uri*, for opening it with Zarr.

    A relative *uri* is resolved against *base*, the location of the store that holds the link, with that
    store taken as a directory. This is the inverse of :py:func:`source_to_uri`. A ``file://`` URI becomes a
    local path. Any other URL is returned as it is.

    :param uri: The ``uri`` of a ``ref`` object
    :param base: The local path or URL of the store that holds the link
    """
    if "://" in uri:
        if uri.startswith("file://"):
            return url2pathname(urlsplit(uri).path)
        return uri
    if "://" in base and not base.startswith("file://"):
        parts = urlsplit(base)
        path = posixpath.normpath(posixpath.join(parts.path.rstrip("/") + "/", uri))
        return urlunsplit((parts.scheme, parts.netloc, path, "", ""))
    if base.startswith("file://"):
        base = url2pathname(urlsplit(base).path)
    return os.path.normpath(os.path.join(base, uri))


def reference_base(array):
    """
    Return the path that the elements of an object reference array are relative to.

    That path is the array's own, when the array uses the convention. For an array in the hdmf-zarr 0.14
    layout, whose elements are absolute paths, or for an in-memory array, return None.

    :param array: The array of references, e.g., a :py:class:`zarr.Array`
    """
    attrs = getattr(array, "attrs", None)
    if attrs is None:
        return None
    attrs = dict(attrs)
    links_references = get_links_references(attrs)
    if links_references is not None and links_references.get("references"):
        return array.name
    return None
