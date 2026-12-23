import unittest
import json
import tempfile
from unittest.mock import patch
from hdmf_zarr import NWBZarrIO
from hdmf.build import BuildManager
import os
import shutil
from datetime import datetime
from dateutil.tz import tzlocal
import numpy as np
import zarr

try:
    from pynwb import NWBFile, TimeSeries, get_type_map
    from pynwb.spec import NWBNamespaceBuilder, NWBGroupSpec
    from pynwb.ophys import PlaneSegmentation
    from pynwb.testing.mock.file import mock_NWBFile
    from pynwb.testing.mock.ophys import mock_ImagingPlane

    PYNWB_AVAILABLE = True
except ImportError:
    PYNWB_AVAILABLE = False


@unittest.skipIf(not PYNWB_AVAILABLE, "PyNWB not installed")
class TestNWBZarrIO(unittest.TestCase):

    def setUp(self):
        self.filepath = "test_io.zarr"

    def tearDown(self):
        if os.path.exists(self.filepath):
            shutil.rmtree(self.filepath)

    def write_test_file(self):
        # Create the NWBFile
        nwbfile = NWBFile(
            session_description="my first synthetic recording",
            identifier="EXAMPLE_ID",
            session_start_time=datetime.now(tzlocal()),
            experimenter="Dr. Bilbo Baggins",
            lab="Bag End Laboratory",
            institution="University of Middle Earth at the Shire",
            experiment_description="I went on an adventure with thirteen dwarves to reclaim vast treasures.",
            session_id="LONELYMTN",
        )

        # Create a device
        nwbfile.create_device(name="array", description="the best array")
        with NWBZarrIO(path=self.filepath, mode="w") as io:
            io.write(nwbfile)

    def test_read_nwb(self):
        """
        Test reading a local file with NWBZarrIO.read_nwb.
        """
        self.write_test_file()
        nwbfile = NWBZarrIO.read_nwb(path=self.filepath)
        self.assertEqual(len(nwbfile.devices), 1)
        self.assertTupleEqual(nwbfile.experimenter, ("Dr. Bilbo Baggins",))

    def test_read_cached_spec_stored_as_array_of_one(self):
        """
        Test reading cached specs stored as an array of one string instead of a scalar string.

        Some HDF5 NWB files cache their specs this way, and a Zarr store made from such a file
        without rewriting it, e.g., by virtualizing it, keeps the shape.
        """
        self.write_test_file()
        root = zarr.open_group(self.filepath, mode="r+", zarr_format=3, use_consolidated=False)
        specs = root[root.attrs[".specloc"]]
        n_replaced = 0
        for namespace in specs.group_keys():
            for version in specs[namespace].group_keys():
                group = specs[namespace][version]
                for name in list(group.array_keys()):
                    value = str(group[name][()])
                    del group[name]
                    group.create_array(name, shape=(1,), dtype=str)[0] = value
                    n_replaced += 1
        self.assertGreater(n_replaced, 0)
        zarr.consolidate_metadata(self.filepath, zarr_format=3)

        with NWBZarrIO(path=self.filepath, mode="r") as io:
            nwbfile = io.read()
            self.assertEqual(len(nwbfile.devices), 1)

    def test_read_nwb_s3_uses_anonymous_storage_options(self):
        """
        An s3:// path is opened anonymously, so that public DANDI assets are readable
        without credentials.
        """
        with (
            patch("hdmf_zarr.nwb.NWBZarrIO.__init__", return_value=None) as mock_init,
            patch("hdmf_zarr.nwb.NWBZarrIO.read", return_value="nwbfile"),
        ):
            NWBZarrIO.read_nwb(path="s3://bucket/file.nwb.zarr")
        self.assertEqual(mock_init.call_args.kwargs["storage_options"], dict(anon=True))

    def test_read_nwb_local_path_passes_no_storage_options(self):
        """
        A local path is opened without storage options, so no fsspec store is constructed.
        """
        with (
            patch("hdmf_zarr.nwb.NWBZarrIO.__init__", return_value=None) as mock_init,
            patch("hdmf_zarr.nwb.NWBZarrIO.read", return_value="nwbfile"),
        ):
            NWBZarrIO.read_nwb(path="local.nwb.zarr")
        self.assertIsNone(mock_init.call_args.kwargs["storage_options"])

    def _check_read_without_consolidated_metadata(self, mode):
        original = np.arange(10.0)
        appended = original + 100
        nwbfile = NWBFile("stale consolidated metadata", "test", datetime.now(tzlocal()))
        nwbfile.add_acquisition(TimeSeries(name="original", data=original, unit="a.u.", rate=1.0))
        with NWBZarrIO(self.filepath, mode="w") as io:
            io.write(nwbfile)

        metadata_path = os.path.join(self.filepath, "zarr.json")
        with open(metadata_path, encoding="utf-8") as f:
            consolidated = json.load(f)["consolidated_metadata"]

        # Append a type whose namespace is absent from the consolidated snapshot.
        with tempfile.TemporaryDirectory() as namespace_dir:
            namespace = "test-unconsolidated"
            builder = NWBNamespaceBuilder("fresh namespace", namespace, version="0.1.0")
            builder.include_namespace("core")
            builder.add_spec(
                "extension.yaml",
                NWBGroupSpec(
                    "appended series", neurodata_type_def="AppendedTimeSeries", neurodata_type_inc="TimeSeries"
                ),
            )
            builder.export("namespace.yaml", outdir=namespace_dir)
            type_map = get_type_map()
            type_map.load_namespaces(os.path.join(namespace_dir, "namespace.yaml"))
            series_class = type_map.get_dt_container_cls("AppendedTimeSeries", namespace)
            with NWBZarrIO(self.filepath, mode="a", manager=BuildManager(type_map)) as io:
                nwbfile = io.read()
                nwbfile.add_acquisition(series_class(name="appended", data=appended, unit="a.u.", rate=1.0))
                io.write(nwbfile, consolidate_metadata=False)

        # Keep an explicitly stale snapshot even if the writer invalidates its cache.
        with open(metadata_path, encoding="utf-8") as f:
            metadata = json.load(f)
        metadata["consolidated_metadata"] = consolidated
        with open(metadata_path, "w", encoding="utf-8") as f:
            json.dump(metadata, f)

        self.assertNotIn(namespace, get_type_map().namespace_catalog.namespaces)
        # The default read mode intentionally uses the existing consolidated view.
        with NWBZarrIO(self.filepath, mode="r") as io:
            nwbfile = io.read()
            self.assertCountEqual(nwbfile.acquisition, ["original"])
            np.testing.assert_array_equal(nwbfile.acquisition["original"].data[:], original)

        with NWBZarrIO(self.filepath, mode=mode) as io:
            nwbfile = io.read()
            self.assertCountEqual(nwbfile.acquisition, ["original", "appended"])
            self.assertEqual(nwbfile.acquisition["appended"].namespace, namespace)
            np.testing.assert_array_equal(nwbfile.acquisition["original"].data[:], original)
            np.testing.assert_array_equal(nwbfile.acquisition["appended"].data[:], appended)
        self.assertNotIn(namespace, get_type_map().namespace_catalog.namespaces)

    def test_read_without_consolidated_metadata(self):
        self._check_read_without_consolidated_metadata("r-")

    def test_read_write_without_consolidated_metadata(self):
        self._check_read_without_consolidated_metadata("r+")

    def test_append_without_consolidated_metadata(self):
        self._check_read_without_consolidated_metadata("a")

    def test_default_namespace_hook_keeps_one_argument(self):
        calls = []

        class LegacyNamespaceHookIO(NWBZarrIO):
            @classmethod
            def _open_for_namespaces(cls, store):
                calls.append(store)
                return super()._open_for_namespaces(store)

        self.write_test_file()
        with LegacyNamespaceHookIO(self.filepath, mode="r") as io:
            self.assertEqual(len(io.read().devices), 1)
        self.assertEqual(len(calls), 1)


@unittest.skipIf(not PYNWB_AVAILABLE, "PyNWB not installed")
class TestNWBZarrIOCompoundDtype(unittest.TestCase):
    def setUp(self):
        self.filepath = "test_io.zarr"

    def tearDown(self):
        if os.path.exists(self.filepath):
            shutil.rmtree(self.filepath)

    def test_write_dataset_compound_dtype(self):
        # Create a mock NWB file with pixel_mask PlaneSegmentation
        nwbfile = mock_NWBFile()
        n_rois = 10
        plane_segmentation = PlaneSegmentation(
            description="no description.",
            imaging_plane=mock_ImagingPlane(nwbfile=nwbfile),
            name="PlaneSegmentation",
        )
        for _ in range(n_rois):
            pixel_mask = [(x, x, 1.0) for x in range(10)]
            plane_segmentation.add_roi(pixel_mask=pixel_mask)
        if "ophys" not in nwbfile.processing:
            nwbfile.create_processing_module("ophys", "ophys")
        nwbfile.processing["ophys"].add(plane_segmentation)

        # write it to disk
        with NWBZarrIO(self.filepath, "w") as read_io:
            read_io.write(nwbfile)

        # read it back
        with NWBZarrIO(self.filepath, "r") as read_io:
            nwbfile = read_io.read()
            expected_dtype = np.dtype([("x", "<u4"), ("y", "<u4"), ("weight", "<f4")])
            actual_dtype = nwbfile.processing["ophys"].data_interfaces["PlaneSegmentation"].pixel_mask.data.dtype

            self.assertEqual(actual_dtype.descr, expected_dtype.descr)

    def test_compound_dtype_export_no_duplication(self):
        """Test that compound data types are exported correctly without data duplication."""
        # Create a mock NWB file with pixel_mask PlaneSegmentation
        nwbfile = mock_NWBFile()
        n_rois = 5
        plane_segmentation = PlaneSegmentation(
            description="no description.",
            imaging_plane=mock_ImagingPlane(nwbfile=nwbfile),
            name="PlaneSegmentation",
        )
        for i in range(n_rois):
            pixel_mask = [(x, x, 1.0) for x in range(3)]  # 3 pixels per ROI
            plane_segmentation.add_roi(pixel_mask=pixel_mask)
        if "ophys" not in nwbfile.processing:
            nwbfile.create_processing_module("ophys", "ophys")
        nwbfile.processing["ophys"].add(plane_segmentation)

        # write it to disk
        with NWBZarrIO(self.filepath, "w") as write_io:
            write_io.write(nwbfile)

        # read it back
        with NWBZarrIO(self.filepath, "r") as read_io:
            read_nwbfile = read_io.read()

            # Check that the data has the correct shape
            pixel_mask_data = read_nwbfile.processing["ophys"].data_interfaces["PlaneSegmentation"].pixel_mask.data
            self.assertEqual(pixel_mask_data.shape, (15,))  # 5 ROIs * 3 pixels = 15 records

            # Check that the data is not duplicated
            first_record = pixel_mask_data[0]
            self.assertEqual(first_record["x"], 0)
            self.assertEqual(first_record["y"], 0)
            self.assertEqual(first_record["weight"], 1.0)

            # Export to a new file
            export_path = self.filepath + "_exported"
            with NWBZarrIO(export_path, "w") as export_io:
                read_nwbfile.set_modified()
                export_io.export(nwbfile=read_nwbfile, src_io=read_io, write_args=dict(link_data=False))

        # Read the exported file
        with NWBZarrIO(export_path, "r") as export_read_io:
            exported_nwbfile = export_read_io.read()

            # Check that the exported data still has the correct shape
            exported_pixel_mask_data = (
                exported_nwbfile.processing["ophys"].data_interfaces["PlaneSegmentation"].pixel_mask.data
            )
            self.assertEqual(exported_pixel_mask_data.shape, (15,))  # Still 15 records, not (15, 3)

            # Check that the data is still correct
            first_record = exported_pixel_mask_data[0]
            self.assertEqual(first_record["x"], 0)
            self.assertEqual(first_record["y"], 0)
            self.assertEqual(first_record["weight"], 1.0)

            # Test double export (this should not fail)
            double_export_path = self.filepath + "_double_exported"
            with NWBZarrIO(double_export_path, "w") as double_export_io:
                exported_nwbfile.set_modified()
                double_export_io.export(
                    nwbfile=exported_nwbfile, src_io=export_read_io, write_args=dict(link_data=False)
                )

        # Clean up additional files
        if os.path.exists(export_path):
            shutil.rmtree(export_path)
        if os.path.exists(double_export_path):
            shutil.rmtree(double_export_path)


@unittest.skipIf(not PYNWB_AVAILABLE, "PyNWB not installed")
class TestNWBZarrIOCompoundReferenceExport(unittest.TestCase):
    """Export of a file with a compound reference column (e.g., epochs.timeseries) using the
    default ``link_data=True`` path, which routes the descriptor produced by ``__read_dataset``
    straight into ``write_dataset`` without going through the BuildManager."""

    def setUp(self):
        self.filepath = "test_compound_ref_export.zarr"
        self.export_path = "test_compound_ref_export_exported.zarr"

    def tearDown(self):
        for path in (self.filepath, self.export_path):
            if os.path.exists(path):
                shutil.rmtree(path)

    def write_test_file(self):
        from pynwb import TimeSeries

        nwbfile = NWBFile(
            session_description="compound reference export",
            identifier="EXAMPLE_ID",
            session_start_time=datetime(2024, 1, 1, tzinfo=tzlocal()),
        )
        ts = TimeSeries(name="ts", data=np.arange(10.0), unit="v", rate=1.0)
        nwbfile.add_acquisition(ts)
        nwbfile.add_epoch(0.0, 1.0, timeseries=[ts])
        nwbfile.add_epoch(1.0, 2.0, timeseries=[ts])
        with NWBZarrIO(self.filepath, mode="w") as io:
            io.write(nwbfile)

    def test_export_with_link_data(self):
        self.write_test_file()

        with NWBZarrIO(self.filepath, mode="r") as read_io:
            with NWBZarrIO(self.export_path, mode="w") as export_io:
                export_io.export(src_io=read_io)

        # The on-disk form: a structured dtype whose reference field holds target paths relative to the array.
        exported = zarr.open_group(self.export_path, mode="r")["intervals/epochs/timeseries"]
        self.assertEqual(exported.dtype.names, ("idx_start", "count", "timeseries"))
        self.assertEqual(exported.attrs["links_references"], {"references": ["timeseries"]})
        self.assertEqual(exported.shape, (2,))
        rows = exported[:]
        for row in range(2):
            self.assertEqual(int(rows[row]["idx_start"]), row)
            self.assertEqual(int(rows[row]["count"]), 1)
            self.assertEqual(str(rows[row]["timeseries"]), "../../../acquisition/ts")

        # The exported file reads back and each stored path resolves to the TimeSeries it names.
        with NWBZarrIO(self.export_path, mode="r") as io:
            exported_nwbfile = io.read()
            ts = exported_nwbfile.acquisition["ts"]
            for row in range(2):
                entry = exported_nwbfile.epochs["timeseries"][row][0]
                self.assertEqual(entry.idx_start, row)
                self.assertEqual(entry.count, 1)
                self.assertIs(entry.timeseries, ts)

    def test_validate_file_with_compound_reference_column(self):
        from pynwb import validate

        self.write_test_file()
        with NWBZarrIO(self.filepath, mode="r") as io:
            errors = validate(io=io)
        self.assertEqual(errors, [])
