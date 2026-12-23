# HDMF-ZARR Changelog

## Upcoming

### Changes
* **Attributes that are `NaN` or infinite are now stored as valid JSON:** `ZarrIO` follows the [Non-Finite Attributes Zarr convention](https://github.com/hdmf-dev/zarr-non-finite-attributes). A number that is not finite is written as the string `"NaN"`, `"Infinity"`, or `"-Infinity"`, a string with the same characters is escaped with the prefix `_str_`, and the Group or Dataset registers the convention in `zarr_conventions`. Files written this way can be opened by Zarr implementations that use a strict JSON parser, such as zarrita.js and Icechunk. Files written by hdmf-zarr 0.14.0, which hold the bare tokens `NaN` and `Infinity`, are still read. hdmf-zarr 0.14.0 reads the new encoding as strings, so a file that has such an attribute needs this release or later to be read. @bendichter [#408](https://github.com/hdmf-dev/hdmf-zarr/pull/408)
* **Attributes that are bytes and not valid UTF-8 can now be written:** they used to raise a `TypeError`. `ZarrIO` stores them following the [Bytes Attributes Zarr convention](https://github.com/hdmf-dev/zarr-bytes-attributes): bytes are written as `"base64:"` followed by the bytes in base64, a string that begins with `base64:` is escaped with the prefix `_str_`, and the Group or Dataset registers the convention in `zarr_conventions`. Byte strings that are valid UTF-8 are written as text, as before. Attributes stored this way, including by shadowzarr, are read back as bytes. @bendichter [#412](https://github.com/hdmf-dev/hdmf-zarr/pull/412)

## 0.14.1 (December 17, 2026)

### Fixed
- Fixed `ZarrV2IO` not reading pickled datasets with `allow_pickle=True` on numcodecs 0.15.2, 0.16.6 and 0.17.1. @h-mayorquin [#414](https://github.com/hdmf-dev/hdmf-zarr/pull/414)
- Fixed `ZarrV2IO` failing with "Found bad link" on a ragged column that zarr v3 cannot parse, such as the pickled `timeseries` column of a trials table. @h-mayorquin [#415](https://github.com/hdmf-dev/hdmf-zarr/pull/415)
- Fixed reading cached specs stored as an array of one string instead of a scalar string. Some HDF5 NWB files cache their specs this way, and a Zarr store made from such a file without rewriting it, e.g., by virtualizing it, keeps the shape. `ZarrSpecReader` now unpacks these, as `H5SpecReader` in HDMF does. @bendichter [#418](https://github.com/hdmf-dev/hdmf-zarr/pull/418)
- Fixed `r-`, `r+`, and `a` using stale consolidated metadata instead of current store contents and cached namespaces, including legacy `ZarrV2IO` reads in `r-` mode. Namespace loaders now accept `use_consolidated=False` to force the same fresh view. @dhairyajangir [#426](https://github.com/hdmf-dev/hdmf-zarr/pull/426)
- Fixed resolving a link to another store (e.g., `source: "../other.nwb.zarr"`) when reading from a remote store, which previously resolved inside the current store. Remote link sources must now be relative paths that stay within the current bucket/container (or host for HTTP); other sources raise a `ValueError`. @cboulay [#413](https://github.com/hdmf-dev/hdmf-zarr/pull/413)

## 0.14.0 (September 22, 2026)

This release marks a major transition for `hdmf-zarr`, updating the core storage format from Zarr v2 to the new Zarr v3 standard. As part of this transition, `hdmf-zarr` has adopted the unified Zarr v3 storage convention developed in collaboration with Zindi and LINDI.

### Migration Notes (Zarr V2 to V3)
- **Zarr V3 Standard:** The primary `ZarrIO` and `NWBZarrIO` classes now write and read Zarr v3 format exclusively, using `zarr-python` v3.
- **Legacy Zarr V2 Support:** Legacy Zarr v2 files cannot be read by `ZarrIO` directly. Instead, use the newly added `ZarrV2IO` and `NWBZarrV2IO` backends to read them. Attempting to open a v2 file with `ZarrIO` will now raise a clear error directing users to the v2 classes.
- **Migration Path:** To migrate existing files to the new format, you can use `NWBZarrV2IO.export_to_v3(...)` or the one-shot `NWBZarrV2IO.convert_to_v3(...)` static helper to efficiently convert NWB Zarr v2 files to Zarr v3.
- **Forward Compatibility:** Files written by this release are Zarr v3 and cannot be opened by `hdmf-zarr` 0.13 or earlier, which require `zarr<3`. Upgrade to `hdmf-zarr` 0.14 in order to read Zarr v3 files written with `hdmf-zarr`.

### Changes
The core functionality has been overhauled to transition to Zarr V3, including structural, encoding, and reading changes.
* **Updated `ZarrIO` to use Zarr V3:** The primary `ZarrIO` and `NWBZarrIO` classes now write and read Zarr v3 format exclusively, using `zarr-python` v3. (see list of contributors and related pull requests below)
* **Adopted New Storage Convention:** Adopted the unified Zarr v3 storage convention shared with Zindi/LINDI. Links are stored in a `_LINKS` attribute on the parent group, dataset types in `_DTYPE` and `_REFERENCE_FIELDS`. Scalar datasets, including scalar object references and scalar compound datasets, are stored as zero-dimensional arrays with shape `()`, matching `HDF5IO`, and are read back as scalars. Attribute references are formatted as `{"_REFERENCE": {"source", "path"}}`, while references in datasets are plain target path strings. `ZarrReference` removes unused `object_id` and `source_object_id` keys. A Zarr v3 store generated by Zindi from an HDF5 NWB file can now be read directly with `NWBZarrIO`. @bendichter [#336](https://github.com/hdmf-dev/hdmf-zarr/pull/336) [#325](https://github.com/hdmf-dev/hdmf-zarr/pull/325)
* **Aligned `ZarrDataIO` with the Zarr v3 codec API:** The `compressor` argument is renamed to `compressors`, the `serializer` (`ArrayBytesCodec`) slot is now directly accessible, and `filters` only applies to `ArrayArrayCodec`. @h-mayorquin [#369](https://github.com/hdmf-dev/hdmf-zarr/pull/369)
* **Support dataset sharding via `ZarrDataIO`:** Added new `shards` argument to `ZarrDataIO` to define custom sharding properties, including support for automatic sharding and guarded parallel iterator writes. @h-mayorquin @alejoe91 [#374](https://github.com/hdmf-dev/hdmf-zarr/pull/374) [#372](https://github.com/hdmf-dev/hdmf-zarr/pull/372)
* **Requirements Changes:** Bumped minimum required Python version to 3.12 and Zarr-Python dependency to `>=3.4.0` due to backwards-incompatible changes in Zarr v3 structured data types and bug fixes in Zarr-Python 3.4.0. Also bumped `hdmf` to `>=6.2.0`, `numpy` to `>=2.2.3` (earlier versions write bytes in string datasets as their Python representation, e.g., `"b'ok'"`, instead of decoding them), and `pynwb` to `>=4.2.0`, and removed the `numcodecs<0.16.0` upper bound. @oruebel @rly [#373](https://github.com/hdmf-dev/hdmf-zarr/pull/373) [#382](https://github.com/hdmf-dev/hdmf-zarr/pull/382) [#402](https://github.com/hdmf-dev/hdmf-zarr/pull/402) [#404](https://github.com/hdmf-dev/hdmf-zarr/pull/404)
* **Removed the `synchronizer` argument:** `ZarrIO` and `NWBZarrIO` no longer accept a `synchronizer` argument, and the `ZarrIO.synchronizer` property is removed. zarr-python v3 does not provide the synchronizer mechanism this wrapped. Passing `synchronizer=...` raises `TypeError`.
* **Removed the `object_codec_class` argument:** `ZarrIO` and `NWBZarrIO` no longer accept an `object_codec_class` argument, and the `ZarrIO.object_codec_class` property is removed. References, cached specs, and compound datasets are serialized as JSON in `StringDType` arrays, so there is no object codec to select. Passing `object_codec_class=...` raises `TypeError`.
* **Removed the `extensions` argument (breaking):** `NWBZarrIO` and `NWBZarrV2IO` no longer accept an `extensions` argument, matching the removal of the same argument from `NWBHDF5IO` in PyNWB 4.0.0. Load the cached namespaces from the file (the default, `load_namespaces=True`) or pass a prebuilt `manager` instead. Passing `extensions=...` raises `TypeError`. @rly [#399](https://github.com/hdmf-dev/hdmf-zarr/pull/399)
* **Supported store classes:** `SUPPORTED_ZARR_STORES` covers `LocalStore`, `FsspecStore`, and any other zarr v3 `Store` subclass. Reading a remote store requires fsspec, which `pip install hdmf-zarr[full]` installs. `DirectoryStore`, `NestedDirectoryStore`, and `TempStore` do not exist in zarr-python v3, so code that constructs one needs to use `LocalStore` instead.
* **Remote write:** Passing `storage_options` is supported only with `mode="r"`. Writing an NWB Zarr file directly to a remote store is not currently supported and raises `ValueError`.

### Added
Added support for reading and converting existing data using Zarr V2:
* **Zarr V2 Legacy Read Support:** Added `ZarrV2IO` and `NWBZarrV2IO` read-only backends for interacting with legacy Zarr v2 files. Opening a Zarr v2 file with `ZarrIO` directly will now raise a clear error message directing users to the appropriate legacy reader. @alejoe91 [#349](https://github.com/hdmf-dev/hdmf-zarr/pull/349)
* **Migration Helpers:** Added helpers `NWBZarrV2IO.export_to_v3` and `NWBZarrV2IO.convert_to_v3` to conveniently convert legacy Zarr v2 files to Zarr v3. @alejoe91 [#349](https://github.com/hdmf-dev/hdmf-zarr/pull/349)

### Fixes
Addressed the following bugs that are independent of the migration to Zarr V3:
* Fixed bug where `ZarrIO.generate_dataset_html` would raise an error when called with a non-Zarr object. @oruebel [#355](https://github.com/hdmf-dev/hdmf-zarr/pull/355)
* Fixed bug where a compound dtype field declared with the spec type `uint` (or `short`) was written as `float64`. @ehennestad [#365](https://github.com/hdmf-dev/hdmf-zarr/pull/365)
* Fixed bug where writing a scalar dataset with a compound dtype, such as `ElectrodeGroup.position`, raised `IndexError`. @rly [#277](https://github.com/hdmf-dev/hdmf-zarr/issues/277)
* Reading or writing a scalar dataset with a compound dtype that has a reference field raises `NotImplementedError`. This combination is not supported. @rly [#391](https://github.com/hdmf-dev/hdmf-zarr/pull/391)
* Fixed the S3 streaming tutorial catching every exception from its read, which let the gallery tests pass without reading the file. It now skips the read only when fsspec is not installed or the network is unavailable. @rly [#400](https://github.com/hdmf-dev/hdmf-zarr/pull/400)

### Contributors
This release was made possible by the efforts of @bendichter, @alejoe91, @h-mayorquin, @ehennestad, @rly, and @oruebel.

### Related Pull Requests
- [#325](https://github.com/hdmf-dev/hdmf-zarr/pull/325) : Migrate hdmf-zarr from zarr-python v2 to v3
- [#336](https://github.com/hdmf-dev/hdmf-zarr/pull/336) : Adopt unified Zarr v3 convention for hdmf-zarr/Zindi interop
- [#363](https://github.com/hdmf-dev/hdmf-zarr/pull/363) : Fix Zarr-to-HDF5 export deadlock
- [#365](https://github.com/hdmf-dev/hdmf-zarr/pull/365) : Resolve compound fields declared `uint` instead of writing them as float64
- [#366](https://github.com/hdmf-dev/hdmf-zarr/pull/366) : Review and propose changes to v3 integration
- [#367](https://github.com/hdmf-dev/hdmf-zarr/pull/367) : Rebuild a resolved compound row as a record instead of a list
- [#368](https://github.com/hdmf-dev/hdmf-zarr/pull/368) : Decode a zarr v2 compound that holds an object field
- [#369](https://github.com/hdmf-dev/hdmf-zarr/pull/369) : Align `ZarrDataIO` with the new zarr version 3 codec API
- [#370](https://github.com/hdmf-dev/hdmf-zarr/pull/370) : Raise instead of truncating when a compound string field is narrower than the data
- [#372](https://github.com/hdmf-dev/hdmf-zarr/pull/372) : Add support for custom sharding properties
- [#373](https://github.com/hdmf-dev/hdmf-zarr/pull/373) : Increase Zarr and Python minimum versions
- [#374](https://github.com/hdmf-dev/hdmf-zarr/pull/374) : Support automatic shards and guard parallel iterator writes
- [#382](https://github.com/hdmf-dev/hdmf-zarr/pull/382) : Fill CHANGELOG gaps and close doc and test gaps from the v3 migration review
- [#393](https://github.com/hdmf-dev/hdmf-zarr/pull/393) : Report a Zarr v2 file in every mode, and improve `allow_pickle` discoverability and the error for the renamed `compressor` argument
- [#396](https://github.com/hdmf-dev/hdmf-zarr/pull/396) : Name the dataset when a value is not valid UTF-8, and correct the `dtype` spec values and compound data types in the docs
- [#397](https://github.com/hdmf-dev/hdmf-zarr/pull/397) : Write a text dataset in one assignment instead of one per element
- [#399](https://github.com/hdmf-dev/hdmf-zarr/pull/399) : Remove the `extensions` argument from `NWBZarrIO` and `NWBZarrV2IO`
- [#400](https://github.com/hdmf-dev/hdmf-zarr/pull/400) : Remove code for zarr<3.3 and fix issues found along the way
- [#402](https://github.com/hdmf-dev/hdmf-zarr/pull/402) : Require zarr>=3.4.0
- [#404](https://github.com/hdmf-dev/hdmf-zarr/pull/404) : Prepare for release of HDMF-Zarr 0.14.0


## 0.13.0 (June 22, 2026)

### Added
- Added `ZarrIO.generate_dataset_html` method to generate rich HTML representations of Zarr arrays for display in Jupyter notebooks. @rly [#306](https://github.com/hdmf-dev/hdmf-zarr/pull/306)
- Added S3 streaming tutorial with consolidated metadata guidance. @rly @oruebel [#308](https://github.com/hdmf-dev/hdmf-zarr/pull/308) [#330](https://github.com/hdmf-dev/hdmf-zarr/pull/330)

### Fixed
- Fixed zarr array `.info` property to display compression data ("No. bytes stored" and "Storage ratio") when using consolidated metadata stores by patching `ConsolidatedMetadataStore.getsize()` to query the underlying chunk store. @rly [#305](https://github.com/hdmf-dev/hdmf-zarr/pull/305)
- Fixed bug where the cached spec was not included in consolidated metadata when exporting using `ZarrIO`. @rly [#315](https://github.com/hdmf-dev/hdmf-zarr/pull/315)
- Fixed bug where consolidated metadata was always written by `ZarrIO`. @rly [#315](https://github.com/hdmf-dev/hdmf-zarr/pull/315)
- Fixed bug where the `specifications` group and its contents were read during `ZarrIO.read_builder`. @rly [#322](https://github.com/hdmf-dev/hdmf-zarr/pull/322)
- Fixed issue with `tox.ini` configuration. @rly [#326](https://github.com/hdmf-dev/hdmf-zarr/pull/326)
- Fixed `ZarrIO.is_remote()` returning `False` for remote stores using consolidated metadata, which caused `resolve_ref` to mangle HTTPS URLs and fail with `PathNotFoundError` when reading links. @rly [#328](https://github.com/hdmf-dev/hdmf-zarr/pull/328)
- Fixed `ZarrIO.resolve_ref` failing with `PathNotFoundError: nothing found at path ''` when resolving self-references (`source == "."`) over fsspec-backed stores. The function now short-circuits the `"."` case and reuses the already-open file instead of re-opening the URL as if it were an external store. Affects every non-trivial NWB Zarr file read over HTTPS, S3, GCS, or any other fsspec scheme. @h-mayorquin [#348](https://github.com/hdmf-dev/hdmf-zarr/pull/348)

### Changed
- Replaced `requirements-min.txt` with `uv pip install --resolution lowest-direct` in tox and converted `test` and `docs` from optional dependencies to dependency groups (PEP 735), making the project compatible with uv. @h-mayorquin [#327](https://github.com/hdmf-dev/hdmf-zarr/pull/327)
- Updated documentation about how the `zarr_dtype` attribute is used to specify a compound dtype (structured array) for a dataset. @rly [#313](https://github.com/hdmf-dev/hdmf-zarr/pull/313)
- Dropped testing for Python 3.9. @rly [#298](https://github.com/hdmf-dev/hdmf-zarr/pull/298)
- Added support for Python 3.14. @rly [#298](https://github.com/hdmf-dev/hdmf-zarr/pull/298)
- Updated HDF5 to Zarr conversion tutorial and test data to use a more modern file. @rly [#312](https://github.com/hdmf-dev/hdmf-zarr/pull/312)


## 0.12.0 (October 8, 2025)

### Changed
- Renamed `ZarrIO.file` property to `ZarrIO._file` to be consistent with PyNWB validator. @rly [#294](https://github.com/hdmf-dev/hdmf-zarr/pull/294)
- When loading namespaces with `ZarrIO`, all namespaces are now passed to `namespace_catalog.load_namespaces` to handle ordering of loading and detection of version conflicts, to be consistent with `HDF5IO`. @rly [#294](https://github.com/hdmf-dev/hdmf-zarr/pull/294)
- Renamed test module `tests/unit/utils.py` to `tests/unit/helpers/utils.py`. [#292](https://github.com/hdmf-dev/hdmf-zarr/pull/292)
- Bumped minimum required version of `numcodecs` to 0.12.0 to address installation issues with Python 3.9 on MacOS. @rly [#299](https://github.com/hdmf-dev/hdmf-zarr/pull/299)

### Added
- Added `ZarrIO.load_namespaces_io` method to load namespaces from a given Zarr group into a given `NamespaceCatalog`. @rly [#292](https://github.com/hdmf-dev/hdmf-zarr/pull/292)


## 0.11.3 (August 8, 2025)

### Added
- Cache consolidated metadata in `ZarrIO` to avoid repeated metadata reads, significantly improving performance for datasets with many references. @rly [#290](https://github.com/hdmf-dev/hdmf-zarr/pull/290)


## 0.11.2 (July 28, 2025)

### Added
* Added `ZarrDataIO.get_io_params`. @rly [#282](https://github.com/hdmf-dev/hdmf-zarr/pull/282)

### Fixed
* Fixed saving of the cached specs in the consolidated metadata. @stephprince [#274](https://github.com/hdmf-dev/hdmf-zarr/pull/274)
* Fixed writing of compound dtype datasets. @mavaylon1 [#276](https://github.com/hdmf-dev/hdmf-zarr/pull/276)
* Fixed pixel mask data shape expansion bug in `__list_fill__` method that was incorrectly duplicating compound data type values during export operations. @pauladkisson [#280](https://github.com/hdmf-dev/hdmf-zarr/pull/280)


## 0.11.1 (April 8, 2025)

### Changed
* Added scipy to optional dependencies to be compatible with HDMF 4.0. @rly [#261](https://github.com/hdmf-dev/hdmf-zarr/pull/261)
* Restricted numcodecs dependency to <0.16 due to incompatibility with the latest zarr<3 version. @rly [#270](https://github.com/hdmf-dev/hdmf-zarr/pull/270)

## 0.11.0 (January 17, 2025)

### Changed
* Adopted changelog format conventions: https://keepachangelog.com/en/1.0.0/ . @rly [#254](https://github.com/hdmf-dev/hdmf-zarr/pull/254)
* Made docs site point to latest stable release: https://hdmf-zarr.readthedocs.io/en/stable/ instead of "latest" tag. @rly [#254](https://github.com/hdmf-dev/hdmf-zarr/pull/254)
* Removed GitHub Actions workflow that automatically generated GitHub pre-releases on the "latest" tag on each commit to dev to simplify maintenance. @rly [#254](https://github.com/hdmf-dev/hdmf-zarr/pull/254)
* Clarified docs and updated links to say that only Zarr v2 is currently supported. @rly [#257](https://github.com/hdmf-dev/hdmf-zarr/pull/257)
* Removed `ZarrIO.get_zarr_parent_path` and `ZarrIO.is_zarr_file` methods. @rly [#256](https://github.com/hdmf-dev/hdmf-zarr/pull/256)
* Fixed bug in how links and references are stored in the Zarr file. They are now written as relative paths from the Zarr file, using "." to indicate the current file. This is how hdmf-zarr wrote internal links and references pre-0.10.0. @rly [#256](https://github.com/hdmf-dev/hdmf-zarr/pull/256)


## 0.10.0 (December 18, 2024)

### Enhancements
* Added initial refactor of export, supporting references and internal/external links from Zarr to Zarr. This will introduce breaking changes that could lead to existing exported files to be invalid. This update removes '.' as the object default file source. @mavaylon1 [#194](https://github.com/hdmf-dev/hdmf-zarr/pull/194)
* Added support for Pathlib paths. @mavaylon1 [#212](https://github.com/hdmf-dev/hdmf-zarr/pull/212)
* Updated packages used for testing and readthedocs configuration. @mavaylon1, @rly [#214](https://github.com/hdmf-dev/hdmf-zarr/pull/214)
* Add `force_overwite` parameter for `ZarrIO.__init__` to allow overwriting an existing file or directory. @oruebel [#229](https://github.com/hdmf-dev/hdmf-zarr/pull/229)
* Remove allowance of `hdmf.Array` in `__init__` of `AbstractZarrTableDataset` and `ZarrDataset` to be compatible with HDMF 4.0. @rly [#236](https://github.com/hdmf-dev/hdmf-zarr/pull/236)
* Remove support for python 3.8 and added testing for Python 3.13. @mavaylon1 [#240](https://github.com/hdmf-dev/hdmf-zarr/pull/240)
* Added `NWBZarrIO.read_nwb` convenience method to simplify reading an NWB file. @oruebel [#226](https://github.com/hdmf-dev/hdmf-zarr/pull/226)
* Updated optional dependency groups in `pyproject.toml` and GitHub Actions workflows. @rly, @mavaylon1 [#239](https://github.com/hdmf-dev/hdmf-zarr/pull/239)
* Applied black code formatter. @rly [#247](https://github.com/hdmf-dev/hdmf-zarr/pull/247)

### Bug Fixes
* Fix reading of cached specs and caching of specs during export. @rly [#232](https://github.com/hdmf-dev/hdmf-zarr/pull/232)
* Fix hiding of pynwb compatibility errors. @rly [242](https://github.com/hdmf-dev/hdmf-zarr/pull/242)


## 0.9.0 (September 16, 2024)

### Enhancements
* Added support for appending a dataset of references. @mavaylon1 [#203](https://github.com/hdmf-dev/hdmf-zarr/pull/203)
* NWBZarrIO load_namespaces=True by default. @mavaylon1 [#204](https://github.com/hdmf-dev/hdmf-zarr/pull/204)
* Added test for opening file with consolidated metadata from DANDI. @mavaylon1 [#206](https://github.com/hdmf-dev/hdmf-zarr/pull/206)
* Add dimension labels compatible with xarray. @mavaylon1 [#207](https://github.com/hdmf-dev/hdmf-zarr/pull/207)
* Added link_data --> clear_cache relationship to support repacking zarr nwbfiles: [#215](https://github.com/hdmf-dev/hdmf-zarr/pull/215)


## 0.8.0 (June 4, 2024)

### Bug Fixes
* Fixed bug when opening a file in with `mode=r+`. The file will open without using the consolidated metadata. @mavaylon1 [#182](https://github.com/hdmf-dev/hdmf-zarr/issues/182)
* Fixed bug on how we access scalar arrays. Added warning filter for Zarr deprecation of NestedDirectoryStore. Fixed bug on how we write a dataset of references. @mavaylon1 [#195](https://github.com/hdmf-dev/hdmf-zarr/pull/195)


## 0.7.0 (May 2, 2024)

### Enhancements
* Added support for python 3.12. @mavaylon1 [#172](https://github.com/hdmf-dev/hdmf-zarr/pull/172)
* Added support for forcing read of files without consolidated metadata using  `mode=r-` in `ZarrIO`. @oruebel [#183](https://github.com/hdmf-dev/hdmf-zarr/pull/183)
- Updated testing to not install in editable mode and not run `coverage` by default. @rly [#188](https://github.com/hdmf-dev/hdmf-zarr/pull/188)

### Docs
* Removed `linkable` from the documentation to keep in line with `hdmf-schema-language`. @mavaylon1 [#180](https://github.com/hdmf-dev/hdmf-zarr/pull/180)

### Bug Fixes
* Fixed bug in `ZarrIO.__open_file_consolidated` that led to remote files being opened without consolidated metadata. @oruebel  [#184](https://github.com/hdmf-dev/hdmf-zarr/pull/184)
* Fixed minor bug where `ZarrIO.__open_file_consolidated` used properties of `ZarrIO` instead of the provided input parameters. @oruebel [#183](https://github.com/hdmf-dev/hdmf-zarr/pull/183)


## 0.6.0 (February 21, 2024)

### Enhancements
* Enhanced `ZarrIO` and `ZarrDataIO` to infer io settings (e.g., chunking and compression) from HDF5 datasets to preserve storage settings on export if possible @oruebel [#153](https://github.com/hdmf-dev/hdmf-zarr/pull/153)
* Updated writing references in compound datasets to same-sized array, rather than iteratively as an array of lists. @sneakers-the-rat [#146](https://github.com/hdmf-dev/hdmf-zarr/pull/146)

### Bug Fixes
* Fixed bug when converting HDF5 datasets with unlimited dimensions @oruebel [#155](https://github.com/hdmf-dev/hdmf-zarr/pull/155)
* Fixed bug resolving bytes dtype when exporting from Zarr to Zarr @oruebel [#161](https://github.com/hdmf-dev/hdmf-zarr/pull/161)
* Adjusted gallery tests to not fail on deprecation warnings from pandas. @rly [#157](https://github.com/hdmf-dev/hdmf-zarr/pull/157)
* Fixed bug in `pyproject.toml` where duplicate versions of `numcodec` where specified. @oruebel [#163](https://github.com/hdmf-dev/hdmf-zarr/pull/163)

### Internal Fixes
* Updated actions in `deploy_release.yml` workflow to avoid use of deprecated Node.js 16. @oruebel [#165](https://github.com/hdmf-dev/hdmf-zarr/pull/165)


## 0.5.0 (December 8, 2023)

### Enhancements
* Added a new default to consolidate metadata in order more efficeintly traverse storage contents. @mavaylon1 [#142](https://github.com/hdmf-dev/hdmf-zarr/pull/142)
* Fix linking for FSSpec and support passing of `storage_options` required reading data from S3 #138. @alejoe91 [#120](https://github.com/hdmf-dev/hdmf-zarr/pull/138)
* Updated versioning to hatch-vcs and deprecated setup.py in full transition to `pyproject.toml`. @mavaylon1 [#143](https://github.com/hdmf-dev/hdmf-zarr/pull/143)

## 0.4.0 (October 3, 2023)

### Enhancements
* Enhanced ZarrIO to resolve object references lazily on read similar to HDMF's `HDF5IO` backend. @mavaylon1 [#120](https://github.com/hdmf-dev/hdmf-zarr/pull/120)
* Updated storage of references to also save the ``object_id`` and ``source_object_id``. While not strictly necessary this information is useful for validation and rigor of references. @oruebel [#57](https://github.com/hdmf-dev/hdmf-zarr/pull/57)

### New Features
* Added parallel write support for the ``ZarrIO`` for datasets wrapped with ``GenericDataChunkIterator``. @CodyCBakerPhD [#118](https://github.com/hdmf-dev/hdmf-zarr/pull/118) @oruebel [#128](https://github.com/hdmf-dev/hdmf-zarr/pull/128)

### Dependencies
* Updated HDMF and PyNWB version to the most recent release @mavaylon1 [#120](https://github.com/hdmf-dev/hdmf-zarr/pull/120)
* Updated minimum Python version from 3.7 to 3.8 @mavaylon1 [#120](https://github.com/hdmf-dev/hdmf-zarr/pull/120)
* Added ``threadpoolctl`` dependency for parallel write. @CodyCBakerPhD [#118](https://github.com/hdmf-dev/hdmf-zarr/pull/118)
* Added support for specifying optional dependencies and add optional dependency for ``tqdm`` used in parallel write. @CodyCBakerPhD [#118](https://github.com/hdmf-dev/hdmf-zarr/pull/118)

### Bug fixes
* Fixed error in deploy workflow. @mavaylon1 [#109](https://github.com/hdmf-dev/hdmf-zarr/pull/109)
* Fixed build error for ReadtheDocs by degrading numpy for python 3.7 support. @mavaylon1 [#115](https://github.com/hdmf-dev/hdmf-zarr/pull/115)
* Fixed bug in the resolution of references to Containers. Previously references were only resolved to Builders. @mavaylon1 [#120](https://github.com/hdmf-dev/hdmf-zarr/pull/120)


## 0.3.0 (July 21, 2023)

### New Features
* Added support, tests, and docs for using ``DirectoryStore``, ``TempStore``, and
  ``NestedDirectoryStore`` Zarr storage backends with ``ZarrIO`` and ``NWBZarrIO``.
  @oruebel [#62](https://github.com/hdmf-dev/hdmf-zarr/pull/62)

### Minor enhancements
* Updated handling of references on read to simplify future integration of file-based Zarr
  stores (e.g., ZipStore or database stores). @oruebel [#62](https://github.com/hdmf-dev/hdmf-zarr/pull/62)
* Added ``can_read`` classmethod to ``ZarrIO``. @bendichter [#97](https://github.com/hdmf-dev/hdmf-zarr/pull/97)

### Test suite enhancements
* Modularized unit tests to simplify running tests for multiple Zarr storage backends.
  @oruebel [#62](https://github.com/hdmf-dev/hdmf-zarr/pull/62)
* Fixed CI testing of minimum and optional installation requirement. @rly
  [#99](https://github.com/hdmf-dev/hdmf-zarr/pull/99)
* Updated tests to handle upcoming changes to ``HDMFIO``. @rly
  [#102](https://github.com/hdmf-dev/hdmf-zarr/pull/102)


### Docs
* Added developer documentation on how to integrate new storage backends with ZarrIO. @oruebel
  [#62](https://github.com/hdmf-dev/hdmf-zarr/pull/62)

### API Changes
* Removed unused ``filepath`` argument from ``ZarrIO.get_builder_exists_on_disk`` [#62](https://github.com/hdmf-dev/hdmf-zarr/pull/62)

### Bug fixes
* Fixed error in nightly CI. @rly [#93](https://github.com/hdmf-dev/hdmf-zarr/pull/93)

## 0.2.0 (January 6, 2023)

### Bugs
* Updated the storage of links/references to use paths relative to the current Zarr file to avoid breaking
  links/reference when moving Zarr files @oruebel [#46](https://github.com/hdmf-dev/hdmf-zarr/pull/46)
* Fixed bugs in requirements defined in setup.py @oruebel [#46](https://github.com/hdmf-dev/hdmf-zarr/pull/46)
* Fixed bug regarding Sphinx external links @mavaylon1 [#53](https://github.com/hdmf-dev/hdmf-zarr/pull/53)
* Updated gallery tests to use test_gallery.py and necessary package dependencies
  @mavaylon1 [#53](https://github.com/hdmf-dev/hdmf-zarr/pull/53)
* Updated dateset used in conversion tutorial, which caused warnings
  @oruebel [#56](https://github.com/hdmf-dev/hdmf-zarr/pull/56)

### Docs
* Added tutorial illustrating how to create a new NWB file with NWBZarrIO
  @oruebel [#46](https://github.com/hdmf-dev/hdmf-zarr/pull/46)
* Added docs for describing the mapping of HDMF schema to Zarr storage
  @oruebel [#48](https://github.com/hdmf-dev/hdmf-zarr/pull/48)
* Added ``docs/gallery/resources`` for storing local files used by the tutorial galleries
  @oruebel [#61](https://github.com/hdmf-dev/hdmf-zarr/pull/61)
* Removed dependency on ``dandi`` library for data download in the conversion tutorial by storing the NWB files as
  local resources @oruebel [#61](https://github.com/hdmf-dev/hdmf-zarr/pull/61)

## 0.1.0 (August 23, 2022)

### New features

* Created new optional Zarr-based I/O backend for writing files using Zarr's `zarr.store.DirectoryStore` backend,
  including support for iterative write, chunking, compression, simple and compound data types, links, object
  references, namespace and spec I/O.
