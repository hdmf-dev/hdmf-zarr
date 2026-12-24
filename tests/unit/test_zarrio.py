"""
Module for testing different Zarr storage backends

This module uses the tests defined in base_tests_zarrio.py and runs them for
the different storage backends supported by ZarrIO. Specifically, the
BaseTestZarrWriter, BaseTestZarrWriteUnit, and BaseTestExportZarrToZarr classes
are used as base classes and the setUp and tearDown methods are customized
to use different backends. I.e, any tests that are being added to those
classes will then be run here with all different backends so that we don't
need to implement the tests separately for the different backends.
"""

from unittest import TestCase
from unittest.mock import patch
from tests.unit.base_tests_zarrio import (
    BaseTestZarrWriter,
    ZarrStoreTestCase,
    BaseTestZarrWriteUnit,
    BaseTestExportZarrToZarr,
)
from zarr.storage import LocalStore
from tests.unit.helpers.utils import Baz, BazData, BazBucket, get_baz_buildmanager, get_foo_buildmanager
from tests.unit.helpers.utils import Foo, FooBucket, FooFile

import zarr
import numpy as np
from hdmf_zarr.backend import ZarrIO, ROOT_NAME, _resolve_remote_source
from hdmf_zarr.utils import HDMFZarrArray, get_store_path
from .helpers.utils import BuildDatasetShapeMixin, BarData, BarDataHolder
from hdmf.spec import DatasetSpec
from hdmf.build import GroupBuilder, DatasetBuilder, ReferenceBuilder
from hdmf.backends.hdf5.h5tools import HDF5IO
import os
import shutil
import sys
import tempfile
import warnings
import pathlib


######################################################
#  Default storage backend using just a string path
######################################################
class TestZarrWriterDefaultStore(BaseTestZarrWriter):
    """
    Test writing of builder with Zarr using the default store.

    All settings are already defined in the BaseTestZarrWriter class so we here only
    need to instantiate the class to run the tests.
    """

    pass


class TestZarrWriteUnitDefaultStore(BaseTestZarrWriteUnit):
    """
    Unit test for individual write functions using the default store.

    All settings are already defined in the BaseTestZarrWriter class so we here only
    need to instantiate the class to run the tests.
    """

    pass


class TestExportZarrToZarrDefaultStore(BaseTestExportZarrToZarr):
    """
    Test exporting Zarr to Zarr using the default store.

    All settings are already defined in the BaseTestZarrWriter class so we here only
    need to instantiate the class to run the tests.
    """

    pass


#####################################################################
#  Default storage backend using just a string path to a subdirectory
#####################################################################
class TestZarrWriterSubdirectory(BaseTestZarrWriter):
    """Test writing of builder with Zarr using a custom DirectoryStore"""

    def setUp(self):
        os.makedirs("test_dir")
        self.store_path = "test_dir/test_io.zarr"
        self.manager = get_foo_buildmanager()

    def tearDown(self):
        if os.path.exists("test_dir"):
            shutil.rmtree("test_dir")


class TestZarrWriteUnitSubdirectory(BaseTestZarrWriteUnit):
    """Unit test for individual write functions using a custom DirectoryStore"""

    def setUp(self):
        os.makedirs("test_dir")
        self.store_path = "test_dir/test_io.zarr"
        self.manager = get_foo_buildmanager()

    def tearDown(self):
        if os.path.exists("test_dir"):
            shutil.rmtree("test_dir")


class TestExportZarrToZarrSubdirectory(BaseTestExportZarrToZarr):
    """Test exporting Zarr to Zarr using DirectoryStore"""

    def setUp(self):
        os.makedirs("test_dir")
        self.store_path = [os.path.join("test_dir", f"file{i}.zarr") for i in range(3)]
        self.manager = get_foo_buildmanager()

    def tearDown(self):
        if os.path.exists("test_dir"):
            shutil.rmtree("test_dir")


#########################################
#  LocalStore tests
#########################################
class TestZarrWriterLocalStore(BaseTestZarrWriter):
    """Test writing of builder with Zarr using a LocalStore"""

    def setUp(self):
        super().setUp()
        self.store = LocalStore(self.store_path)


class TestZarrWriteUnitLocalStore(BaseTestZarrWriteUnit):
    """Unit test for individual write functions using a LocalStore"""

    def setUp(self):
        self.store_path = "test_io.zarr"
        self.store = LocalStore(self.store_path)


class TestExportZarrToZarrLocalStore(BaseTestExportZarrToZarr):
    """Test exporting Zarr to Zarr using LocalStore"""

    def setUp(self):
        super().setUp()
        self.store = [LocalStore(p) for p in self.store_path]


#########################################
#  Pathlib Tests
#########################################
class TestPathlib(BaseTestZarrWriter):
    """Test writing of builder with Zarr using a custom DirectoryStore"""

    def setUp(self):
        super().setUp()
        self.store = pathlib.Path(self.store_path)


#########################################
#  Consolidate Metadata tests
#########################################
class TestConsolidateMetadata(ZarrStoreTestCase):
    """
    Tests for consolidated metadata and corresponding helper methods.
    """

    def test_get_store_path_shallow(self):
        self.create_zarr(consolidate_metadata=False)
        store = LocalStore(self.store_path)
        path = get_store_path(store)
        # a LocalStore resolves to an absolute filesystem path
        self.assertEqual(path, str(pathlib.Path(self.store_path).resolve()))

    def test_get_store_path_deep(self):
        self.create_zarr()
        zarr_obj = zarr.open_consolidated(self.store_path, mode="r")
        store = zarr_obj.store
        path = get_store_path(store)
        self.assertEqual(path, str(pathlib.Path(self.store_path).resolve()))

    def test_force_open_without_consolidated(self):
        """Test that read-mode -r forces a regular read with mode r"""
        self.create_zarr(consolidate_metadata=True)
        # Confirm that opening the file 'r' mode works
        with ZarrIO(self.store_path, mode="r") as read_io:
            read_io.open()
            self.assertIsNotNone(read_io._file)
        # Confirm that opening the file IN 'r-' mode also works
        with ZarrIO(self.store_path, mode="r-") as read_io:
            read_io.open()
            self.assertIsNotNone(read_io._file)

    def test_force_open_without_consolidated_fails(self):
        """
        Test that we indeed can't use '_open_file_consolidated' function in r- read mode, which
        is used to force read without consolidated metadata.
        """
        self.create_zarr(consolidate_metadata=True)
        with ZarrIO(self.store_path, mode="r") as read_io:
            # Check that using 'r-' fails
            msg = "Mode r- not allowed for reading with consolidated metadata"
            with self.assertRaisesWith(ValueError, msg):
                read_io._open_file_consolidated(store=self.store_path, mode="r-")
            # Check that using 'r' does not fail
            try:
                read_io._open_file_consolidated(store=self.store_path, mode="r")
            except ValueError as e:
                self.fail("ZarrIO._open_file_consolidated raised an unexpected ValueError: {}".format(e))

    def test_is_remote_local_with_consolidated(self):
        """Test that is_remote() returns False for local stores with consolidated metadata."""
        self.create_zarr(consolidate_metadata=True)
        with ZarrIO(self.store_path, mode="r") as read_io:
            read_io.open()
            self.assertFalse(read_io.is_remote())

    def test_is_remote_local_without_consolidated(self):
        """Test that is_remote() returns False for local stores without consolidated metadata."""
        self.create_zarr()
        with ZarrIO(self.store_path, mode="r-") as read_io:
            read_io.open()
            self.assertFalse(read_io.is_remote())


class TestResolveRef(ZarrStoreTestCase):
    """
    Tests for ``ZarrIO.resolve_ref``, focusing on the ``source == "."`` self-reference
    short-circuit that reuses the already-open file instead of re-opening the store.
    """

    def test_resolve_self_reference_to_object(self):
        """A self-reference to an object returns that object and its name."""
        self.create_zarr()
        with ZarrIO(self.store_path, mode="r") as read_io:
            read_io.open()
            target_name, target_obj = read_io.resolve_ref({"source": ".", "path": "/dataset_1"})
            self.assertEqual(target_name, "dataset_1")
            self.assertEqual(target_obj.name, "/dataset_1")
            np.testing.assert_array_equal(target_obj[:], read_io._file["/dataset_1"][:])

    def test_resolve_self_reference_to_root(self):
        """A self-reference with no path returns the root group named ROOT_NAME."""
        self.create_zarr()
        with ZarrIO(self.store_path, mode="r") as read_io:
            read_io.open()
            target_name, target_obj = read_io.resolve_ref({"source": ".", "path": None})
            self.assertEqual(target_name, ROOT_NAME)
            self.assertIs(target_obj, read_io._file)

    def test_resolve_self_reference_bad_path(self):
        """A self-reference to a nonexistent path raises a descriptive ValueError."""
        self.create_zarr()
        with ZarrIO(self.store_path, mode="r") as read_io:
            read_io.open()
            with self.assertRaisesRegex(ValueError, "Found bad link to object /does_not_exist"):
                read_io.resolve_ref({"source": ".", "path": "/does_not_exist"})


class TestResolveRemoteSource(TestCase):
    """Tests for ``_resolve_remote_source``, which resolves link sources on remote stores (#411)."""

    def test_sibling_store(self):
        self.assertEqual(
            _resolve_remote_source("http://127.0.0.1:8767/b.nwb.zarr/", "../a.nwb.zarr"),
            "http://127.0.0.1:8767/a.nwb.zarr",
        )
        self.assertEqual(
            _resolve_remote_source("s3://bucket/dir/b.nwb.zarr", "../a.nwb.zarr"), "s3://bucket/dir/a.nwb.zarr"
        )

    def test_same_store(self):
        self.assertEqual(_resolve_remote_source("s3://bucket/b.zarr/", "."), "s3://bucket/b.zarr")
        self.assertEqual(_resolve_remote_source("s3://bucket/b.zarr", "./sub"), "s3://bucket/b.zarr/sub")

    def test_query_string_reattached(self):
        self.assertEqual(
            _resolve_remote_source("https://host/b.zarr?sig=abc", "../a.zarr"), "https://host/a.zarr?sig=abc"
        )

    def test_rejects_absolute_source(self):
        for source in ("s3://other-bucket/a.zarr", "https://evil.example/a.zarr", "/etc/passwd"):
            with self.assertRaisesRegex(ValueError, "must be a relative path"):
                _resolve_remote_source("s3://bucket/b.zarr", source)

    def test_rejects_leaving_bucket_or_host(self):
        for source in ("../../other-bucket/a.zarr", "../../../a.zarr"):
            with self.assertRaisesRegex(ValueError, "may not leave 'bucket'"):
                _resolve_remote_source("s3://bucket/b.zarr", source)
        with self.assertRaisesRegex(ValueError, "may not leave 'host'"):
            _resolve_remote_source("https://host/b.zarr", "../../evil.example/a.zarr")


class TestOverwriteExistingFile(ZarrStoreTestCase):
    def test_force_overwrite_when_file_exists(self):
        """
        Test that we can overwrite a file when opening with `w` mode even if there is
        an existing file. Zarr can write into a directory but not a file.
        """
        # create a dummy text file
        with open(self.store_path, "w") as file:
            file.write("Just a test file used in  TestOverwriteExistingFile")
        # try to create a Zarr file at the same location (i.e., self.store) as the
        # test text file to force overwriting the existing file.
        self.create_zarr(force_overwrite=True, mode="w")

    def test_force_overwrite_when_dir_exists(self):
        """
        Test that we can overwrite a directory when opening with `w` mode even if there is
        an existing directory.
        """
        # create a Zarr file
        self.create_zarr()
        # try to overwrite the existing Zarr file
        self.create_zarr(force_overwrite=True, mode="w")


class TestDimensionLabels(BuildDatasetShapeMixin):
    """
    This is to test setting the dimension_labels as a zarr attribute '_ARRAY_DIMENSIONS'.
    """

    def tearDown(self):
        shutil.rmtree(self.store)

    def get_base_shape_dims(self):
        return [None, None], ["a", "b"]

    def get_dataset_inc_spec(self):
        dataset_inc_spec = DatasetSpec(
            doc="A BarData",
            data_type_inc="BarData",
            quantity="*",
        )
        return dataset_inc_spec

    def test_build(self):
        bar_data_inst = BarData(name="my_bar", data=[[1, 2, 3], [4, 5, 6]], attr1="a string")
        bar_data_holder_inst = BarDataHolder(
            name="my_bar_holder",
            bar_datas=[bar_data_inst],
        )

        with ZarrIO(self.store, manager=self.manager, mode="w") as io:
            io.write(bar_data_holder_inst)

        with ZarrIO(self.store, manager=self.manager, mode="r") as io:
            file = io.read()
            self.assertEqual(file.bar_datas[0].data.attrs["_ARRAY_DIMENSIONS"], ["a", "b"])


class TestDatasetOfReferences(TestCase):
    def setUp(self):
        self.store_path = "test_io.zarr"

    def tearDown(self):
        """
        Remove all files and folders defined by self.store_path
        """
        paths = self.store_path if isinstance(self.store_path, list) else [self.store_path]
        for path in paths:
            if os.path.exists(path):
                if os.path.isdir(path):
                    shutil.rmtree(path)
                elif os.path.isfile(path):
                    os.remove(path)
                else:
                    warnings.warn("Could not remove: %s" % path)

    def test_append_references(self):
        # Setup a file container with references
        num_bazs = 10
        bazs = []  # set up dataset of references
        for i in range(num_bazs):
            bazs.append(Baz(name="baz%d" % i))
        baz_data = BazData(name="baz_data", data=bazs)
        container = BazBucket(bazs=bazs, baz_data=baz_data)
        manager = get_baz_buildmanager()

        with ZarrIO(self.store_path, manager=manager, mode="w") as writer:
            writer.write(container=container)

        with ZarrIO(self.store_path, manager=manager, mode="a") as append_io:
            read_container = append_io.read()
            new_baz = Baz(name="new")
            read_container.add_baz(new_baz)

            DoR = read_container.baz_data.data
            DoR.append(new_baz)

            append_io.write(read_container)

        with ZarrIO(self.store_path, manager=manager, mode="r") as append_io:
            read_container = append_io.read()
            self.assertEqual(len(read_container.baz_data.data), 11)
            self.assertIs(read_container.baz_data.data[10], read_container.bazs["new"])


class TestGenerateDatasetHtml(TestCase):
    """Test the generate_dataset_html static method"""

    def test_generate_dataset_html_basic(self):
        """Test basic HTML generation for a Zarr array"""
        from zarr.codecs import BloscCodec

        # Create a test zarr array
        store = zarr.storage.MemoryStore()
        z = zarr.create_array(store, shape=(100, 100), chunks=(10, 10), dtype="f4", compressors=[BloscCodec()])
        z[:] = np.random.random((100, 100))

        # Generate HTML representation
        html = ZarrIO.generate_dataset_html(z)

        # Verify that HTML is generated and contains expected content
        self.assertIsInstance(html, str)
        self.assertIn("Zarr Array", html)
        self.assertIn("Float32", html)
        self.assertIn("table", html)  # Should contain HTML table

    def test_generate_dataset_html_with_compression(self):
        """Test HTML generation includes compression information"""
        from zarr.codecs import BloscCodec

        # Create a zarr array with specific compression
        store = zarr.storage.MemoryStore()
        z = zarr.create_array(
            store, shape=(50, 50), chunks=(25, 25), dtype="i4", compressors=[BloscCodec(cname="zstd", clevel=9)]
        )
        z[:] = np.arange(2500).reshape(50, 50)

        # Generate HTML representation
        html = ZarrIO.generate_dataset_html(z)

        # Verify compression info is included
        self.assertIn("Int32", html)

    def test_generate_dataset_html_no_compression(self):
        """Test HTML generation for uncompressed array"""
        # Create an uncompressed zarr array
        store = zarr.storage.MemoryStore()
        z = zarr.create_array(store, shape=(10, 10), chunks=(5, 5), dtype="f8", compressors=None)
        z[:] = np.random.random((10, 10))

        # Generate HTML representation
        html = ZarrIO.generate_dataset_html(z)

        # Verify basic info is present
        self.assertIn("Zarr Array", html)
        self.assertIn("Float64", html)
        self.assertIn("(10, 10)", html)

    def test_generate_dataset_html_non_zarr_object(self):
        """Test that passing a non-Zarr object returns an empty info dict in HTML"""
        non_zarr_array = np.float64(5)  # Just a float, not a Zarr array
        html = ZarrIO.generate_dataset_html(non_zarr_array)

        # Verify that HTML is generated and contains expected content
        self.assertIsInstance(html, str)
        self.assertIn("Array Read from ZarrIO (not a Zarr Array)", html)


class TestStringDatasetRead(TestCase):
    """
    StringDType (zarr v3 variable-length string) datasets remain lazy on read. Their
    HDMF-compatible wrapper exposes object dtype and decodes accessed arrays to native
    Python strings so HDMF can infer ``utf8`` and export them correctly.
    """

    def setUp(self):
        self.paths = []

    def tearDown(self):
        for path in self.paths:
            if os.path.isdir(path):
                shutil.rmtree(path)

    def _roundtrip(self, data):
        from hdmf.common import DynamicTable, VectorData, get_manager

        path = f"test_stringdata_{len(self.paths)}.zarr"
        self.paths.append(path)
        col = VectorData(name="text", description="d", data=data)
        table = DynamicTable(name="tbl", description="d", columns=[col])
        with ZarrIO(path, manager=get_manager(), mode="w") as io:
            io.write(table)
        read_io = ZarrIO(path, manager=get_manager(), mode="r")
        self.addCleanup(read_io.close)
        return read_io.read()["text"].data

    def test_1d_is_lazily_decoded_to_object_str(self):
        data = self._roundtrip(["alpha", "beta", "gamma"])
        self.assertIsInstance(data, HDMFZarrArray)
        self.assertEqual(data.dtype, np.dtype(object))
        self.assertEqual(data.shape, (3,))
        self.assertIsInstance(data[0], str)
        self.assertEqual(list(data[:]), ["alpha", "beta", "gamma"])
        self.assertEqual(np.asarray(data).dtype, np.dtype(object))

    def test_2d_supports_multidimensional_indexing(self):
        """A 2-D string dataset must support data[i, j] indexing (regression: list(...) did not)."""
        data = self._roundtrip([["a", "b"], ["c", "d"]])
        self.assertEqual(data.shape, (2, 2))
        self.assertEqual(data[1, 1], "d")
        self.assertEqual(data[0, 1], "b")


class TestHDMFZarrArray(TestCase):
    """Unit tests for the Zarr array compatibility wrapper."""

    @staticmethod
    def _make_array(shape, values, dtype):
        array = zarr.create_array(
            zarr.storage.MemoryStore(),
            shape=shape,
            dtype=dtype,
        )
        array[:] = np.array(values, dtype=dtype)
        array.__class__ = HDMFZarrArray
        return array

    def _make_string_array(self, shape, values):
        return self._make_array(shape, values, np.dtypes.StringDType())

    def test_numeric_array_preserves_zarr_array_behavior(self):
        array = self._make_array((2, 2), [[1, 2], [3, 4]], dtype="i4")

        self.assertEqual(array.dtype, np.dtype("i4"))
        self.assertEqual(array.shape[0], 2)
        np.testing.assert_array_equal(list(array), [[1, 2], [3, 4]])
        np.testing.assert_array_equal(np.asarray(array), [[1, 2], [3, 4]])

    def test_zero_dimensional_result_is_unwrapped(self):
        array = self._make_array((2,), [1, 2], dtype="i4")

        self.assertEqual(array[0], 1)
        self.assertNotIsInstance(array[0], np.ndarray)

    def test_string_array_is_not_materialized_when_wrapped(self):
        """Applying the wrapper must not access a string array's data."""
        array = zarr.create_array(
            zarr.storage.MemoryStore(),
            shape=(3,),
            dtype=np.dtypes.StringDType(),
        )
        array[:] = np.array(["alpha", "beta", "gamma"], dtype=np.dtypes.StringDType())
        original_getitem = zarr.Array.__getitem__
        reads = []

        def record_read(zarr_array, key):
            reads.append(key)
            return original_getitem(zarr_array, key)

        with patch.object(zarr.Array, "__getitem__", record_read):
            array.__class__ = HDMFZarrArray
            self.assertEqual(reads, [])
            self.assertEqual(array[0], "alpha")
            self.assertEqual(reads, [0])

    def test_string_array_decodes_lazily_and_preserves_dimensions(self):
        array = self._make_string_array((2, 2), [["a", "b"], ["c", "d"]])

        self.assertEqual(array.dtype, np.dtype(object))
        self.assertEqual(array.shape, (2, 2))
        self.assertEqual(array[1, 1], "d")
        self.assertEqual(array[:].dtype, np.dtype(object))
        self.assertEqual(array[:].shape, (2, 2))
        self.assertEqual(np.asarray(array).dtype, np.dtype(object))
        self.assertEqual(np.asarray(array).shape, (2, 2))

    def test_string_array_rejects_copy_false_array_conversion(self):
        array = self._make_string_array((2,), ["a", "b"])

        with self.assertRaisesRegex(ValueError, "`copy=False` is not supported"):
            np.asarray(array, copy=False)


class TestPathNormalization(TestCase):
    """Local paths are made absolute, but protocol URLs must be left untouched."""

    def _init_path(self, path, storage_options=None):
        """Construct a ZarrIO with open() stubbed out and return the normalized path."""
        with patch.object(ZarrIO, "open", lambda self: None):
            io = ZarrIO(path, mode="r", storage_options=storage_options)
        return io.path

    def test_local_paths_made_absolute(self):
        for path in ["relative/local.zarr", "./x.zarr", "/abs/local.zarr"]:
            self.assertEqual(self._init_path(path), os.path.abspath(path))

    def test_protocol_urls_unchanged(self):
        """Non-s3 fsspec protocols must not be rewritten into a local absolute path."""
        for path in [
            "s3://bucket/f.zarr",
            "gcs://bucket/f.zarr",
            "gs://bucket/f.zarr",
            "abfs://container/f.zarr",
            "az://container/f.zarr",
            "http://host/f.zarr",
            "https://host/f.zarr",
            "simplecache::s3://bucket/f.zarr",
        ]:
            self.assertEqual(
                self._init_path(path, storage_options={"anon": True}),
                path,
                f"protocol URL {path!r} was corrupted",
            )


class TestRemoteStoreWithoutFsspec(TestCase):
    """Opening a remote store without fsspec installed raises an ImportError that says how to install it."""

    def test_open_remote_url_without_fsspec(self):
        for storage_options in (None, {"anon": True}):
            with self.subTest(storage_options=storage_options), patch.dict(sys.modules, {"fsspec": None}):
                with self.assertRaisesRegex(ImportError, r"pip install hdmf-zarr\[full\]"):
                    ZarrIO("https://host/f.zarr", mode="r", storage_options=storage_options)


class TestCopyArray(TestCase):
    """Tests for ZarrIO._copy_array, used when copying arrays during export."""

    @staticmethod
    def _dest_group():
        return zarr.open_group(zarr.storage.MemoryStore(), mode="w")

    def test_copy_multichunk_numeric(self):
        """Data spanning multiple chunks is copied correctly (chunk-wise)."""
        source = zarr.create_array(zarr.storage.MemoryStore(), shape=(5, 4), chunks=(2, 3), dtype="i4")
        source[:] = np.arange(20).reshape(5, 4)
        source.attrs["zarr_dtype"] = "int32"
        dest = ZarrIO._copy_array(source, self._dest_group(), "x")
        np.testing.assert_array_equal(dest[:], source[:])
        self.assertEqual(dest.chunks, source.chunks)
        self.assertEqual(dest.attrs["zarr_dtype"], "int32")

    def test_copy_object_becomes_stringdtype(self):
        source = zarr.create_array(zarr.storage.MemoryStore(), shape=(3,), chunks=(2,), dtype=np.dtypes.StringDType())
        source[:] = np.array(["aa", "bb", "cc"], dtype=np.dtypes.StringDType())
        dest = ZarrIO._copy_array(source, self._dest_group(), "y")
        self.assertEqual(list(dest[:]), ["aa", "bb", "cc"])

    def test_copy_scalar(self):
        source = zarr.create_array(zarr.storage.MemoryStore(), shape=(), dtype="f8")
        source[...] = 3.14
        dest = ZarrIO._copy_array(source, self._dest_group(), "z")
        self.assertEqual(dest[()], 3.14)
        self.assertEqual(dest.shape, ())


class TestCompoundStringWidthCheck(ZarrStoreTestCase):
    """
    Writing into an existing compound dataset whose fixed-length string fields are narrower than the
    data raises instead of letting numpy truncate the values silently.
    """

    def _write_text_compound(self, name, mode):
        spec = [{"name": "id", "dtype": "int"}, {"name": "name", "dtype": "text"}]
        builder = GroupBuilder(ROOT_NAME, datasets={"tbl": DatasetBuilder("tbl", [(0, name), (1, "b")], dtype=spec)})
        with ZarrIO(self.store_path, mode=mode) as io:
            io.write_builder(builder)

    def test_text_field_wider_than_existing_raises(self):
        self._write_text_compound("a", mode="w")
        with self.assertRaisesRegex(ValueError, "compound dataset 'tbl': a value in field 'name' needs 600 characters"):
            self._write_text_compound("x" * 600, mode="a")

    def test_text_field_that_fits_is_written(self):
        self._write_text_compound("a", mode="w")
        self._write_text_compound("x" * 100, mode="a")
        written = zarr.open(os.path.join(self.store_path, "tbl"), mode="r")
        self.assertEqual(len(str(written[:]["name"][0])), 100)

    def _write_reference_compound(self, name, mode):
        dataset_1 = DatasetBuilder("dataset_1", np.arange(10))
        spec = [
            {"name": "id", "dtype": "int"},
            {"name": "name", "dtype": str},
            {"name": "reference", "dtype": "object"},
        ]
        rows = [(0, name, ReferenceBuilder(dataset_1))]
        builder = GroupBuilder(
            ROOT_NAME,
            datasets={"dataset_1": dataset_1, "ref_dataset": DatasetBuilder("ref_dataset", rows, dtype=spec)},
        )
        with ZarrIO(self.store_path, mode=mode) as io:
            io.write_builder(builder)

    def test_reference_compound_field_wider_than_existing_raises(self):
        self._write_reference_compound("a", mode="w")
        expected = "compound dataset 'ref_dataset': a value in field 'name' needs 600 characters"
        with self.assertRaisesRegex(ValueError, expected):
            self._write_reference_compound("x" * 600, mode="a")


class TestResolveCompoundDtype(ZarrStoreTestCase):
    """
    Tests for resolving spec dtypes, in particular the fields of a compound dtype.

    A field dtype that the lookup table does not know resolves to None, which numpy reads
    as "unspecified" and turns into float64. Unlike a plain dataset, a compound dtype
    cannot fall back to inferring the type from the data, because the None is consumed
    while the compound dtype is being built.
    """

    def test_resolve_integer_aliases(self):
        """The spec aliases 'uint' and 'short' resolve to the same types HDF5IO uses."""
        self.assertIs(ZarrIO.__resolve_dtype_helper__("uint"), np.uint32)
        self.assertIs(ZarrIO.__resolve_dtype_helper__("short"), np.int16)

    def test_resolve_compound_dtype_keeps_unsigned_field(self):
        """A compound field declared 'uint' resolves to uint32 rather than float64."""
        spec = [{"name": "idx", "dtype": "uint"}, {"name": "name", "dtype": "text"}]
        resolved = ZarrIO.__resolve_dtype_helper__(spec)
        self.assertEqual(resolved["idx"], np.dtype(np.uint32))

    def test_resolve_compound_dtype_matches_hdf5(self):
        """The integer fields of a compound dtype resolve the same way on both backends."""
        spec = [{"name": "idx", "dtype": "uint"}, {"name": "count", "dtype": "short"}]
        zarr_dtype = ZarrIO.__resolve_dtype_helper__(spec)
        hdf5_dtype = HDF5IO.__resolve_dtype_helper__(spec)
        for field in ("idx", "count"):
            self.assertEqual(zarr_dtype[field], hdf5_dtype[field])

    def test_resolve_unknown_compound_field_raises(self):
        """An unresolvable field dtype raises instead of silently becoming float64."""
        spec = [{"name": "idx", "dtype": "not_a_dtype"}]
        with self.assertRaisesWith(ValueError, "Can't resolve dtype 'not_a_dtype' for compound field 'idx'"):
            ZarrIO.__resolve_dtype_helper__(spec)

    def test_resolve_unknown_scalar_dtype_still_falls_back(self):
        """A plain dataset still infers its dtype from the data when the spec is unknown."""
        data = np.array([1, 2, 3], dtype=np.uint32)
        self.assertIs(ZarrIO.__resolve_dtype__("not_a_dtype", data), np.uint32)

    def test_write_compound_dtype_preserves_unsigned_field(self):
        """An unsigned field of a written compound dataset keeps its type on disk."""
        spec = [{"name": "idx", "dtype": "uint"}, {"name": "value", "dtype": "float"}]
        builder = GroupBuilder(
            ROOT_NAME,
            datasets={"tbl": DatasetBuilder("tbl", [(0, 1.5), (1, 2.5)], dtype=spec)},
        )
        with ZarrIO(self.store_path, mode="w") as io:
            io.write_builder(builder)

        written = zarr.open(os.path.join(self.store_path, "tbl"), mode="r")
        self.assertEqual(written.dtype["idx"], np.dtype(np.uint32))
        self.assertEqual(written[:]["idx"].tolist(), [0, 1])


class TestScalarDataset(ZarrStoreTestCase):
    """Scalar datasets are stored as zero-dimensional arrays and read back as scalars."""

    def _roundtrip(self, datasets):
        with ZarrIO(self.store_path, mode="w") as io:
            io.write_builder(GroupBuilder(ROOT_NAME, datasets=datasets))
        return zarr.open_group(self.store_path, mode="r"), ZarrIO(self.store_path, mode="r")

    def test_numeric_and_string(self):
        group, io = self._roundtrip(
            {"num": DatasetBuilder("num", 5), "txt": DatasetBuilder("txt", "hi")},
        )
        with io:
            read = io.read_builder()
            for name, expected in (("num", 5), ("txt", "hi")):
                self.assertEqual(group[name].shape, ())
                self.assertNotIsInstance(read[name].data, (np.ndarray, zarr.Array))
                self.assertEqual(read[name].data, expected)

    def test_reference(self):
        target = DatasetBuilder("target", np.arange(3))
        group, io = self._roundtrip(
            {"target": target, "ref": DatasetBuilder("ref", ReferenceBuilder(target), dtype="object")},
        )
        with io:
            read = io.read_builder()
            self.assertEqual(group["ref"].shape, ())
            self.assertIsInstance(read["ref"].data, ReferenceBuilder)
            self.assertIs(read["ref"].data.builder, read["target"])

    def test_compound(self):
        """A compound scalar with a string field is sized to fit the value (issue #277)."""
        dtype = [{"name": "x", "dtype": "float32"}, {"name": "label", "dtype": "text"}]
        value = np.array((1.5, "a" * 600), dtype=[("x", "<f4"), ("label", object)])
        group, io = self._roundtrip({"pos": DatasetBuilder("pos", value, dtype=dtype)})
        with io:
            data = io.read_builder()["pos"].data
            self.assertEqual(group["pos"].shape, ())
            self.assertEqual(data.shape, ())
            self.assertEqual(data["x"], 1.5)
            self.assertEqual(data["label"], "a" * 600)

    def test_compound_with_reference_field_write(self):
        """Writing a compound scalar with a reference field reports that it is unsupported."""
        target = DatasetBuilder("target", np.arange(3))
        dtype = [{"name": "idx", "dtype": "int32"}, {"name": "ref", "dtype": "object"}]
        value = np.array((1, ReferenceBuilder(target)), dtype=[("idx", "<i4"), ("ref", object)])
        builder = GroupBuilder(
            ROOT_NAME,
            datasets={"target": target, "cs": DatasetBuilder("cs", value, dtype=dtype)},
        )
        with ZarrIO(self.store_path, mode="w") as io:
            with self.assertRaisesWith(
                NotImplementedError,
                "Zero-dimensional compound dataset with a reference field is not supported: cs",
            ):
                io.write_builder(builder)

    def test_compound_with_reference_field_read(self):
        """Reading a compound scalar with a reference field reports that it is unsupported."""
        group = zarr.open_group(self.store_path, mode="w")
        group.attrs["zarr_dtype"] = "group"
        dtype = np.dtype([("idx", "<i4"), ("ref", "U32")])
        array = group.create_array("cs", shape=(), dtype=dtype)
        array[()] = np.array((7, "/target"), dtype=dtype)
        array.attrs["_DTYPE"] = [
            {"name": "idx", "dtype": "int32"},
            {"name": "ref", "dtype": "object_reference"},
        ]
        array.attrs["_REFERENCE_FIELDS"] = ["ref"]
        with ZarrIO(self.store_path, mode="r") as io:
            with self.assertRaises(NotImplementedError):
                io.read_builder()


#########################################
#  Export through a symlinked path
#########################################
class TestExportThroughSymlinkedPath(TestCase):
    """
    Test exporting a file whose path contains a symlinked component.

    The export source is compared against the path a LocalStore reports, which is
    symlink-resolved, so both sides must be resolved for datasets to be recognized as
    belonging to the file being exported.
    """

    def setUp(self):
        self.real_dir = os.path.realpath(tempfile.mkdtemp())
        self.link_dir = tempfile.mktemp()
        os.symlink(self.real_dir, self.link_dir)
        self.source_path = os.path.join(self.link_dir, "source.zarr")
        self.export_path = os.path.join(self.link_dir, "export.zarr")

    def tearDown(self):
        if os.path.islink(self.link_dir):
            os.unlink(self.link_dir)
        shutil.rmtree(self.real_dir, ignore_errors=True)

    def test_export_through_symlinked_path_copies_data(self):
        builder = GroupBuilder("root", attributes={"namespace": "test"})
        builder.set_dataset(DatasetBuilder("my_data", np.arange(5), attributes={}))
        with ZarrIO(self.source_path, mode="w") as io:
            io.write_builder(builder)

        with ZarrIO(self.source_path, mode="r") as read_io:
            with ZarrIO(self.export_path, mode="w") as export_io:
                export_io.export(src_io=read_io)

        exported = zarr.open_group(self.export_path, mode="r")
        self.assertIn("my_data", [name for name, _ in exported.members()])
        self.assertIsNone(exported.attrs.get("_LINKS"))

        # the exported file holds its own chunks, so it outlives the source
        shutil.rmtree(os.path.join(self.real_dir, "source.zarr"))
        with ZarrIO(self.export_path, mode="r") as io:
            read_builder = io.read_builder()
            self.assertListEqual(list(read_builder["my_data"].data[:]), [0, 1, 2, 3, 4])


#########################################
#  Links after moving the files
#########################################
class TestLinksAfterMove(TestCase):
    """
    Test that links and references still work after the files are moved together.

    The files are written with paths relative to one working directory. After the move, they are
    read with absolute and relative paths from different working directories.
    """

    def setUp(self):
        self.temp_dir = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.temp_dir, ignore_errors=True)
        # change back to the original directory before the current one is removed
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.temp_dir)

        # file 1 contains a link and a reference to its own objects
        foo1 = Foo("foo1", [1, 2, 3, 4, 5], "I am foo1", 17, 3.14)
        file1 = FooFile(buckets=[FooBucket("bucket1", [foo1])], foofile_data=foo1.my_data, foo_ref_attr=foo1)
        source_path = os.path.join("source", "file1.zarr")
        with ZarrIO(source_path, manager=get_foo_buildmanager(), mode="w") as io:
            io.write(file1)

        # file 2, in a subdirectory, contains links to a group and a dataset in file 1
        manager = get_foo_buildmanager()
        with ZarrIO(source_path, manager=manager, mode="r") as read_io:
            read_foo1 = read_io.read().buckets["bucket1"].foos["foo1"]
            file2 = FooFile(foo_link=read_foo1, foofile_data=read_foo1.my_data)
            with ZarrIO(os.path.join("source", "sub", "file2.zarr"), manager=manager, mode="w") as write_io:
                write_io.write(file2)

        self.moved_dir = os.path.join(self.temp_dir, "target", "moved")
        shutil.move("source", self.moved_dir)

    def check_links(self, moved_dir):
        """Read both files from the given path to the moved directory."""
        file1_path = os.path.join(self.moved_dir, "file1.zarr")

        with ZarrIO(os.path.join(moved_dir, "file1.zarr"), manager=get_foo_buildmanager(), mode="r") as io:
            file1 = io.read()
            self.assertIs(file1.foo_ref_attr, file1.buckets["bucket1"].foos["foo1"])
            self.assertListEqual(list(file1.foofile_data[:]), [1, 2, 3, 4, 5])

        with ZarrIO(os.path.join(moved_dir, "sub", "file2.zarr"), manager=get_foo_buildmanager(), mode="r") as io:
            file2 = io.read()
            self.assertEqual(file2.foo_link.container_source, file1_path)
            self.assertListEqual(list(file2.foo_link.my_data[:]), [1, 2, 3, 4, 5])
            self.assertEqual(str(file2.foofile_data.store.root), file1_path)
            self.assertListEqual(list(file2.foofile_data[:]), [1, 2, 3, 4, 5])

    def test_absolute_path(self):
        self.check_links(self.moved_dir)

    def test_relative_path_from_original_directory(self):
        self.check_links(os.path.join("target", "moved"))

    def test_relative_path_from_moved_directory(self):
        os.chdir(self.moved_dir)
        self.check_links(".")

    def test_relative_path_from_other_directory(self):
        os.mkdir("other")
        os.chdir("other")
        self.check_links(os.path.join("..", "target", "moved"))


class TestNonUTF8BytesDataset(TestCase):
    """Bytes that are not valid UTF-8 have no representation in a Zarr v3 text dataset."""

    def setUp(self):
        self.path = tempfile.mkdtemp() + "/nonutf8.zarr"

    def tearDown(self):
        shutil.rmtree(os.path.dirname(self.path), ignore_errors=True)

    def _write(self, dataset):
        builder = GroupBuilder("root", datasets={"d": dataset})
        with ZarrIO(self.path, mode="w") as io:
            io.write_builder(builder)

    def test_list_names_the_dataset(self):
        """The dataset holding the bad value is named, and the message points somewhere."""
        with self.assertRaises(ValueError) as cm:
            self._write(DatasetBuilder("d", [b"\xff\xfe"], dtype="ascii"))
        msg = str(cm.exception)
        self.assertIn("'d'", msg)
        self.assertIn("hdmf-zarr/issues", msg)

    def test_scalar_names_the_dataset(self):
        with self.assertRaises(ValueError) as cm:
            self._write(DatasetBuilder("d", b"\xff\xfe", dtype="ascii"))
        self.assertIn("'d'", str(cm.exception))

    def test_utf8_bytes_are_written_as_text(self):
        """Decodable bytes keep working, so the guard does not reject ordinary ascii data."""
        self._write(DatasetBuilder("d", [b"ok", "été".encode("utf-8")], dtype="ascii"))
        with ZarrIO(self.path, mode="r") as io:
            self.assertListEqual(list(io.read_builder()["d"].data[:]), ["ok", "été"])
