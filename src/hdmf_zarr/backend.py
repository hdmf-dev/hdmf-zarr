"""Module with the Zarr-based I/O-backend for HDMF"""

# Python imports
import importlib.util
import itertools
import json
import os
import posixpath
import shutil
import warnings
import numpy as np
from typing import Union, Optional
import logging

# Zarr imports
import zarr
from zarr import Group, Array
from zarr.abc.store import Store as _ZarrStoreABC
from zarr.abc.codec import Codec as ZarrV3Codec
from zarr.registry import get_codec_class
from zarr.storage import FsspecStore, LocalStore

# HDMF-ZARR imports
from .utils import (
    HDMFZarrArray,
    ZarrDataIO,
    ZarrReference,
    ZarrSpecWriter,
    ZarrSpecReader,
    ZarrIODataChunkIteratorQueue,
    get_store_path,
)
from .zarr_utils import BuilderZarrReferenceDataset, BuilderZarrTableDataset, is_reference_dtype
from .links_references import (
    CONVENTIONS_ATTR,
    LINKS_REFERENCES_ATTR,
    LINKS_REFERENCES_CONVENTION,
    REF_CONVENTION,
    add_conventions,
    without_conventions,
    declares,
    get_links_references,
    get_ref_object,
    relative_path,
    resolve_path,
    resolve_uri,
    source_to_uri,
)

# HDMF imports
from hdmf.backends.io import HDMFIO
from hdmf.backends.errors import UnsupportedOperation
from hdmf.backends.utils import NamespaceToBuilderHelper, WriteStatusTracker
from hdmf.utils import docval, getargs, popargs, get_docval, get_data_shape, generate_array_html_repr
from hdmf.build import Builder, GroupBuilder, DatasetBuilder, LinkBuilder, BuildManager, ReferenceBuilder, TypeMap
from hdmf.data_utils import AbstractDataChunkIterator
from hdmf.spec import NamespaceCatalog
from hdmf.query import HDMFDataset
from hdmf.container import Container

from pathlib import Path

# Module variables
ROOT_NAME = "root"
"""
Name of the root builder for read/write
"""

SPEC_LOC_ATTR = ".specloc"
"""
Reserved attribute storing the path to the Group where the schema for the file are cached
"""

DEFAULT_SPEC_LOC_DIR = "specifications"
"""
Default name of the group where specifications should be cached
"""

REFERENCE_DTYPE_ATTR_VALUE = "object_reference"
"""
Value of the ``_DTYPE`` attribute that marks a dataset of object references in the hdmf-zarr 0.14 layout
(see :ref:`sec-zarr-storage-references`). This is an on-disk name only, and ``ZarrIO`` only reads it, since it
writes references with the Links and Object References convention. When a file is read, it is translated to
``DatasetBuilder.OBJECT_REF_TYPE``, the reference dtype that hdmf and the rest of hdmf-zarr use. Reference fields
of a compound dataset are listed in ``_REFERENCE_FIELDS`` and receive the same translation.
"""

COMPOUND_DTYPE_MIN_STRING_LENGTH = 512
"""
Minimum fixed-length Unicode string size (in characters) for string and reference fields in compound
dtypes. This provides headroom for appending rows with longer values without rewriting the dataset.
"""


def _check_compound_string_widths(dset, dtype):
    """
    Raise if a fixed-length string field of an existing compound dataset is narrower than the data
    needs. ``require_array`` returns the existing dataset and ignores the requested dtype, and numpy
    truncates silently on assignment into a narrower ``U`` field.

    :param dset: The compound zarr array returned by ``require_array``
    :param dtype: The structured numpy dtype sized to the data being written
    """
    for field_name in dtype.names:
        want = dtype[field_name]
        have = dset.dtype[field_name]
        if want.kind == "U" and have.kind == "U" and have.itemsize < want.itemsize:
            raise ValueError(
                f"Cannot write to the compound dataset '{dset.path}': a value in field '{field_name}' "
                f"needs {want.itemsize // 4} characters but the existing dataset stores at most "
                f"{have.itemsize // 4} in that field. The width of string and reference fields in a "
                "compound dataset is fixed when the dataset is first written, so the data cannot be "
                "written in place without truncation. Export the file to a new location to rewrite "
                "the dataset with wider fields."
            )


def _decode_for_text_dataset(value, name, parent_name):
    """
    Return *value* as ``str`` for storage in a text dataset, decoding it when it is ``bytes``.
    Zarr v3 has no byte-string data type, so ``ascii``, ``bytes`` and ``string_`` datasets are
    stored as UTF-8 text, and bytes that are not valid UTF-8 have no representation.

    :param value: The value being written, decoded when it is ``bytes``
    :param name: Name of the dataset holding the value
    :param parent_name: Name of the group holding the dataset
    """
    if not isinstance(value, (bytes, np.bytes_)):
        return value
    try:
        return value.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise _invalid_utf8_error(value, name, parent_name) from exc


def _invalid_utf8_error(value, name, parent_name):
    """
    Return the error for *value*, which has no representation in the text dataset *name*.

    :param value: The value that is not valid UTF-8
    :param name: Name of the dataset holding the value
    :param parent_name: Name of the group holding the dataset
    """
    return ValueError(
        f"Cannot write the dataset '{name}' in '{parent_name}': the value {value!r} is not "
        "valid UTF-8. Zarr v3 has no byte-string data type, so ascii and bytes datasets are "
        "stored as UTF-8 text. If you have data that needs byte strings, please report it at "
        "https://github.com/hdmf-dev/hdmf-zarr/issues so the format can account for it."
    )


SUPPORTED_ZARR_STORES = (LocalStore, FsspecStore, _ZarrStoreABC)
"""
Tuple listing all Zarr storage backends supported by ZarrIO
"""


def _unwrap_ref(val):
    """Unwrap a _REFERENCE dict to a plain path string, or return as-is."""
    if isinstance(val, dict) and "_REFERENCE" in val:
        return val["_REFERENCE"]["path"]
    return val


def _resolve_remote_source(root, source):
    """Resolve the relative *source* of a link against the remote store URL *root*.

    *source* comes from the file being read, and the target is opened with the reader's
    ``storage_options``, so only relative sources that stay within the scheme and first
    path segment of *root* (the bucket/container, or the host for HTTP) are allowed.
    A query string on *root* (e.g., a signed URL) is re-attached to the target.
    """
    root, sep, query = root.partition("?")
    root = root.rstrip("/")
    if source in ("", "."):
        return root + sep + query
    if "://" in source or source.startswith("/"):
        raise ValueError(f"A link to another store must be a relative path: {source!r}")
    scheme, _, rest = root.partition("://")
    target = posixpath.normpath(posixpath.join(rest, source))
    top = rest.split("/")[0]
    if target.startswith("..") or target.split("/")[0] != top:
        raise ValueError(f"A link may not leave {top!r}: {source!r}")
    return f"{scheme}://{target}" + sep + query


def _resolve_remote_uri(root, uri):
    """Resolve the ``uri`` of a convention link held by the remote store at URL *root*.

    The same limits as in :func:`_resolve_remote_source` apply, except that an absolute URL is also accepted
    when it has the scheme and first path segment (bucket/container, or host for HTTP) of *root*.
    """
    if "://" not in uri:
        return _resolve_remote_source(root, uri)
    scheme, _, rest = root.partition("?")[0].partition("://")
    uri_scheme, _, uri_rest = uri.partition("://")
    top = rest.split("/")[0]
    target = posixpath.normpath(uri_rest.partition("?")[0])
    if uri_scheme != scheme or target.split("/")[0] != top:
        raise ValueError(f"A link may not leave {scheme}://{top}: {uri!r}")
    return uri


class ZarrIO(HDMFIO):
    #: Whether this backend reads Zarr v2 files. False for the Zarr v3 ``ZarrIO``;
    #: ``ZarrV2IO`` sets it to True so the v2 read-error hint is not raised against itself.
    _reads_zarr_v2 = False

    #: Name of the read-only Zarr v2 backend recommended when this v3 backend is pointed at a
    #: Zarr v2 file. NWB-layer subclasses override it so the hint names their own class.
    _zarr_v2_backend_name = "ZarrV2IO"

    @staticmethod
    def can_read(path):
        try:
            # TODO: how to use storage_options? Maybe easier to just check for ".zarr" suffix
            zarr.open(path, mode="r")
            return True
        except Exception:
            return False

    @staticmethod
    def generate_dataset_html(dataset):
        """
        Generates an HTML representation for a dataset for the ZarrIO class.

        This method extracts metadata from a Zarr array using its info object
        and formats it as an HTML table for display in Jupyter notebooks and other
        HTML-based interfaces.

        :param dataset: The Zarr array for which to generate an HTML representation
        :type dataset: zarr.Array
        :returns: HTML representation of the dataset
        :rtype: str
        """
        # Get info from zarr array and generate html repr
        # Safeguard in case the function is called with a non-Zarr object
        if isinstance(dataset, Array):
            # In zarr v3, .info is a property that returns an object, not info_items()
            # Build a dict from the info string representation
            info_str = str(dataset.info)
            zarr_info_dict = {}
            for line in info_str.strip().split("\n"):
                if ":" in line:
                    key, _, value = line.partition(":")
                    zarr_info_dict[key.strip()] = value.strip()
            repr_html = generate_array_html_repr(zarr_info_dict, dataset, "Zarr Array")
        else:
            repr_html = generate_array_html_repr({}, dataset, "Array Read from ZarrIO (not a Zarr Array)")
        return repr_html

    @docval(
        {
            "name": "path",
            "type": (str, Path, *SUPPORTED_ZARR_STORES),
            "doc": "the path to the Zarr file or a supported Zarr store",
        },
        {
            "name": "manager",
            "type": BuildManager,
            "doc": "the BuildManager to use for I/O",
            "default": None,
        },
        {
            "name": "mode",
            "type": str,
            "doc": (
                'the mode to open the Zarr file with, one of ("w", "r", "r+", "a", "r-"). '
                "the mode r- is used to force open without consolidated metadata in read only mode."
            ),
        },
        {
            "name": "storage_options",
            "type": dict,
            "doc": "Zarr storage options to read remote folders",
            "default": None,
        },
        {
            "name": "force_overwrite",
            "type": bool,
            "doc": (
                "force overwriting existing object when in 'w' mode. The existing file or directory"
                " will be deleted when before opening (even if the object is not Zarr, e.g,. an HDF5 file)"
            ),
            "default": False,
        },
    )
    def __init__(self, **kwargs):
        self.logger = logging.getLogger("%s.%s" % (self.__class__.__module__, self.__class__.__qualname__))
        path, manager, mode, storage_options, force_overwrite = popargs(
            "path",
            "manager",
            "mode",
            "storage_options",
            "force_overwrite",
            kwargs,
        )
        if manager is None:
            manager = BuildManager(TypeMap(NamespaceCatalog()))
        self.__force_overwrite = force_overwrite
        if isinstance(path, Path):
            path = str(path)
        # Resolve local paths so the source matches the path a LocalStore reports for the
        # same file, which is symlink-resolved. Leave protocol URLs (e.g. s3://, gcs://,
        # gs://, abfs://, az://, http(s)://, or chained fsspec protocols like
        # simplecache::s3://) untouched so their URLs are not corrupted.
        if isinstance(path, str) and "://" not in path:
            path = str(Path(path).resolve())
        # FsspecStore is read-only; enforce read mode for remote paths
        if storage_options is not None and mode != "r":
            raise ValueError(
                f"FsspecStore (remote storage) only supports read mode ('r'), but mode='{mode}' was specified."
            )
        self.__mode = mode
        self.__path = path
        self.__file = None
        self.__storage_options = storage_options
        # Whether the builder being written used the Links and Object References convention on any node
        self.__links_references_used = False
        # Location (local path or URL) used to open each store reached through a ``uri``, by store path
        self.__store_locations = dict()
        self.__built = dict()
        self._written_builders = WriteStatusTracker()  # track which builders were written (or read) by this IO object
        self.__dci_queue = None  # Will be initialized on call to io.write
        # Cache for consolidated metadata to avoid repeated opening of the same files
        self._consolidated_cache = {}
        source_path = self.__path
        if isinstance(self.__path, SUPPORTED_ZARR_STORES):
            source_path = get_store_path(self.__path)
        super().__init__(manager, source=source_path)

    @property
    def _file(self):
        """
        The Zarr Group (or Array) opened by the backend.
        May be None in case open has not been called yet, e.g., if no data has been
        read or written yet via this instance.
        """
        return self.__file

    @property
    def path(self):
        """The path to the Zarr file as set by the user"""
        return self.__path

    @property
    def abspath(self):
        """The absolute path to the Zarr file"""
        return os.path.abspath(self.source)

    @property
    def mode(self):
        """
        The mode specified by the user when creating the ZarrIO instance.

        NOTE: The Zarr library may not honor the mode. E.g., LocalStore in Zarr uses
        append mode and does not allow setting a file to read-only mode.
        """
        return self.__mode

    def open(self):
        """Open the Zarr file"""
        if self.__file is None:
            # Allow overwriting an existing file (e.g., an HDF5 file). Zarr will normally fail if the
            # existing object at the path is a file. So if we are in `w` mode we need to delete the file first
            if self.mode == "w" and self.__force_overwrite:
                if isinstance(self.path, (str, Path)) and os.path.exists(self.path):
                    if os.path.isdir(self.path):  # directory
                        shutil.rmtree(self.path)
                    else:  # File
                        os.remove(self.path)

            # Within zarr, open_consolidated only allows the mode to be 'r' or 'r+'.
            # As a result, when in other modes, the file will not use consolidated metadata.
            try:
                if self.mode != "r":
                    # r- is only an internal mode in ZarrIO to force the use of regular open. For Zarr we need to
                    # use the regular mode r when r- is specified
                    mode_to_use = self.mode if self.mode != "r-" else "r"
                    self.__file = self._open_file(
                        store=self.path,
                        mode=mode_to_use,
                        storage_options=self.__storage_options,
                    )
                else:
                    self.__file = self._open_file_consolidated(
                        store=self.path,
                        mode=self.mode,
                        storage_options=self.__storage_options,
                    )
            except Exception as e:
                # A Zarr v2 file whose metadata zarr-python cannot map, such as an
                # object-dtype array with a pickle, json2 or vlen-utf8 codec, or an int
                # fill_value, fails here with a cryptic error. Point the user at the Zarr
                # v2 backend instead.
                self._raise_if_zarr_v2(e)
                raise
            # A Zarr v2 file written without consolidated metadata can open successfully
            # and report zarr_format=2. While this is often caught downstream on read(),
            # it's better to catch this case on open(). This also prevents rare edge cases,
            # where groups and arrays created under this v2 file would inherit zarr_format=2,
            # so a write would emit Zarr v2 output.
            if not self._reads_zarr_v2 and getattr(self.__file.metadata, "zarr_format", None) == 2:
                raise ValueError(self._zarr_v2_error_message(self.source))

    def close(self):
        """Close the Zarr file"""
        self.__file = None
        return

    def is_remote(self):
        """Return True if the file is remote, False otherwise"""
        return isinstance(self.__file.store, FsspecStore)

    @classmethod
    @docval(
        {
            "name": "namespace_catalog",
            "type": (NamespaceCatalog, TypeMap),
            "doc": "the NamespaceCatalog or TypeMap to load namespaces into",
        },
        {
            "name": "path",
            "type": (str, Path, *SUPPORTED_ZARR_STORES),
            "doc": "the path to the Zarr file or a supported Zarr store",
            "default": None,
        },
        {
            "name": "file",
            "type": zarr.Group,
            "doc": "An already opened Zarr group",
            "default": None,
        },
        {
            "name": "storage_options",
            "type": dict,
            "doc": "Zarr storage options to read remote folders",
            "default": None,
        },
        {"name": "namespaces", "type": list, "doc": "the namespaces to load", "default": None},
        {
            "name": "use_consolidated",
            "type": bool,
            "doc": (
                "whether to prefer consolidated metadata when opening path; False forces an unconsolidated read. "
                "Ignored when file is provided"
            ),
            "default": True,
        },
        returns=(
            "dict mapping the names of the loaded namespaces to a dict mapping included namespace names and "
            "the included data types"
        ),
        rtype=dict,
    )
    def load_namespaces(
        cls, namespace_catalog, path, file, storage_options, namespaces=None, use_consolidated=True
    ) -> dict:
        """
        Load cached namespaces from a file.
        """
        if path is not None and file is not None:
            raise ValueError("Only one of 'path' and 'file' must be provided.")

        if path is not None:
            store = cls._resolve_store(path, storage_options)
            try:
                open_namespaces = (
                    cls._open_for_namespaces if use_consolidated else cls._open_for_namespaces_unconsolidated
                )
                f = open_namespaces(store)
                return cls._load_namespaces(namespace_catalog, namespaces, f)
            except Exception as e:
                # Opening a Zarr v2 file with the Zarr v3 backend, or reading its cached
                # specs, fails here with a cryptic error. Point the user at the Zarr v2
                # backend instead.
                if not cls._reads_zarr_v2 and cls._looks_like_zarr_v2_path(path, storage_options):
                    raise ValueError(cls._zarr_v2_error_message(path)) from e
                raise
        return cls._load_namespaces(namespace_catalog, namespaces, file)

    @classmethod
    def _open_for_namespaces(cls, store):
        """Hook: open *store* read-only for the namespace-loading step.

        Subclasses may override to add backend-specific fallbacks.
        """
        return zarr.open(store, mode="r")

    @classmethod
    def _open_for_namespaces_unconsolidated(cls, store):
        """Hook: open *store* for namespace loading without consolidated metadata."""
        return zarr.open(store, mode="r", use_consolidated=False)

    @docval(
        {
            "name": "namespace_catalog",
            "type": (NamespaceCatalog, TypeMap),
            "doc": "the NamespaceCatalog or TypeMap to load namespaces into",
        },
        {"name": "namespaces", "type": list, "doc": "the namespaces to load", "default": None},
        returns=(
            "dict mapping the names of the loaded namespaces to a dict mapping included namespace names and "
            "the included data types"
        ),
        rtype=dict,
    )
    def load_namespaces_io(self, **kwargs):
        """Load cached namespaces from this ZarrIO object itself."""
        namespace_catalog, namespaces = getargs("namespace_catalog", "namespaces", kwargs)
        if not self.__file:
            raise UnsupportedOperation("Cannot load namespaces from closed Zarr file '%s'" % self.source)
        return self._load_namespaces(namespace_catalog, namespaces, self.__file)

    @classmethod
    def _load_namespaces(
        cls, namespace_catalog: Union[NamespaceCatalog, TypeMap], namespaces: Optional[list[str]], f: Group
    ) -> dict:
        """
        Load cached namespaces from a Zarr group.

        Subclasses may override to provide backend-specific functionality, e.g., using a different spec reader.

        :param namespace_catalog: The NamespaceCatalog or TypeMap to load namespaces into.
        :param namespaces: The namespaces to load.
        :param f: The Zarr group from which to load the namespaces.
        :return: A dictionary mapping the names of the loaded namespaces to a dictionary mapping
        included namespace names and the included data types.
        """
        if SPEC_LOC_ATTR not in f.attrs:
            msg = "No cached namespaces found in %s" % get_store_path(f.store)
            warnings.warn(msg)
            return {}

        spec_loc = _unwrap_ref(f.attrs[SPEC_LOC_ATTR])
        spec_group = f[spec_loc]
        if namespaces is None:
            namespaces = list(spec_group.keys())

        readers = dict()
        for ns in namespaces:
            ns_group = spec_group[ns]
            latest_version = list(ns_group.keys())[-1]
            latest_ns_group = ns_group[latest_version]
            readers[ns] = ZarrSpecReader(latest_ns_group)

        d = namespace_catalog.load_namespaces("namespace", reader=readers)
        return d

    @docval(
        {"name": "container", "type": Container, "doc": "the Container object to write"},
        {"name": "cache_spec", "type": bool, "doc": "cache specification to file", "default": True},
        {
            "name": "link_data",
            "type": bool,
            "doc": "If not specified otherwise link (True) or copy (False) Datasets",
            "default": True,
        },
        {
            "name": "exhaust_dci",
            "type": bool,
            "doc": (
                "exhaust DataChunkIterators one at a time. If False, add "
                "them to the internal queue self.__dci_queue and exhaust them concurrently at the end"
            ),
            "default": True,
        },
        {
            "name": "number_of_jobs",
            "type": int,
            "doc": (
                "Number of worker processes to use in parallel during write "
                "(only works with GenericDataChunkIterator-wrapped datasets). For sharded arrays, "
                "parallel tasks own separate shards. Shard and iterator buffer shapes therefore affect "
                "the number of independent tasks and available parallelism. See the ZarrDataIO ``shards`` parameter "
                "for buffer alignment and memory guidance."
            ),
            "default": 1,
        },
        {
            "name": "max_threads_per_process",
            "type": int,
            "doc": ("Limits the number of threads used by each process. The default is None (no limits)."),
            "default": None,
        },
        {
            "name": "multiprocessing_context",
            "type": str,
            "doc": (
                "Context for multiprocessing. It can be None (default), 'fork' or 'spawn'. "
                "Note that 'fork' is only available on UNIX systems (not Windows)."
            ),
            "default": None,
        },
        {
            "name": "consolidate_metadata",
            "type": bool,
            "doc": ("Consolidate metadata into the root group's zarr.json to accelerate read."),
            "default": True,
        },
    )
    def write(self, **kwargs):
        """Overwrite the write method to add support for caching the specification and parallelization."""
        cache_spec, number_of_jobs, max_threads_per_process, multiprocessing_context = popargs(
            "cache_spec",
            "number_of_jobs",
            "max_threads_per_process",
            "multiprocessing_context",
            kwargs,
        )
        consolidate_metadata = kwargs["consolidate_metadata"]

        self.__dci_queue = ZarrIODataChunkIteratorQueue(
            number_of_jobs=number_of_jobs,
            max_threads_per_process=max_threads_per_process,
            multiprocessing_context=multiprocessing_context,
        )

        super().write(**kwargs)
        if cache_spec:
            self.__cache_spec()

        # Reconsolidate metadata after the spec has been cached
        if consolidate_metadata:
            zarr.consolidate_metadata(store=self.path)

    def __cache_spec(self):
        """Internal function used to cache the spec in the current file"""
        ref = self.__file.attrs.get(SPEC_LOC_ATTR)
        spec_group = None
        if ref is not None:
            spec_group = self.__file[_unwrap_ref(ref)]
        else:
            path = DEFAULT_SPEC_LOC_DIR  # do something to figure out where the specifications should go
            spec_group = self.__file.require_group(path)
            self.__file.attrs[SPEC_LOC_ATTR] = path
        ns_catalog = self.manager.namespace_catalog
        for ns_name in ns_catalog.namespaces:
            ns_builder = NamespaceToBuilderHelper.convert_namespace(ns_catalog, ns_name)
            namespace = ns_catalog.get_namespace(ns_name)
            if namespace.version is None:
                group_name = "%s/unversioned" % ns_name
            else:
                group_name = "%s/%s" % (ns_name, namespace.version)
            ns_group = spec_group.require_group(group_name)
            writer = ZarrSpecWriter(ns_group)
            ns_builder.export("namespace", writer=writer)

    @docval(
        *get_docval(HDMFIO.export),
        {"name": "cache_spec", "type": bool, "doc": "whether to cache the specification to file", "default": True},
        {
            "name": "number_of_jobs",
            "type": int,
            "doc": (
                "Number of worker processes to use in parallel during write "
                "(only works with GenericDataChunkIterator-wrapped datasets). For sharded arrays, "
                "parallel tasks own separate shards. Shard and iterator buffer shapes therefore affect "
                "the number of independent tasks and available parallelism. See the ZarrDataIO ``shards`` parameter "
                "for buffer alignment and memory guidance."
            ),
            "default": 1,
        },
        {
            "name": "max_threads_per_process",
            "type": int,
            "doc": "Limits the number of threads used by each process. The default is None (no limits).",
            "default": None,
        },
        {
            "name": "multiprocessing_context",
            "type": str,
            "doc": (
                "Context for multiprocessing. It can be None (default), 'fork' or 'spawn'. "
                "Note that 'fork' is only available on UNIX systems (not Windows)."
            ),
            "default": None,
        },
        {
            "name": "consolidate_metadata",
            "type": bool,
            "doc": ("Consolidate metadata into the root group's zarr.json to accelerate read."),
            "default": True,
        },
    )
    def export(self, **kwargs):
        """Export data read from a file from any backend to Zarr.
        See :py:meth:`hdmf.backends.io.HDMFIO.export` for more details.
        """
        if self.mode != "w":
            raise UnsupportedOperation(
                "Cannot export to file %s in mode '%s'. Please use mode 'w'." % (self.source, self.mode)
            )

        src_io = getargs("src_io", kwargs)
        write_args, cache_spec = popargs("write_args", "cache_spec", kwargs)
        number_of_jobs, max_threads_per_process, multiprocessing_context = popargs(
            "number_of_jobs", "max_threads_per_process", "multiprocessing_context", kwargs
        )
        consolidate_metadata = popargs("consolidate_metadata", kwargs)

        self.__dci_queue = ZarrIODataChunkIteratorQueue(
            number_of_jobs=number_of_jobs,
            max_threads_per_process=max_threads_per_process,
            multiprocessing_context=multiprocessing_context,
        )

        if not isinstance(src_io, ZarrIO) and write_args.get("link_data", True):
            raise UnsupportedOperation(
                f"Cannot export from non-Zarr backend {src_io.__class__.__name__} "
                "to Zarr with write argument link_data=True. "
                "Set write_args={'link_data': False}"
            )

        write_args["export_source"] = src_io.source  # pass export_source=src_io.source to write_builder
        write_args["consolidate_metadata"] = consolidate_metadata
        ckwargs = kwargs.copy()
        ckwargs["write_args"] = write_args
        if not write_args.get("link_data", True):
            ckwargs["clear_cache"] = True
        super().export(**ckwargs)
        if cache_spec:
            # add any namespaces from the src_io that have not yet been loaded
            for namespace in src_io.manager.namespace_catalog.namespaces:
                if namespace not in self.manager.namespace_catalog.namespaces:
                    self.manager.namespace_catalog.add_namespace(
                        name=namespace, namespace=src_io.manager.namespace_catalog.get_namespace(namespace)
                    )
            self.__cache_spec()

        # Reconsolidate metadata after the spec has been cached
        if consolidate_metadata:
            zarr.consolidate_metadata(store=self.path)

    def get_written(self, builder, check_on_disk=False):
        """
        Return True if this builder has been written to (or read from) disk by this IO object, False otherwise.

        :param builder: Builder object to get the written flag for
        :type builder: Builder
        :param check_on_disk: Check that the builder has been physically written to disk not just flagged as written
                              by this I/O backend
        :type check_on_disk: bool
        :return: True if the builder is found in self._written_builders using the builder ID, False otherwise. If
                 check_on_disk is enabled then the function cals get_builder_exists_on_disk in addition to verify
                 that the builder has indeed been written to disk.
        """
        written = self._written_builders.get_written(builder)
        if written and check_on_disk:
            written = written and self.get_builder_exists_on_disk(builder=builder)
        return written

    @docval({"name": "builder", "type": Builder, "doc": "The builder of interest"})
    def get_builder_exists_on_disk(self, **kwargs):
        """
        Convenience function to check whether a given builder exists on disk in this Zarr file.
        """
        builder = getargs("builder", kwargs)
        builder_path = self.get_builder_disk_path(builder=builder, filepath=None)
        exists_on_disk = os.path.exists(builder_path)
        return exists_on_disk

    @docval(
        {"name": "builder", "type": Builder, "doc": "The builder of interest"},
        {"name": "filepath", "type": str, "doc": "The path to the Zarr file or None for this file", "default": None},
    )
    def get_builder_disk_path(self, **kwargs):
        builder, filepath = getargs("builder", "filepath", kwargs)
        basepath = filepath if filepath is not None else self.source
        builder_path = os.path.join(basepath, self.__get_path(builder).lstrip("/"))
        return builder_path

    @docval(
        {"name": "builder", "type": GroupBuilder, "doc": "the GroupBuilder object representing the NWBFile"},
        {
            "name": "link_data",
            "type": bool,
            "doc": "If not specified otherwise link (True) or copy (False) Zarr Datasets",
            "default": True,
        },
        {
            "name": "exhaust_dci",
            "type": bool,
            "doc": (
                "Exhaust DataChunkIterators one at a time. If False, add "
                "them to the internal queue self.__dci_queue and exhaust them concurrently at the end"
            ),
            "default": True,
        },
        {
            "name": "export_source",
            "type": str,
            "doc": "The source of the builders when exporting",
            "default": None,
        },
        {
            "name": "consolidate_metadata",
            "type": bool,
            "doc": "Consolidate metadata into the root group's zarr.json to accelerate read.",
            "default": True,
        },
    )
    def write_builder(self, **kwargs):
        """Write a builder to disk."""
        f_builder, link_data, exhaust_dci, export_source, consolidate_metadata = getargs(
            "builder", "link_data", "exhaust_dci", "export_source", "consolidate_metadata", kwargs
        )
        self.__links_references_used = False
        for name, gbldr in f_builder.groups.items():
            self.write_group(
                parent=self.__file,
                builder=gbldr,
                link_data=link_data,
                exhaust_dci=exhaust_dci,
                export_source=export_source,
            )
        for name, dbldr in f_builder.datasets.items():
            self.write_dataset(
                parent=self.__file,
                builder=dbldr,
                link_data=link_data,
                exhaust_dci=exhaust_dci,
                export_source=export_source,
            )
        self.write_attributes(self.__file, f_builder.attributes)  # the same as set_attributes in HDMF
        if self.__links_references_used:
            # The root registers both conventions whenever any node in the hierarchy uses them
            self.__register_conventions(self.__file, LINKS_REFERENCES_CONVENTION, REF_CONVENTION)
        self.__dci_queue.exhaust_queue()  # Write any remaining DataChunkIterators that have been queued
        self._written_builders.set_written(f_builder)
        self.logger.debug(
            "Done writing %s '%s' to path '%s'" % (f_builder.__class__.__qualname__, f_builder.name, self.source)
        )

        # Consolidate metadata for the entire file after everything has been written
        if consolidate_metadata:
            zarr.consolidate_metadata(store=self.path)

    @staticmethod
    def _resolve_store(store, storage_options=None):
        """Resolve a store path to a Zarr store, using FsspecStore for remote paths.

        :raises ImportError: If the store is remote and fsspec is not installed. zarr creates
            an FsspecStore for a protocol URL, and FsspecStore imports fsspec only when it is used.
        """
        is_remote_url = isinstance(store, str) and "://" in store and not store.startswith("file://")
        if (storage_options is not None or is_remote_url) and importlib.util.find_spec("fsspec") is None:
            raise ImportError("fsspec is required to read remote files. Install it with `pip install hdmf-zarr[full]`.")
        if storage_options is not None:
            return FsspecStore.from_url(str(store), storage_options=storage_options)
        return store

    def _open_file(self, store, mode, storage_options=None):
        """Open a zarr file without consolidated metadata."""
        store = self._resolve_store(store, storage_options)
        return zarr.open(store=store, mode=mode, use_consolidated=False)

    def _open_file_consolidated(self, store, mode, storage_options=None):
        """
        This method will check to see if the metadata has been consolidated.
        If so, use open_consolidated. Uses caching to avoid repeated opening of the same files.
        """
        # This check is just a safeguard for possible errors in the future. But this should never happen
        if mode == "r-":
            raise ValueError("Mode r- not allowed for reading with consolidated metadata")

        # Create a cache key based on the store path and parameters
        store_path = str(store)

        # Create a cache key that includes relevant parameters
        cache_key = (store_path, mode, str(storage_options))

        # Check if we already have this file cached
        if cache_key in self._consolidated_cache:
            return self._consolidated_cache[cache_key]

        # Open the file and cache the result
        open_store = self._resolve_store(store, storage_options)

        try:
            zarr_obj = zarr.open_consolidated(
                store=open_store,
                mode=mode,
            )
        except Exception:  # Catches errors when consolidated metadata doesn't exist
            zarr_obj = zarr.open(
                store=open_store,
                mode=mode,
            )

        # Cache the result
        self._consolidated_cache[cache_key] = zarr_obj
        return zarr_obj

    @docval(
        {"name": "parent", "type": Group, "doc": "the parent Zarr object"},
        {"name": "builder", "type": GroupBuilder, "doc": "the GroupBuilder to write"},
        {
            "name": "link_data",
            "type": bool,
            "doc": "If not specified otherwise link (True) or copy (False) Zarr Datasets",
            "default": True,
        },
        {
            "name": "exhaust_dci",
            "type": bool,
            "doc": (
                "exhaust DataChunkIterators one at a time. If False, add "
                "them to the internal queue self.__dci_queue and exhaust them concurrently at the end"
            ),
            "default": True,
        },
        {"name": "export_source", "type": str, "doc": "The source of the builders when exporting", "default": None},
        returns="the Group that was created",
        rtype="Group",
    )
    def write_group(self, **kwargs):
        """Write a GroupBuider to file"""
        parent, builder, link_data, exhaust_dci, export_source = getargs(
            "parent", "builder", "link_data", "exhaust_dci", "export_source", kwargs
        )

        if self.get_written(builder):
            group = parent[builder.name]
        else:
            group = parent.require_group(builder.name)

        subgroups = builder.groups
        if subgroups:
            for subgroup_name, sub_builder in subgroups.items():
                self.write_group(
                    parent=group,
                    builder=sub_builder,
                    link_data=link_data,
                    exhaust_dci=exhaust_dci,
                    export_source=export_source,
                )

        datasets = builder.datasets
        if datasets:
            for dset_name, sub_builder in datasets.items():
                self.write_dataset(
                    parent=group,
                    builder=sub_builder,
                    link_data=link_data,
                    exhaust_dci=exhaust_dci,
                    export_source=export_source,
                )

        links = builder.links
        if links:
            for link_name, sub_builder in links.items():
                # Note: sub_builder is a LinkBuilder not the builder within.
                self.write_link(group, sub_builder, export_source)

        attributes = builder.attributes
        self.write_attributes(group, attributes)
        self._written_builders.set_written(builder)  # record that the builder has been written
        return group

    @docval(
        {"name": "obj", "type": (Group, Array), "doc": "the Zarr object to add attributes to"},
        {
            "name": "attributes",
            "type": dict,
            "doc": "a dict containing the attributes on the Group or Dataset, indexed by attribute name",
        },
    )
    def write_attributes(self, **kwargs):
        """Set (i.e., write) the attributes on a given Zarr Group or Array."""
        obj, attributes = getargs("obj", "attributes", kwargs)

        for key, value in attributes.items():
            if key == CONVENTIONS_ATTR:
                continue  # merged with the registrations already on the node below
            # Case 1: list, set, tuple type attributes
            if isinstance(value, (set, list, tuple)) or (isinstance(value, np.ndarray) and np.ndim(value) != 0):
                # Convert to tuple for writing (e.g., numpy arrays are not JSON serializable)
                if isinstance(value, np.ndarray):
                    tmp = tuple(value.tolist())
                else:
                    tmp = tuple(value)
                # Attempt write of the attribute
                try:
                    obj.attrs[key] = tmp
                # Numpy scalars and bytes are not JSON serializable. Try to convert to a serializable type instead
                except TypeError as e:
                    try:
                        # TODO: refactor this to be more readable
                        tmp = tuple(
                            [
                                (
                                    i.item()
                                    if (isinstance(i, np.generic) and not isinstance(i, np.bytes_))
                                    else i.decode("utf-8") if isinstance(i, (bytes, np.bytes_)) else i
                                )
                                for i in value
                            ]
                        )
                        obj.attrs[key] = tmp
                    except:  # noqa: E722
                        raise TypeError(str(e) + " type=" + str(type(value)) + "  data=" + str(value)) from e
            # Case 2: References
            elif isinstance(value, (Builder, ReferenceBuilder)):
                refs = self._create_ref(value, ref_link_source=self.path)
                # A ``ref`` object whose node is relative to the Group or Array holding the attribute
                obj.attrs[key] = {"ref": {"node": relative_path(refs["path"], obj.name)}}
                self.__register_conventions(obj, REF_CONVENTION)
            # Case 3: Scalar attributes
            else:
                # Attempt to write the attribute
                try:
                    obj.attrs[key] = value
                # Numpy scalars and bytes are not JSON serializable. Try to convert to a serializable type instead
                except TypeError as e:
                    try:
                        val = value.item() if isinstance(value, np.ndarray) else value
                        # TODO: refactor this to be more readable
                        val = (
                            val.item()
                            if (isinstance(val, np.generic) and not isinstance(val, np.bytes_))
                            else val.decode("utf-8") if isinstance(val, (bytes, np.bytes_)) else val
                        )
                        obj.attrs[key] = val
                    except:  # noqa: E722
                        msg = str(e) + "key=" + key + " type=" + str(type(value)) + "  data=" + str(value)
                        raise TypeError(msg) from e

        # Keep the registrations of other conventions that the builder names, next to those already on the node
        others = without_conventions(attributes.get(CONVENTIONS_ATTR), LINKS_REFERENCES_CONVENTION, REF_CONVENTION)
        if others:
            self.__register_conventions(obj, *others)

    def __get_path(self, builder):
        """Get the path to the builder.
        If builder.location is set then it is used as the path, otherwise the function
        determines the path by constructing it iteratively from the parents of the
        builder.
        """
        if builder.location is not None:
            path = os.path.normpath(os.path.join(builder.location, builder.name)).replace("\\", "/")
        else:
            curr = builder
            names = list()
            while curr is not None and curr.name != ROOT_NAME:
                names.append(curr.name)
                curr = curr.parent
            delim = "/"
            path = "%s%s" % (delim, delim.join(reversed(names)))
        return path

    @staticmethod
    def get_zarr_parent_path(zarr_object):
        """
        Get the absolute Unix path to the parent of a zarr_object from the root of the Zarr file
        :param zarr_object: Object for which we are looking up the path
        :type zarr_object: Zarr Group or Array
        :return: String with the path
        """
        parent_path = "/" + os.path.dirname(zarr_object.path).replace("\\", "/")
        return parent_path

    def resolve_ref(self, zarr_ref):
        """
        Get the full path to the object linked to by the zarr reference

        The function only constructs the links to the target object, but it does not check if the object exists

        :param zarr_ref: A reference to resolve. Can be a dict with `source` and `path` keys,
            a `ZarrReference` object, a JSON string, or a scalar ``np.ndarray`` of ``StringDType``.
        :return: 1) name of the target object
                 2) the target zarr object within the target file
        """
        # In zarr v3, references may be stored as plain path strings, JSON strings,
        # or numpy StringDType scalars
        if isinstance(zarr_ref, np.ndarray):
            if zarr_ref.ndim != 0:
                raise ValueError(f"Expected scalar np.ndarray for zarr_ref, got shape {zarr_ref.shape}")
            zarr_ref = zarr_ref[()]
        if isinstance(zarr_ref, str):
            # Try JSON first (backward compat), fall back to plain path string
            try:
                zarr_ref = json.loads(zarr_ref)
            except json.JSONDecodeError:
                # Plain path string — treat as same-file reference
                zarr_ref = {"source": ".", "path": zarr_ref}

        # Self-reference (`source == "."`): the target lives in this same store. Reuse
        # the already-open file directly. Without this guard, the remote branch below
        # would re-open the same URL via __open_file_consolidated, which fails over
        # fsspec stores with PathNotFoundError on empty path keys.
        if zarr_ref.get("source", None) == ".":
            object_path = zarr_ref.get("path", None)
            target_name = os.path.basename(object_path) if object_path else ROOT_NAME
            target_zarr_obj = self.__file
            if object_path is not None:
                try:
                    target_zarr_obj = self._open_ref_target(target_zarr_obj, object_path)
                except Exception:
                    raise ValueError("Found bad link to object %s in file %s" % (object_path, self.source))
            return target_name, target_zarr_obj

        # Extract the path as defined in the zarr_ref object
        source = zarr_ref.get("source", None)
        object_path = zarr_ref.get("path", None)

        if object_path:
            target_name = os.path.basename(object_path)
        else:
            target_name = ROOT_NAME

        if source is None:
            source_file = str(zarr_ref["path"])
        else:
            source_file = str(source)

        if not self.is_remote():
            if isinstance(self.source, str) and self.source.startswith(("s3://")):
                source_file = self.source
            else:
                source_file = self._resolve_ref_source(source_file)
        else:
            source_file = _resolve_remote_source(str(self.path), source_file)

        target_zarr_obj = self._open_file_consolidated(
            store=source_file,
            mode="r",
            storage_options=self.__storage_options,
        )
        if object_path is not None:
            try:
                target_zarr_obj = self._open_ref_target(target_zarr_obj, object_path)
            except Exception:
                raise ValueError("Found bad link to object %s in file %s" % (object_path, source_file))
        # Return the create path
        return target_name, target_zarr_obj

    def _resolve_convention_ref(self, holder, ref):
        """
        Get the object that a ``ref`` object of the Links and Object References convention points to.

        See :ref:`sec-zarr-storage-links-references-convention`. Without a ``uri``, the ``node`` of the ``ref``
        object is a path relative to *holder* in the store that holds it. With a ``uri``, the target is in the
        store at that URI and ``node`` is its path from the root of that store. A relative ``uri`` is resolved
        against the location of the store that holds the link.

        :param holder: The Zarr Group or Array that holds the link or reference
        :param ref: The ``ref`` object, a dict with a ``node`` key and an optional ``uri`` key
        :return: 1) name of the target object
                 2) the target zarr object
        :raises ValueError: If the target cannot be found
        """
        node = ref.get("node") if isinstance(ref, dict) else None
        if not isinstance(node, str):
            raise ValueError("The ref object %s has no 'node' path" % str(ref))
        uri = ref.get("uri")
        holder_store = get_store_path(holder.store)
        if uri is None:
            path = resolve_path(holder.name, node)
            location = self.__store_location(holder_store)
            root = self.__open_store_root(holder_store, holder.store)
        else:
            path = resolve_path("/", node)
            base = self.__store_location(holder_store)
            if "://" in base and not base.startswith("file://"):
                location = _resolve_remote_uri(base, str(uri))
            else:
                location = resolve_uri(str(uri), base)
            try:
                root = self._open_file_consolidated(
                    store=location,
                    mode="r",
                    storage_options=self.__storage_options if "://" in location else None,
                )
            except Exception as e:
                raise ValueError("Could not open the Zarr store %s" % location) from e
            self.__store_locations.setdefault(get_store_path(root.store), location)
        target_name = ROOT_NAME if path == "/" else posixpath.basename(path)
        target_zarr_obj = root
        if path != "/":
            try:
                target_zarr_obj = self._open_ref_target(root, path.lstrip("/"))
            except Exception as e:
                raise ValueError("Found bad link to object %s in file %s" % (path, location)) from e
        return target_name, target_zarr_obj

    def __store_location(self, store_path):
        """Get the local path or URL of the store identified by *store_path*, for resolving a relative ``uri``"""
        if self.__file is not None and store_path == get_store_path(self.__file.store):
            return self.__path if isinstance(self.__path, str) else self.source
        return self.__store_locations.get(store_path, store_path)

    def __open_store_root(self, store_path, store):
        """Get the root Group of the store identified by *store_path*"""
        if self.__file is not None and store_path == get_store_path(self.__file.store):
            return self.__file
        location = self.__store_locations.get(store_path)
        if location is not None:
            return self._open_file_consolidated(
                store=location,
                mode="r",
                storage_options=self.__storage_options if "://" in location else None,
            )
        return zarr.open_group(store=store, mode="r")

    def __read_target(self, target_name, target_zarr_obj):
        """Read the builder for the target of a link or reference. Cached builders are reused."""
        if isinstance(target_zarr_obj, Group):
            return self.__read_group(target_zarr_obj, target_name)
        return self.__read_dataset(target_zarr_obj, target_name)

    def _open_ref_target(self, root, object_path):
        """Open the target *object_path* of a reference inside the group *root*.

        Hook for subclasses that cannot open every target through zarr, such as :class:`ZarrV2IO`.
        """
        return root[object_path]

    def _create_ref(self, ref_object, ref_link_source=None):
        """
        Create a ZarrReference object that points to the given container.
        Only stores ``source`` and ``path`` — the minimal info needed to resolve a reference.

        :param ref_object: the object to be referenced
        :type ref_object: Builder, Container, ReferenceBuilder
        :returns: ZarrReference object
        """
        if isinstance(ref_object, Builder):
            if isinstance(ref_object, LinkBuilder):
                builder = ref_object.builder
            else:
                builder = ref_object
        elif isinstance(ref_object, ReferenceBuilder):
            builder = ref_object.builder

        path = self.__get_path(builder)  # This is the internal path in the store to the item.

        # by checking os.isdir makes sure we have a valid link path to a dir for Zarr. For conversion
        # between backends a user should always use export which takes care of creating a clean set of builders.
        if ref_link_source is None:
            # TODO: Refactor appending a dataset of references so this doesn't need to be called.
            ref_link_source = (
                builder.source if (builder.source is not None and os.path.isdir(builder.source)) else self.source
            )

        # self.path is sometimes given as the ref_link_source. It can
        # be either a (str, Path, *SUPPORTED_ZARR_STORES). That being said,
        # when self.path is a Path, it is converted to a str in __init__.
        # We only have to deal with *SUPPORTED_ZARR_STORES and strings.
        if isinstance(ref_link_source, SUPPORTED_ZARR_STORES):
            ref_link_source = get_store_path(ref_link_source)
        elif not isinstance(ref_link_source, str):
            ref_link_source = str(ref_link_source)

        # Note: We want want to construct the relative path with
        # os.path.relpath(<absolute_path_to_the_target>, <absolute_path_to_the_file_that_is_being_exported_to>)
        # That being said, we want to avoid a reference being defined as '.' because '.' means whatever file you
        # are in. This does not help if you are trying to access a link/ref in another file and the source says
        # '.' so look in yourself. That is why the dirname is there.

        # Note: Don't use just os.path.relpath() with just a single arg, i.e., source. This will make the
        # path relative to the working directory. We want it relative to where it lives in the file system.
        if isinstance(self.path, SUPPORTED_ZARR_STORES):
            str_path = get_store_path(self.path)
        elif not isinstance(self.path, str):
            str_path = str(self.path)
        else:
            str_path = self.path
        try:
            rel_source = os.path.relpath(os.path.abspath(ref_link_source), os.path.abspath(str_path))
        except ValueError:
            # On Windows, relpath raises ValueError when paths span different drives.
            rel_source = os.path.abspath(ref_link_source)

        # Return the ZarrReference object
        ref = ZarrReference(
            source=rel_source,
            path=path,
        )
        return ref

    def __add_link__(self, parent, target_source, target_path, link_name):
        """
        Add a link to the file
        :param parent: The parent Zarr group containing the link
        :type parent: zarr.Group
        :param target_source: Source path within the Zarr file to the linked object
        :type target_source: str
        :param target_path: Path to the Zarr file containing the linked object
        :param link_name: Name of the link
        :type link_name: str
        """
        if not isinstance(target_source, str):  # a store
            target_source = get_store_path(target_source)
        if target_source == ".":
            # A link within the store, relative to the group that holds it
            ref = {"node": relative_path(target_path, parent.name)}
        else:
            # A link to another store, identified by a URI relative to this store
            ref = {"uri": source_to_uri(target_source), "node": "/" + target_path.lstrip("/")}
        links_references = dict(parent.attrs.get(LINKS_REFERENCES_ATTR) or {})
        links = dict(links_references.get("links") or {})
        links[link_name] = {"ref": ref}
        links_references["links"] = links
        parent.attrs[LINKS_REFERENCES_ATTR] = links_references
        self.__register_conventions(parent, LINKS_REFERENCES_CONVENTION, REF_CONVENTION)

    def __register_conventions(self, obj, *conventions):
        """Register *conventions* in the ``zarr_conventions`` attribute of a Zarr Group or Array"""
        registered = obj.attrs.get(CONVENTIONS_ATTR)
        updated = add_conventions(registered, *conventions)
        if updated != list(registered or []):
            obj.attrs[CONVENTIONS_ATTR] = updated
        if any(convention in (LINKS_REFERENCES_CONVENTION, REF_CONVENTION) for convention in conventions):
            self.__links_references_used = True

    def __mark_reference_array(self, dset, ref_field_names=None):
        """
        Mark *dset* as an array of object references.

        :param ref_field_names: The names of the reference fields of a compound array, or None for an array
                                whose elements are all references
        """
        references = True if ref_field_names is None else list(ref_field_names)
        dset.attrs[LINKS_REFERENCES_ATTR] = {"references": references}
        self.__register_conventions(dset, LINKS_REFERENCES_CONVENTION)

    def __stored_reference(self, ref, dset_path):
        """
        Get the string that stores the reference *ref* in the array at *dset_path*.

        This is the path of the target relative to the array, or an empty string for a null reference.
        """
        if ref is None:
            return ""
        return relative_path(ref["path"], dset_path)

    def __create_refs(self, items):
        """Create a ZarrReference for each item of a reference array. A None item is a null reference."""
        return [None if item is None else self._create_ref(item, ref_link_source=self.path) for item in items]

    @docval(
        {"name": "parent", "type": Group, "doc": "the parent Zarr object"},
        {"name": "builder", "type": LinkBuilder, "doc": "the LinkBuilder to write"},
        {"name": "export_source", "type": str, "doc": "The source of the builders when exporting", "default": None},
    )
    def write_link(self, **kwargs):
        parent, builder, export_source = getargs("parent", "builder", "export_source", kwargs)
        if self.get_written(builder):
            self.logger.debug(
                "Skipping LinkBuilder '%s' already written to parent group '%s'" % (builder.name, parent.name)
            )
            return
        self.logger.debug("Writing LinkBuilder '%s' to parent group '%s'" % (builder.name, parent.name))

        target_builder = builder.builder

        group_filename = get_store_path(parent.store)
        if export_source is not None:
            if target_builder.source in (group_filename, export_source):
                # Case 1:
                # target_builder.source == export_source
                # This means we have a SoftLink for a group and so we want the exported link to
                # also point "inwards" in the file being created.
                #################################
                # Case 2:
                # target_builder.source == group_filename
                # This is still a SoftLink; however, it is from adding a link to a group after FileA
                # has been read and we are exporting that to FileB. We still want the link to be "inwards".
                ref_link_source = group_filename
            else:
                # Create an ExternalLink to whatever file that has what we are targeting.
                ref_link_source = target_builder.source
        else:
            # This is when we are not exporting and so export_source will be None.
            # We use target_builder.source instead of builder source in case we creating an external link
            # during write.
            ref_link_source = target_builder.source

        name = builder.name
        # Get the reference
        zarr_ref = self._create_ref(builder, ref_link_source=ref_link_source)

        self.__add_link__(parent, zarr_ref.source, zarr_ref.path, name)
        self._written_builders.set_written(builder)  # record that the builder has been written

    @classmethod
    def __setup_chunked_dataset__(cls, parent, name, data, options=None):
        """
        Setup a dataset for writing to one-chunk-at-a-time based on the given DataChunkIterator. This
        is a helper function for write_dataset()
        :param parent: The parent object to which the dataset should be added
        :type parent: Zarr Group or File
        :param name: The name of the dataset
        :type name: str
        :param data: The data to be written.
        :type data: AbstractDataChunkIterator
        :param options: Dict with options for creating a dataset. available options are 'dtype' and 'io_settings'
        :type options: dict
        """
        io_settings = {}
        if options is not None:
            if "io_settings" in options:
                io_settings = options.get("io_settings")
        # Define the chunking options if the user has not set them explicitly. We need chunking for the iterative write.
        if "chunks" not in io_settings:
            recommended_chunks = data.recommended_chunk_shape()
            if recommended_chunks is not None:
                io_settings["chunks"] = recommended_chunks
            else:
                # omit chunking option to use zarr defaults. Similar to chunks=True in HDF5.
                pass
        # Define the shape of the data if not provided by the user
        if "shape" not in io_settings:
            io_settings["shape"] = data.recommended_data_shape()
        if "dtype" not in io_settings:
            if (options is not None) and ("dtype" in options) and options["dtype"] is not None:
                io_settings["dtype"] = options["dtype"]
            else:
                io_settings["dtype"] = data.dtype
            if isinstance(io_settings["dtype"], str):
                # map to real dtype if we were given a string
                io_settings["dtype"] = cls.__dtypes.get(io_settings["dtype"])
        try:
            dset = parent.create_array(name, **io_settings)
            dset.attrs["_DTYPE"] = np.dtype(io_settings["dtype"]).str
        except Exception as exc:
            raise Exception("Could not create dataset %s in %s" % (name, parent.name)) from exc
        return dset

    @staticmethod
    def _to_v3_codecs(codecs):
        """Convert a list of source codecs to zarr v3-compatible codecs.

        zarr v3 arrays can only be created with zarr v3 codecs. A zarr v2 source
        (read via :class:`~hdmf_zarr.backend_zarrv2.ZarrV2IO`) exposes numcodecs codecs
        (e.g. ``numcodecs.Blosc``). These are mapped to their ``numcodecs.zarr3``
        wrappers via the zarr codec registry so the original compression/filters are
        preserved on export. Codecs that are already zarr v3 codecs are kept as-is,
        and codecs that cannot be mapped are dropped (with a warning) so that the
        zarr v3 defaults apply.
        """
        converted = []
        for codec in codecs:
            if isinstance(codec, ZarrV3Codec):
                converted.append(codec)
                continue
            get_config = getattr(codec, "get_config", None)
            config = get_config() if callable(get_config) else None
            codec_id = config.get("id") if config else None
            if codec_id is None:
                warnings.warn(f"Dropping incompatible codec {codec!r} during zarr v3 export.")
                continue
            try:
                v3_cls = get_codec_class(f"numcodecs.{codec_id}")
                converted.append(v3_cls(**{k: v for k, v in config.items() if k != "id"}))
            except Exception:
                warnings.warn(
                    f"Could not map codec '{codec_id}' to a zarr v3 codec during export; "
                    "falling back to zarr v3 defaults."
                )
        return converted

    @staticmethod
    def _copy_array(source, dest_group, name):
        """
        Copy a zarr Array from source to dest_group with the given name.
        This replaces zarr.copy() which is not implemented in zarr v3.
        """
        # Create the new array with the same properties
        source_dtype = source.dtype
        # zarr v3 cannot create arrays with object dtype - convert to StringDType
        if source_dtype == np.dtype("O"):
            source_dtype = np.dtypes.StringDType()

        kwargs = {
            "name": name,
            "shape": source.shape,
            "chunks": source.chunks,
            "dtype": source_dtype,
        }

        # Copy compressors/codecs if available (zarr v3 uses 'compressors' plural).
        # v2 sources expose numcodecs codecs (e.g. numcodecs.Blosc) which zarr v3
        # rejects, so map them to their numcodecs.zarr3 wrappers (see _to_v3_codecs)
        # to preserve the original compression/filters on v2 -> v3 export.
        if hasattr(source, "compressors") and source.compressors:
            compressors = ZarrIO._to_v3_codecs(source.compressors)
            if compressors:
                kwargs["compressors"] = compressors
        if hasattr(source, "filters") and source.filters:
            filters = ZarrIO._to_v3_codecs(source.filters)
            if filters:
                kwargs["filters"] = filters
        if hasattr(source, "fill_value"):
            kwargs["fill_value"] = source.fill_value

        dest = dest_group.create_array(**kwargs)

        # Copy the data one chunk region at a time so that peak memory is bounded to a
        # single chunk rather than decompressing the entire (possibly multi-GB) array into
        # a single in-memory ndarray, which would risk OOM when exporting large datasets.
        chunks = dest.chunks
        chunk_ranges = [range(0, dim, max(cs, 1)) for dim, cs in zip(source.shape, chunks)]
        for start in itertools.product(*chunk_ranges):
            region = tuple(slice(s, min(s + cs, dim)) for s, cs, dim in zip(start, chunks, source.shape))
            dest[region] = source[region]

        # Copy attributes
        for k, v in source.attrs.items():
            dest.attrs[k] = v

        return dest

    @docval(
        {"name": "parent", "type": Group, "doc": "the parent Zarr object"},  # noqa: C901
        {"name": "builder", "type": DatasetBuilder, "doc": "the DatasetBuilder to write"},
        {
            "name": "link_data",
            "type": bool,
            "doc": "If not specified otherwise link (True) or copy (False) Zarr Datasets",
            "default": True,
        },
        {
            "name": "exhaust_dci",
            "type": bool,
            "doc": (
                "exhaust DataChunkIterators one at a time. If False, add "
                "them to the internal queue self.__dci_queue and exhaust them concurrently at the end"
            ),
            "default": True,
        },
        {
            "name": "force_data",
            "type": None,
            "doc": "Used internally to force the data being used when we have to load the data",
            "default": None,
        },
        {"name": "export_source", "type": str, "doc": "The source of the builders when exporting", "default": None},
        returns="the Zarr array that was created",
        rtype=Array,
    )
    def write_dataset(self, **kwargs):  # noqa: C901
        parent, builder, link_data, exhaust_dci, export_source = getargs(
            "parent", "builder", "link_data", "exhaust_dci", "export_source", kwargs
        )

        force_data = getargs("force_data", kwargs)

        if exhaust_dci and self.__dci_queue is None:
            self.__dci_queue = ZarrIODataChunkIteratorQueue()

        if self.get_written(builder):
            return None
        name = builder.name
        data = builder.data if force_data is None else force_data
        options = dict()
        # Check if data is a h5py.Dataset to infer I/O settings if necessary
        if ZarrDataIO.is_h5py_dataset(data):
            # Wrap the h5py.Dataset in ZarrDataIO with chunking and compression settings inferred from the input data
            data = ZarrDataIO.from_h5py_dataset(h5dataset=data)
        # Separate data values and io_settings for write
        if isinstance(data, ZarrDataIO):
            options["io_settings"] = data.io_settings
            link_data = data.link_data
            data = data.data
        else:
            options["io_settings"] = {}

        if builder.dimension_labels is not None:
            builder.attributes["_ARRAY_DIMENSIONS"] = builder.dimension_labels

        attributes = builder.attributes
        options["dtype"] = builder.dtype

        linked = False

        # Write a regular Zarr array
        dset = None
        if isinstance(data, Array):
            # copy the dataset
            data_filename = get_store_path(data.store)
            str_path = self.path
            if not isinstance(str_path, str):  # a store
                str_path = str(self.path)
            try:
                rel_data_filename = os.path.relpath(os.path.abspath(data_filename), os.path.abspath(str_path))
            except ValueError:
                # On Windows, relpath raises ValueError when paths span different drives.
                rel_data_filename = os.path.abspath(data_filename)
            if link_data:
                if export_source is None:  # not exporting
                    self.__add_link__(parent, rel_data_filename, data.name, name)
                    linked = True
                    dset = None
                else:  # exporting
                    # Zarr group names are absolute POSIX-style paths (the root group is "/"), so use
                    # posixpath.dirname rather than splitting on "/", which yields "" for root-level datasets.
                    data_parent = posixpath.dirname(data.name)
                    # Case 1: The dataset is NOT in the export source, create a link to preserve the external link.
                    if data_filename != export_source:
                        self.__add_link__(parent, rel_data_filename, data.name, name)
                        linked = True
                        dset = None
                    # Case 2: If the dataset is in the export source and has a DIFFERENT path as the builder,
                    # then create a link.
                    elif parent.name != data_parent:
                        self.__add_link__(parent, ".", data.name, name)
                        linked = True
                        dset = None
                    # Case 3: The dataset is in the export source and has the SAME path as the builder, so copy.
                    else:
                        dset = self._copy_array(data, parent, name)
            else:
                dset = self._copy_array(data, parent, name)
        # When converting data between backends we may see an HDMFDataset, e.g., a H55ReferenceDataset, with references
        elif isinstance(data, HDMFDataset):
            # If we have a dataset of containers we need to make the references to the containers
            if len(data) > 0 and isinstance(data[0], Container):
                ref_data = [self._create_ref(data[i], ref_link_source=self.path) for i in range(len(data))]
                shape = (len(data),)
                # Store references as plain path strings
                dset_path = posixpath.join(parent.name, name)
                json_refs = [self.__stored_reference(r, dset_path) for r in ref_data]
                dset = parent.require_array(
                    name,
                    shape=shape,
                    dtype=np.dtypes.StringDType(),
                    **options["io_settings"],
                )
                self.__mark_reference_array(dset)
                for i, jr in enumerate(json_refs):
                    dset[i] = jr
                self._written_builders.set_written(builder)  # record that the builder has been written
            # If we have a regular dataset, then load the data and write the builder after load
            else:
                dset = self.write_dataset(
                    parent=parent,
                    builder=builder,
                    link_data=link_data,
                    force_data=data[:],
                    export_source=export_source,
                )
                self._written_builders.set_written(builder)  # record that the builder has been written
        # Write a compound dataset
        elif isinstance(options["dtype"], list):
            refs = [i for i, dts in enumerate(options["dtype"]) if is_reference_dtype(dts["dtype"])]
            ref_field_names = [options["dtype"][i]["name"] for i in refs]

            if len(refs) > 0:
                if get_data_shape(data) == ():
                    raise NotImplementedError(
                        "Zero-dimensional compound dataset with a reference field is not supported: " + str(name)
                    )
                self._written_builders.set_written(builder)  # record that the builder has been written
                dset_path = posixpath.join(parent.name, name)

                # gather items to write
                new_items = []
                for j, item in enumerate(data):
                    new_item = list(item)
                    for i in refs:
                        new_item[i] = self.__create_refs([item[i]])[0]
                    new_items.append(tuple(new_item))

                # Create dtype for storage - in zarr v3 we use str for object fields
                new_dtype = []
                for field in options["dtype"]:
                    if field["dtype"] is str or field["dtype"] in (
                        "str",
                        "text",
                        "utf",
                        "utf8",
                        "utf-8",
                        "isodatetime",
                    ):
                        new_dtype.append((field["name"], "O"))
                    elif isinstance(field["dtype"], dict):
                        new_dtype.append((field["name"], "O"))
                    else:
                        new_dtype.append((field["name"], self.__resolve_dtype_helper__(field["dtype"])))
                dtype = np.dtype(new_dtype)

                # cast and store compound dataset
                arr = np.array(new_items, dtype=dtype)
                # For compound datasets with refs, serialize ref fields as JSON strings
                # and use a string-compatible compound dtype.
                # First, convert object fields to string values so we can determine the
                # max string length needed for each field dynamically.
                str_fields = {}  # field_name -> list of string values
                for field in options["dtype"]:
                    field_name = field["name"]
                    is_ref_field = field_name in ref_field_names or isinstance(field["dtype"], dict)
                    is_str_field = (
                        field["dtype"] is str
                        or field["dtype"] in ("str", "text", "utf", "utf8", "utf-8", "isodatetime")
                        or is_ref_field
                    )
                    if is_str_field:
                        str_vals = []
                        for idx in range(len(arr)):
                            val = arr[field_name][idx]
                            if is_ref_field and isinstance(val, dict):
                                # Store reference as plain path string
                                str_vals.append(self.__stored_reference(val, dset_path))
                            elif isinstance(val, dict):
                                str_vals.append(json.dumps(val))
                            else:
                                str_vals.append(str(val) if val is not None else "")
                        str_fields[field_name] = str_vals

                # Build dtype with string lengths sized to fit actual data, with a minimum
                # length to support appending rows with longer values
                new_dtype_v3 = []
                for field in options["dtype"]:
                    field_name = field["name"]
                    if field_name in str_fields:
                        max_len = max((len(s) for s in str_fields[field_name]), default=1)
                        max_len = max(max_len, COMPOUND_DTYPE_MIN_STRING_LENGTH)
                        new_dtype_v3.append((field_name, f"U{max_len}"))
                    else:
                        new_dtype_v3.append((field_name, self.__resolve_dtype_helper__(field["dtype"])))
                dtype_v3 = np.dtype(new_dtype_v3)

                # Fill the array with converted values
                new_arr = np.empty(len(arr), dtype=dtype_v3)
                for field_name in dtype.names:
                    if field_name in str_fields:
                        for idx, val in enumerate(str_fields[field_name]):
                            new_arr[field_name][idx] = val
                    else:
                        new_arr[field_name] = arr[field_name]

                dset = parent.require_array(
                    name,
                    shape=(len(new_arr),),
                    dtype=dtype_v3,
                    **options["io_settings"],
                )
                _check_compound_string_widths(dset, dtype_v3)
                # Mark which fields contain references
                self.__mark_reference_array(dset, ref_field_names)
                dset[...] = new_arr
            elif get_data_shape(data) == ():
                dset = self.__scalar_fill__(parent, name, data, options)
            else:
                # write a compound datatype
                dset = self.__list_fill__(parent, name, data, options)
        # Write a dataset of references
        elif is_reference_dtype(options["dtype"]):
            # Note: ref_link_source is set to self.path because we do not do external references
            # We only support external links.
            dset_path = posixpath.join(parent.name, name)
            if isinstance(data, ReferenceBuilder):
                shape = ()
                refs = self._create_ref(data, ref_link_source=self.path)
            else:
                shape = (len(data),)
                refs = self.__create_refs(data)

            # Store references as plain path strings
            dset = parent.require_array(
                name,
                shape=shape,
                dtype=np.dtypes.StringDType(),
                **options["io_settings"],
            )
            self._written_builders.set_written(builder)  # record that the builder has been written
            self.__mark_reference_array(dset)
            if self._is_collection(refs) and not isinstance(refs, dict):
                for i, r in enumerate(refs):
                    dset[i] = self.__stored_reference(r, dset_path)
            else:
                dset[()] = self.__stored_reference(refs, dset_path)
        # write a 'regular' dataset without DatasetIO info
        else:
            if isinstance(data, (str, bytes)):
                dset = self.__scalar_fill__(parent, name, data, options)
            # Iterative write of a data chunk iterator
            elif isinstance(data, AbstractDataChunkIterator):
                dset = self.__setup_chunked_dataset__(parent, name, data, options)
                self.__dci_queue.append(dataset=dset, data=data)
            elif self._is_collection(data):
                dset = self.__list_fill__(parent, name, data, options)
            else:
                dset = self.__scalar_fill__(parent, name, data, options)
        if not linked:
            self.write_attributes(dset, attributes)
        # record that the builder has been written
        self._written_builders.set_written(builder)
        # Exhaust the DataChunkIterator if the dataset was given this way. Note this is a no-op
        # if the self.__dci_queue is empty
        if exhaust_dci:
            self.__dci_queue.exhaust_queue()
        return dset

    __dtypes = {
        "float": np.float32,
        "float32": np.float32,
        "double": np.float64,
        "float64": np.float64,
        "long": np.int64,
        "int64": np.int64,
        "uint64": np.uint64,
        "int": np.int32,
        "int32": np.int32,
        "short": np.int16,
        "int16": np.int16,
        "int8": np.int8,
        "uint": np.uint32,
        "bool": np.bool_,
        "bool_": np.bool_,
        "text": str,
        "utf": str,
        "utf8": str,
        "utf-8": str,
        "ascii": str,
        "bytes": str,
        "str": str,
        "isodatetime": str,
        "string_": str,
        "uint32": np.uint32,
        "uint16": np.uint16,
        "uint8": np.uint8,
        "ref": ZarrReference,
        "reference": ZarrReference,
        "object": ZarrReference,
    }

    @classmethod
    def __serial_dtype__(cls, dtype):
        if isinstance(dtype, type):
            return dtype.__name__
        elif isinstance(dtype, np.dtype):
            if dtype.names is None:
                return dtype.type.__name__
            else:
                ret = list()
                for n in dtype.names:
                    item = dict()
                    item["name"] = n
                    item["dtype"] = cls.__serial_dtype__(dtype[n])
                    ret.append(item)
                return ret
        # TODO Does not work when Reference in compound datatype
        elif dtype == ZarrReference:
            return "object"

    @classmethod
    def __resolve_dtype__(cls, dtype, data):
        dtype = cls.__resolve_dtype_helper__(dtype)
        if dtype is None:
            dtype = cls.get_type(data)
        return dtype

    @classmethod
    def __resolve_dtype_helper__(cls, dtype):
        if dtype is None:
            return None
        elif isinstance(dtype, (type, np.dtype)):
            return dtype
        elif isinstance(dtype, str):
            return cls.__dtypes.get(dtype)
        elif isinstance(dtype, dict):
            return cls.__dtypes.get(dtype["reftype"])
        elif isinstance(dtype, list):
            # A field dtype that does not resolve must not be passed on to np.dtype, which reads
            # None as "unspecified" and silently substitutes float64. Unlike the scalar case,
            # __resolve_dtype__ cannot fall back to inferring the dtype from the data here,
            # because the None is consumed while the compound dtype is being built.
            fields = []
            for field in dtype:
                field_dtype = cls.__resolve_dtype_helper__(field["dtype"])
                if field_dtype is None:
                    raise ValueError(f"Can't resolve dtype {field['dtype']!r} for compound field {field['name']!r}")
                fields.append((field["name"], field_dtype))
            return np.dtype(fields)
        else:
            raise ValueError(f"Can't resolve dtype {dtype}")

    @classmethod
    def get_type(cls, data):
        if isinstance(data, str):
            return cls.__dtypes.get("str")
        elif isinstance(data, bytes):
            return cls.__dtypes.get("bytes")
        elif isinstance(data, np.ndarray) and data.ndim == 0:
            return type(data.item())
        elif not cls._is_collection(data):
            return type(data)
        else:
            if cls._get_length(data) == 0:
                raise ValueError("cannot determine type for empty data")
            return cls.get_type(data[0])

    @staticmethod
    def _is_collection(data):
        """Check if data is a collection (array-like with elements) vs a scalar.

        Uses ndim for array-like objects (numpy, zarr, h5py, dask) and falls back
        to __len__ for plain Python containers (list, tuple). Strings and bytes
        are treated as scalars.
        """
        if isinstance(data, (str, bytes)):
            return False
        if hasattr(data, "ndim"):
            return data.ndim > 0
        return hasattr(data, "__len__")

    @staticmethod
    def _get_length(data):
        """Get the length of the first dimension of a collection.

        Uses shape[0] for array-like objects and len() for plain containers.
        """
        if hasattr(data, "shape") and data.shape is not None:
            return data.shape[0]
        return len(data)

    __reserve_attribute = (
        "_DTYPE",
        "_LINKS",
        "_REFERENCE_FIELDS",
        "zarr_dtype",
        "zarr_link",  # backward compat with old convention
        SPEC_LOC_ATTR,
        CONVENTIONS_ATTR,
    )

    @staticmethod
    def __size_compound_string_fields__(data, dtype):
        """Give the string fields of a compound dtype a fixed length that fits the data.

        Zarr v3 structured data types store strings as fixed-length Unicode. Each string field is
        sized to its longest value in ``data``, with a minimum of ``COMPOUND_DTYPE_MIN_STRING_LENGTH``
        characters to support appending rows with longer values. ``data`` may hold a single compound
        value or an array of them.

        :returns: ``data`` as a numpy array that can be indexed by field name, and the sized dtype.
            Both are returned unchanged when the dtype has no string fields.
        """

        def is_string(field_dtype):
            return np.issubdtype(field_dtype, np.flexible) or np.issubdtype(field_dtype, np.object_)

        if not any(is_string(dtype[fn]) for fn in dtype.names):
            return data, dtype
        # Convert data to numpy array so we can index by field name.
        # Use object dtype for string/flexible fields to avoid truncation
        # when the original dtype has zero-length strings (e.g. <U0).
        if not isinstance(data, np.ndarray):
            obj_dtype = np.dtype([(fn, "O") if is_string(dtype[fn]) else (fn, dtype[fn]) for fn in dtype.names])
            data = np.array(data, dtype=obj_dtype)
        new_fields = []
        for field_name in dtype.names:
            field_dtype = dtype[field_name]
            # A nested struct dtype also counts as flexible, so it is excluded by its field names
            if field_dtype.names is None and is_string(field_dtype):
                max_len = max((len(str(v)) for v in np.ravel(data[field_name])), default=1)
                max_len = max(max_len, COMPOUND_DTYPE_MIN_STRING_LENGTH)
                new_fields.append((field_name, f"U{max_len}"))
            else:
                new_fields.append((field_name, field_dtype))
        return data, np.dtype(new_fields)

    def __list_fill__(self, parent, name, data, options=None):  # noqa: C901
        dtype = None
        io_settings = dict()
        if options is not None:
            dtype = options.get("dtype")
            if options.get("io_settings") is not None:
                io_settings = options.get("io_settings")
        # Determine the dtype
        # np.ndarray as a type is not a valid dtype - force re-resolution from data
        if dtype is np.ndarray:
            dtype = None
        if not isinstance(dtype, type):
            try:
                dtype = self.__resolve_dtype__(dtype, data)
            except Exception as exc:
                msg = "cannot add %s to %s - could not determine type" % (name, parent.name)  # noqa: F821
                raise Exception(msg) from exc

        # Set the type_str
        type_str = self.__serial_dtype__(dtype)

        # Determine the shape and update the dtype if necessary when dtype==object
        if "shape" in io_settings:  # Use the shape set by the user
            data_shape = io_settings.pop("shape")
        # If we have a numeric numpy-like array (e.g., numpy.array or h5py.Dataset) then use its shape
        elif isinstance(dtype, np.dtype) and np.issubdtype(dtype, np.number) or dtype == np.bool_:
            if hasattr(data, "shape") and data.shape is not None:
                data_shape = data.shape
            else:  # pragma: no cover
                data_shape = get_data_shape(data)  # pragma: no cover
        # Deal with object dtype
        elif isinstance(dtype, np.dtype):
            data = data[:]  # load the data in case we come from HDF5 or another on-disk data source we don't know
            data_shape = (len(data),)
            # if we have a compound data type
            if dtype.names:
                data, dtype = self.__size_compound_string_fields__(data, dtype)
            # sometimes bytes and strings can hide as object in numpy array so lets try
            # to write those as strings and bytes rather than as objects
            elif len(data) > 0 and isinstance(data, np.ndarray):
                if isinstance(data.item(0), (bytes, str)):
                    # In zarr v3, use str dtype for both bytes and string data
                    dtype = str
                    data_shape = get_data_shape(data)
            # For generic object arrays, use str dtype instead
            else:
                dtype = str
        # Determine the shape from the data if all other cases have not been hit
        else:
            data_shape = get_data_shape(data)

        # Create the dataset
        # In zarr v3, require_array can't cast StringDType to <U0, so use StringDType explicitly
        zarr_dtype = np.dtypes.StringDType() if dtype == str else dtype  # noqa: E721
        dset = parent.require_array(name, shape=data_shape, dtype=zarr_dtype, **io_settings)
        if isinstance(dtype, np.dtype) and dtype.names is not None:
            _check_compound_string_widths(dset, dtype)
        # Zarr v3's structured data_type carries compound field info natively,
        # so _DTYPE is only set for non-compound types.
        if not isinstance(type_str, list):
            dset.attrs["_DTYPE"] = type_str

        # Write the data to file
        if dtype == str:  # noqa: E721
            try:
                # StringDType decodes bytes as UTF-8, so one array covers str and bytes alike
                dset[...] = np.array(data, dtype=zarr_dtype)
            except UnicodeDecodeError as exc:
                # exc.object is the value that could not be decoded
                raise _invalid_utf8_error(exc.object, name, parent.name) from exc
            return dset
        # standard write
        else:
            try:
                dset[:] = np.array(data, dtype=dtype)
            # If data is an h5py.Dataset then this will copy the data
            # For compound data types containing strings Zarr sometimes does not like writing multiple values
            # try to write them one-at-a-time instead then
            except ValueError:
                for i in range(len(data)):
                    dset[i] = data[i]
            except TypeError:  # If data is an h5py.Dataset with strings, they may need to be decoded
                for c in np.ndindex(data_shape):
                    o = data
                    for i in c:
                        o = o[i]
                    dset[c] = _decode_for_text_dataset(o, name, parent.name)
        return dset

    def __scalar_fill__(self, parent, name, data, options=None):
        dtype = None
        io_settings = dict()
        if options is not None:
            dtype = options.get("dtype")
            io_settings = options.get("io_settings")
            if io_settings is None:
                io_settings = dict()
        # np.ndarray as a type is not a valid dtype - force re-resolution from data
        if dtype is np.ndarray:
            dtype = None
        if not isinstance(dtype, type):
            try:
                dtype = self.__resolve_dtype__(dtype, data)
            except Exception as exc:
                msg = "cannot add %s to %s - could not determine type" % (name, parent.name)
                raise Exception(msg) from exc
        # In zarr v3, no object codec needed - use str for object types
        if dtype == object:  # noqa: E721
            dtype = str

        # A scalar is stored as a zero-dimensional array
        if isinstance(dtype, np.dtype) and dtype.names is not None:
            data, dtype = self.__size_compound_string_fields__(data, dtype)
            dset = parent.require_array(name, shape=(), dtype=dtype, **io_settings)
            _check_compound_string_widths(dset, dtype)
            dset[()] = np.array(data, dtype=dtype)
            return dset
        # In zarr v3, require_array can't cast StringDType to <U0, so use StringDType explicitly
        zarr_dtype = np.dtypes.StringDType() if dtype == str else dtype  # noqa: E721
        dset = parent.require_array(name, shape=(), dtype=zarr_dtype, **io_settings)
        data = _decode_for_text_dataset(data, name, parent.name)
        dset[()] = data
        dset.attrs["_DTYPE"] = self.__serial_dtype__(dtype)
        return dset

    @docval(returns="a GroupBuilder representing the NWB Dataset", rtype="GroupBuilder")
    def read_builder(self):
        # ignore cached specs when reading builder
        ignore_groups = set()
        specloc = self.__file.attrs.get(SPEC_LOC_ATTR)
        if specloc is not None:
            ignore_groups.add(self.__file[_unwrap_ref(specloc)].name)
        try:
            f_builder = self.__read_group(self.__file, ROOT_NAME, ignore_groups=ignore_groups)
        except Exception as e:
            # A Zarr v2 file read with the Zarr v3 backend fails here with a cryptic
            # zarr-python error deep in the read. Convert that to a message pointing at
            # the Zarr v2 backend; any other error is re-raised unchanged.
            self._raise_if_zarr_v2(e)
            raise
        return f_builder

    @classmethod
    def _zarr_v2_error_message(cls, source):
        """Build the error shown when this backend is pointed at a Zarr v2 file."""
        return (
            f"'{source}' is a Zarr v2 file and {cls.__name__} reads and writes Zarr v3 files. "
            f"Open it read-only with {cls._zarr_v2_backend_name}."
        )

    @classmethod
    def _looks_like_zarr_v2_path(cls, path, storage_options=None):
        """Best-effort check of whether *path* is a Zarr v2 hierarchy.

        Used only on the read-error path to produce a helpful message. Any failure of
        the check itself is swallowed so it never masks the original read error.
        """
        try:
            from .backend_zarrv2 import is_zarr_v2_file

            return is_zarr_v2_file(path, storage_options)
        except Exception:
            return False

    def _raise_if_zarr_v2(self, exc):
        """Convert a failure caused by a Zarr v2 file into a helpful error.

        Opening a Zarr v2 file with the Zarr v3 backend fails with a cryptic
        zarr-python error, in every mode. When this backend is pointed at a path that
        is in fact a Zarr v2 hierarchy, raise a ``ValueError`` that points at the Zarr
        v2 backend, chaining *exc* as the cause. Otherwise return without raising so
        the caller can re-raise *exc* unchanged.
        """
        if not self._reads_zarr_v2 and self._looks_like_zarr_v2_path(self.path, self.__storage_options):
            raise ValueError(self._zarr_v2_error_message(self.source)) from exc

    def __set_built(self, zarr_obj, builder):
        fpath = get_store_path(zarr_obj.store)
        path = zarr_obj.path
        path = os.path.join(fpath, path)
        self.__built.setdefault(path, builder)

    @docval(
        {
            "name": "zarr_obj",
            "type": (Array, Group),
            "doc": "the Zarr object to the corresponding Container/Data object for",
        }
    )
    def get_container(self, **kwargs):
        """
        Get the container for the corresponding Zarr Group or Dataset

        :raises ValueError: When no builder has been constructed yet for the given h5py object
        """
        zarr_obj = getargs("zarr_obj", kwargs)
        builder = self.get_builder(zarr_obj)
        container = self.manager.construct(builder)
        return container  # TODO: This method should be moved to HDMFIO

    @docval(
        {"name": "zarr_obj", "type": (Array, Group), "doc": "the Zarr object to the corresponding Builder object for"}
    )
    def get_builder(self, **kwargs):  # TODO: move this to HDMFIO (define skeleton in there at least)
        """
        Get the builder for the corresponding Group or Dataset

        :raises ValueError: When no builder has been constructed
        """
        zarr_obj = kwargs["zarr_obj"]
        builder = self.__get_built(zarr_obj)
        if builder is None:
            msg = "%s has not been built" % (zarr_obj.name)
            raise ValueError(msg)
        return builder

    def __get_built(self, zarr_obj):
        """
        Look up a builder for the given zarr object
        """
        fpath = get_store_path(zarr_obj.store)
        path = zarr_obj.path
        path = os.path.join(fpath, path)
        return self.__built.get(path, None)

    def _resolve_ref_source(self, source_file):
        """Resolve the *source_file* of a Zarr reference to an absolute filesystem path.

        Hook for subclasses to alter the resolution policy. The default resolves
        *source_file* relative to ``self.source``: this matches what the current
        hdmf-zarr writer produces (self-references stored as ``"."``).

        This method is only called for **local** files. Remote files (any store
        backed by :class:`~zarr.storage.FsspecStore`, including S3 / GCS / HTTP)
        are handled by the ``is_remote()`` branch in the reference-reading path and
        never reach this method. S3 URLs that are opened without ``storage_options``
        are likewise caught by the ``self.source.startswith("s3://")`` guard before
        this method is invoked.
        """
        return os.path.abspath(os.path.normpath(os.path.join(self.source, source_file)))

    def _iter_children(self, zarr_obj):
        """Yield ``(name, child)`` pairs for the children of *zarr_obj*.

        *child* is a :class:`zarr.Group` or :class:`zarr.Array`. Subclasses may
        yield a pre-built :class:`~hdmf.build.DatasetBuilder` instead when they
        need to bypass the standard zarr read path.
        """
        for sub_name, sub_group in zarr_obj.groups():
            yield sub_name, sub_group
        for sub_name, sub_array in zarr_obj.arrays():
            yield sub_name, sub_array

    def __read_group(self, zarr_obj, name=None, ignore_groups=set()):
        # NOTE: ignore_groups is a set of group names to skip when reading and only
        # used when reading the root group to skip the specification group
        ret = self.__get_built(zarr_obj)
        if ret is not None:
            return ret

        if name is None:
            name = str(os.path.basename(zarr_obj.name))

        # Note: The source should be from the zarr object and not assumed to be
        # from the file being read.
        source = get_store_path(zarr_obj.store)

        # Create the GroupBuilder
        attributes = self.__read_attrs(zarr_obj)
        ret = GroupBuilder(name=name, source=source, attributes=attributes)
        ret.location = ZarrIO.get_zarr_parent_path(zarr_obj)

        for sub_name, child in self._iter_children(zarr_obj):
            if isinstance(child, DatasetBuilder):
                # ZarrV2IO._iter_children yields pre-built DatasetBuilders for
                # arrays that zarr-python v3 cannot parse (e.g. object-dtype arrays
                # with v2-only codecs such as pickle/json2/vlen-utf8). Groups are
                # never pre-built because zarr v3 can always open v2 groups.
                ret.set_dataset(child)
            elif isinstance(child, Group):
                if child.name in ignore_groups:
                    continue
                sub_builder = self.__read_group(child, sub_name)
                ret.set_group(sub_builder)
            elif isinstance(child, Array):
                sub_builder = self.__read_dataset(child, sub_name)
                ret.set_dataset(sub_builder)

        # read the links
        self.__read_links(zarr_obj=zarr_obj, parent=ret)

        self._written_builders.set_written(ret)  # record that the builder has been written
        self.__set_built(zarr_obj, ret)
        return ret

    def __read_links(self, zarr_obj, parent):
        """
        Read the links associated with a zarr group

        Links are read from the ``_LINKS`` attribute of the hdmf-zarr 0.14 layout and from the ``links`` of the
        Links and Object References convention. A group may hold links in both.
        """
        # read links — check new attribute name first, then fall back to old name
        if "_LINKS" in zarr_obj.attrs:
            links = zarr_obj.attrs["_LINKS"]
        elif "zarr_link" in zarr_obj.attrs:
            # Zarr v2 convention (hdmf-zarr < 0.14). Read-only support via ZarrV2IO.
            links = zarr_obj.attrs["zarr_link"]
        else:
            links = None
        if links is not None:
            for link in links:
                link_name = link["name"]
                target_name, target_zarr_obj = self.resolve_ref(link)
                # NOTE: __read_group and __read_dataset return the cached builders if the target has already been built
                builder = self.__read_target(target_name, target_zarr_obj)
                self.__set_link_builder(parent, link_name, builder)

        links_references = get_links_references(zarr_obj.attrs)
        convention_links = links_references.get("links") if links_references is not None else None
        if isinstance(convention_links, dict):
            for link_name, link in convention_links.items():
                try:
                    target_name, target_zarr_obj = self._resolve_convention_ref(
                        zarr_obj, link.get("ref") if isinstance(link, dict) else None
                    )
                except ValueError as e:
                    # The convention asks readers to treat a link whose target does not exist as absent
                    warnings.warn(
                        "Ignoring link '%s' in group '%s' of '%s' because its target cannot be found: %s"
                        % (link_name, zarr_obj.name, self.source, e)
                    )
                    continue
                builder = self.__read_target(target_name, target_zarr_obj)
                self.__set_link_builder(parent, link_name, builder)

    def __set_link_builder(self, parent, link_name, builder):
        """Add a LinkBuilder named *link_name* that points to *builder* to the GroupBuilder *parent*"""
        link_builder = LinkBuilder(builder=builder, name=link_name, source=self.source)
        link_builder.location = os.path.join(parent.location, parent.name)
        self._written_builders.set_written(link_builder)  # record that the builder has been written
        parent.set_link(link_builder)

    def __read_dataset(self, zarr_obj, name):
        if isinstance(zarr_obj, DatasetBuilder):
            # A reference target that ZarrV2IO decoded itself because zarr cannot open it
            return zarr_obj
        ret = self.__get_built(zarr_obj)
        if ret is not None:
            return ret

        # Resolve dtype from new unified convention attributes, with backward compat for old names
        dtype_attr = zarr_obj.attrs.get("_DTYPE", None)
        ref_fields = zarr_obj.attrs.get("_REFERENCE_FIELDS", None)
        # Under the Links and Object References convention, `references` is True for an array of references
        # and lists the reference fields of a compound array
        links_references = get_links_references(zarr_obj.attrs)
        convention_refs = links_references.get("references") if links_references is not None else None
        if isinstance(convention_refs, list):
            ref_fields = convention_refs

        compound_dtype = None
        if hasattr(zarr_obj, "dtype") and hasattr(zarr_obj.dtype, "names") and zarr_obj.dtype.names is not None:
            # Reconstruct compound dtype descriptor from zarr v3 structured data_type
            compound_dtype = []
            for field_name in zarr_obj.dtype.names:
                if ref_fields and field_name in ref_fields:
                    compound_dtype.append({"name": field_name, "dtype": DatasetBuilder.OBJECT_REF_TYPE})
                else:
                    field_dt = self.__serial_dtype__(zarr_obj.dtype[field_name])
                    compound_dtype.append({"name": field_name, "dtype": field_dt})

        if compound_dtype is not None:
            zarr_dtype = compound_dtype
        elif convention_refs is True:
            zarr_dtype = DatasetBuilder.OBJECT_REF_TYPE
        elif dtype_attr is not None:
            zarr_dtype = DatasetBuilder.OBJECT_REF_TYPE if dtype_attr == REFERENCE_DTYPE_ATTR_VALUE else dtype_attr
        elif "zarr_dtype" in zarr_obj.attrs:
            # Zarr v2 convention (hdmf-zarr < 0.14) stored everything in zarr_dtype.
            # Read-only support via ZarrV2IO.
            zarr_dtype = zarr_obj.attrs["zarr_dtype"]
        elif hasattr(zarr_obj, "dtype"):  # Fallback for invalid files
            zarr_dtype = zarr_obj.dtype
            warnings.warn(
                "Inferred dtype from zarr type. Dataset missing dtype attributes: " + str(name) + "   " + str(zarr_obj)
            )
        else:
            raise ValueError("Dataset missing dtype attributes: " + str(name) + "   " + str(zarr_obj))

        source = get_store_path(zarr_obj.store)

        kwargs = {
            "attributes": self.__read_attrs(zarr_obj),
            "dtype": zarr_dtype,
            "maxshape": zarr_obj.shape,
            "chunks": not (zarr_obj.shape == zarr_obj.chunks),
            "source": source,
        }
        dtype = kwargs["dtype"]

        # By default, use the zarr Array as data for lazy data load. HDMFZarrArray
        # is a subclass of zarr.Array and provides additional functionality. In particular,
        # it exposes StringDType arrays as object dtype and decodes them on access, so
        # HDMF recognizes them as UTF-8 without materializing them during this read,
        # enabling lazy loading of variable-length strings. It further adds __len__,
        # __iter__ methods that are missing on Zarr arrays.
        zarr_obj.__class__ = HDMFZarrArray
        data = zarr_obj

        # Read scalar dataset, which is stored as a zero-dimensional array
        if zarr_obj.ndim == 0:
            if is_reference_dtype(dtype):
                if convention_refs is True:
                    # A path relative to this array, or an empty string for a null reference
                    node = zarr_obj[()]
                    if isinstance(node, np.ndarray):
                        node = node[()]
                    node = str(node)
                    if node == "":
                        data = None
                    else:
                        target = self.__read_target(*self._resolve_convention_ref(zarr_obj, {"node": node}))
                        data = ReferenceBuilder(target)
                else:
                    target_name, target_zarr_obj = self.resolve_ref(zarr_obj[()])
                    data = ReferenceBuilder(self.__read_target(target_name, target_zarr_obj))
            elif isinstance(dtype, list):
                if any(is_reference_dtype(dts["dtype"]) for dts in dtype):
                    raise NotImplementedError(
                        "Zero-dimensional compound dataset with a reference field is not supported: "
                        + str(name)
                        + "   "
                        + str(zarr_obj)
                    )
                data = np.array(zarr_obj[()], dtype=zarr_obj.dtype)
            else:
                data = zarr_obj[()]
        elif dtype == "scalar":
            # Zarr v2 convention (hdmf-zarr < 0.14) stored a scalar as a one-element array.
            # Read-only support via ZarrV2IO.
            data = zarr_obj[()]
        elif isinstance(dtype, list):
            # Check compound dataset where one of the subsets contains references
            has_reference = any(is_reference_dtype(dts["dtype"]) for dts in dtype)
            retrieved_dtypes = [dtype_dict["dtype"] for dtype_dict in dtype]
            if has_reference:
                data = BuilderZarrTableDataset(zarr_obj, self, retrieved_dtypes)
        elif is_reference_dtype(dtype):
            # Array of references
            data = BuilderZarrReferenceDataset(data, self)

        kwargs["data"] = data
        if name is None:
            name = str(os.path.basename(zarr_obj.name))
        ret = DatasetBuilder(name, **kwargs)  # create builder object for dataset
        ret.location = ZarrIO.get_zarr_parent_path(zarr_obj)
        self._written_builders.set_written(ret)  # record that the builder has been written
        self.__set_built(zarr_obj, ret)
        return ret

    def __read_attrs(self, zarr_obj):
        ret = dict()
        attrs = dict(zarr_obj.attrs)
        uses_links_references = declares(attrs, LINKS_REFERENCES_CONVENTION)
        for k, v in attrs.items():
            if k == CONVENTIONS_ATTR:
                # The registrations of the conventions that ZarrIO implements describe how the node is stored,
                # and are written again as needed. The registrations of other conventions are kept.
                others = without_conventions(v, LINKS_REFERENCES_CONVENTION, REF_CONVENTION)
                if others:
                    ret[k] = others
                continue
            if k in self.__reserve_attribute:
                continue
            if k == LINKS_REFERENCES_ATTR and uses_links_references:
                # Links and the reference fields of arrays, read by __read_links and __read_dataset
                continue
            ref = get_ref_object(v, attrs)
            # Links and Object References convention: a ``ref`` object relative to this node
            if ref is not None:
                ret[k] = self.__read_target(*self._resolve_convention_ref(zarr_obj, ref))
            # hdmf-zarr 0.14 layout: references wrapped with _REFERENCE key
            elif isinstance(v, dict) and "_REFERENCE" in v:
                ret[k] = self.__read_target(*self.resolve_ref(v["_REFERENCE"]))
            # Zarr v2 convention (hdmf-zarr < 0.14): reference wrapped in zarr_dtype dict
            elif isinstance(v, dict) and "zarr_dtype" in v:
                if v["zarr_dtype"] == "object":
                    ret[k] = self.__read_target(*self.resolve_ref(v["value"]))
                else:
                    raise NotImplementedError("Unsupported zarr_dtype for attribute " + str(v))
            else:
                ret[k] = v
        return ret
