"""
Tests for writing and reading links and object references with the Links and Object References convention.

See the section "Links and Object References Convention" in docs/source/storage.rst. The tests check the
attributes on disk directly, so that a change to the layout is caught even when hdmf-zarr still reads its own
files. They read files written by hand in the layout that other writers of the convention (VirtualiZarr)
produce, and files rewritten in the hdmf-zarr 0.14 layout, which ZarrIO still reads but no longer writes.
"""

import os
import shutil
import warnings
from pathlib import Path

import numpy as np
import pytest
import zarr

from hdmf.build import DatasetBuilder, GroupBuilder, LinkBuilder, ReferenceBuilder

from hdmf_zarr import ZarrIO
from hdmf_zarr.backend import _resolve_remote_uri
from hdmf_zarr.links_references import (
    CONVENTIONS_ATTR,
    LINKS_REFERENCES_ATTR,
    LINKS_REFERENCES_CONVENTION,
    REF_CONVENTION,
    add_conventions,
    declares,
    relative_path,
    resolve_path,
    resolve_uri,
    source_to_uri,
)
from hdmf_zarr.zarr_utils import BuilderZarrReferenceDataset

from tests.unit.helpers.utils import (
    Baz,
    BazBucket,
    BazData,
    Foo,
    FooBucket,
    FooFile,
    get_baz_buildmanager,
    get_foo_buildmanager,
)

FOO1_PATH = "/buckets/bucket1/foo_holder/foo1"

# The registration that VirtualiZarr writes, which points to the specification under another URL.
# Readers match a convention by its uuid, so it is the same convention.
VIRTUALIZARR_LINKS_REFERENCES_CONVENTION = dict(
    LINKS_REFERENCES_CONVENTION,
    schema_url="https://raw.githubusercontent.com/catalystneuro/zarr-links-references/refs/heads/main/schema.json",
    spec_url="https://github.com/catalystneuro/zarr-links-references/blob/main/README.md",
)


def node_attrs(store_path, node="/"):
    """Read the attributes of a node straight from the store, without hdmf-zarr"""
    root = zarr.open_group(str(store_path), mode="r", use_consolidated=False)
    obj = root if node == "/" else root[node.lstrip("/")]
    return dict(obj.attrs)


def node_values(store_path, node):
    """Read the values of an array straight from the store, as a list of str"""
    root = zarr.open_group(str(store_path), mode="r", use_consolidated=False)
    values = root[node.lstrip("/")][...]
    return [str(v) for v in np.asarray(values).ravel()]


def assert_is_foo1(foo):
    """Check that a Foo that was read back holds the values of the Foo made by make_foofile"""
    assert foo.name == "foo1"
    np.testing.assert_array_equal(foo.my_data[:], [1, 2, 3, 4, 5])
    assert (foo.attr1, foo.attr2, foo.attr3) == ("I am foo1", 17, 3.14)


def make_foofile(**kwargs):
    foo1 = Foo("foo1", [1, 2, 3, 4, 5], "I am foo1", 17, 3.14)
    foobucket = FooBucket("bucket1", [foo1])
    return FooFile(buckets=[foobucket], **kwargs), foo1


def make_bazbucket(num_bazs=3):
    bazs = [Baz(name="baz%d" % i) for i in range(num_bazs)]
    baz_data = BazData(name="baz_data", data=list(bazs))
    return BazBucket(bazs=bazs, baz_data=baz_data)


def rewrite_as_0_14_layout(store_path):
    """
    Rewrite the links and references of a file that ZarrIO wrote as hdmf-zarr 0.14 wrote them.

    ZarrIO no longer writes the 0.14 layout, so this is how the tests get files in that layout to read: absolute
    paths, ``_LINKS``, ``_DTYPE`` and ``_REFERENCE_FIELDS`` on reference arrays, and ``_REFERENCE`` attributes.
    The files have no null references, which the 0.14 layout cannot store.
    """
    root = zarr.open_group(str(store_path), mode="r+", use_consolidated=False)
    for obj in [root] + [member for _, member in root.members(max_depth=None)]:
        attrs = dict(obj.attrs)
        links_references = attrs.pop(LINKS_REFERENCES_ATTR, None)
        if not declares(attrs, LINKS_REFERENCES_CONVENTION):
            links_references = None
        has_ref_convention = declares(attrs, REF_CONVENTION)
        attrs.pop(CONVENTIONS_ATTR, None)
        if not (links_references or has_ref_convention):
            continue
        for key, value in attrs.items():
            if has_ref_convention and isinstance(value, dict) and set(value) == {"ref"}:
                attrs[key] = {"_REFERENCE": {"source": ".", "path": resolve_path(obj.name, value["ref"]["node"])}}
        links_references = links_references or {}
        links = []
        for name, link in links_references.get("links", {}).items():
            ref = link["ref"]
            if "uri" in ref:
                links.append({"source": ref["uri"], "path": ref["node"], "name": name})
            else:
                links.append({"source": ".", "path": resolve_path(obj.name, ref["node"]), "name": name})
        if links:
            attrs["_LINKS"] = links
        references = links_references.get("references")
        if references is True:
            values = [resolve_path(obj.name, str(v)) for v in np.asarray(obj[...]).ravel()]
            obj[...] = np.array(values).reshape(obj.shape)
            attrs["_DTYPE"] = "object_reference"
        elif references:
            rows = obj[...]
            for field in references:
                rows[field] = [resolve_path(obj.name, str(v)) for v in rows[field]]
            obj[...] = rows
            attrs["_REFERENCE_FIELDS"] = list(references)
        obj.attrs.put(attrs)
    zarr.consolidate_metadata(str(store_path))


###############################################################################
# Helpers of the convention
###############################################################################
class TestHelpers:

    @pytest.mark.parametrize(
        "target, start, expected",
        [
            # The example of the specification: an array that references a sibling of its parent group
            ("/general/extracellular_ephys/g", "/general/extracellular_ephys/electrodes/group", "../../g"),
            ("/buckets/bucket1/foo_holder/foo1", "/links", "../buckets/bucket1/foo_holder/foo1"),
            ("/bazs/baz0", "/baz_data", "../bazs/baz0"),
            ("/a/b", "/", "a/b"),
            ("/", "/a/b", "../.."),
            ("/a", "/a", "."),
        ],
    )
    def test_relative_path_round_trip(self, target, start, expected):
        assert relative_path(target, start) == expected
        assert resolve_path(start, expected) == target

    def test_resolve_path_absolute(self):
        assert resolve_path("/x/y", "/a//b/") == "/a/b"

    def test_source_to_uri(self, tmp_path):
        assert source_to_uri("../file1.zarr") == "../file1.zarr"
        assert source_to_uri("s3://bucket/file1.zarr") == "s3://bucket/file1.zarr"
        absolute = str(tmp_path / "file1.zarr")
        assert source_to_uri(absolute) == Path(absolute).as_uri()

    def test_resolve_uri(self, tmp_path):
        base = str(tmp_path / "file2.zarr")
        expected = os.path.normpath(str(tmp_path / "file1.zarr"))
        # A relative URI is relative to the store that holds the link, taken as a directory
        assert resolve_uri("../file1.zarr", base) == expected
        assert resolve_uri(Path(expected).as_uri(), base) == expected
        assert resolve_uri("../file1.zarr", Path(base).as_uri()) == expected
        assert resolve_uri("https://host/data/file1.zarr", base) == "https://host/data/file1.zarr"
        assert resolve_uri("../file1.zarr", "https://host/data/file2.zarr") == "https://host/data/file1.zarr"
        assert resolve_uri("../file1.zarr", "s3://bucket/data/file2.zarr/") == "s3://bucket/data/file1.zarr"

    def test_declares_matches_uuid(self):
        attrs = {CONVENTIONS_ATTR: [VIRTUALIZARR_LINKS_REFERENCES_CONVENTION]}
        assert declares(attrs, LINKS_REFERENCES_CONVENTION)
        assert not declares(attrs, REF_CONVENTION)
        # An entry without a uuid matches by name
        assert declares({CONVENTIONS_ATTR: [{"name": "ref"}]}, REF_CONVENTION)
        # An entry with another uuid does not match, whatever its name
        assert not declares({CONVENTIONS_ATTR: [{"uuid": "other", "name": "ref"}]}, REF_CONVENTION)
        assert not declares({}, REF_CONVENTION)

    def test_add_conventions_registers_once(self):
        registered = add_conventions(None, LINKS_REFERENCES_CONVENTION)
        assert registered == [LINKS_REFERENCES_CONVENTION]
        registered = add_conventions(registered, LINKS_REFERENCES_CONVENTION, REF_CONVENTION)
        assert registered == [LINKS_REFERENCES_CONVENTION, REF_CONVENTION]
        # A registration that matches by uuid is not added again
        assert add_conventions([VIRTUALIZARR_LINKS_REFERENCES_CONVENTION], LINKS_REFERENCES_CONVENTION) == [
            VIRTUALIZARR_LINKS_REFERENCES_CONVENTION
        ]


###############################################################################
# Writing and reading with ZarrIO
###############################################################################
class TestWriteConvention:

    def test_soft_link(self, tmp_path):
        path = tmp_path / "file.zarr"
        foofile, foo1 = make_foofile()
        foofile.foo_link = foo1
        with ZarrIO(str(path), manager=get_foo_buildmanager(), mode="w") as io:
            io.write(foofile)

        attrs = node_attrs(path, "/links")
        assert "_LINKS" not in attrs
        assert attrs[LINKS_REFERENCES_ATTR] == {"links": {"foo_link": {"ref": {"node": "../" + FOO1_PATH[1:]}}}}
        assert declares(attrs, LINKS_REFERENCES_CONVENTION)
        assert declares(attrs, REF_CONVENTION)
        root_attrs = node_attrs(path)
        assert declares(root_attrs, LINKS_REFERENCES_CONVENTION)
        assert declares(root_attrs, REF_CONVENTION)

        with ZarrIO(str(path), manager=get_foo_buildmanager(), mode="r") as io:
            read_foofile = io.read()
            read_foo1 = read_foofile.buckets["bucket1"].foos["foo1"]
            assert read_foofile.foo_link is read_foo1
            assert_is_foo1(read_foo1)

    def test_attribute_reference(self, tmp_path):
        path = tmp_path / "file.zarr"
        foofile, foo1 = make_foofile()
        foofile.foo_ref_attr = foo1
        with ZarrIO(str(path), manager=get_foo_buildmanager(), mode="w") as io:
            io.write(foofile)

        root_attrs = node_attrs(path)
        assert root_attrs["foo_ref_attr"] == {"ref": {"node": FOO1_PATH[1:]}}
        assert declares(root_attrs, REF_CONVENTION)
        assert declares(root_attrs, LINKS_REFERENCES_CONVENTION)

        with ZarrIO(str(path), manager=get_foo_buildmanager(), mode="r") as io:
            read_foofile = io.read()
            assert read_foofile.foo_ref_attr is read_foofile.buckets["bucket1"].foos["foo1"]

    def test_external_link(self, tmp_path):
        path1 = tmp_path / "data" / "file1.zarr"
        path2 = tmp_path / "data" / "file2.zarr"
        foofile, foo1 = make_foofile()
        with ZarrIO(str(path1), manager=get_foo_buildmanager(), mode="w") as io:
            io.write(foofile)

        manager = get_foo_buildmanager()
        with ZarrIO(str(path1), manager=manager, mode="r") as read_io:
            read_foofile = read_io.read()
            foofile2 = FooFile(foo_link=read_foofile.buckets["bucket1"].foos["foo1"])
            with ZarrIO(str(path2), manager=manager, mode="w") as write_io:
                write_io.write(foofile2)

        # The link identifies the other store by a URI relative to this store, so the two can be moved together
        attrs = node_attrs(path2, "/links")
        assert attrs[LINKS_REFERENCES_ATTR] == {
            "links": {"foo_link": {"ref": {"uri": "../file1.zarr", "node": FOO1_PATH}}}
        }

        with ZarrIO(str(path2), manager=get_foo_buildmanager(), mode="r") as io:
            read_foofile2 = io.read()
            assert read_foofile2.foo_link.container_source == str(path1.resolve())
            assert_is_foo1(read_foofile2.foo_link)

        moved = tmp_path / "moved"
        shutil.move(str(tmp_path / "data"), str(moved))
        with ZarrIO(str(moved / "file2.zarr"), manager=get_foo_buildmanager(), mode="r") as io:
            read_foofile2 = io.read()
            assert read_foofile2.foo_link.container_source == str((moved / "file1.zarr").resolve())
            assert_is_foo1(read_foofile2.foo_link)

    def test_external_dataset_link(self, tmp_path):
        """A Zarr array from another file is linked rather than copied"""
        path1 = tmp_path / "file1.zarr"
        path2 = tmp_path / "file2.zarr"
        foofile, foo1 = make_foofile()
        with ZarrIO(str(path1), manager=get_foo_buildmanager(), mode="w") as io:
            io.write(foofile)

        manager = get_foo_buildmanager()
        with ZarrIO(str(path1), manager=manager, mode="r") as read_io:
            read_foofile = read_io.read()
            foofile2 = FooFile(foofile_data=read_foofile.buckets["bucket1"].foos["foo1"].my_data)
            with ZarrIO(str(path2), manager=manager, mode="w") as write_io:
                write_io.write(foofile2)

        attrs = node_attrs(path2)
        assert attrs[LINKS_REFERENCES_ATTR] == {
            "links": {"foofile_data": {"ref": {"uri": "../file1.zarr", "node": FOO1_PATH + "/my_data"}}}
        }
        with ZarrIO(str(path2), manager=get_foo_buildmanager(), mode="r") as io:
            read_foofile2 = io.read()
            np.testing.assert_array_equal(read_foofile2.foofile_data[:], [1, 2, 3, 4, 5])

    def test_reference_dataset(self, tmp_path):
        path = tmp_path / "file.zarr"
        container = make_bazbucket()
        with ZarrIO(str(path), manager=get_baz_buildmanager(), mode="w") as io:
            io.write(container)

        attrs = node_attrs(path, "/baz_data")
        assert "_DTYPE" not in attrs
        assert attrs[LINKS_REFERENCES_ATTR] == {"references": True}
        assert declares(attrs, LINKS_REFERENCES_CONVENTION)
        assert node_values(path, "/baz_data") == ["../bazs/baz0", "../bazs/baz1", "../bazs/baz2"]
        assert declares(node_attrs(path), LINKS_REFERENCES_CONVENTION)

        with ZarrIO(str(path), manager=get_baz_buildmanager(), mode="r") as io:
            read_container = io.read()
            data = read_container.baz_data.data
            assert len(data) == 3
            for i in range(3):
                assert data[i] is read_container.bazs["baz%d" % i]
            assert list(data[0:2]) == [read_container.bazs["baz0"], read_container.bazs["baz1"]]

    def test_append_to_reference_dataset(self, tmp_path):
        """Appending to a dataset of references keeps the paths relative to the array"""
        path = tmp_path / "file.zarr"
        container = make_bazbucket(num_bazs=2)
        with ZarrIO(str(path), manager=get_baz_buildmanager(), mode="w") as io:
            io.write(container)

        with ZarrIO(str(path), manager=get_baz_buildmanager(), mode="a") as io:
            read_container = io.read()
            read_container.baz_data.data.append(read_container.bazs["baz0"])

        assert node_values(path, "/baz_data") == ["../bazs/baz0", "../bazs/baz1", "../bazs/baz0"]
        # The consolidated metadata predates the append
        zarr.consolidate_metadata(str(path))
        with ZarrIO(str(path), manager=get_baz_buildmanager(), mode="r") as io:
            read_container = io.read()
            assert len(read_container.baz_data.data) == 3
            assert read_container.baz_data.data[2] is read_container.bazs["baz0"]

    def test_builders(self, tmp_path):
        """Scalar, 1-D, null and compound references, written and read as builders"""
        path = tmp_path / "file.zarr"
        group = GroupBuilder("group")
        other = DatasetBuilder("other", np.arange(3))
        dataset = DatasetBuilder("dataset", np.arange(5), attributes={"target": ReferenceBuilder(other)})
        group.set_dataset(dataset)
        group.set_dataset(other)
        scalar = DatasetBuilder("scalar_ref", ReferenceBuilder(dataset), dtype="object")
        refs = DatasetBuilder("refs", [ReferenceBuilder(group), None, ReferenceBuilder(dataset)], dtype="object")
        compound = DatasetBuilder(
            "compound",
            [(1, "group", ReferenceBuilder(group)), (2, "dataset", ReferenceBuilder(dataset))],
            dtype=[
                {"name": "id", "dtype": "int"},
                {"name": "name", "dtype": str},
                {"name": "reference", "dtype": "object"},
            ],
        )
        tables = GroupBuilder("tables", datasets={"scalar_ref": scalar, "refs": refs, "compound": compound})
        root = GroupBuilder("root", groups={"group": group, "tables": tables})

        writer = ZarrIO(str(path), mode="w")
        writer.open()
        writer.write_builder(root)
        writer.close()

        assert node_values(path, "/tables/scalar_ref") == ["../../group/dataset"]
        assert node_values(path, "/tables/refs") == ["../../group", "", "../../group/dataset"]
        compound_attrs = node_attrs(path, "/tables/compound")
        assert "_REFERENCE_FIELDS" not in compound_attrs
        assert compound_attrs[LINKS_REFERENCES_ATTR] == {"references": ["reference"]}
        compound_values = zarr.open_group(str(path), mode="r")["tables/compound"][...]
        assert [str(v) for v in compound_values["reference"]] == ["../../group", "../../group/dataset"]
        dataset_attrs = node_attrs(path, "/group/dataset")
        assert dataset_attrs["target"] == {"ref": {"node": "../other"}}
        assert declares(dataset_attrs, REF_CONVENTION)

        reader = ZarrIO(str(path), mode="r")
        reader.open()
        read_root = reader.read_builder()
        read_group = read_root["group"]
        read_dataset = read_group["dataset"]
        read_tables = read_root["tables"]
        assert read_dataset.attributes["target"] is read_group["other"]
        assert CONVENTIONS_ATTR not in read_dataset.attributes
        assert CONVENTIONS_ATTR not in read_root.attributes

        assert read_tables["scalar_ref"].dtype == DatasetBuilder.OBJECT_REF_TYPE
        assert isinstance(read_tables["scalar_ref"].data, ReferenceBuilder)
        assert read_tables["scalar_ref"].data.builder is read_dataset

        assert read_tables["refs"].dtype == DatasetBuilder.OBJECT_REF_TYPE
        assert isinstance(read_tables["refs"].data, BuilderZarrReferenceDataset)
        assert read_tables["refs"].data[0] is read_group
        assert read_tables["refs"].data[1] is None
        assert read_tables["refs"].data[2] is read_dataset

        read_compound = read_tables["compound"]
        assert read_compound.dtype[2] == {"name": "reference", "dtype": DatasetBuilder.OBJECT_REF_TYPE}
        rows = read_compound.data[:]
        assert list(rows["id"]) == [1, 2]
        assert rows["reference"][0] is read_group
        assert rows["reference"][1] is read_dataset
        reader.close()

    def test_no_links_or_references(self, tmp_path):
        """A file without links or references registers no conventions"""
        path = tmp_path / "file.zarr"
        foofile, _ = make_foofile()
        with ZarrIO(str(path), manager=get_foo_buildmanager(), mode="w") as io:
            io.write(foofile)
        assert CONVENTIONS_ATTR not in node_attrs(path)


###############################################################################
# Reading files in the hdmf-zarr 0.14 layout
###############################################################################
class TestRead014Layout:

    def test_link_and_attribute_reference(self, tmp_path):
        path = tmp_path / "file.zarr"
        foofile, foo1 = make_foofile()
        foofile.foo_link = foo1
        foofile.foo_ref_attr = foo1
        with ZarrIO(str(path), manager=get_foo_buildmanager(), mode="w") as io:
            io.write(foofile)
        rewrite_as_0_14_layout(path)

        root_attrs = node_attrs(path)
        assert CONVENTIONS_ATTR not in root_attrs
        assert root_attrs["foo_ref_attr"] == {"_REFERENCE": {"source": ".", "path": FOO1_PATH}}
        links_attrs = node_attrs(path, "/links")
        assert LINKS_REFERENCES_ATTR not in links_attrs
        assert links_attrs["_LINKS"] == [{"source": ".", "path": FOO1_PATH, "name": "foo_link"}]

        with ZarrIO(str(path), manager=get_foo_buildmanager(), mode="r") as io:
            read_foofile = io.read()
            read_foo1 = read_foofile.buckets["bucket1"].foos["foo1"]
            assert read_foofile.foo_link is read_foo1
            assert read_foofile.foo_ref_attr is read_foo1
            assert_is_foo1(read_foo1)

    def test_reference_dataset(self, tmp_path):
        path = tmp_path / "file.zarr"
        with ZarrIO(str(path), manager=get_baz_buildmanager(), mode="w") as io:
            io.write(make_bazbucket())
        rewrite_as_0_14_layout(path)

        attrs = node_attrs(path, "/baz_data")
        assert attrs["_DTYPE"] == "object_reference"
        assert LINKS_REFERENCES_ATTR not in attrs and CONVENTIONS_ATTR not in attrs
        assert node_values(path, "/baz_data") == ["/bazs/baz0", "/bazs/baz1", "/bazs/baz2"]
        with ZarrIO(str(path), manager=get_baz_buildmanager(), mode="r") as io:
            read_container = io.read()
            for i in range(3):
                assert read_container.baz_data.data[i] is read_container.bazs["baz%d" % i]

    def test_export_to_convention(self, tmp_path):
        """A file in the 0.14 layout is exported with the convention"""
        path1 = tmp_path / "file1.zarr"
        path2 = tmp_path / "file2.zarr"
        foofile, foo1 = make_foofile()
        foofile.foo_link = foo1
        foofile.foo_ref_attr = foo1
        with ZarrIO(str(path1), manager=get_foo_buildmanager(), mode="w") as io:
            io.write(foofile)
        rewrite_as_0_14_layout(path1)

        with ZarrIO(str(path1), manager=get_foo_buildmanager(), mode="r") as read_io:
            with ZarrIO(str(path2), mode="w") as export_io:
                export_io.export(src_io=read_io)

        assert node_attrs(path2)["foo_ref_attr"] == {"ref": {"node": FOO1_PATH[1:]}}
        links_attrs = node_attrs(path2, "/links")
        assert "_LINKS" not in links_attrs
        assert links_attrs[LINKS_REFERENCES_ATTR] == {"links": {"foo_link": {"ref": {"node": "../" + FOO1_PATH[1:]}}}}

        with ZarrIO(str(path2), manager=get_foo_buildmanager(), mode="r") as io:
            read_foofile = io.read()
            read_foo1 = read_foofile.buckets["bucket1"].foos["foo1"]
            assert read_foofile.foo_link is read_foo1
            assert read_foofile.foo_ref_attr is read_foo1
            assert_is_foo1(read_foo1)
            assert read_foofile.foo_link.container_source == str(path2.resolve())


###############################################################################
# Reading files written by other writers of the convention
###############################################################################
def write_convention_file(path, other_path):
    """
    Write by hand a file in the layout that VirtualiZarr writes for an HDF5 file with links and references:
    relative paths, an empty string for a null reference, a ``file://`` URI for a link to another store,
    and a registration that matches the convention by its uuid.
    """
    conventions = [VIRTUALIZARR_LINKS_REFERENCES_CONVENTION, REF_CONVENTION]

    other = zarr.open_group(str(other_path), mode="w")
    other.create_group("x").create_array("values", data=np.arange(4))

    root = zarr.open_group(str(path), mode="w")
    root.attrs[CONVENTIONS_ATTR] = conventions
    a = root.create_group("a")
    a.create_array("data", data=np.arange(3))

    b = root.create_group("b")
    b.attrs.update(
        {
            CONVENTIONS_ATTR: conventions,
            LINKS_REFERENCES_ATTR: {
                "links": {
                    "data_link": {"ref": {"node": "../a/data"}},
                    "external": {"ref": {"uri": Path(other_path).resolve().as_uri(), "node": "/x"}},
                    "missing": {"ref": {"node": "../does_not_exist"}},
                }
            },
            "target": {"ref": {"node": "../a"}},
        }
    )

    refs = root.create_array("refs", data=np.array(["../a/data", "", "../b"], dtype=np.dtypes.StringDType()))
    refs.attrs.update(
        {CONVENTIONS_ATTR: [VIRTUALIZARR_LINKS_REFERENCES_CONVENTION], LINKS_REFERENCES_ATTR: {"references": True}}
    )

    # Undeclared, so the attributes are not links or references
    c = root.create_group("c")
    c.attrs.update(
        {
            LINKS_REFERENCES_ATTR: {"links": {"not_a_link": {"ref": {"node": "../a"}}}},
            "not_a_reference": {"ref": {"node": "../a"}},
        }
    )

    # Links in both layouts on one group
    m = root.create_group("m")
    m.attrs.update(
        {
            "_LINKS": [{"name": "old_link", "source": ".", "path": "/a"}],
            CONVENTIONS_ATTR: conventions,
            LINKS_REFERENCES_ATTR: {"links": {"new_link": {"ref": {"node": "../a/data"}}}},
        }
    )
    zarr.consolidate_metadata(str(path))


class TestReadConvention:

    @pytest.fixture
    def read_root(self, tmp_path):
        path = tmp_path / "file.zarr"
        other_path = tmp_path / "other.zarr"
        write_convention_file(path, other_path)
        reader = ZarrIO(str(path), mode="r")
        reader.open()
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            root = reader.read_builder()
        yield root, caught, other_path
        reader.close()

    def test_links(self, read_root):
        root, _, _ = read_root
        links = root["b"].links
        assert isinstance(links["data_link"], LinkBuilder)
        assert links["data_link"].builder is root["a"]["data"]

    def test_link_to_other_store(self, read_root):
        root, _, other_path = read_root
        external = root["b"].links["external"].builder
        assert external.name == "x"
        assert external.source == str(Path(other_path).resolve())
        np.testing.assert_array_equal(external["values"].data[:], np.arange(4))

    def test_dangling_link_is_absent(self, read_root):
        root, caught, _ = read_root
        assert "missing" not in root["b"].links
        messages = [str(w.message) for w in caught]
        assert any("Ignoring link 'missing'" in m for m in messages)

    def test_attribute_reference(self, read_root):
        root, _, _ = read_root
        assert root["b"].attributes["target"] is root["a"]
        assert LINKS_REFERENCES_ATTR not in root["b"].attributes
        assert CONVENTIONS_ATTR not in root["b"].attributes
        assert CONVENTIONS_ATTR not in root.attributes

    def test_reference_dataset(self, read_root):
        root, _, _ = read_root
        refs = root["refs"]
        assert refs.dtype == DatasetBuilder.OBJECT_REF_TYPE
        assert refs.data[0] is root["a"]["data"]
        assert refs.data[1] is None
        assert refs.data[2] is root["b"]

    def test_undeclared_attributes_are_kept(self, read_root):
        root, _, _ = read_root
        c = root["c"]
        assert len(c.links) == 0
        assert c.attributes[LINKS_REFERENCES_ATTR] == {"links": {"not_a_link": {"ref": {"node": "../a"}}}}
        assert c.attributes["not_a_reference"] == {"ref": {"node": "../a"}}

    def test_links_in_both_layouts(self, read_root):
        root, _, _ = read_root
        links = root["m"].links
        assert set(links) == {"old_link", "new_link"}
        assert links["old_link"].builder is root["a"]
        assert links["new_link"].builder is root["a"]["data"]

    def test_dangling_attribute_reference_raises(self, tmp_path):
        path = tmp_path / "file.zarr"
        root = zarr.open_group(str(path), mode="w")
        root.attrs.update({CONVENTIONS_ATTR: [REF_CONVENTION], "target": {"ref": {"node": "does_not_exist"}}})
        reader = ZarrIO(str(path), mode="r")
        reader.open()
        with pytest.raises(ValueError, match="does_not_exist"):
            reader.read_builder()
        reader.close()


###############################################################################
# NWB
###############################################################################
class TestNWB:

    @pytest.fixture
    def nwbfile(self):
        pynwb = pytest.importorskip("pynwb")
        from pynwb.ecephys import ElectricalSeries
        from pynwb.testing.mock.file import mock_NWBFile

        nwbfile = mock_NWBFile()
        device = nwbfile.create_device(name="probe")
        group = nwbfile.create_electrode_group(name="shank0", description="a shank", location="CA1", device=device)
        for _ in range(3):
            nwbfile.add_electrode(group=group, location="CA1")
        region = nwbfile.create_electrode_table_region([0, 2], "two electrodes")
        es = ElectricalSeries(name="es", data=np.zeros((5, 2)), electrodes=region, rate=10.0)
        nwbfile.add_acquisition(es)
        # The timeseries column of the epochs table is a compound dataset with a reference field
        nwbfile.add_epoch(0.0, 0.5, timeseries=[es])
        assert pynwb is not None
        return nwbfile

    @staticmethod
    def check_layout(path):
        links = node_attrs(path, "/general/extracellular_ephys/shank0")[LINKS_REFERENCES_ATTR]["links"]
        assert links["device"] == {"ref": {"node": "../../devices/probe"}}
        group_column = "/general/extracellular_ephys/electrodes/group"
        assert node_attrs(path, group_column)[LINKS_REFERENCES_ATTR] == {"references": True}
        assert node_values(path, group_column) == ["../../shank0"] * 3
        assert node_attrs(path, "/acquisition/es/electrodes")["table"] == {
            "ref": {"node": "../../../general/extracellular_ephys/electrodes"}
        }
        assert node_attrs(path, "/intervals/epochs/timeseries")[LINKS_REFERENCES_ATTR] == {"references": ["timeseries"]}
        rows = zarr.open_group(str(path), mode="r", use_consolidated=False)["intervals/epochs/timeseries"][...]
        assert [str(v) for v in rows["timeseries"]] == ["../../../acquisition/es"]

    @staticmethod
    def check_read(path):
        from hdmf_zarr import NWBZarrIO

        with NWBZarrIO(str(path), mode="r") as io:
            read_nwbfile = io.read()
            group = read_nwbfile.electrode_groups["shank0"]
            assert group.device is read_nwbfile.devices["probe"]
            assert all(g is group for g in read_nwbfile.electrodes["group"][:])
            electrodes = read_nwbfile.acquisition["es"].electrodes
            assert electrodes.table is read_nwbfile.electrodes
            np.testing.assert_array_equal(electrodes.data[:], [0, 2])
            epoch_timeseries = read_nwbfile.epochs["timeseries"][0]
            assert epoch_timeseries[0].timeseries is read_nwbfile.acquisition["es"]

    def test_roundtrip(self, nwbfile, tmp_path):
        from hdmf_zarr import NWBZarrIO

        path = tmp_path / "file.nwb.zarr"
        with NWBZarrIO(str(path), mode="w") as io:
            io.write(nwbfile)
        self.check_layout(path)
        self.check_read(path)

    def test_export_from_hdf5(self, nwbfile, tmp_path):
        from pynwb import NWBHDF5IO
        from hdmf_zarr import NWBZarrIO

        hdf5_path = tmp_path / "file.nwb"
        path = tmp_path / "file.nwb.zarr"
        with NWBHDF5IO(str(hdf5_path), mode="w") as io:
            io.write(nwbfile)
        with NWBHDF5IO(str(hdf5_path), mode="r") as hdf5_io:
            with NWBZarrIO(str(path), mode="w") as io:
                io.export(src_io=hdf5_io, write_args={"link_data": False})
        self.check_layout(path)
        self.check_read(path)

    def test_read_0_14_layout(self, nwbfile, tmp_path):
        from hdmf_zarr import NWBZarrIO

        path = tmp_path / "file.nwb.zarr"
        with NWBZarrIO(str(path), mode="w") as io:
            io.write(nwbfile)
        rewrite_as_0_14_layout(path)

        assert node_attrs(path, "/general/extracellular_ephys/shank0")["_LINKS"] == [
            {"source": ".", "path": "/general/devices/probe", "name": "device"}
        ]
        group_column = "/general/extracellular_ephys/electrodes/group"
        assert node_attrs(path, group_column)["_DTYPE"] == "object_reference"
        assert node_values(path, group_column) == ["/general/extracellular_ephys/shank0"] * 3
        assert node_attrs(path, "/intervals/epochs/timeseries")["_REFERENCE_FIELDS"] == ["timeseries"]
        self.check_read(path)


class TestRemoteUri:
    """A link held by a remote store may not leave the bucket/container, or the host for HTTP, of that store."""

    base = "s3://bucket/data/file2.zarr"

    @pytest.mark.parametrize(
        "uri, expected",
        [
            ("../file1.zarr", "s3://bucket/data/file1.zarr"),
            ("s3://bucket/other/file1.zarr", "s3://bucket/other/file1.zarr"),
        ],
    )
    def test_allowed(self, uri, expected):
        assert _resolve_remote_uri(self.base, uri) == expected

    @pytest.mark.parametrize(
        "uri",
        [
            "s3://other/file1.zarr",
            "s3://bucket/../other/file1.zarr",
            "https://bucket/file1.zarr",
            "file:///data/file1.zarr",
            "../../../other/file1.zarr",
            "/data/file1.zarr",
        ],
    )
    def test_refused(self, uri):
        with pytest.raises(ValueError):
            _resolve_remote_uri(self.base, uri)

    def test_query_is_kept(self):
        assert _resolve_remote_uri("https://host/file2.zarr?sig=1", "../file1.zarr") == (
            "https://host/file1.zarr?sig=1"
        )


def test_registrations_of_other_conventions_are_kept(tmp_path):
    """Other registrations are kept next to those ZarrIO writes, on the node and through a rewrite."""
    other = {"uuid": "00000000-0000-0000-0000-000000000000", "name": "other"}
    target = GroupBuilder("target", attributes={"x": 1})
    holder = GroupBuilder(
        "holder",
        groups={"target": target},
        datasets={"data": DatasetBuilder("data", [1, 2])},
        links={"link": LinkBuilder(target, "link")},
        attributes={"ref": target, CONVENTIONS_ATTR: [other]},
    )
    first, second = str(tmp_path / "first.zarr"), str(tmp_path / "second.zarr")
    with ZarrIO(first, mode="w") as io:
        io.write_builder(GroupBuilder("root", groups={"holder": holder}))
    with ZarrIO(first, mode="r") as io:
        builder = io.read_builder()
        assert builder["holder"].attributes[CONVENTIONS_ATTR] == [other]
        with ZarrIO(second, mode="w") as export_io:
            export_io.write_builder(builder, export_source=io.source)
    for path in (first, second):
        attrs = dict(zarr.open_group(path, mode="r")["holder"].attrs)
        assert other in attrs[CONVENTIONS_ATTR]
        assert declares(attrs, LINKS_REFERENCES_CONVENTION) and declares(attrs, REF_CONVENTION)
