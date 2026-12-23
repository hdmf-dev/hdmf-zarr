"""
Utilities for the Zarr I/O backend,
e.g., for wrapping Zarr arrays on read, wrapping arrays for configuring write, or
writing the spec among others
"""

import json
from abc import ABCMeta, abstractmethod
from copy import copy
import numpy as np

from zarr import Array

from hdmf.build import DatasetBuilder
from hdmf.data_utils import append_data
from hdmf.query import HDMFDataset, ReferenceResolver, ContainerResolver, BuilderResolver
from hdmf.spec import DtypeSpec, RefSpec
from hdmf.utils import docval, popargs, get_docval

from .links_references import reference_base, relative_path


def is_reference_dtype(dtype):
    """
    Return whether a dtype describes object references.

    ``dtype`` is a dtype as hdmf represents it in memory: a :py:class:`~hdmf.spec.spec.RefSpec`, a
    :py:class:`~hdmf.spec.spec.DtypeSpec` (a compound field), ``DatasetBuilder.OBJECT_REF_TYPE``, or any other
    dtype (e.g., a numpy dtype) that is not a reference.

    Note: The on-disk ``_DTYPE`` value :py:const:`~hdmf_zarr.backend.REFERENCE_DTYPE_ATTR_VALUE` is not accepted.
    ``ZarrIO`` translates it to ``DatasetBuilder.OBJECT_REF_TYPE`` when a file is read, so it never appears as
    an in-memory dtype.
    """
    if isinstance(dtype, DtypeSpec):
        return is_reference_dtype(dtype.dtype)
    elif isinstance(dtype, RefSpec):
        return True
    elif isinstance(dtype, np.dtype):
        return False
    else:
        return dtype == DatasetBuilder.OBJECT_REF_TYPE


class ZarrDataset(HDMFDataset):
    """
    Extension of HDMFDataset to add Zarr compatibility
    """

    @docval(
        {"name": "dataset", "type": (np.ndarray, Array), "doc": "the Zarr file lazily evaluate"},
        {"name": "io", "type": "ZarrIO", "doc": "the IO object that was used to read the underlying dataset"},
    )
    def __init__(self, **kwargs):
        self.__io = popargs("io", kwargs)
        super().__init__(**kwargs)

    @property
    def io(self):
        return self.__io

    def __len__(self):
        # In zarr v3, Array does not implement __len__
        return self.dataset.shape[0]

    @property
    def shape(self):
        return self.dataset.shape


class DatasetOfReferences(ZarrDataset, ReferenceResolver, metaclass=ABCMeta):
    """
    An extension of the base ReferenceResolver class to add more abstract methods for
    subclasses that will read Zarr references
    """

    @abstractmethod
    def get_object(self, zarr_obj):
        """
        A class that maps an Zarr object to a Builder or Container
        """
        pass

    def invert(self):
        """
        Return an object that defers reference resolution
        but in the opposite direction.
        """
        if not hasattr(self, "__inverted"):
            cls = self.get_inverse_class()
            docval = get_docval(cls.__init__)
            kwargs = dict()
            for arg in docval:
                kwargs[arg["name"]] = getattr(self, arg["name"])
            self.__inverted = cls(**kwargs)
        return self.__inverted

    @property
    def _reference_base(self):
        """
        The path that the stored references are relative to, which is the path of the array under the
        Links and Object References convention, or None for the absolute paths of the hdmf-zarr 0.14 layout
        """
        try:
            return self.__reference_base
        except AttributeError:
            self.__reference_base = reference_base(self.dataset)
            return self.__reference_base

    def _get_ref(self, ref):
        base = self._reference_base
        if base is not None:
            # Links and Object References convention: a path relative to the array, or "" for a null reference
            if isinstance(ref, bytes):
                ref = ref.decode("utf-8")
            if ref is None or ref == "":
                return None
            name, zarr_obj = self.io._resolve_convention_ref(self.dataset, {"node": str(ref)})
            return self.get_object(zarr_obj)
        # References are stored as plain path strings; JSON strings are accepted for files
        # written by pre-release versions of the zarr v3 backend
        if isinstance(ref, str):
            try:
                ref = json.loads(ref)
            except (json.JSONDecodeError, TypeError):
                pass
        name, zarr_obj = self.io.resolve_ref(ref)  # ref is a json dict containing the path to the object
        return self.get_object(zarr_obj)

    def __iter__(self):
        for ref in super().__iter__():
            yield self._get_ref(ref)

    def __next__(self):
        return self._get_ref(super().__next__())

    def append(self, arg):
        # Building the root parent first.
        # (Doing so will correctly set the parent of the child builder, which is needed to create the reference)
        # Note: If the arg is a nested child such that objB is the parent of arg and objA is the parent of objB
        # (and objA is not the root), then we need to have objA already added to the root as a child. Otherwise,
        # the loop will use objA as the root. This might not raise an error (meaning the path could be correct),
        # but it could lead to having an incorrect path for the reference.
        # Having objA NOT be an orphaned container ensures correct functionality.
        child = arg
        while True:
            if child.parent is not None:
                parent = child.parent
                child = parent
            else:
                parent = child
                break
        self.io.manager.build(parent)
        builder = self.io.manager.build(arg)

        # Create ZarrReference
        ref = self.io._create_ref(builder)
        # Store the reference as a plain target path string (see storage.rst, "Storing object references in Datasets"),
        # relative to the array under the Links and Object References convention
        base = self._reference_base
        append_data(self.dataset, ref["path"] if base is None else relative_path(ref["path"], base))


class BuilderResolverMixin(BuilderResolver):  # refactor to backend/utils.py
    """
    A mixin for adding to Zarr reference-resolving types
    the get_object method that returns Builders
    """

    def get_object(self, zarr_obj):
        """
        A class that maps an Zarr object to a Builder
        """
        return self.io.get_builder(zarr_obj)


class ContainerResolverMixin(ContainerResolver):  # refactor to backend/utils.py
    """
    A mixin for adding to Zarr reference-resolving types
    the get_object method that returns Containers
    """

    def get_object(self, zarr_obj):
        """
        A class that maps an Zarr object to a Container
        """
        return self.io.get_container(zarr_obj)


class AbstractZarrTableDataset(DatasetOfReferences):
    """
    Extension of DatasetOfReferences to serve as the base class for resolving Zarr
    references in compound datasets to either Builders and Containers.
    """

    @docval(
        {"name": "dataset", "type": (np.ndarray, Array), "doc": "the Zarr file lazily evaluate"},
        {"name": "io", "type": "ZarrIO", "doc": "the IO object that was used to read the underlying dataset"},
        {"name": "types", "type": (list, tuple), "doc": "the list/tuple of reference types"},
    )
    def __init__(self, **kwargs):
        types = popargs("types", kwargs)
        super().__init__(**kwargs)
        self.__refgetters = dict()
        for i, t in enumerate(types):
            if is_reference_dtype(t):
                self.__refgetters[i] = self._get_ref
            elif t is str:
                self.__refgetters[i] = self._get_utf
        self.__types = types
        tmp = list()
        for i in range(len(self.dataset.dtype)):
            sub = self.dataset.dtype[i]
            if np.issubdtype(sub, np.dtype("O")):
                tmp.append("object")
            elif np.issubdtype(sub, np.str_):
                # In zarr v3, string fields in compound dtypes use fixed-length Unicode
                # Check if this field holds references (plain path strings)
                tmp.append("object" if is_reference_dtype(types[i]) else "utf")
            elif sub.metadata:
                if "vlen" in sub.metadata:
                    t = sub.metadata["vlen"]
                    if t is str:
                        tmp.append("utf")
                    elif t is bytes:
                        tmp.append("ascii")
            else:
                tmp.append(sub.type.__name__)
        self.__dtype = tmp

        # The dtype a resolved row has in memory. Zarr v3 stores a reference inside a compound as a
        # fixed-width string, which cannot hold the resolved Container or Builder, so the reference
        # fields are widened to object here. This is also the dtype the HDF5 backend hands back.
        self.__resolved_dtype = np.dtype(
            [
                (
                    name,
                    object if is_reference_dtype(types[index]) else self.dataset.dtype[index],
                )
                for index, name in enumerate(self.dataset.dtype.names)
            ]
        )

    @property
    def types(self):
        return self.__types

    @property
    def dtype(self):
        return self.__dtype

    def __getitem__(self, arg):
        rows = copy(super().__getitem__(arg))
        if np.issubdtype(type(arg), np.integer):
            resolved = np.empty((), dtype=self.__resolved_dtype)
            resolved[()] = tuple(self.__resolve_row(rows))
            return resolved[()]

        rows = np.asarray(rows)
        resolved = np.empty(rows.shape, dtype=self.__resolved_dtype)
        for index, row in enumerate(rows):
            resolved[index] = tuple(self.__resolve_row(row))
        return resolved

    def __resolve_row(self, row):
        # In zarr v3 a structured array element is a 0-d numpy void, so unpack it before swapping.
        row_list = list(row.item()) if hasattr(row, "item") and getattr(row, "ndim", None) == 0 else list(row)
        self.__swap_refs(row_list)
        return row_list

    def __swap_refs(self, row):
        for i in self.__refgetters:
            getref = self.__refgetters[i]
            row[i] = getref(row[i])

    def _get_utf(self, string):
        """
        Decode a dataset element to unicode
        """
        return string.decode("utf-8") if isinstance(string, bytes) else string

    def __get_regref(self, ref):
        obj = self._get_ref(ref)
        return obj[ref]

    def resolve(self, manager):
        return self[0 : len(self)]

    def __iter__(self):
        for i in range(len(self)):
            yield self[i]


class AbstractZarrReferenceDataset(DatasetOfReferences):
    """
    Extension of DatasetOfReferences to serve as the base class for resolving Zarr
    references in datasets to either Builders and Containers.
    """

    def __getitem__(self, arg):
        ref = super().__getitem__(arg)
        if isinstance(ref, np.ndarray) and ref.ndim > 0:
            return [self._get_ref(x) for x in ref]
        else:
            # In zarr v3, scalar indexing may return a 0-d array; extract the item
            if isinstance(ref, np.ndarray) and ref.ndim == 0:
                ref = ref.item()
            return self._get_ref(ref)

    @property
    def dtype(self):
        return "object"


class ContainerZarrTableDataset(ContainerResolverMixin, AbstractZarrTableDataset):
    """
    A reference-resolving dataset for resolving references inside tables
    (i.e. compound dtypes) that returns resolved references as Containers
    """

    @classmethod
    def get_inverse_class(cls):
        return BuilderZarrTableDataset


class BuilderZarrTableDataset(BuilderResolverMixin, AbstractZarrTableDataset):
    """
    A reference-resolving dataset for resolving references inside tables
    (i.e. compound dtypes) that returns resolved references as Builders
    """

    @classmethod
    def get_inverse_class(cls):
        return ContainerZarrTableDataset


class ContainerZarrReferenceDataset(ContainerResolverMixin, AbstractZarrReferenceDataset):
    """
    A reference-resolving dataset for resolving object references that returns
    resolved references as Containers
    """

    @classmethod
    def get_inverse_class(cls):
        return BuilderZarrReferenceDataset


class BuilderZarrReferenceDataset(BuilderResolverMixin, AbstractZarrReferenceDataset):
    """
    A reference-resolving dataset for resolving object references that returns
    resolved references as Builders
    """

    @classmethod
    def get_inverse_class(cls):
        return ContainerZarrReferenceDataset
