"""Backward compatibility test: read a zarr v2 NWB file with the current (zarr v3) code.

This test reads a NWB zarr file that was generated with hdmf-zarr<0.14 + zarr<3
(see ``helpers/generate_nwb_zarrv2.py``) and validates that key metadata and
data can be read correctly.

The test file (``helpers/nwb_zarrv2_test.nwb.zarr``) and its expected metadata
(``helpers/nwb_zarrv2_expected.json``) are checked into the repository, so the
test runs without any generation step. To regenerate them (e.g. after changing
the generation script), run the script in a temporary venv with zarr v2::

    # Step 1 — regenerate the v2 fixture in a temporary venv
    python -m venv /tmp/zarr_v2_env
    /tmp/zarr_v2_env/bin/pip install "hdmf-zarr<0.14" "zarr>=2.18,<3" pynwb
    /tmp/zarr_v2_env/bin/python tests/unit/helpers/generate_nwb_zarrv2.py \
        --nwb-output-path tests/unit/helpers/nwb_zarrv2_test.nwb.zarr \
        --expectations-output-path tests/unit/helpers/nwb_zarrv2_expected.json

    # Step 2 — run this test with the current code
    pytest tests/unit/test_zarrv2_backward_compat.py -v
"""

import json
import os
import pickle
import shutil
import tempfile
import unittest
import warnings
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import zarr
from zarr.storage import LocalStore

from pynwb import get_manager

from hdmf_zarr import ZarrIO, NWBZarrIO, NWBZarrV2IO, is_zarr_v2_file
from hdmf_zarr.backend_zarrv2 import IncompleteConversionError, UnsafePickleCodecError, ZarrV2IO

# Paths relative to the repo root
_HERE = os.path.dirname(os.path.abspath(__file__))
_HELPERS = os.path.join(_HERE, "helpers")
_V2_FILE = os.path.join(_HELPERS, "nwb_zarrv2_test.nwb.zarr")
_V2_EXPECTATIONS = os.path.join(_HELPERS, "nwb_zarrv2_expected.json")

_HAS_V2_FILE = os.path.exists(_V2_FILE) and os.path.exists(_V2_EXPECTATIONS)


class TestV2ConsolidatedMetadata(unittest.TestCase):
    def test_read_without_consolidated_metadata(self):
        import zarr

        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "stale.zarr")
            root = zarr.open_group(path, mode="w", zarr_format=2)
            root.create_array("original", data=np.arange(3.0))
            zarr.consolidate_metadata(root.store)
            root = zarr.open_group(path, mode="a", use_consolidated=False)
            root.create_array("appended", data=np.arange(3.0) + 100)

            with ZarrV2IO(path, mode="r") as io:
                self.assertCountEqual(io._file.array_keys(), ["original"])

            with ZarrV2IO(path, mode="r-") as io:
                self.assertCountEqual(io._file.array_keys(), ["original", "appended"])
                np.testing.assert_array_equal(io._file["appended"][:], np.arange(3.0) + 100)


class TestZarrV2FileDetection(unittest.TestCase):
    """Tests for local and protocol URL detection of v2 Zarr stores."""

    def test_protocol_urls_use_zarr_open_without_storage_options(self):
        for path in (
            "s3://bucket/file.zarr",
            "gcs://bucket/file.zarr",
            "gs://bucket/file.zarr",
            "abfs://container/file.zarr",
            "az://container/file.zarr",
            "http://host/file.zarr",
            "https://host/file.zarr",
            "simplecache::s3://bucket/file.zarr",
        ):
            with (
                self.subTest(path=path),
                patch(
                    "hdmf_zarr.backend_zarrv2.zarr.open",
                    return_value=SimpleNamespace(metadata=SimpleNamespace(zarr_format=2)),
                ) as open_zarr,
            ):
                self.assertTrue(is_zarr_v2_file(path))
                open_zarr.assert_called_once_with(path, mode="r", storage_options={})


class TestV2ObjectChunkDecoding(unittest.TestCase):
    """Regression tests for raw v2 object-array chunk decoding."""

    @staticmethod
    def _write_chunk(array_path, chunk_index, values, codec):
        chunk_name = ".".join(str(index) for index in chunk_index)
        with open(os.path.join(array_path, chunk_name), "wb") as f:
            f.write(codec.encode(np.array(values, dtype=object)))

    def test_multichunk_2d_vlen_utf8_array(self):
        """Flat vlen-decoded chunks must be reshaped before N-D slice assignment."""
        from numcodecs import VLenUTF8

        chunk_values = {
            (0, 0): ["00", "01", "10", "11"],
            (0, 1): ["02", "padding", "12", "padding"],
            (1, 0): ["20", "21", "padding", "padding"],
            (1, 1): ["22", "padding", "padding", "padding"],
        }
        metadata = {
            "shape": [3, 3],
            "chunks": [2, 2],
            "dtype": "|O",
            "compressor": None,
            "filters": [{"id": "vlen-utf8"}],
            "order": "C",
            "dimension_separator": ".",
        }
        codec = VLenUTF8()

        with tempfile.TemporaryDirectory() as tmpdir:
            array_path = os.path.join(tmpdir, "array")
            os.makedirs(array_path)
            with open(os.path.join(array_path, ".zarray"), "w") as f:
                json.dump(metadata, f)
            for chunk_index, values in chunk_values.items():
                self._write_chunk(array_path, chunk_index, values, codec)

            result = ZarrV2IO._decode_v2_dataset(
                store=LocalStore(tmpdir),
                dataset_key="array",
                zarray_meta=metadata,
            )

        expected = np.array([["00", "01", "02"], ["10", "11", "12"], ["20", "21", "22"]], dtype=object)
        self.assertEqual(result.shape, (3, 3))
        self.assertEqual(result.dtype, np.dtype(object))
        np.testing.assert_array_equal(result, expected)

    def test_compound_dtype_with_an_object_field(self):
        """A compound holding an object field is pickled whole, like a plain object array.

        hdmf-zarr wrote every reference column this way before v3. The dtype comes out of the
        ``.zarray`` JSON as a list of lists, which ``np.dtype`` only takes as tuples, the chunk comes
        back from the codec as an ndarray rather than a buffer to reinterpret, and the fill for the
        missing chunk is stored as base64 of a pickled scalar.
        """
        from numcodecs import Pickle

        from hdmf_zarr.utils import ZarrReference

        dtype = [("idx_start", "<i4"), ("count", "<i4"), ("timeseries", "O")]
        metadata = {
            "shape": [6],
            "chunks": [2],
            "dtype": [["idx_start", "<i4"], ["count", "<i4"], ["timeseries", "|O"]],
            "compressor": None,
            "filters": [{"id": "pickle", "protocol": 5}],
            "fill_value": "gAVLAC4=",  # base64 of a pickled 0, which is what zarr v2 writes here
            "order": "C",
            "dimension_separator": ".",
        }
        codec = Pickle(protocol=5)

        with tempfile.TemporaryDirectory() as tmpdir:
            array_path = os.path.join(tmpdir, "array")
            os.makedirs(array_path)
            with open(os.path.join(array_path, ".zarray"), "w") as f:
                json.dump(metadata, f)
            # Two chunks written and the third left missing, so the fill value is used.
            for chunk_index in (0, 1):
                values = np.array(
                    [
                        (index, index * 2, ZarrReference(source=".", path=f"/acquisition/s{index}"))
                        for index in (2 * chunk_index, 2 * chunk_index + 1)
                    ],
                    dtype=dtype,
                )
                with open(os.path.join(array_path, str(chunk_index)), "wb") as f:
                    f.write(codec.encode(values))

            result = ZarrV2IO._decode_v2_dataset(
                store=LocalStore(tmpdir),
                dataset_key="array",
                zarray_meta=metadata,
                allow_pickle=True,
            )

        self.assertTupleEqual(result.dtype.names, ("idx_start", "count", "timeseries"))
        np.testing.assert_array_equal(result["idx_start"][:4], [0, 1, 2, 3])
        self.assertEqual(result["timeseries"][3]["path"], "/acquisition/s3")
        self.assertEqual(tuple(result[4]), (0, 0, 0))
        self.assertEqual(tuple(result[5]), (0, 0, 0))

    def test_missing_object_chunk_uses_declared_fill_value(self):
        """Missing object chunks are initialized from v2 ``fill_value`` metadata."""
        from numcodecs import VLenUTF8

        metadata = {
            "shape": [3, 3],
            "chunks": [2, 2],
            "dtype": "|O",
            "compressor": None,
            "filters": [{"id": "vlen-utf8"}],
            "fill_value": "missing",
            "order": "C",
            "dimension_separator": ".",
        }
        codec = VLenUTF8()

        with tempfile.TemporaryDirectory() as tmpdir:
            array_path = os.path.join(tmpdir, "array")
            os.makedirs(array_path)
            self._write_chunk(array_path, (0, 0), ["00", "01", "10", "11"], codec)
            self._write_chunk(array_path, (0, 1), ["02", "padding", "12", "padding"], codec)
            self._write_chunk(array_path, (1, 0), ["20", "21", "padding", "padding"], codec)

            result = ZarrV2IO._decode_v2_dataset(
                store=LocalStore(tmpdir),
                dataset_key="array",
                zarray_meta=metadata,
            )

        expected = np.array(
            [["00", "01", "02"], ["10", "11", "12"], ["20", "21", "missing"]],
            dtype=object,
        )
        np.testing.assert_array_equal(result, expected)

    def test_missing_numeric_chunks_use_declared_fill_value(self):
        """Missing numeric chunks, including a sole chunk, use ``fill_value``."""
        metadata = {
            "shape": [3, 3],
            "chunks": [2, 2],
            "dtype": "<i4",
            "compressor": None,
            "filters": None,
            "fill_value": -1,
            "order": "C",
            "dimension_separator": ".",
        }

        with tempfile.TemporaryDirectory() as tmpdir:
            array_path = os.path.join(tmpdir, "array")
            os.makedirs(array_path)
            for chunk_index, values in {
                (0, 0): [[0, 1], [3, 4]],
                (0, 1): [[2, -1], [5, -1]],
                (1, 0): [[6, 7], [-1, -1]],
            }.items():
                chunk_name = ".".join(str(index) for index in chunk_index)
                with open(os.path.join(array_path, chunk_name), "wb") as f:
                    f.write(np.array(values, dtype="<i4").tobytes())

            result = ZarrV2IO._decode_v2_dataset(
                store=LocalStore(tmpdir),
                dataset_key="array",
                zarray_meta=metadata,
            )

            empty_metadata = metadata | {"shape": [2], "chunks": [2], "fill_value": 7}
            empty_result = ZarrV2IO._decode_v2_dataset(
                store=LocalStore(tmpdir),
                dataset_key="missing",
                zarray_meta=empty_metadata,
            )

        np.testing.assert_array_equal(result, [[0, 1, 2], [3, 4, 5], [6, 7, -1]])
        np.testing.assert_array_equal(empty_result, [7, 7])

    def test_pickle_codecs_are_rejected_by_default(self):
        metadata = {
            "shape": [1],
            "chunks": [1],
            "dtype": "|O",
            "compressor": None,
            "filters": None,
        }
        with tempfile.TemporaryDirectory() as tmpdir:
            for key in ("compressor", "filters"):
                with self.subTest(codec_location=key):
                    unsafe_metadata = metadata.copy()
                    unsafe_metadata[key] = {"id": "pickle"} if key == "compressor" else [{"id": "pickle"}]
                    with self.assertRaisesRegex(UnsafePickleCodecError, "allow_pickle=True"):
                        ZarrV2IO._decode_v2_dataset(
                            store=LocalStore(tmpdir),
                            dataset_key="array",
                            zarray_meta=unsafe_metadata,
                        )


class TestV2ReferenceToUndecodableArray(unittest.TestCase):
    """A reference to an array that zarr v3 cannot parse resolves through the v2 store fallback."""

    def test_ragged_column_stored_with_pickle(self):
        """The index of a ragged column refers to the column, so reading the index resolves that reference.

        hdmf-zarr 0.13 pickled object columns, such as the `timeseries` column of a trials table, and zarr v3
        cannot parse a pickled array.
        """
        with tempfile.TemporaryDirectory() as tmpdir:
            table = zarr.open_group(tmpdir, mode="w", zarr_format=2)
            table.attrs.update(
                colnames=["col"],
                description="a table",
                namespace="hdmf-common",
                neurodata_type="DynamicTable",
                object_id="table",
            )
            ids = table.create_array("id", data=np.array([0, 1]))
            ids.attrs.update(
                namespace="hdmf-common", neurodata_type="ElementIdentifiers", object_id="id", zarr_dtype="int64"
            )
            index = table.create_array("col_index", data=np.array([2, 3], dtype="u1"))
            index.attrs.update(
                description="index of col",
                namespace="hdmf-common",
                neurodata_type="VectorIndex",
                object_id="col_index",
                target={"zarr_dtype": "object", "value": {"source": ".", "path": "/col"}},
                zarr_dtype="uint8",
            )
            # zarr v3 cannot write the pickle codec, so the column is written by hand
            column = os.path.join(tmpdir, "col")
            os.makedirs(column)
            metadata = {
                "zarr_format": 2,
                "shape": [3],
                "chunks": [3],
                "dtype": "|O",
                "compressor": None,
                "filters": [{"id": "pickle", "protocol": 5}],
                "fill_value": 0,
                "order": "C",
            }
            attrs = {
                "description": "a ragged column",
                "namespace": "hdmf-common",
                "neurodata_type": "VectorData",
                "object_id": "col",
                "zarr_dtype": "str",
            }
            for name, content in ((".zarray", metadata), (".zattrs", attrs)):
                with open(os.path.join(column, name), "w") as f:
                    json.dump(content, f)
            with open(os.path.join(column, "0"), "wb") as f:
                f.write(pickle.dumps(np.array(["a", "b", "c"], dtype=object)))

            with ZarrV2IO(tmpdir, mode="r", manager=get_manager(), allow_pickle=True) as io:
                table = io.read()
                self.assertEqual(table["col"][0], ["a", "b"])
                self.assertEqual(table["col"][1], ["c"])


@unittest.skipIf(not _HAS_V2_FILE, "v2 test file not generated — run generate_nwb_zarrv2.py first")
class TestV2BackwardCompat(unittest.TestCase):
    """Read a zarr v2 NWB file and verify metadata and data integrity."""

    @classmethod
    def setUpClass(cls):
        with open(_V2_EXPECTATIONS, "r") as f:
            cls.expected = json.load(f)

        with warnings.catch_warnings():
            warnings.simplefilter("always")
            cls.io = NWBZarrV2IO(_V2_FILE, mode="r", allow_pickle=True)
            cls.nwbfile = cls.io.read()

    @classmethod
    def tearDownClass(cls):
        cls.io.close()

    def test_pickle_codecs_require_explicit_opt_in(self):
        with NWBZarrV2IO(_V2_FILE, mode="r") as io:
            with self.assertRaisesRegex(UnsafePickleCodecError, "electrodes/group.*allow_pickle=True"):
                io.read()

    def test_read_without_consolidated_metadata(self):
        with NWBZarrV2IO(_V2_FILE, mode="r-", allow_pickle=True) as io:
            nwbfile = io.read()
            self.assertEqual(nwbfile.identifier, self.expected["identifier"])
            series = nwbfile.acquisition[self.expected["ephys_name"]]
            np.testing.assert_array_equal(series.data[:], self.expected["ephys_data"])

    # ---- scalar / string metadata ----

    def test_identifier(self):
        self.assertEqual(self.nwbfile.identifier, self.expected["identifier"])

    def test_session_description(self):
        self.assertEqual(self.nwbfile.session_description, self.expected["session_description"])

    def test_session_id(self):
        self.assertEqual(self.nwbfile.session_id, self.expected["session_id"])

    def test_lab(self):
        self.assertEqual(self.nwbfile.lab, self.expected["lab"])

    def test_institution(self):
        self.assertEqual(self.nwbfile.institution, self.expected["institution"])

    def test_experiment_description(self):
        self.assertEqual(self.nwbfile.experiment_description, self.expected["experiment_description"])

    # ---- datetime fields (fill_value=0 issue) ----

    def test_session_start_time(self):
        t = self.nwbfile.session_start_time
        self.assertIsNotNone(t)
        self.assertEqual(t.year, self.expected["session_start_time_year"])
        self.assertEqual(t.month, self.expected["session_start_time_month"])
        self.assertEqual(t.day, self.expected["session_start_time_day"])

    def test_timestamps_reference_time(self):
        self.assertIsNotNone(self.nwbfile.timestamps_reference_time)

    # ---- subject (object-dtype date_of_birth) ----

    def test_subject_exists(self):
        self.assertIsNotNone(self.nwbfile.subject)

    def test_subject_id(self):
        self.assertEqual(self.nwbfile.subject.subject_id, self.expected["subject_id"])

    def test_subject_species(self):
        self.assertEqual(self.nwbfile.subject.species, self.expected["subject_species"])

    def test_subject_sex(self):
        self.assertEqual(self.nwbfile.subject.sex, self.expected["subject_sex"])

    def test_subject_age(self):
        self.assertEqual(self.nwbfile.subject.age, self.expected["subject_age"])

    def test_subject_date_of_birth(self):
        self.assertIsNotNone(self.nwbfile.subject.date_of_birth)

    # ---- devices / electrode groups (object references) ----

    def test_n_devices(self):
        self.assertEqual(len(self.nwbfile.devices), self.expected["n_devices"])

    def test_device_name(self):
        self.assertIn(self.expected["device_name"], self.nwbfile.devices)

    def test_n_electrode_groups(self):
        self.assertEqual(len(self.nwbfile.electrode_groups), self.expected["n_electrode_groups"])

    def test_electrode_group_name(self):
        self.assertIn(self.expected["electrode_group_name"], self.nwbfile.electrode_groups)

    # ---- electrodes table (object-dtype 'group' column) ----

    def test_n_electrodes(self):
        self.assertEqual(len(self.nwbfile.electrodes), self.expected["n_electrodes"])

    def test_electrodes_columns(self):
        col_names = self.nwbfile.electrodes.colnames
        for expected_col in ("x", "y", "z", "location", "group", "filtering"):
            self.assertIn(expected_col, col_names)

    def test_electrodes_group_column(self):
        """The 'group' column has |O dtype with pickle codec — verify it reads."""
        groups = self.nwbfile.electrodes["group"]
        self.assertEqual(len(groups), self.expected["n_electrodes"])

    # ---- acquisition data (numerical, normal zarr path) ----

    def test_ephys_exists(self):
        self.assertIn(self.expected["ephys_name"], self.nwbfile.acquisition)

    def test_ephys_data_shape(self):
        series = self.nwbfile.acquisition[self.expected["ephys_name"]]
        expected_shape = tuple(self.expected["ephys_data_shape"])
        self.assertEqual(series.data.shape, expected_shape)

    def test_ephys_data_values(self):
        series = self.nwbfile.acquisition[self.expected["ephys_name"]]
        np.testing.assert_array_almost_equal(np.asarray(series.data), np.array(self.expected["ephys_data"]))

    def test_ephys_timestamps(self):
        series = self.nwbfile.acquisition[self.expected["ephys_name"]]
        np.testing.assert_array_almost_equal(np.asarray(series.timestamps), np.array(self.expected["ephys_timestamps"]))

    # ---- units table (ragged spike_times — VectorIndex / object-dtype) ----

    def test_units_exists(self):
        self.assertIsNotNone(self.nwbfile.units)

    def test_n_units(self):
        self.assertEqual(len(self.nwbfile.units), self.expected["n_units"])

    def test_units_spike_times(self):
        for i, expected_spikes in enumerate(self.expected["unit_spike_times"]):
            spikes = self.nwbfile.units["spike_times"][i]
            np.testing.assert_array_almost_equal(np.asarray(spikes), np.array(expected_spikes))

    def test_units_quality_column(self):
        labels = list(self.nwbfile.units["quality"][:])
        self.assertEqual(labels, self.expected["unit_quality_labels"])

    def test_is_zarr_v2_file(self):
        self.assertTrue(is_zarr_v2_file(_V2_FILE))


@unittest.skipIf(not _HAS_V2_FILE, "v2 test file not generated — run generate_nwb_zarrv2.py first")
class TestV2ReadWithV3Backend(unittest.TestCase):
    """Reading a v2 file with the v3 backend must raise a message pointing at the v2 backend."""

    def _assert_helpful_v2_error(self, cm):
        msg = str(cm.exception)
        self.assertIn("Zarr v2 file", msg)
        self.assertIn("NWBZarrV2IO", msg)

    def test_nwbzarrio_default_raises_hint(self):
        """The default read path (load_namespaces=True) fails while opening for namespaces."""
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            with self.assertRaises(ValueError) as cm:
                with NWBZarrIO(_V2_FILE, mode="r") as io:
                    io.read()
        self._assert_helpful_v2_error(cm)

    def test_nwbzarrio_no_namespaces_raises_hint(self):
        """With load_namespaces=False the failure surfaces later, still with the hint."""
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            with self.assertRaises(ValueError) as cm:
                with NWBZarrIO(_V2_FILE, mode="r", load_namespaces=False) as io:
                    io.read()
        self._assert_helpful_v2_error(cm)

    def test_plain_zarrio_message_stays_in_hdmf_layer(self):
        """The base ZarrIO must point at ZarrV2IO and not reference the NWB-layer classes."""
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            with self.assertRaises(ValueError) as cm:
                ZarrIO(_V2_FILE, mode="r")
        msg = str(cm.exception)
        self.assertIn("Zarr v2 file", msg)
        self.assertIn("ZarrV2IO", msg)
        self.assertNotIn("NWBZarrV2IO", msg)
        self.assertNotIn("NWBZarrIO", msg)

    def test_read_builder_path_raises_hint(self):
        """The hint is raised when the failure surfaces in read_builder rather than open().

        Removing the consolidated ``.zmetadata`` forces the non-consolidated open path,
        which succeeds on the v2 root group. The unreadable v2 arrays then fail inside
        ``read_builder`` instead of ``open()``, and that path must produce the same hint.
        """
        tmpdir = tempfile.mkdtemp()
        try:
            dst = os.path.join(tmpdir, "v2_noconsolidated.nwb.zarr")
            shutil.copytree(_V2_FILE, dst)
            os.remove(os.path.join(dst, ".zmetadata"))
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                with self.assertRaises(ValueError) as cm:
                    with NWBZarrIO(dst, mode="r", load_namespaces=False) as io:
                        io.read()
            self._assert_helpful_v2_error(cm)
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    def test_supplied_manager_without_consolidated_metadata_raises_at_open(self):
        """A v2 file written without consolidated metadata opens cleanly, so the open has to check it.

        ``NWBZarrIO`` normally catches a v2 file in ``load_namespaces`` before the open matters,
        but supplying a manager skips that. Without consolidated metadata there is nothing for
        the open to choke on either, so the caller is handed a ``zarr_format=2`` file and learns
        of the problem only once it reads. A shared manager passed to a reader and an exporter
        reaches this.
        """
        tmpdir = tempfile.mkdtemp()
        try:
            dst = os.path.join(tmpdir, "v2_noconsolidated.nwb.zarr")
            shutil.copytree(_V2_FILE, dst)
            os.remove(os.path.join(dst, ".zmetadata"))
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                with self.assertRaises(ValueError) as cm:
                    NWBZarrIO(dst, mode="r", manager=get_manager())
            msg = str(cm.exception)
            self.assertIn("Zarr v2 file", msg)
            self.assertIn("NWBZarrV2IO", msg)
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    def test_append_mode_raises_hint(self):
        """Opening a v2 file for append gives the v2 hint rather than the raw zarr error."""
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            with self.assertRaises(ValueError) as cm:
                ZarrIO(_V2_FILE, mode="a")
        msg = str(cm.exception)
        self.assertIn("Zarr v2 file", msg)
        self.assertIn("ZarrV2IO", msg)

    def test_write_into_zarr_v2_group_is_refused(self):
        """A Zarr v2 group that opens without error is refused instead of being written as v2.

        Groups and arrays created under a Zarr v2 parent inherit ``zarr_format=2``, so an
        open that succeeds here would emit Zarr v2 output and mutate the legacy hierarchy.
        """
        tmpdir = tempfile.mkdtemp()
        try:
            path = os.path.join(tmpdir, "v2_group.zarr")
            os.makedirs(path)
            with open(os.path.join(path, ".zgroup"), "w") as f:
                f.write('{"zarr_format": 2}')
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                with self.assertRaises(ValueError) as cm:
                    ZarrIO(path, mode="a")
            msg = str(cm.exception)
            self.assertIn("Zarr v2 file", msg)
            self.assertIn("ZarrV2IO", msg)
            self.assertEqual(os.listdir(path), [".zgroup"])
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    def test_load_namespaces_path_raises_hint(self):
        """The hint is raised when the failure surfaces while reading the cached specs.

        Without the consolidated ``.zmetadata`` the v2 root group opens, so the default
        read (load_namespaces=True) first fails when zarr v3 reads the ``json2``-encoded
        cached spec arrays, and that path must produce the same hint.
        """
        tmpdir = tempfile.mkdtemp()
        try:
            dst = os.path.join(tmpdir, "v2_noconsolidated.nwb.zarr")
            shutil.copytree(_V2_FILE, dst)
            os.remove(os.path.join(dst, ".zmetadata"))
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                with self.assertRaises(ValueError) as cm:
                    NWBZarrIO(dst, mode="r")
            self._assert_helpful_v2_error(cm)
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)


@unittest.skipIf(not _HAS_V2_FILE, "v2 test file not generated — run generate_nwb_zarrv2.py first")
class TestV2ExportToV3(unittest.TestCase):
    """Export a zarr v2 NWB file to zarr v3 and verify it round-trips via the v3 reader."""

    @classmethod
    def setUpClass(cls):
        with open(_V2_EXPECTATIONS, "r") as f:
            cls.expected = json.load(f)

        cls.tmpdir = tempfile.mkdtemp()
        cls.v3_path = os.path.join(cls.tmpdir, "exported_v3.nwb.zarr")

        # Convert the v2 file to a new zarr v3 file using the one-shot static helper.
        with warnings.catch_warnings():
            warnings.simplefilter("always")
            NWBZarrV2IO.convert_to_v3(source_path=_V2_FILE, dest_path=cls.v3_path, allow_pickle=True)

        # Read the exported file back with the v3 reader.
        cls.io = NWBZarrIO(cls.v3_path, mode="r")
        cls.nwbfile = cls.io.read()

    @classmethod
    def tearDownClass(cls):
        cls.io.close()
        shutil.rmtree(cls.tmpdir, ignore_errors=True)

    def test_exported_file_is_zarr_v3(self):
        """The exported file must be a zarr v3 hierarchy, not v2."""
        self.assertFalse(is_zarr_v2_file(self.v3_path))

    def test_read_nwb_from_to_v3(self):
        """NWBZarrIO.read_nwb should read the exported zarrv3 file directly."""
        with warnings.catch_warnings():
            warnings.simplefilter("always")
            nwbfile = NWBZarrIO.read_nwb(self.v3_path)
        self.assertEqual(nwbfile.identifier, self.expected["identifier"])

    # ---- scalar / string metadata ----

    def test_identifier(self):
        self.assertEqual(self.nwbfile.identifier, self.expected["identifier"])

    def test_session_description(self):
        self.assertEqual(self.nwbfile.session_description, self.expected["session_description"])

    def test_session_id(self):
        self.assertEqual(self.nwbfile.session_id, self.expected["session_id"])

    def test_lab(self):
        self.assertEqual(self.nwbfile.lab, self.expected["lab"])

    def test_institution(self):
        self.assertEqual(self.nwbfile.institution, self.expected["institution"])

    def test_experiment_description(self):
        self.assertEqual(self.nwbfile.experiment_description, self.expected["experiment_description"])

    # ---- datetime fields ----

    def test_session_start_time(self):
        t = self.nwbfile.session_start_time
        self.assertIsNotNone(t)
        self.assertEqual(t.year, self.expected["session_start_time_year"])
        self.assertEqual(t.month, self.expected["session_start_time_month"])
        self.assertEqual(t.day, self.expected["session_start_time_day"])

    def test_timestamps_reference_time(self):
        self.assertIsNotNone(self.nwbfile.timestamps_reference_time)

    # ---- subject ----

    def test_subject_id(self):
        self.assertEqual(self.nwbfile.subject.subject_id, self.expected["subject_id"])

    def test_subject_species(self):
        self.assertEqual(self.nwbfile.subject.species, self.expected["subject_species"])

    def test_subject_date_of_birth(self):
        self.assertIsNotNone(self.nwbfile.subject.date_of_birth)

    # ---- devices / electrode groups ----

    def test_n_devices(self):
        self.assertEqual(len(self.nwbfile.devices), self.expected["n_devices"])

    def test_n_electrode_groups(self):
        self.assertEqual(len(self.nwbfile.electrode_groups), self.expected["n_electrode_groups"])

    # ---- electrodes table (object-dtype 'group' column) ----

    def test_n_electrodes(self):
        self.assertEqual(len(self.nwbfile.electrodes), self.expected["n_electrodes"])

    def test_electrodes_columns(self):
        col_names = self.nwbfile.electrodes.colnames
        for expected_col in ("x", "y", "z", "location", "group", "filtering"):
            self.assertIn(expected_col, col_names)

    def test_electrodes_group_column(self):
        groups = self.nwbfile.electrodes["group"]
        self.assertEqual(len(groups), self.expected["n_electrodes"])

    # ---- acquisition data ----

    def test_ephys_exists(self):
        self.assertIn(self.expected["ephys_name"], self.nwbfile.acquisition)

    def test_ephys_data_values(self):
        series = self.nwbfile.acquisition[self.expected["ephys_name"]]
        np.testing.assert_array_almost_equal(np.asarray(series.data), np.array(self.expected["ephys_data"]))

    def test_ephys_timestamps(self):
        series = self.nwbfile.acquisition[self.expected["ephys_name"]]
        np.testing.assert_array_almost_equal(np.asarray(series.timestamps), np.array(self.expected["ephys_timestamps"]))

    def test_ephys_data_values_match_v2(self):
        """Exported data values must match the original v2 file exactly."""
        with NWBZarrV2IO(_V2_FILE, mode="r", allow_pickle=True) as v2_io:
            v2_nwbfile = v2_io.read()
            v2_data = np.asarray(v2_nwbfile.acquisition[self.expected["ephys_name"]].data)
        v3_data = np.asarray(self.nwbfile.acquisition[self.expected["ephys_name"]].data)
        np.testing.assert_array_equal(v3_data, v2_data)

    # ---- units table ----

    def test_units_exists(self):
        self.assertIsNotNone(self.nwbfile.units)

    def test_n_units(self):
        self.assertEqual(len(self.nwbfile.units), self.expected["n_units"])

    def test_units_spike_times(self):
        for i, expected_spikes in enumerate(self.expected["unit_spike_times"]):
            spikes = self.nwbfile.units["spike_times"][i]
            np.testing.assert_array_almost_equal(np.asarray(spikes), np.array(expected_spikes))

    def test_units_quality_column(self):
        labels = list(self.nwbfile.units["quality"][:])
        self.assertEqual(labels, self.expected["unit_quality_labels"])

    def test_instance_export_to_v3(self):
        """The instance method export_to_v3 should also produce a readable v3 file."""
        dest = os.path.join(self.tmpdir, "instance_export_v3.nwb.zarr")
        with warnings.catch_warnings():
            warnings.simplefilter("always")
            with NWBZarrV2IO(_V2_FILE, mode="r", allow_pickle=True) as v2_io:
                v2_io.export_to_v3(path=dest)
        self.assertFalse(is_zarr_v2_file(dest))
        with NWBZarrIO(dest, mode="r") as io:
            nwbfile = io.read()
            self.assertEqual(nwbfile.identifier, self.expected["identifier"])


@unittest.skipUnless(_HAS_V2_FILE, "zarr v2 test file not available")
class TestPickleGateOnCachedSpecs(unittest.TestCase):
    """A spec array is decoded while the IO is constructed, so the gate must hold there."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.source = os.path.join(self.tmpdir, "source.nwb.zarr")
        shutil.copytree(_V2_FILE, self.source)
        # Declare a benign object codec ahead of pickle. Zarr resolves the dtype from the
        # first object codec and so parses this metadata, but decoding runs both.
        spec_array = os.path.join(self.source, "specifications", "hdmf-common", "1.10.0", "namespace")
        zarray_path = os.path.join(spec_array, ".zarray")
        with open(zarray_path, "r") as f:
            meta = json.load(f)
        meta["dtype"] = "|O"
        meta["compressor"] = None
        meta["filters"] = [{"id": "vlen-utf8"}, {"id": "pickle", "protocol": 5}]
        with open(zarray_path, "w") as f:
            json.dump(meta, f)
        os.remove(os.path.join(self.source, ".zmetadata"))

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_allow_pickle_does_not_permit_a_pickled_spec(self):
        """allow_pickle covers data written by hdmf-zarr, which never pickled a spec."""
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            with self.assertRaisesRegex(UnsafePickleCodecError, "cached spec"):
                NWBZarrV2IO(self.source, mode="r", allow_pickle=True)


@unittest.skipUnless(_HAS_V2_FILE, "zarr v2 test file not available")
class TestPickleGateOnOpenedArrays(unittest.TestCase):
    """Without allow_pickle, an array zarr opens with the pickle codec is refused before it is decoded.

    Each test works on a copy of the fixture without its pickled ``electrodes/group`` column, so the
    crafted array is the only pickle codec in the file. zarr parses a pickle codec only after another
    object codec, so the crafted arrays declare ``vlen-utf8`` first.
    """

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.source = os.path.join(self.tmpdir, "source.nwb.zarr")
        shutil.copytree(_V2_FILE, self.source)
        shutil.rmtree(os.path.join(self.source, "general", "extracellular_ephys", "electrodes", "group"))

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _write_pickle_zarray(self, array_path):
        os.makedirs(os.path.join(self.source, array_path))
        with open(os.path.join(self.source, array_path, ".zarray"), "w") as f:
            json.dump(
                {
                    "chunks": [1],
                    "compressor": None,
                    "dtype": "|O",
                    "fill_value": None,
                    "filters": [{"id": "vlen-utf8"}, {"id": "pickle", "protocol": 5}],
                    "order": "C",
                    "shape": [1],
                    "zarr_format": 2,
                },
                f,
            )

    def test_group_member(self):
        path = "acquisition/pickled"
        self._write_pickle_zarray(path)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            with NWBZarrV2IO(self.source, mode="r") as io:
                with self.assertRaisesRegex(UnsafePickleCodecError, path):
                    io.read_builder()

    def test_link_to_an_array_group_iteration_does_not_visit(self):
        """The target sits inside another array's directory, so only the link opens it."""
        path = "general/extracellular_ephys/electrodes/location/pickled"
        self._write_pickle_zarray(path)
        with open(os.path.join(self.source, "acquisition", ".zattrs"), "w") as f:
            json.dump({"zarr_link": [{"name": "pickled", "source": ".", "path": f"/{path}"}]}, f)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            with NWBZarrV2IO(self.source, mode="r") as io:
                with self.assertRaisesRegex(UnsafePickleCodecError, path):
                    io.read_builder()


@unittest.skipUnless(_HAS_V2_FILE, "zarr v2 test file not available")
class TestV2CachedNamespaces(unittest.TestCase):
    """The fixture carries its cached schema, and the reader reads it."""

    def test_every_cached_namespace_has_a_schema(self):
        specs = os.path.join(_V2_FILE, "specifications")
        namespaces = sorted(d for d in os.listdir(specs) if os.path.isdir(os.path.join(specs, d)))
        self.assertIn("core", namespaces)
        for namespace in namespaces:
            with self.subTest(namespace=namespace):
                versions = [
                    v
                    for v in os.listdir(os.path.join(specs, namespace))
                    if os.path.isdir(os.path.join(specs, namespace, v))
                ]
                self.assertTrue(versions, f"'{namespace}' has no cached version directory")
                for version in versions:
                    contents = os.listdir(os.path.join(specs, namespace, version))
                    self.assertIn("namespace", contents)

    def test_reading_reports_no_unreadable_cached_namespace(self):
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            with NWBZarrV2IO(_V2_FILE, mode="r", allow_pickle=True) as io:
                io.read()
        unreadable = [str(w.message) for w in caught if "Could not read cached namespace" in str(w.message)]
        self.assertEqual(unreadable, [])


@unittest.skipUnless(_HAS_V2_FILE, "zarr v2 test file not available")
class TestV2ConversionRefusesToDropEntries(unittest.TestCase):
    """A conversion must not silently omit source entries it could not read."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.source = os.path.join(self.tmpdir, "source.nwb.zarr")
        shutil.copytree(_V2_FILE, self.source)
        # Declare a codec this environment does not provide, so neither zarr v3 nor the
        # raw v2 chunk decoder can read the dataset.
        zarray_path = os.path.join(self.source, "acquisition", "test_ephys", "data", ".zarray")
        with open(zarray_path, "r") as f:
            meta = json.load(f)
        meta["compressor"] = {"id": "a-codec-that-does-not-exist"}
        with open(zarray_path, "w") as f:
            json.dump(meta, f)
        os.remove(os.path.join(self.source, ".zmetadata"))
        self.dest = os.path.join(self.tmpdir, "dest.nwb.zarr")

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_convert_to_v3_raises_and_writes_nothing(self):
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            with self.assertRaises(IncompleteConversionError) as ctx:
                NWBZarrV2IO.convert_to_v3(source_path=self.source, dest_path=self.dest, allow_pickle=True)
        self.assertIn("/acquisition/test_ephys/data", str(ctx.exception))
        self.assertFalse(os.path.exists(self.dest))

    def test_reading_records_the_skipped_entry_and_continues(self):
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            with NWBZarrV2IO(self.source, mode="r", allow_pickle=True) as io:
                nwbfile = io.read()
                skipped = io.skipped_entries
        self.assertIsNotNone(nwbfile.session_description)
        self.assertEqual([entry for entry, _ in skipped], ["/acquisition/test_ephys/data"])
        self.assertTrue(any("Skipping" in str(w.message) for w in caught))

    def test_intact_fixture_skips_nothing(self):
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            with NWBZarrV2IO(_V2_FILE, mode="r", allow_pickle=True) as io:
                io.read()
                self.assertEqual(io.skipped_entries, [])

    def test_fallback_read_warning_as_error_propagates(self):
        """An entry the fallback read is not recorded as skipped when its warning is raised as an error."""
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            warnings.filterwarnings("error", message="Read .* via zarr v2 store fallback", category=UserWarning)
            with NWBZarrV2IO(_V2_FILE, mode="r", allow_pickle=True) as io:
                with self.assertRaisesRegex(UserWarning, "via zarr v2 store fallback"):
                    io.read_builder()
                self.assertEqual(io.skipped_entries, [])


if __name__ == "__main__":
    unittest.main()
